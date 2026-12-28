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
    monkeypatch.setattr(obj, "_staging_dir", lambda: pytest.fail("不应暂存"))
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


def test_failed_update_preserves_file_loaded_config_and_state(project, monkeypatch):
    obj, source = project
    obj.config_apply(source)
    before = source.read_bytes()
    config, state = obj.config, obj.state_data
    source.write_text("# changed\n" + source.read_text())
    manager = obj.state_manager
    transaction = manager.transaction

    @contextmanager
    def fail_commit(write=True):
        with transaction(write=write):
            yield manager
            if write:
                assert Path(obj.config_path).read_bytes() == source.read_bytes()
                raise sqlite3.OperationalError("模拟提交失败")

    monkeypatch.setattr(manager, "transaction", fail_commit)
    with pytest.raises(sqlite3.OperationalError, match="模拟提交失败"):
        obj.config_update(source)
    assert Path(obj.config_path).read_bytes() == before
    assert obj.state_data is state and obj.config is config
    assert obj._read_state() == state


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
    monkeypatch.setattr(obj, "_prepare_directory", lambda *_: pytest.fail("不应准备项目结构"))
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
    monkeypatch.setattr(obj, "_prepare_directory", lambda *_: pytest.fail("不应初始化 Git"))
    with pytest.raises(IocNotFoundError):
        obj.config_apply(source)
    assert obj.presence == presence
    assert obj.state_manager.read_ioc(obj.name) == before
    if presence == "record_lost":
        assert list(root.iterdir()) == [Path(obj.config_path)]
        assert Path(obj.config_path).read_text() == "original"
    else:
        assert not root.exists()
