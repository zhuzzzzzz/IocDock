"""用独立进程验证 IOC 写操作的锁边界，全部使用临时仓库和数据库。"""

import errno
import multiprocessing
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from core import ioc, ioc_state_manager, settings
from core.exceptions import DatabaseRollbackError, IocError, IocPartialSuccessError, IocRollbackError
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


def test_apply_staged_changes_checks_own_thread_and_lock_scope(tmp_path):
    obj = IOC("Alpha")
    staged = tmp_path / "staged"
    staged.mkdir()
    with IOC._project_lock("Beta"):
        with pytest.raises(RuntimeError, match="未持有 IOC 项目锁: Alpha"):
            obj._apply_staged_changes(staged)
        with IOC._project_lock("alpha"):
            with IOC._project_lock("Alpha"):
                obj._apply_staged_changes(staged)
                assert Path(obj.dir_path).is_dir()

            staged.mkdir()
            (staged / settings.CONFIG_FILE_NAME).write_text("new")
            with ThreadPoolExecutor(max_workers=1) as pool:
                with pytest.raises(RuntimeError, match="未持有 IOC 项目锁: Alpha"):
                    pool.submit(obj._apply_staged_changes, staged).result(timeout=2)
            obj._apply_staged_changes(staged, config_only=True)
            assert Path(obj.config_path).read_text() == "new"
        with pytest.raises(RuntimeError, match="未持有 IOC 项目锁: Alpha"):
            obj._apply_staged_changes(staged)
        assert Path(obj.config_path).read_text() == "new"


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


def test_check_project_dir_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(ioc, "get_state_manager", lambda: pytest.fail("校验路径无需查询数据库"))
    root = Path(settings.IOC_REPOSITORY_HOME)
    assert IOC._check_project_dir("Alpha", allow_missing=True) is False
    with pytest.raises(IocNotFoundError):
        IOC._check_project_dir("Alpha")
    assert not root.exists()
    (root / "Alpha").mkdir(parents=True)
    assert IOC._check_project_dir("Alpha") is True
    for path in (str(tmp_path), "../Bad", "Alpha/src"):
        with pytest.raises(ValueError, match="invalid IOC name"):
            IOC._check_project_dir(path, allow_missing=True)


