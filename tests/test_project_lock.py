"""用独立进程验证 IOC 写操作的锁边界，全部使用临时仓库和数据库。"""

import multiprocessing
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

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


@pytest.mark.parametrize("invalid", [
    None, "", "A", "1invalid", "bad_name", "../Bad", "Bad\0Name", "A" * (settings.MAX_NAME_LENGTH + 1),
])
def test_lock_validates_all_names_before_creating_lock_files(invalid):
    with pytest.raises(ValueError, match="invalid IOC name"):
        with IOC._project_lock("Alpha", invalid):
            pytest.fail("无效名称不应取得项目锁")
    assert not Path(settings.IOC_REPOSITORY_HOME).exists()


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


def test_validate_project_path_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(ioc, "get_state_manager", lambda: pytest.fail("校验路径无需查询数据库"))
    root = Path(settings.IOC_REPOSITORY_HOME)
    assert IOC._validate_project_path("Alpha", allow_missing=True) is False
    with pytest.raises(IocNotFoundError):
        IOC._validate_project_path("Alpha")
    assert not root.exists()
    (root / "Alpha").mkdir(parents=True)
    assert IOC._validate_project_path("Alpha") is True
    for path in (str(tmp_path), "../Bad", "Alpha/src"):
        with pytest.raises(ValueError, match="invalid IOC name"):
            IOC._validate_project_path(path, allow_missing=True)


