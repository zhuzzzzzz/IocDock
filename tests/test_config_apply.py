"""配置应用只创建全新项目，不巡检或修复已有项目。"""

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from core import ioc, settings
from core.cli_framework import dispatch
from core.commands import COMMANDS
from core.exceptions import IocPartialSuccessError
from core.ioc import IOC, IocConfig, IocConfigError, IocExistsError, IocNotFoundError
from core.ioc_state_manager import IocStateManager


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "IOC_REPOSITORY_HOME", str(tmp_path / "repo"))
    db = tmp_path / "state.db"
    IocStateManager.initialize(db)
    manager = IocStateManager(db)
    manager.connect()
    monkeypatch.setattr(ioc, "get_state_manager", lambda: manager)
    try:
        obj = IOC("Alpha")
        source = tmp_path / "config.yaml"
        IocConfig.create_template(source, "", obj.name)
        yield obj, source
    finally:
        manager.close()


def test_apply_creates_new_project_only_once(project):
    obj, source = project
    with pytest.raises(IocNotFoundError):
        obj.config_update(source)
    obj.config_apply(source)
    assert obj.presence == "intact"
    assert Path(obj.src_path, ".gitkeep").is_file()
    assert obj.repository.is_initialized()
    original_id = obj.state_data.id
    db_file = Path(obj.src_path, "test.db")
    db_file.write_text("original")
    head = obj.repository.commit("original project")

    source.write_text("# updated\n" + source.read_text())
    obj.config_apply(source)
    assert Path(obj.config_path).read_bytes() == source.read_bytes()
    assert obj.state_data.id == original_id
    assert obj.repository.head() == head
    assert db_file.read_text() == "original"


def test_apply_rejects_case_conflict_before_staging(project, monkeypatch):
    obj, source = project
    obj.state_manager.create_ioc("alpha")
    monkeypatch.setattr(ioc.tempfile, "TemporaryDirectory", lambda **kwargs: pytest.fail("不应暂存"))
    with pytest.raises(IocExistsError, match="alpha"):
        obj.config_apply(source)
    assert obj.presence == "absent"


def test_existing_config_writes_skip_case_checks_and_output(project, monkeypatch, capsys):
    obj, source = project
    IOC.create(obj.name)
    (Path(obj.dir_path).parent / "alpha").touch()
    check = Mock(side_effect=AssertionError("更新配置不应检查名称冲突"))
    monkeypatch.setattr(IOC, "_check_case_conflict", check)
    obj.config_update(source)
    obj.config_apply(source)
    obj.config_edit("true")
    check.assert_not_called()
    assert capsys.readouterr().out == ""
    assert Path(obj.config_path).read_bytes() == source.read_bytes()
    assert obj.config.path == obj.config_path


def test_cli_import_validates_once_and_preserves_yaml(project, monkeypatch, capsys):
    obj, source = project
    load = IocConfig.load
    reads = []

    def track_load(config, **kwargs):
        reads.append(Path(config.path))
        return load(config, **kwargs)

    monkeypatch.setattr(IocConfig, "load", track_load)
    for action, verb in (("apply", "应用"), ("update", "更新")):
        reads.clear()
        source.write_text(f"# {action}\n" + source.read_text())
        assert dispatch(COMMANDS, ["ioc", "config", action, str(source)]) == 0
        assert reads == [source]
        assert Path(obj.config_path).read_bytes() == source.read_bytes()
        assert capsys.readouterr().out.strip() == f"配置已{verb}: {obj.config_path}"


def test_failed_commit_keeps_installed_config_and_backup(project, monkeypatch):
    obj, source = project
    obj.config_apply(source)
    before = source.read_bytes()
    backup_dir = Path(obj.dir_path).parent / ".backup"
    state = obj.state_data
    IocConfig(path=source).update_fields({"basic.description": "updated"}, raise_on_error=True)
    manager = obj.state_manager
    transaction = manager.transaction

    @contextmanager
    def fail_commit():
        assert Path(obj.config_path).read_bytes() == source.read_bytes()
        backup, = backup_dir.glob(".Alpha.*")
        assert backup.read_bytes() == before
        with transaction():
            yield
            raise sqlite3.OperationalError("模拟提交失败")

    with monkeypatch.context() as patch:
        patch.setattr(manager, "transaction", fail_commit)
        with pytest.raises(IocPartialSuccessError, match="模拟提交失败") as exc:
            obj.config_update(source)
    backup, = backup_dir.iterdir()
    assert str(backup) in str(exc.value) and backup.read_bytes() == before
    assert Path(obj.config_path).read_bytes() == source.read_bytes()
    assert obj.config.path == obj.config_path and obj.config.data.basic.description == "updated"
    assert obj.state_data is state and obj._read_state() == state