def test_record_operation_does_not_access_project_path(monkeypatch):
    obj = IOC.create("Alpha")
    monkeypatch.setattr(
        obj, "_check_project_dir", lambda *args, **kwargs: pytest.fail("记录操作无需访问项目目录")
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
    monkeypatch.setattr(ioc.tempfile, "TemporaryDirectory", lambda **kwargs: pytest.fail("不应暂存"))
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
        patch.setattr(ioc.tempfile, "TemporaryDirectory", lambda **kwargs: pytest.fail("不应暂存"))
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
    init_directory = IOC._init_project_directory

    def pause_copy(path):
        staged.set()
        assert resume.wait(10)
        return init_directory(path)

    worker = ctx.Process(target=IOC.copy, args=("Alpha", "Beta"))
    # 仅让 fork 出的复制进程保留暂停逻辑。
    with monkeypatch.context() as patch:
        patch.setattr(IOC, "_init_project_directory", staticmethod(pause_copy))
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
    start, waiting = ctx.Event(), ctx.Event()
    obj = IOC("Alpha")
    monkeypatch.setattr(settings, "PROJECT_LOCK_TIMEOUT", 3)

    def competing_create():
        import fcntl

        flock = fcntl.flock

        def notify_on_contention(fd, operation):
            try:
                return flock(fd, operation)
            except BlockingIOError:
                waiting.set()
                raise

        fcntl.flock = notify_on_contention
        assert start.wait(5)
        with pytest.raises(IocExistsError):
            IOC.create("Alpha")

    worker = ctx.Process(target=competing_create)
    worker.start()
    try:
        with IOC._project_lock(obj.name):
            start.set()
            assert waiting.wait(5)
            IOC.create("Alpha")
    finally:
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


def test_refresh_restores_registration_without_inventing_creation_time():
    obj = IOC.create("Alpha")
    assert obj.state_data.created_at is not None
    obj.state_manager.delete_ioc(obj.name)

    state = obj.refresh()
    assert state.created_at is None
    assert state.checked_at is not None
    assert state.status_message and state.status_message != "尚未检查"
    assert any(issue.code == IssueCode.RECORD_RESET for issue in state.issues)


def test_refresh_preserves_registration_error(monkeypatch):
    obj = IOC.create("Alpha")
    obj.state_manager.delete_ioc(obj.name)
    error = sqlite3.OperationalError("模拟补登记失败")
    monkeypatch.setattr(obj.state_manager, "create_ioc", Mock(side_effect=error))

    with pytest.raises(sqlite3.OperationalError) as exc:
        obj.refresh()
    assert exc.value is error
    assert IOC.refresh_all()[obj.name] is error
    assert obj.presence == "record_lost"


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
        assert name.lower() in ioc._project_lock_state.held
        assert not list(Path(settings.IOC_REPOSITORY_HOME).glob(".ioc-*"))
        reads.append(name)
        return exists(name)

    monkeypatch.setattr(manager, "ioc_exists", track_read)
    IOC.create("Alpha")
    assert reads == ["Alpha"]


@pytest.mark.parametrize("config_only", [False, True])
def test_project_transaction_requires_lock_before_file_changes(config_only):
    obj = IOC("Alpha")
    target = Path(obj.dir_path)
    staged = target.parent / ".ioc-test"
    target.mkdir(parents=True)
    staged.mkdir(mode=0o700)
    Path(obj.config_path).write_text("old")
    config = staged / settings.CONFIG_FILE_NAME
    config.write_text("new")
    config.chmod(0o600)

    with pytest.raises(RuntimeError, match="未持有 IOC 项目锁: Alpha"):
        obj._apply_staged_changes(staged, config_only=config_only)

    assert staged.stat().st_mode & 0o777 == 0o700
    assert config.stat().st_mode & 0o777 == 0o600
    assert Path(obj.config_path).read_text() == "old"
    assert not (target.parent / ".backup").exists()


@pytest.mark.parametrize("config_only", [False, True])
@pytest.mark.parametrize("kind", ["file", "symlink", "missing"])
def test_project_transaction_rejects_invalid_staging_directory(tmp_path, config_only, kind):
    obj = IOC("Alpha")
    target = Path(obj.dir_path)
    staged = target.parent / ".ioc-test"
    target.mkdir(parents=True)
    Path(obj.config_path).write_text("old")
    if kind == "file":
        staged.write_text("invalid")
    elif kind == "symlink":
        (tmp_path / settings.CONFIG_FILE_NAME).write_text("new")
        staged.symlink_to(tmp_path)

    error = FileNotFoundError if kind == "missing" else NotADirectoryError
    with obj._project_lock(obj.name), pytest.raises(error) as exc:
        obj._apply_staged_changes(staged, config_only=config_only)
    assert str(staged) in str(exc.value)
    assert Path(obj.config_path).read_text() == "old"
    assert not (target.parent / ".backup").exists()


@pytest.mark.parametrize("kind", ["directory", "symlink", "missing"])
def test_project_transaction_rejects_invalid_staged_config(tmp_path, kind):
    obj = IOC("Alpha")
    target = Path(obj.dir_path)
    staged = target.parent / ".ioc-test"
    target.mkdir(parents=True)
    Path(obj.config_path).write_text("old")
    staged.mkdir()
    config = staged / settings.CONFIG_FILE_NAME
    if kind == "directory":
        config.mkdir(mode=0o700)
    elif kind == "symlink":
        outside = tmp_path / "outside.yaml"
        outside.write_text("new")
        outside.chmod(0o600)
        config.symlink_to(outside)

    error = FileNotFoundError if kind == "missing" else ValueError
    with obj._project_lock(obj.name), pytest.raises(error) as exc:
        obj._apply_staged_changes(staged, config_only=True)
    assert str(config) in str(exc.value)
    if kind == "symlink":
        assert outside.stat().st_mode & 0o777 == 0o600
    assert Path(obj.config_path).read_text() == "old"
    assert not (target.parent / ".backup").exists()


@pytest.mark.parametrize("config_only", [False, True])
def test_project_transaction_returns_backup_without_database_access(monkeypatch, config_only):
    monkeypatch.setattr(ioc, "get_state_manager", lambda: pytest.fail("项目事务不应访问数据库"))
    obj = IOC("Alpha")
    target = Path(obj.dir_path)
    staged = target.parent / ".ioc-test"
    with obj._project_lock(obj.name):
        target.mkdir()
        staged.mkdir()
        Path(obj.config_path).write_text("old")
        (staged / settings.CONFIG_FILE_NAME).write_text("new")
        backup = obj._apply_staged_changes(staged, config_only=config_only)
        assert Path(obj.config_path).read_text() == "new"
        assert backup.parent == target.parent / ".backup"
        previous = backup if config_only else backup / settings.CONFIG_FILE_NAME
        assert previous.read_text() == "old"


@pytest.mark.parametrize("copy", [False, True])
@pytest.mark.parametrize("fail_commit", [False, True])
def test_project_installed_before_database_and_backup_kept_until_commit(monkeypatch, copy, fail_commit):
    obj = IOC.create("Alpha")
    target = Path(obj.dir_path)
    original = target / "original"
    original.write_text("keep")
    if copy:
        src = IOC.create("Beta")
        Path(src.src_path, "test.db").write_text("copy")
    manager = obj.state_manager
    manager.update_ioc(obj.name, status_message="旧登记")
    manager.delete_issues(obj.name, ioc.IssueSource.OPERATION)
    transaction = manager.transaction

    def install():
        if copy:
            IOC.copy(src.name, obj.name, force=True)
        else:
            IOC.create(obj.name, force=True)

    @contextmanager
    def check_transaction():
        assert (target / "src" / ".gitkeep").is_file() and not original.exists()
        backup, = (target.parent / ".backup").iterdir()
        assert (backup / "original").read_text() == "keep"
        with transaction():
            yield
            assert backup.is_dir()
            if fail_commit:
                raise RuntimeError("模拟提交失败")
        assert backup.is_dir()

    monkeypatch.setattr(manager, "transaction", check_transaction)
    if fail_commit:
        with pytest.raises(IocPartialSuccessError, match="模拟提交失败") as exc:
            install()
        backup, = (target.parent / ".backup").iterdir()
        assert (backup / "original").read_text() == "keep"
        assert str(backup) in str(exc.value)
        assert manager.read_ioc(obj.name).status_message == "旧登记"
        assert manager.read_issues(obj.name) == []
    else:
        install()
        assert not list((target.parent / ".backup").iterdir())
        assert manager.read_ioc(obj.name).status_message == "尚未检查"
        issue, = manager.read_issues(obj.name)
        assert issue.code == (IssueCode.COPY if copy else IssueCode.CREATE)
    assert target.is_dir() and not original.exists()
    if copy:
        assert (target / "src" / "test.db").read_text() == "copy"
    assert not list(target.parent.glob(".ioc-*"))


@pytest.mark.parametrize("method", ["create_ioc", "add_issues"])
def test_database_write_failure_keeps_new_unregistered_project(monkeypatch, method):
    obj = IOC("Alpha")
    error = sqlite3.OperationalError("模拟写入失败")
    monkeypatch.setattr(obj.state_manager, method, Mock(side_effect=error))
    with pytest.raises(IocPartialSuccessError, match="模拟写入失败") as exc:
        IOC.create(obj.name)
    assert exc.value.__cause__ is error
    assert obj.dir_path in str(exc.value)
    assert obj.presence == "record_lost"
    assert (Path(obj.dir_path) / ".git").is_dir()


@pytest.mark.parametrize("interrupt_at", ["backup", "install", "rollback"])
def test_interrupt_during_project_transaction(monkeypatch, interrupt_at):
    obj = IOC.create("Alpha")
    target = Path(obj.dir_path)
    (target / "original").write_text("keep")
    backups = target.parent / ".backup"
    rename = Path.rename

    def interrupt_rename(path, dest):
        if interrupt_at == "rollback" and dest == target:
            if path.parent == backups:
                raise KeyboardInterrupt("回滚中断")
            raise KeyboardInterrupt("安装中断")
        result = rename(path, dest)
        if interrupt_at == "backup" and dest.parent == backups:
            raise KeyboardInterrupt("备份后中断")
        if interrupt_at == "install" and dest == target and path.parent != backups:
            raise KeyboardInterrupt("安装后中断")
        return result

    monkeypatch.setattr(Path, "rename", interrupt_rename)
    monkeypatch.setattr(obj.state_manager, "transaction", lambda: pytest.fail("不应开启写事务"))
    with pytest.raises(KeyboardInterrupt, match="回滚中断" if interrupt_at == "rollback" else "后中断"):
        IOC.create(obj.name, force=True)

    if interrupt_at == "rollback":
        backup, = backups.iterdir()
        assert (backup / "original").read_text() == "keep"
        assert not target.exists()
    else:
        assert (target / "original").read_text() == "keep"
        assert not list(backups.iterdir())
    assert not list(target.parent.glob(".ioc-*"))


@pytest.mark.parametrize("existing", [False, True])
def test_failed_rollback_keeps_timestamped_project_backup(monkeypatch, existing):
    obj = IOC.create("Alpha")
    target = Path(obj.dir_path)
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 29, 15, 30, 45)
    monkeypatch.setattr(ioc, "datetime", clock)
    first = target.parent / ".backup" / ".Alpha.20261229-153045"
    if existing:
        first.mkdir(parents=True)
        (first / "original").write_text("older")
    (target / "original").write_text("keep")
    rename = Path.rename
    install_error = OSError("模拟安装失败")
    restore_error = PermissionError("模拟恢复失败")

    def fail_install_and_restore(path, dest):
        if dest == target:
            raise install_error if path.name.startswith(".ioc-") else restore_error
        return rename(path, dest)

    monkeypatch.setattr(Path, "rename", fail_install_and_restore)
    with pytest.raises(IocRollbackError) as exc:
        IOC.create(obj.name, force=True)

    backup = first
    if existing:
        assert (first / "original").read_text() == "older"
        backup = first.parent / ".Alpha.20261229-153045-2"
    assert exc.value.original_error is install_error
    assert exc.value.rollback_error is restore_error
    assert exc.value.__cause__ is restore_error
    assert exc.value.backup_path == backup
    assert (backup / "original").read_text() == "keep"
    assert "内部" in IOC.list_repository("other")[".backup"][1]


