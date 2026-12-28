"""本地目录决定列表成员，数据库只提供状态信息。"""

import os

import pytest

from core import ioc, settings
from core.cli_framework import dispatch
from core.commands import COMMANDS
from core.ioc import IOC, IocConfig, IocExistsError, IocNotFoundError, IocStatus, ScanFlag
from core.ioc_state_manager import IocStateManager


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "ioc"
    monkeypatch.setattr(settings, "IOC_REPOSITORY_HOME", str(root))
    monkeypatch.setattr(ioc, "get_state_manager", lambda: pytest.fail("不应访问数据库"))
    return root


@pytest.fixture
def manager(repo, monkeypatch):
    path = repo.parent / "state.db"
    IocStateManager.initialize(path)
    db = IocStateManager(path)
    db.connect()
    monkeypatch.setattr(ioc, "get_state_manager", lambda: db)
    db.create_ioc("Missing", status=IocStatus.NORMAL)
    db.create_ioc("Registered", status=IocStatus.NORMAL)
    (repo / "Registered" / "src").mkdir(parents=True)
    (repo / "Local" / "src").mkdir(parents=True)
    try:
        yield db
    finally:
        db.close()


def test_local_listing_without_database(repo, capsys):
    assert IOC.list_repository() == {}
    assert not repo.exists()
    for name in ("Zulu", "Alpha", "1invalid", ".locks", ".ioc-temp", "X" * 41):
        (repo / name / "src").mkdir(parents=True)
    (repo / "Empty").mkdir()
    (repo / "Deleted" / ".git").mkdir(parents=True)
    (repo / "Alias").symlink_to(repo / "Alpha", target_is_directory=True)
    (repo / "File").touch()
    assert list(IOC.list_repository("ioc")) == ["Alpha", "Zulu"]
    assert [project.name for project in IOC.query()] == ["Alpha", "Zulu"]
    assert dispatch(COMMANDS, ["ioc", "list"]) == 0
    assert capsys.readouterr().out.strip() == "Alpha Zulu"
    assert dispatch(COMMANDS, ["ioc", "ls", "--list-from", "Missing", "Zulu"]) == 0
    assert capsys.readouterr().out.strip() == "Zulu"


def test_classification_and_filters(repo):
    (repo / "Complete" / "src").mkdir(parents=True)
    (repo / "Complete" / ".git").mkdir()
    (repo / "Source" / "src").mkdir(parents=True)
    (repo / "Git" / ".git").mkdir(parents=True)
    (repo / "Git" / "README").touch()
    (repo / "Config").mkdir()
    (repo / "Config" / settings.CONFIG_FILE_NAME).write_text("invalid: [")
    (repo / "Deleted" / ".git").mkdir(parents=True)
    (repo / "Empty").mkdir()

    projects = IOC.list_repository("ioc")
    assert list(projects) == ["Complete", "Config", "Git", "Source"]
    assert all(flag is ScanFlag.IOC for flag, _ in projects.values())
    assert "正常" in projects["Complete"][1]
    assert "src/" in projects["Git"][1]
    assert ".git/" in projects["Source"][1]
    assert "src/" in projects["Config"][1] and ".git/" in projects["Config"][1]
    assert IOC.list_repository(exclude=["deleted", "other"]) == projects
    assert IOC.list_repository("ioc", ScanFlag.DELETED) == IOC.list_repository(exclude=ScanFlag.OTHER)
    assert IOC.list_repository("ioc", "deleted", exclude="ioc") == IOC.list_repository("deleted")
    assert list(IOC.list_repository()) == sorted(os.listdir(repo))
    assert IOC.list_repository("other", exclude="other") == {}


def test_invalid_flags_are_rejected_even_without_a_repository(repo):
    with pytest.raises(ValueError):
        IOC.list_repository("all")
    with pytest.raises(ValueError):
        IOC.list_repository(exclude="others")