def test_record_operation_does_not_access_project_path(monkeypatch):
    obj = IOC.create("Alpha")
    monkeypatch.setattr(
        obj, "_validate_project_path", lambda *args, **kwargs: pytest.fail("记录操作无需访问项目目录")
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


def test_case_check_by_name_without_project_or_repository():
    ioc_state_manager.get_state_manager().create_ioc("Alpha")
    IOC._check_case_conflict("Alpha")
    IOC._check_case_conflict("ALPHA", exclude_name="Alpha")
    with pytest.raises(IocExistsError, match="Alpha"):
        IOC._check_case_conflict("alpha")
    assert not Path(settings.IOC_REPOSITORY_HOME).exists()


@pytest.mark.parametrize("entry", ["file", "directory", "registration"])
def test_case_conflicts_block_creation_copy_and_rename_before_staging(entry, monkeypatch):
    obj = IOC.create("Alpha")
    path = Path(settings.IOC_REPOSITORY_HOME, "beta")
    if entry == "file":
        path.touch()
    elif entry == "directory":
        path.mkdir()
    else:
        obj.state_manager.create_ioc("beta")
    monkeypatch.setattr(IOC, "_staging_dir", lambda self: pytest.fail("不应暂存"))
    for operation in (
        lambda: IOC.create("Beta", force=True),
        lambda: IOC.copy("Alpha", "Beta", force=True),
        lambda: obj.rename("Beta"),
    ):
        with pytest.raises(IocExistsError):
            operation()
        assert IOC("Beta").presence == "absent"
        assert obj.name == "Alpha" and obj.presence == "intact"


@pytest.mark.parametrize("presence", ["intact", "dir_lost", "record_lost"])
@pytest.mark.parametrize("copy", [False, True])
def test_existing_target_requires_force_before_staging(presence, copy, monkeypatch):
    IOC.create("Source")
    target = IOC("Target")
    if presence != "dir_lost":
        Path(target.dir_path).mkdir()
    if presence != "record_lost":
        target.state_manager.create_ioc(target.name)

    def create(force):
        if copy:
            return IOC.copy("Source", target.name, force=force)
        return IOC.create(target.name, force=force)

    with monkeypatch.context() as patch:
        patch.setattr(IOC, "_staging_dir", lambda self: pytest.fail("不应暂存"))
        with pytest.raises(IocExistsError, match=target.name):
            create(force=False)
    assert target.presence == presence
    assert create(force=True).presence == "intact"


def test_symlinks_are_rejected_for_reads_writes_and_targets(tmp_path):
    src = IOC.create("Alpha")
    link = IOC("Alias")
    Path(link.dir_path).symlink_to(tmp_path, target_is_directory=True)
    for operation in (
        lambda: link.presence,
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
        IOC.copy("Alpha", "../Bad")
    with pytest.raises(ValueError):
        obj.rename("../Bad")
    assert not Path(settings.IOC_REPOSITORY_HOME).exists()


def test_allow_missing_does_not_allow_regular_files():
    path = Path(IOC("Alpha").dir_path)
    path.parent.mkdir()
    path.write_text("keep")
    with pytest.raises(NotADirectoryError):
        _ = IOC("Alpha").presence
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


def test_case_only_rename_and_nested_operations(monkeypatch):
    obj = IOC.create("Alpha")
    with monkeypatch.context() as patch:
        patch.setattr(IOC, "__init__", lambda *args: pytest.fail("重命名无需构造目标实例"))
        obj.rename("ALPHA")
    assert obj.presence == "intact"
    obj.config_edit("true")
    obj.refresh()
    assert list(IOC.list_repository("ioc")) == ["ALPHA"]


def test_case_only_rename_cannot_take_another_registration():
    obj = IOC.create("Alpha")
    obj.state_manager.create_ioc("ALPHA")
    with pytest.raises(IocExistsError, match="ALPHA"):
        obj.rename("ALPHA", force=True)
    assert obj.name == "Alpha" and obj.presence == "intact"
    assert IOC("ALPHA").presence == "dir_lost"


def test_refresh_rejects_case_conflict_when_restoring_registration():
    obj = IOC.create("Alpha")
    obj.state_manager.delete_ioc(obj.name)
    obj.state_manager.create_ioc("alpha")
    with pytest.raises(IocExistsError, match="alpha"):
        obj.refresh()
    assert obj.presence == "record_lost"
    assert IOC("alpha").presence == "dir_lost"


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


def test_create_checks_presence_under_lock_before_staging(monkeypatch):
    manager = ioc_state_manager.get_state_manager()
    exists = manager.ioc_exists
    reads = []

    def track_read(name):
        assert any(key[-1] == name.lower() for key in ioc._project_lock_state.held)
        assert not list(Path(settings.IOC_REPOSITORY_HOME).glob(".ioc-*"))
        reads.append(name)
        return exists(name)

    monkeypatch.setattr(manager, "ioc_exists", track_read)
    IOC.create("Alpha")
    assert reads == ["Alpha"]


def test_failed_rollback_leaves_backup_named_after_target(monkeypatch):
    obj = IOC.create("Alpha")
    target = Path(obj.dir_path)
    (target / "original").write_text("keep")
    rename = Path.rename

    def fail_install_and_restore(path, dest):
        if dest == target:
            raise OSError("模拟安装和恢复失败")
        return rename(path, dest)

    monkeypatch.setattr(Path, "rename", fail_install_and_restore)
    with pytest.raises(OSError, match="模拟安装和恢复失败"):
        IOC.create(obj.name, force=True)

    backup, = target.parent.glob(".ioc-Alpha-*.previous")
    assert (backup / "original").read_text() == "keep"


@pytest.mark.parametrize("fail_install", [False, True])
def test_install_backs_up_directory_present_at_replacement(monkeypatch, fail_install):
    obj = IOC("Alpha")
    target = Path(obj.dir_path)
    prepare_directory = IOC._prepare_directory
    rename = Path.rename

    def prepare(self, staged_path):
        prepare_directory(self, staged_path)
        target.mkdir()
        (target / "original").write_text("keep")

    def install(path, dest):
        if dest == target and path.name == "new":
            backup, = target.parent.glob(".ioc-Alpha-*.previous")
            assert (backup / "original").read_text() == "keep"
            if fail_install:
                raise OSError("模拟安装失败")
        return rename(path, dest)

    monkeypatch.setattr(IOC, "_prepare_directory", prepare)
    monkeypatch.setattr(Path, "rename", install)
    if fail_install:
        with pytest.raises(OSError, match="模拟安装失败"):
            IOC.create(obj.name, force=True)
        assert obj.presence == "record_lost"
        assert (target / "original").read_text() == "keep"
    else:
        IOC.create(obj.name, force=True)
        assert obj.presence == "intact"
        assert not (target / "original").exists()
    assert not list(target.parent.glob(".ioc-Alpha-*.previous"))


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