def deny_rollback(action, operation, *args):
    if operation == "ROLLBACK" and action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@pytest.mark.parametrize("copy", [False, True])
def test_installed_project_reports_partial_success_when_database_rollback_fails(monkeypatch, copy):
    obj = IOC.create("Alpha")
    target = Path(obj.dir_path)
    (target / "original").write_text("keep")
    if copy:
        IOC.create("Beta")
    manager = obj.state_manager
    write_error = sqlite3.OperationalError("模拟记录失败")
    monkeypatch.setattr(manager, "add_issues", Mock(side_effect=write_error))
    manager._conn.set_authorizer(deny_rollback)

    with pytest.raises(IocPartialSuccessError, match="数据库回滚失败") as exc:
        if copy:
            IOC.copy("Beta", obj.name, force=True)
        else:
            IOC.create(obj.name, force=True)

    db_error = exc.value.__cause__
    assert isinstance(db_error, DatabaseRollbackError)
    assert db_error.original_error is write_error
    assert isinstance(db_error.rollback_error, sqlite3.Error)
    assert (target / "src" / ".gitkeep").is_file() and not (target / "original").exists()
    assert (exc.value.backup_path / "original").read_text() == "keep"


@pytest.mark.parametrize("db_rollback_fails", [False, True])
def test_failed_rename_rollback_reports_both_paths(monkeypatch, db_rollback_fails):
    obj = IOC.create("Alpha")
    old_dir = obj.dir_path
    new_dir = IOC("Beta").dir_path
    rename = ioc.os.rename
    write_error = sqlite3.OperationalError("模拟登记改名失败")
    restore_error = PermissionError("模拟目录改名回滚失败")

    def fail_restore(src, dst):
        if dst == old_dir:
            raise restore_error
        return rename(src, dst)

    monkeypatch.setattr(obj.state_manager, "update_ioc", Mock(side_effect=write_error))
    monkeypatch.setattr(ioc.os, "rename", fail_restore)
    if db_rollback_fails:
        obj.state_manager._conn.set_authorizer(deny_rollback)
    with pytest.raises(IocRollbackError) as exc:
        obj.rename("Beta")
    if db_rollback_fails:
        db_error = exc.value.original_error
        assert isinstance(db_error, DatabaseRollbackError)
        assert db_error.original_error is write_error
        assert isinstance(db_error.rollback_error, sqlite3.Error)
        obj.state_manager.connect()
    else:
        assert exc.value.original_error is write_error
    assert exc.value.rollback_error is restore_error
    assert exc.value.backup_path is None
    assert old_dir in str(exc.value) and new_dir in str(exc.value)
    assert Path(new_dir).is_dir() and obj.state_manager.ioc_exists("Alpha")