def test_apply_new_project_keeps_config_when_registration_fails(project, monkeypatch):
    obj, source = project
    error = sqlite3.OperationalError("模拟登记失败")
    monkeypatch.setattr(obj.state_manager, "create_ioc", Mock(side_effect=error))
    with pytest.raises(IocPartialSuccessError, match="模拟登记失败"):
        obj.config_apply(source)
    assert obj.presence == "record_lost"
    assert obj.state_data is None and obj.config.is_valid
    assert Path(obj.config_path).read_bytes() == source.read_bytes()


def test_config_update_rejects_directory_before_backup(project):
    obj, source = project
    IOC.create(obj.name)
    target = Path(obj.config_path)
    target.mkdir()
    (target / "original").write_text("keep")
    with pytest.raises(ValueError, match="配置路径不是普通文件"):
        obj.config_update(source)
    assert (target / "original").read_text() == "keep"
    assert not (target.parent.parent / ".backup").exists()


@pytest.mark.parametrize("fail_rollback", [False, True])
def test_config_install_failure_skips_database(project, monkeypatch, capsys, fail_rollback):
    obj, source = project
    obj.config_apply(source)
    before = source.read_bytes()
    source.write_text("# updated\n" + source.read_text())
    target = Path(obj.config_path)
    backup_dir = Path(obj.dir_path).parent / ".backup"
    rename = Path.rename

    def fail_rename(path, dest):
        if dest == target and path.parent.name.startswith(".ioc-"):
            assert not target.exists()
            backup, = backup_dir.iterdir()
            assert backup.read_bytes() == before
            raise PermissionError("模拟替换失败")
        if fail_rollback and path.parent == backup_dir:
            raise PermissionError("模拟恢复配置失败")
        return rename(path, dest)

    monkeypatch.setattr(obj.state_manager, "transaction", lambda: pytest.fail("不应开启写事务"))
    monkeypatch.setattr(Path, "rename", fail_rename)
    assert dispatch(COMMANDS, ["ioc", "config", "update", str(source)]) == 1
    output = capsys.readouterr().out
    assert "模拟替换失败" in output and "部分成功" not in output
    if fail_rollback:
        assert not target.exists()
        backup, = backup_dir.iterdir()
        assert backup.read_bytes() == before
        assert "项目回滚失败" in output and "模拟恢复配置失败" in output
        assert "项目回滚成功" not in output
        assert str(backup) in output
    else:
        assert output.splitlines() == ["更新失败: 模拟替换失败", "  - 项目回滚成功"]
        assert target.read_bytes() == before
        assert not list(backup_dir.iterdir())


@pytest.mark.parametrize("existing, interrupt_at", [(False, "install"), (True, "backup"), (True, "install")])
def test_interrupt_during_config_update_restores_original_state(project, monkeypatch, existing, interrupt_at):
    obj, source = project
    if existing:
        obj.config_apply(source)
    else:
        IOC.create(obj.name)
    before = source.read_bytes()
    source.write_text("# updated\n" + source.read_text())
    target = Path(obj.config_path)
    rename = Path.rename

    def interrupt_rename(path, dest):
        result = rename(path, dest)
        if interrupt_at == "backup" and dest.parent.name == ".backup":
            assert not target.exists() and dest.read_bytes() == before
            raise KeyboardInterrupt
        if interrupt_at == "install" and path.parent.name.startswith(".ioc-"):
            assert target.read_bytes() == source.read_bytes()
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(Path, "rename", interrupt_rename)
    monkeypatch.setattr(obj.state_manager, "transaction", lambda: pytest.fail("不应开启写事务"))
    with pytest.raises(KeyboardInterrupt):
        obj.config_update(source)
    if existing:
        assert target.read_bytes() == before
    else:
        assert not target.exists()
    assert not list(target.parent.parent.glob(".backup/.Alpha.*"))


def test_cli_reports_partial_success_when_config_database_rollback_fails(project, monkeypatch, capsys):
    obj, source = project
    obj.config_apply(source)
    before = source.read_bytes()
    source.write_text("# updated\n" + source.read_text())
    manager = obj.state_manager

    def deny_rollback(action, operation, *args):
        if action == sqlite3.SQLITE_TRANSACTION and operation == "ROLLBACK":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    manager._conn.set_authorizer(deny_rollback)
    error = sqlite3.OperationalError("模拟记录失败")
    monkeypatch.setattr(manager, "add_issues", Mock(side_effect=error))
    assert dispatch(COMMANDS, ["ioc", "config", "update", str(source)]) == 1
    output = capsys.readouterr().out
    assert "数据库回滚失败" in output and "项目回滚失败" not in output
    assert manager.db_path in output and "模拟记录失败" in output
    backup, = (Path(obj.dir_path).parent / ".backup").iterdir()
    assert "部分成功" in output and str(backup) in output
    assert obj.config_path in output
    assert backup.read_bytes() == before
    assert Path(obj.config_path).read_bytes() == source.read_bytes()


