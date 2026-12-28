"""用独立进程验证 IOC 写操作的锁边界，全部使用临时仓库和数据库。"""

import multiprocessing
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from core import ioc, ioc_state_manager, settings
from core.ioc import IOC, IocExistsError, IocNotFoundError, IssueCode, IssueLevel


@pytest.fixture(autouse=True)
def repository(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "IOC_REPOSITORY_HOME", str(tmp_path / "ioc"))
    monkeypatch.setattr(settings, "DEFAULT_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setattr(settings, "PROJECT_LOCK_TIMEOUT", 0.1)
    monkeypatch.setattr(ioc_state_manager, "_shared", None)
    monkeypatch.setattr(ioc_state_manager, "_shared_pid", None)
    ioc_state_manager.IocStateManager.initialize()
    yield
    if ioc_state_manager._shared is not None:
        ioc_state_manager._shared.close()


def test_init_validates_name_without_accessing_repository_or_database(monkeypatch):
    monkeypatch.setattr(ioc, "get_state_manager", lambda: pytest.fail("不应访问数据库"))
    for invalid in (None, "A", "1invalid", "../Bad", "A" * (settings.MAX_NAME_LENGTH + 1)):
        with pytest.raises(ValueError):
            IOC(invalid)
    obj = IOC("Alpha")
    with pytest.raises(AttributeError):
        obj.name = "Beta"
    assert not Path(settings.IOC_REPOSITORY_HOME).exists()


def test_each_project_name_is_validated_once(monkeypatch):
    validate = Mock(wraps=ioc.check_ioc_name)
    monkeypatch.setattr(ioc, "check_ioc_name", validate)
    obj = IOC.create("Alpha")
    obj.refresh()
    assert obj.presence == "intact"
    validate.assert_called_once_with("Alpha")
    validate.reset_mock()
    copied = IOC.copy("Alpha", "Beta")
    copied.rename("Gamma")
    assert validate.call_args_list == [call("Alpha"), call("Beta"), call("Gamma")]
    assert copied.name == "Gamma" and Path(copied.dir_path).name == "Gamma"


def test_missing_directory_policy_on_reentry_and_after_delete():
    obj = IOC("Alpha")
    with IOC._project_lock("Alpha"), IOC._project_lock("alpha"):
        assert not Path(obj.dir_path).exists()
        with pytest.raises(IocNotFoundError):
            obj.src_add([])
    IOC.create("Alpha")
    obj.src_list()
    IOC("Alpha").delete(force=True, prune=True)
    with pytest.raises(IocNotFoundError):
        obj.src_list()
    with pytest.raises(IocNotFoundError):
        obj.src_add([])


def test_lock_only_uses_names(tmp_path, monkeypatch):
    root = Path(settings.IOC_REPOSITORY_HOME)
    root.mkdir()
    (root / "File").touch()
    (root / "Alias").symlink_to(tmp_path)
    monkeypatch.setattr(ioc, "get_state_manager", lambda: pytest.fail("锁不能查询数据库"))
    with IOC._project_lock("Missing", "Alias", "File", "file"):
        assert not (root / "Missing").exists()
        assert {p.name for p in (root / ".locks").iterdir()} == {
            "missing.lock", "alias.lock", "file.lock",
        }


def test_waiter_does_not_use_old_lock_after_rename(monkeypatch):
    obj = IOC.create("Alpha")
    waiting = threading.Event()
    flock = ioc.fcntl.flock

    def notify_on_contention(fd, operation):
        try:
            return flock(fd, operation)
        except BlockingIOError:
            waiting.set()
            raise

    monkeypatch.setattr(settings, "PROJECT_LOCK_TIMEOUT", 3)
    monkeypatch.setattr(ioc.fcntl, "flock", notify_on_contention)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with IOC._project_lock("Alpha"):
            result = pool.submit(obj.delete, force=True, prune=True)
            assert waiting.wait(2)
            obj.rename("Beta")
        with pytest.raises(IocNotFoundError, match="Alpha 已重命名"):
            result.result(timeout=3)
    assert obj.name == "Beta" and obj.presence == "intact"


def test_record_operation_does_not_access_project_path(monkeypatch):
    obj = IOC.create("Alpha")
    monkeypatch.setattr(
        obj, "_validate_project_path", lambda **kwargs: pytest.fail("记录操作无需访问项目目录")
    )
    obj.record_operation(IssueLevel.INFO, IssueCode.CREATE, "test")
    assert obj.state_data.issues[-1].message == "test"


def test_record_operation_defers_state_read_until_requested(monkeypatch):
    obj = IOC.create("Alpha")
    read_state = Mock(wraps=obj._read_state)
    monkeypatch.setattr(obj, "_read_state", read_state)
    obj.record_operation(IssueLevel.INFO, IssueCode.CREATE, "first")
    obj.record_operation(IssueLevel.INFO, IssueCode.CREATE, "second")
    read_state.assert_not_called()
    state = obj.state_data
    assert [entry.message for entry in state.issues[-2:]] == ["first", "second"]
    assert obj.state_data is state
    read_state.assert_called_once_with()
    obj.record_operation(IssueLevel.INFO, IssueCode.CREATE, "third")
    read_state.assert_called_once_with()
    assert obj.state_data.issues[-1].message == "third"
    obj.delete(force=True)
    assert obj.state_data is None


@pytest.mark.parametrize("force", [False, True])
def test_rename_never_registers_unregistered_project(force):
    obj = IOC.create("Alpha")
    obj.state_manager.delete_ioc(obj.name)
    with pytest.raises(IocNotFoundError, match="未登记"):
        obj.rename("Beta", force=force)
    assert obj.name == "Alpha" and obj.presence == "record_lost"
    assert IOC("Beta").presence == "absent"
    assert Path(obj.src_path).is_dir()


def test_name_conflicts_still_block_creation_copy_and_rename():
    obj = IOC.create("Alpha")
    Path(settings.IOC_REPOSITORY_HOME, "beta").touch()
    for operation in (
        lambda: IOC.create("Beta", force=True),
        lambda: IOC.copy("Alpha", "Beta", force=True),
        lambda: obj.rename("Beta"),
    ):
        with pytest.raises(IocExistsError):
            operation()
        assert IOC("Beta").presence == "absent"
        assert obj.name == "Alpha" and obj.presence == "intact"


def test_symlinks_are_rejected_for_reads_writes_and_targets(tmp_path):
    src = IOC.create("Alpha")
    link = IOC("Alias")
    Path(link.dir_path).symlink_to(tmp_path, target_is_directory=True)
    for operation in (
        link.src_list,
        link.config_show,
        lambda: link.delete(force=True, prune=True),
        lambda: IOC.create("Alias", force=True),
        lambda: IOC.copy("Alpha", "Alias", force=True),
        lambda: IOC.copy("Alias", "Beta"),
        lambda: src.rename("Alias", force=True),
    ):
        with pytest.raises(ValueError, match="符号链接"):
            operation()
    assert Path(link.dir_path).is_symlink()
    assert src.presence == "intact"


def test_invalid_targets_rejected_before_lock_files_are_created():
    obj = IOC("Alpha")
    with pytest.raises(ValueError):
        with IOC._project_lock("Alpha", "../Bad"):
            pytest.fail("不应允许锁文件路径逃逸")
    with pytest.raises(ValueError):
        IOC.copy("Alpha", "../Bad")
    with pytest.raises(ValueError):
        obj.rename("../Bad")
    assert not Path(settings.IOC_REPOSITORY_HOME).exists()


def test_allow_missing_does_not_allow_regular_files():
    path = Path(IOC("Alpha").dir_path)
    path.parent.mkdir()
    path.write_text("keep")
    with pytest.raises(NotADirectoryError):
        IOC.create("Alpha", force=True)
    assert path.read_text() == "keep"


def test_force_rename_can_finish_after_directory_was_moved():
    obj = IOC.create("Alpha")
    dest = IOC("Beta")
    Path(obj.dir_path).rename(dest.dir_path)
    with pytest.raises(IocNotFoundError):
        obj.rename(dest.name)
    obj.rename(dest.name, force=True)
    assert obj.name == dest.name
    assert obj.presence == "intact"
    assert IOC("Alpha").presence == "absent"


def test_copy_locks_both_names_through_staging(monkeypatch):
    src = IOC.create("Alpha")
    Path(src.src_path, "a.db").write_text("original")
    ctx = multiprocessing.get_context("fork")
    staged, resume = ctx.Event(), ctx.Event()
    prepare = IOC._prepare_directory

    def pause_copy(self, path, **kwargs):
        if self.name == "Beta":
            staged.set()
            assert resume.wait(10)
        return prepare(self, path, **kwargs)

    monkeypatch.setattr(IOC, "_prepare_directory", pause_copy)
    worker = ctx.Process(target=IOC.copy, args=("Alpha", "Beta"))
    worker.start()
    try:
        assert staged.wait(5)
        with pytest.raises(TimeoutError):
            src.src_delete(["a.db"])
        with pytest.raises(TimeoutError):
            IOC.create("BETA", force=True)
        # 复制暂停时，其他项目仍能完成建库和数据库提交。
        assert IOC.create("Gamma").presence == "intact"
    finally:
        resume.set()
        worker.join(5)
    assert worker.exitcode == 0
    assert Path(IOC("Beta").src_path, "a.db").read_text() == "original"
    src.delete(force=True, prune=True)
    IOC("Beta").rename("Alpha")


def test_all_writers_wait_before_checking_or_changing_files(monkeypatch):
    obj = IOC.create("Beta")
    monkeypatch.setattr(settings, "PROJECT_LOCK_TIMEOUT", 0)
    operations = [
        lambda: IOC.create("Beta", force=True),
        lambda: IOC.copy("Beta", "Alpha"),
        lambda: IOC.copy("Alpha", "Beta"),
        lambda: obj.rename("Alpha"),
        lambda: IOC("Alpha").rename("Beta"),
        lambda: obj.delete(force=True, prune=True),
        lambda: obj.src_add([]),
        lambda: obj.src_delete([]),
        lambda: obj.src_restore("abcd", ["file.db"]),
        lambda: obj.config_edit("false"),
        lambda: obj.config_update("missing"),
        lambda: obj.config_apply("missing"),
        lambda: obj.record_operation(IssueLevel.INFO, IssueCode.CREATE, "test"),
        obj.refresh,
    ]
    with ThreadPoolExecutor(max_workers=1) as pool, IOC._project_lock("beta"):
        for operation in operations:
            with pytest.raises(TimeoutError, match="beta"):
                pool.submit(operation).result(timeout=2)
        assert isinstance(pool.submit(IOC.refresh_all).result(timeout=2)["Beta"], TimeoutError)
        # 双项目操作在第二把锁超时后必须释放第一把。
        assert IOC.create("Alpha").presence == "intact"
    assert obj.presence == "intact"


def test_process_exit_releases_lock():
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()

    def hold_lock():
        with IOC._project_lock("Alpha"):
            ready.set()
            ctx.Event().wait(10)

    worker = ctx.Process(target=hold_lock)
    worker.start()
    try:
        assert ready.wait(5)
        with pytest.raises(TimeoutError):
            IOC.create("Alpha")
    finally:
        worker.kill()
        worker.join(5)
    assert IOC.create("Alpha").presence == "intact"


def test_waiter_checks_presence_after_first_create(monkeypatch):
    ctx = multiprocessing.get_context("fork")
    waiting = ctx.Event()
    obj = IOC("Alpha")
    monkeypatch.setattr(settings, "PROJECT_LOCK_TIMEOUT", 3)

    def competing_create():
        # fork 继承了父进程的线程局部变量，仍须独立获取锁。
        import fcntl

        flock = fcntl.flock

        def notify_on_contention(fd, operation):
            try:
                return flock(fd, operation)
            except BlockingIOError:
                waiting.set()
                raise

        fcntl.flock = notify_on_contention
        with pytest.raises(IocExistsError):
            IOC.create("Alpha")

    with IOC._project_lock(obj.name):
        worker = ctx.Process(target=competing_create)
        worker.start()
        assert waiting.wait(5)
        IOC.create("Alpha")
    worker.join(5)
    assert worker.exitcode == 0
    assert obj.presence == "intact"


def test_case_only_rename_and_nested_operations():
    obj = IOC.create("Alpha")
    obj.rename("ALPHA")
    assert obj.presence == "intact"
    obj.config_edit("true")
    obj.refresh()
    assert list(IOC.list_repository("ioc")) == ["ALPHA"]


def test_writes_reuse_presence_under_project_lock(monkeypatch):
    manager = ioc_state_manager.get_state_manager()
    exists = Mock(wraps=manager.ioc_exists)
    monkeypatch.setattr(manager, "ioc_exists", exists)

    for name, operation in [
        ("Alpha", lambda: IOC.create("Alpha")),
        ("Alpha", lambda: IOC.create("Alpha", force=True)),
        ("Beta", lambda: IOC.copy("Alpha", "Beta")),
        ("Beta", lambda: IOC("Beta").delete(force=True, prune=True)),
    ]:
        exists.reset_mock()
        operation()
        exists.assert_called_once_with(name)


def test_presence_is_read_only_inside_write_transaction(monkeypatch):
    obj = IOC("Alpha")
    manager = obj.state_manager
    exists = manager.ioc_exists
    reads = []

    def track_read(name):
        reads.append((name, manager._in_tx))
        return exists(name)

    monkeypatch.setattr(manager, "ioc_exists", track_read)
    with IOC._project_lock(obj.name), obj._project_staging_dir() as staged_path:
        assert staged_path.is_dir()
        assert not reads
        manager.create_ioc(obj.name)
        with obj._project_write_transaction(staged_path, completed_message="已写入") as presence:
            assert presence == "dir_lost"
    assert reads == [("Alpha", True)]


def test_force_does_not_replace_directory_created_during_staging(monkeypatch):
    def prepare(self, staged_path):
        Path(self.dir_path).mkdir()
        Path(self.dir_path, "keep").touch()

    monkeypatch.setattr(IOC, "_prepare_directory", prepare)
    with pytest.raises(IocExistsError):
        IOC.create("Alpha", force=True)
    obj = IOC("Alpha")
    assert obj.presence == "record_lost"
    assert Path(obj.dir_path, "keep").is_file()


def test_refresh_all_skips_project_deleted_after_scan(monkeypatch):
    obj = IOC.create("Alpha")
    scan = IOC.list_repository

    def delete_after_scan(*flags):
        names = scan(*flags)
        obj.delete(force=True)
        return names

    monkeypatch.setattr(IOC, "list_repository", staticmethod(delete_after_scan))
    assert IOC.refresh_all() == {}
    assert obj.presence == "record_lost"