@pytest.mark.parametrize("savepoint", [False, True])
def test_database_rollback_failure_discards_connection(savepoint):
    manager = IOC.create("Alpha").state_manager
    original = RuntimeError("模拟业务失败")

    manager._conn.set_authorizer(deny_rollback)
    with pytest.raises(DatabaseRollbackError) as exc:
        with manager.transaction():
            manager.delete_ioc("Alpha")
            if savepoint:
                manager.delete_ioc("Missing")
            raise original
    assert not isinstance(exc.value, IocError)
    assert exc.value.db_path == manager.db_path
    assert exc.value.__cause__ is exc.value.rollback_error
    if savepoint:
        assert exc.value.savepoint.startswith("ioc_operation_")
        assert isinstance(exc.value.original_error, KeyError)
    else:
        assert exc.value.savepoint is None
        assert exc.value.original_error is original
    assert isinstance(exc.value.rollback_error, sqlite3.Error)
    assert manager._conn is None
    manager.connect()
    assert manager.ioc_exists("Alpha")


def test_backup_rejects_symlink_without_moving_project(tmp_path):
    obj = IOC.create("Alpha")
    target = Path(obj.dir_path)
    (target / "original").write_text("keep")
    outside = tmp_path / "outside"
    outside.mkdir()
    (target.parent / ".backup").symlink_to(outside)
    with pytest.raises(ValueError, match="备份目录不能是符号链接"):
        IOC.create(obj.name, force=True)
    assert (target / "original").read_text() == "keep"
    assert not list(outside.iterdir())