def test_other_entries_and_links(repo):
    for name in (".locks", ".ioc-test", "1invalid", "A" * (settings.MAX_NAME_LENGTH + 1)):
        (repo / name / "src").mkdir(parents=True)
    (repo / "Empty").mkdir()
    (repo / "Unknown").mkdir()
    (repo / "Unknown" / "README").touch()
    (repo / "File").touch()
    os.mkfifo(repo / "Pipe")
    (repo / "Alias").symlink_to(repo / "1invalid")
    (repo / "Broken").symlink_to(repo / "Missing")
    (repo / "Links").mkdir()
    (repo / "Links" / "src").symlink_to(repo / "Empty")
    (repo / "Links" / settings.CONFIG_FILE_NAME).symlink_to(repo / "File")
    (repo / "GitLink").mkdir()
    (repo / "GitLink" / ".git").symlink_to(repo / "Empty")
    (repo / "GitFile").mkdir()
    (repo / "GitFile" / ".git").touch()

    others = IOC.list_repository("other")
    assert list(others) == sorted(os.listdir(repo))
    assert all(flag is ScanFlag.OTHER and message for flag, message in others.values())
    assert "内部" in others[".locks"][1] and "内部" in others[".ioc-test"][1]
    assert "命名" in others["1invalid"][1]
    assert "空目录" in others["Empty"][1]
    assert "普通文件" in others["File"][1]
    assert "特殊文件" in others["Pipe"][1]
    assert "符号链接" in others["Broken"][1]
    assert IOC.list_repository("ioc", "deleted") == {}


def test_inaccessible_entry_does_not_hide_other_projects(repo, monkeypatch):
    (repo / "Blocked").mkdir(parents=True)
    (repo / "Local" / "src").mkdir(parents=True)
    scandir = os.scandir

    def deny_one_directory(path):
        if path == repo / "Blocked":
            raise PermissionError("禁止访问")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", deny_one_directory)
    entries = IOC.list_repository()
    assert entries["Blocked"][0] is ScanFlag.OTHER
    assert "禁止访问" in entries["Blocked"][1]
    assert entries["Local"][0] is ScanFlag.IOC


def test_config_filters_and_regex_without_database(repo, capsys):
    (repo / "Local").mkdir(parents=True)
    IocConfig.create_template(IOC("Local").config_path, "", "Local")
    assert dispatch(COMMANDS, ["ioc", "list", "-r", "-f", "name=^Loc", "-f", "host=swarm"]) == 0
    assert capsys.readouterr().out.strip() == "Local"
    assert dispatch(COMMANDS, ["ioc", "list", "--description"]) == 0
    assert "Local" in capsys.readouterr().out
    assert dispatch(COMMANDS, ["ioc", "config", "show", "-r", "^Loc"]) == 0
    assert "=== Local ===" in capsys.readouterr().out


def test_panel_and_state_filters_only_include_local_projects(manager, capsys):
    assert list(IOC.list_repository("ioc")) == ["Local", "Registered"]
    assert [p.name for p in IOC.query(filters=["status=normal"])] == ["Registered"]
    assert [p.name for p in IOC.query(filters=["status=unknown"])] == ["Local"]
    assert dispatch(COMMANDS, ["ioc", "list", "--panel"]) == 0
    panel = capsys.readouterr().out
    assert "Local" in panel and "未登记" in panel
    assert "Registered" in panel and "normal" in panel
    assert "Missing" not in panel
    assert not manager.ioc_exists("Local")


def test_inspection_and_conflicts_still_include_database_only_names(manager):
    with pytest.raises(IocExistsError):
        IOC.create("missing")
    assert IOC.refresh_all() == {"Local": None, "Missing": None, "Registered": None}
    assert manager.read_ioc("Missing").status == IocStatus.ERROR
    assert manager.ioc_exists("Local")
    assert list(IOC.list_repository("ioc")) == ["Local", "Registered"]


def test_deleted_and_other_entries_are_not_registered(repo, manager):
    project = IOC.create("Deleted")
    project.delete(force=True)
    (repo / "Empty").mkdir()
    assert project.repository.is_initialized()
    assert "Deleted" not in IOC.list_repository("ioc")
    assert IOC.list_repository("deleted")["Deleted"][0] is ScanFlag.DELETED
    with pytest.raises(IocNotFoundError):
        project.rename("Renamed")
    assert project.refresh() is None
    assert IOC("Empty").refresh() is None
    with pytest.raises(IocNotFoundError):
        IOC("Absent").refresh()
    assert IOC("Local").refresh().name == "Local"
    assert set(IOC.refresh_all()) == {"Local", "Missing", "Registered"}
    for name in ("Deleted", "Empty"):
        assert not manager.ioc_exists(name)
        with pytest.raises(IocExistsError):
            IOC.create(name.lower())