def test_cleanup_failure_after_commit_remains_partial_success(project, monkeypatch):
    obj, source = project
    obj.config_apply(source)
    source.write_text("# updated\n" + source.read_text())
    backup_dir = Path(obj.dir_path).parent / ".backup"
    unlink = Path.unlink

    def fail_cleanup(path, **kwargs):
        if path.parent == backup_dir:
            raise PermissionError("模拟清理失败")
        return unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_cleanup)
    with pytest.raises(IocPartialSuccessError, match="模拟清理失败"):
        obj.config_update(source)
    assert Path(obj.config_path).read_bytes() == source.read_bytes()


def test_import_rejects_invalid_or_mismatched_config(project):
    obj, source = project
    other = IOC.create("Other")
    with pytest.raises(IocConfigError):
        other.config_update(source)
    assert not Path(other.config_path).exists()
    source.write_text("basic: [")
    with pytest.raises(IocConfigError):
        IOC.import_config(source, apply=True)
    assert obj.presence == "absent"


def test_history_returns_data_and_cli_formats_it(project, capsys):
    obj, source = project
    obj.config_apply(source)
    assert obj.src_history() == []
    assert capsys.readouterr().out == ""
    command = ["ioc", "source", "history", obj.name]
    assert dispatch(COMMANDS, command) == 0
    assert capsys.readouterr().out.strip() == "No commits yet."
    obj.repository.commit("first")
    Path(obj.src_path, "test.db").touch()
    head = obj.repository.commit("second")
    assert [c["id"] for c in obj.src_history(limit=1)] == [head]
    assert capsys.readouterr().out == ""
    assert dispatch(COMMANDS, [*command, "--limit", "1"]) == 0
    output = capsys.readouterr().out
    assert head[:8] in output and "second" in output and "first" not in output
    assert "older commits not shown" in output
    assert dispatch(COMMANDS, [*command, "--limit", "0"]) == 1


def test_force_template_replacement_failure_preserves_original(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "Alpha.yaml"
    path.write_text("original")
    command = ["ioc", "create", "template", "Alpha"]
    assert dispatch(COMMANDS, command) == 0
    assert path.read_text() == "original"

    def fail_replace(src, dest):
        assert Path(dest) == path and path.read_text() == "original"
        assert Path(src).is_file()
        raise OSError("模拟替换失败")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        assert dispatch(COMMANDS, [*command, "--force"]) == 1
    assert "模拟替换失败" in capsys.readouterr().out
    assert path.read_text() == "original"
    assert list(tmp_path.iterdir()) == [path]
    assert dispatch(COMMANDS, [*command, "--force"]) == 0
    assert "覆盖文件" in capsys.readouterr().out
    assert IocConfig(path).load(raise_on_error=True) == path.read_text()


@pytest.mark.parametrize("missing", ["src", ".git", "both"])
def test_apply_does_not_repair_existing_project(project, missing, monkeypatch):
    obj, source = project
    IOC.create(obj.name)
    root = Path(obj.dir_path)
    for name in ("src", ".git"):
        if missing in (name, "both"):
            (root / name).rename(source.parent / name)
    before = set(root.iterdir())
    monkeypatch.setattr(obj, "_init_project_directory", lambda *_: pytest.fail("不应准备项目结构"))
    monkeypatch.setattr(obj, "_refresh", lambda: pytest.fail("不应巡检"))
    obj.config_apply(source)
    assert set(root.iterdir()) == before | {Path(obj.config_path)}
    assert Path(obj.config_path).read_bytes() == source.read_bytes()
    assert obj.state_data.checked_at is None


@pytest.mark.parametrize("presence", ["record_lost", "dir_lost"])
def test_apply_rejects_missing_registration_or_directory(project, presence, monkeypatch):
    obj, source = project
    root = Path(obj.dir_path)
    if presence == "record_lost":
        root.mkdir(parents=True)
        Path(obj.config_path).write_text("original")
    else:
        obj.state_manager.create_ioc(obj.name)
    before = obj.state_manager.read_ioc(obj.name)
    monkeypatch.setattr(obj, "_init_project_directory", lambda *_: pytest.fail("不应初始化 Git"))
    with pytest.raises(IocNotFoundError):
        obj.config_apply(source)
    assert obj.presence == presence
    assert obj.state_manager.read_ioc(obj.name) == before
    if presence == "record_lost":
        assert list(root.iterdir()) == [Path(obj.config_path)]
        assert Path(obj.config_path).read_text() == "original"
    else:
        assert not root.exists()