@pytest.mark.parametrize("install_errno", [None, errno.EEXIST, errno.ENOTEMPTY])
def test_install_backs_up_directory_present_at_replacement(monkeypatch, install_errno):
    obj = IOC("Alpha")
    target = Path(obj.dir_path)
    init_directory = IOC._init_project_directory
    rename = Path.rename

    def prepare(staged_path):
        assert staged_path.parent == target.parent
        assert staged_path.name.startswith(".ioc-")
        repository = init_directory(staged_path)
        target.mkdir()
        (target / "original").write_text("keep")
        return repository

    def install(path, dest):
        if dest == target and path.name.startswith(".ioc-"):
            backup, = (target.parent / ".backup").glob(".Alpha.*")
            assert (backup / "original").read_text() == "keep"
            if install_errno is not None:
                raise OSError(install_errno, "模拟安装失败")
        return rename(path, dest)

    monkeypatch.setattr(IOC, "_init_project_directory", staticmethod(prepare))
    monkeypatch.setattr(Path, "rename", install)
    if install_errno is not None:
        monkeypatch.setattr(obj.state_manager, "transaction", lambda: pytest.fail("不应开启写事务"))
        with pytest.raises(OSError, match="模拟安装失败") as exc:
            IOC.create(obj.name, force=True)
        assert exc.value.errno == install_errno
        assert obj.presence == "record_lost"
        assert (target / "original").read_text() == "keep"
    else:
        IOC.create(obj.name, force=True)
        assert obj.presence == "intact"
        assert not (target / "original").exists()
        assert target.stat().st_mode & 0o777 == 0o775
    assert not list(target.parent.glob(".ioc-*"))
    assert not list((target.parent / ".backup").iterdir())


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
