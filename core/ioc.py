import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import settings
from core.exceptions import (
    IocConfigError,
    IocExistsError,
    IocInitError,
    IocNotFoundError,
    IocPartialSuccessError,
    UncommittedChangesError,
)
from core.ioc_config import IocConfig
from core.ioc_schema import (
    IocStatus,
    IssueCode,
    IssueEntry,
    IssueLevel,
    IssueSource,
    _Src,
    sort_by_priority,
)
from core.ioc_state_manager import get_state_manager
from core.utils import atomic_write, get_now_str, preserve_error, yaml_to_string
from core.versioned_directory import DirectoryState, VersionedDirectory

NAME_PATTERN = re.compile(settings.IOC_NAME_PATTERN)


def check_ioc_name(name):
    """Raise ValueError unless `name` can be the name of an IOC."""
    if (
        not isinstance(name, str)
        or len(name) > settings.MAX_NAME_LENGTH
        or not NAME_PATTERN.fullmatch(name)
    ):
        raise ValueError(
            f"invalid IOC name {name!r}: use 2 to {settings.MAX_NAME_LENGTH} letters "
            "and digits, starting with a letter"
        )


_PRESENCE_MESSAGES = {
    "intact": "{name}: already exists",
    "dir_lost": "{name}: is in the database, but its directory is missing: {path}",
    "record_lost": "{name}: not in the database, but the directory {path} exists",
}

_CASE_CONFLICT_MESSAGE = "{name}: differs only in case from the existing {other}"


class IOC:

    def __init__(self, name):
        """Bind project paths only; inspection and registration are explicit."""
        self.name = name
        self._bind_paths()
        self.state_data = None

    def _bind_paths(self):
        self.dir_path = self._ioc_dir(self.name)
        self.config_path = os.path.join(self.dir_path, settings.CONFIG_FILE_NAME)
        self.src_path = os.path.join(self.dir_path, "src")
        self.config = IocConfig(path=self.config_path)
        self.repository = VersionedDirectory(self.dir_path)

    @property
    def state_manager(self):
        return get_state_manager()

    @property
    def presence(self):
        return self.check_presence(self.name)

    # --- 基础工具 --------------------------------------------------------------

    @staticmethod
    def _ioc_dir(name):
        return os.path.join(settings.IOC_REPOSITORY_HOME, name)

    @classmethod
    def _find_case_conflict(cls, name):
        lower = name.lower()
        names = cls._directory_names() | set(cls.list_all_iocs())
        return next(
            (n for n in names if n != name and n.lower() == lower), None
        )

    @staticmethod
    def _directory_names():
        if not os.path.isdir(settings.IOC_REPOSITORY_HOME):
            return set()
        with os.scandir(settings.IOC_REPOSITORY_HOME) as entries:
            return {
                e.name for e in entries
                if e.is_dir(follow_symlinks=False) and NAME_PATTERN.fullmatch(e.name)
                and len(e.name) <= settings.MAX_NAME_LENGTH
            }

    @staticmethod
    def list_all_iocs():
        """仅查询已登记项目。目录扫描和补登记由巡检负责。"""
        return sorted(row["name"] for row in get_state_manager().read_ioc(fields="name"))

    @classmethod
    def query(cls, filters=(), regex=False, list_from=None, load_config=False):
        """筛选已登记项目。多个条件取交集，支持状态字段和点分隔的配置字段。"""
        conditions = []
        for expression in filters:
            key, sep, value = expression.partition("=")
            key = key.strip()
            if not sep or not key:
                raise ValueError(f"过滤条件应为 key=value: {expression}")
            conditions.append((key, re.compile(value) if regex else value))

        selected = None if list_from is None else set(list_from)
        projects = []
        for state in get_state_manager().read_ioc():
            if selected is not None and state.name not in selected:
                continue
            ioc = cls(state.name)
            ioc.state_data = state
            values = state.model_dump(mode="json")
            if load_config or any(key not in values for key, _ in conditions):
                ioc._validate_project_path(allow_missing=True)
                ioc.config.load()
                if ioc.config.is_valid:
                    data = ioc.config.data.model_dump()
                    values.update(data)
                    values.update({k: v for k, v in data["basic"].items() if k != "name"})
            if all(cls._matches(values, key, value) for key, value in conditions):
                projects.append(ioc)
        return sorted(projects, key=lambda ioc: ioc.name)

    @staticmethod
    def _matches(values, key, expected):
        value = values
        for part in key.split("."):
            if not isinstance(value, dict) or part not in value:
                return False
            value = value[part]
        for item in value if isinstance(value, list) else [value]:
            text = "" if item is None else str(item)
            if isinstance(item, bool):
                text = text.lower()
            if isinstance(expected, re.Pattern):
                if expected.search(text):
                    return True
            elif text == expected:
                return True
        return False

    def _validate_project_path(self, *, allow_missing=False):
        """校验 IOC 名称和项目目录路径，拒绝符号链接。

        默认要求项目目录已存在。allow_missing=True 时跳过目录存在性检查。
        此处不检查数据库登记、配置文件或 Git 仓库。
        """
        check_ioc_name(self.name)
        if os.path.islink(self.dir_path):
            raise ValueError(f"项目目录不能是符号链接: {self.dir_path}")
        if not allow_missing and not os.path.isdir(self.dir_path):
            raise IocNotFoundError(f"IOC 项目目录不存在: {self.dir_path}")

    @classmethod
    def check_presence(cls, name):
        """Check how much of the IOC `name` is present.
        Returns one of four strings:
        "absent"       nothing: no record in the database, no directory
        "intact"       both present: a record in the database and its directory
        "dir_lost"     database record exists, but the directory is gone
        "record_lost"  directory exists, but no record in the database"""
        check_ioc_name(name)
        registered = get_state_manager().ioc_exists(name)
        has_dir = os.path.isdir(cls._ioc_dir(name))
        if registered:
            return "intact" if has_dir else "dir_lost"
        return "record_lost" if has_dir else "absent"

    # --- 状态巡检 --------------------------------------------------------------

    @classmethod
    def refresh_all(cls):
        """巡检项目，补建缺失登记，并修正配置名称。"""
        registered = set(cls.list_all_iocs())
        names = sorted(cls._directory_names() | registered)
        results = {}
        for name in names:
            try:
                ioc = cls(name)
                # 普通删除仅留下 .git，巡检不能把已删除的项目重新登记。
                if name not in registered and os.listdir(ioc.dir_path) == [".git"]:
                    continue
                ioc._refresh()
                results[name] = None
            except Exception as e:
                results[name] = e
        return results

    def refresh(self):
        """巡检项目，补建缺失登记，修正配置名称并读取状态。"""
        self._refresh()
        self.state_data = self._read_state()
        return self.state_data

    def _refresh(self):
        self._validate_project_path(allow_missing=True)
        issues = self._collect_check_issues()
        status, message = self._check_status(issues)
        manager = self.state_manager
        with manager.transaction():
            if not manager.ioc_exists(self.name):
                self._register_missing_record()
            manager.update_ioc(
                self.name, status=status, status_message=message, checked_at=get_now_str()
            )
            manager.delete_issues(self.name, IssueSource.CHECK)
            manager.add_issues(
                self.name, IssueSource.CHECK, sort_by_priority(issues)[:settings.MAX_CHECK_ISSUES]
            )
        self._repair_config_name()

    def _register_missing_record(self):
        if not os.path.isdir(self.dir_path):
            raise IocNotFoundError(self.name)
        other = self._find_case_conflict(self.name)
        if other is not None:
            raise IocExistsError(_CASE_CONFLICT_MESSAGE.format(name=self.name, other=other))
        self._insert_registration(created_at=None)
        self.state_manager.add_issues(self.name, IssueSource.REPAIR, [IssueEntry(
            source=IssueSource.REPAIR, level=IssueLevel.INFO, code=IssueCode.RECORD_RESET,
            message=f"补建项目登记: {self.name}", time=get_now_str(),
        )])

    def _read_state(self):
        manager = self.state_manager
        with manager.transaction(write=False):
            record = manager.read_ioc(self.name)
            if record is None:
                raise IocNotFoundError(f"项目尚未登记: {self.name}")
            return record.model_copy(update={"issues": manager.read_issues(self.name)})

    def _collect_check_issues(self):
        check_ioc_name(self.name)
        if not os.path.isdir(self.dir_path):
            return [IssueEntry(
                source=IssueSource.CHECK, level=IssueLevel.ERROR,
                code=IssueCode.DIR_MISSING,
                message=_PRESENCE_MESSAGES["dir_lost"].format(
                    name=self.name, path=self.dir_path),
                time=get_now_str(),
            )]
        issues = self._check_config()
        if not os.path.isdir(self.src_path):
            issues.append(IssueEntry(
                source=IssueSource.CHECK, level=IssueLevel.ERROR,
                code=IssueCode.STRUCTURE_INVALID,
                message=f"source directory not found: {self.src_path}", time=get_now_str(),
            ))
        issues += self._check_repository()
        return issues

    @staticmethod
    def _check_status(entries):
        errors = [i for i in entries if i.level is IssueLevel.ERROR]
        warnings = [i for i in entries if i.level is IssueLevel.WARNING]
        if errors:
            status = IocStatus.ERROR
            message = f"{len(errors)} 个错误"
            if warnings:
                message += f"，{len(warnings)} 个警告"
            primary = errors[0]
        elif warnings:
            status = IocStatus.WARNING
            message = f"{len(warnings)} 个警告"
            primary = warnings[0]
        else:
            return IocStatus.NORMAL, "检查正常"
        brief = next((line.strip() for line in primary.message.splitlines() if line.strip()), "")
        if brief:
            message += f"：{brief}"
        return status, message if len(message) <= 200 else message[:197] + "..."

    def record_operation(self, level, code, message):
        self.state_manager.add_issues(self.name, IssueSource.OPERATION, [IssueEntry(
            source=IssueSource.OPERATION, level=level, code=code,
            message=message, time=get_now_str(),
        )])
        self.state_data = self._read_state()

    def _config_name_mismatch(self, config):
        if config.is_valid and config.data.basic.name != self.name:
            return f"basic.name: {config.data.basic.name!r} does not match project name {self.name!r}"
        return None

    def _check_config(self):
        self.config.load()
        issues = list(self.config.issues)
        mismatch = self._config_name_mismatch(self.config)
        if mismatch:
            issues.append(IssueEntry(
                source=IssueSource.CHECK, level=IssueLevel.WARNING,
                code=IssueCode.CONFIG_INVALID, message=mismatch, time=get_now_str(),
            ))
        return issues

    def _repair_config_name(self):
        """修正配置名称并记录结果，失败时由调用方决定是否继续。"""
        if not self._config_name_mismatch(self.config) or not os.path.isdir(self.dir_path):
            return
        message = f"basic.name: {self.config.data.basic.name!r} → {self.name!r}"
        try:
            changed = self.config.update_fields({"basic.name": self.name}, raise_on_error=True)
        except Exception as error:
            with preserve_error(error, "记录配置名称修复结果"):
                self._record_name_repair(IssueLevel.ERROR, f"修正失败，{message}，原因是 {error}")
            raise
        if changed:
            self._record_name_repair(IssueLevel.INFO, message)

    def _record_name_repair(self, level, message):
        self.state_manager.add_issues(self.name, IssueSource.REPAIR, [IssueEntry(
            source=IssueSource.REPAIR, level=level, code=IssueCode.CONFIG_NAME_REPAIR,
            message=message, time=get_now_str(),
        )])

    def _check_repository(self):
        report = self.repository.check()
        state = report["state"]
        if state is DirectoryState.NO_REPOSITORY:
            return [
                IssueEntry(
                    source=IssueSource.CHECK,
                    level=IssueLevel.WARNING,
                    code=IssueCode.REPO_MISSING,
                    message=f"no git repository in {self.dir_path}, its history is not kept",
                    prompt="",
                    time=get_now_str(),
                )
            ]
        if state in (
            DirectoryState.UNREADABLE,
            DirectoryState.IO_ERROR,
            DirectoryState.TIMEOUT,
            DirectoryState.NO_GIT,
            DirectoryState.NO_DIRECTORY,
        ):
            return [
                IssueEntry(
                    source=IssueSource.CHECK,
                    level=IssueLevel.ERROR,
                    code=IssueCode.REPO_UNREADABLE,
                    message=f"cannot read the history of {self.dir_path}: {report['error']}",
                    prompt="",
                    time=get_now_str(),
                )
            ]
        if (
            state is DirectoryState.NO_COMMIT
        ):  # nothing has been committed, so there is nothing to differ from
            return []
        head, status = report["head"], report["changes"]
        issues = []
        for kind in ("modified", "added", "deleted"):
            for path in status[kind]:
                issues.append(
                    IssueEntry(
                        source=IssueSource.CHECK,
                        level=IssueLevel.WARNING,
                        code=IssueCode.FILE_CHANGED,
                        message=f"{path}: {kind} since the snapshot {head[:8]}",
                        prompt="",
                        time=get_now_str(),
                    )
                )
        return issues

    # --- 生命周期管理 --------------------------------------------------------------

    @classmethod
    def create(cls, name, force=False):
        """创建空项目. force=True 时覆盖同名目录并重新登记项目."""
        check_ioc_name(name)
        ioc = cls(name)
        with ioc._project_staging_dir() as (presence, staged_path):
            if presence != "absent" and not force:
                raise IocExistsError(
                    _PRESENCE_MESSAGES[presence].format(name=ioc.name, path=ioc.dir_path)
                )
            ioc._prepare_directory(staged_path)
            with ioc._project_install_transaction(
                staged_path, presence, completed=f"IOC {name} 已创建"
            ):
                ioc._register_new_project()
                ioc.record_operation(IssueLevel.INFO, IssueCode.CREATE, f"创建项目 {name}")
        return ioc

    def _register_new_project(self):
        manager = self.state_manager
        if manager.ioc_exists(self.name):
            manager.delete_ioc(self.name)
        self._insert_registration(created_at=get_now_str())

    def _insert_registration(self, *, created_at):
        """只在新建登记时转换数据库错误，保留其他阶段的异常类型。"""
        manager = self.state_manager
        try:
            manager.create_ioc(self.name, created_at=created_at, status_message="尚未检查")
        except (sqlite3.Error, RuntimeError) as exc:
            reason = str(exc) or type(exc).__name__
            raise IocInitError(f"无法登记 IOC {self.name}: {reason}") from exc

    @contextmanager
    def _project_staging_dir(self):
        """提供项目当前状态和暂存目录。准备文件期间不持有数据库写锁，退出时清理暂存目录。"""
        self._validate_project_path(allow_missing=True)
        os.makedirs(settings.IOC_REPOSITORY_HOME, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".ioc-", dir=settings.IOC_REPOSITORY_HOME
        ) as tmp:
            staged_path = Path(tmp) / "new"
            staged_path.mkdir()
            yield self.presence, staged_path

    @contextmanager
    def _project_install_transaction(
        self, staged_path, expected_presence, *, completed, in_place=False
    ):
        """在数据库写事务中复查目标、更新登记并安装暂存文件。提交失败时撤销文件变更。"""
        # 备份留在临时目录之外，回滚失败时仍可手工恢复。
        previous = staged_path.parent.with_name(staged_path.parent.name + ".previous")
        target = Path(self.dir_path)
        rollback = ExitStack()
        try:
            with self.state_manager.transaction():
                self._validate_project_path(allow_missing=True)
                other = self._find_case_conflict(self.name)
                if other is not None:
                    raise IocExistsError(
                        _CASE_CONFLICT_MESSAGE.format(name=self.name, other=other)
                    )
                presence = self.presence
                if presence != expected_presence:
                    if presence == "absent":
                        raise IocNotFoundError(self.name)
                    raise IocExistsError(
                        _PRESENCE_MESSAGES[presence].format(
                            name=self.name, path=self.dir_path
                        )
                    )

                rollback.callback(setattr, self, "state_data", self.state_data)
                yield

                if in_place:
                    self._install_updates(staged_path, previous, rollback)
                else:
                    if presence in ("intact", "record_lost"):
                        target.rename(previous)
                        rollback.callback(previous.rename, target)
                    staged_path.rename(target)
                    rollback.callback(target.rename, staged_path)
        except BaseException as error:
            with preserve_error(error, f"回滚项目 {self.name}，备份位置 {previous}"):
                rollback.close()
            raise
        try:
            if previous.is_dir():
                shutil.rmtree(previous)
            elif previous.exists():
                previous.unlink()
        except OSError as exc:
            raise IocPartialSuccessError(
                completed, f"清理旧备份 {previous}", exc
            ) from exc

    def _prepare_directory(self, staged_path, *, repair=False):
        """新建完整骨架，或仅准备已有项目缺失的部分。"""
        if not repair or not os.path.isdir(self.src_path):
            (staged_path / "src").mkdir()
            (staged_path / "src" / ".gitkeep").touch()
        if not repair or not self.repository.is_initialized():
            repository = VersionedDirectory(staged_path)
            repository.init()
            return repository

    def _install_updates(self, staged_path, previous, rollback):
        """只补入缺失的目录和已暂存的配置，保留现有源文件和 Git 历史。"""
        for name in ("src", ".git"):
            target = Path(self.dir_path, name)
            if target.is_symlink():
                raise ValueError(f"项目结构包含符号链接: {target}")
            if not target.is_dir() and (staged_path / name).is_dir():
                (staged_path / name).rename(target)
                rollback.callback(target.rename, staged_path / name)

        config = staged_path / settings.CONFIG_FILE_NAME
        if config.exists():
            target = Path(self.config_path)
            if target.is_symlink():
                raise ValueError(f"不支持写入符号链接: {target}")
            if not target.exists():
                config.replace(target)
                rollback.callback(target.unlink, missing_ok=True)
                return

            # 硬链接保留旧内容，替换配置时不会出现原路径短暂消失的窗口。
            config.chmod(target.stat().st_mode & 0o777)
            os.link(target, previous)
            try:
                config.replace(target)
            except BaseException as error:
                with preserve_error(error, f"清理配置备份 {previous}"):
                    previous.unlink()
                raise
            rollback.callback(previous.replace, target)

    def delete(self, force=False, prune=False):
        """删除 IOC.

        force=True:  丢弃未提交改动直接删
        prune=True:  彻底删除整个目录(包括 .git); 否则保留 .git 以便将来手工恢复

        Raises:
            UncommittedChangesError: 有未提交改动且 force=False
            IocNotFoundError:         数据库无记录且目录不存在
        """
        self._validate_project_path(allow_missing=True)
        presence = self.check_presence(self.name)
        if presence == "absent":
            raise IocNotFoundError(f"找不到 IOC 项目 {self.name}")

        # 有目录时检查未提交改动
        if os.path.isdir(self.dir_path) and not force:
            head, _, changes = self.repository.read_state()
            if head is None:
                changes["added"] = [p for p in changes["added"] if p != "src/.gitkeep"]
            if any(changes.values()):
                raise UncommittedChangesError(
                    f"{self.name} 有未提交改动: "
                    + ", ".join(
                        path
                        for k in ("modified", "added", "deleted")
                        for path in changes[k]
                    )
                    + ". 使用 --force 强制删除",
                    changes,
                )

        with self.state_manager.transaction():
            if self.state_manager.ioc_exists(self.name):
                self.state_manager.delete_ioc(self.name)
            if prune and os.path.isdir(self.dir_path):
                shutil.rmtree(self.dir_path)
            else:
                # 只删目录下除 .git 以外的所有东西, 保留 git 历史
                if os.path.isdir(self.dir_path):
                    for entry in os.listdir(self.dir_path):
                        p = os.path.join(self.dir_path, entry)
                        if entry == ".git":
                            continue
                        if os.path.isdir(p) and not os.path.islink(p):
                            shutil.rmtree(p)
                        else:
                            os.remove(p)

    def rename(self, new_name, force=False):
        """Rename directory and registration while preserving project identity.

        force can finish registration after the directory was already renamed.
        """
        self._validate_project_path(allow_missing=force)
        check_ioc_name(new_name)
        if new_name == self.name:
            return self
        manager = self.state_manager
        old_dir, new_dir = self.dir_path, self._ioc_dir(new_name)
        moved = False
        try:
            with manager.transaction():
                other = self._find_case_conflict(new_name)
                if other is not None and other != self.name:
                    raise IocExistsError(_CASE_CONFLICT_MESSAGE.format(name=new_name, other=other))
                if (
                    manager.ioc_exists(new_name)
                    and new_name.lower() != self.name.lower()
                ):
                    raise IocExistsError(f"{new_name}: already registered")
                if os.path.isdir(old_dir):
                    if os.path.lexists(new_dir):
                        raise IocExistsError(f"{new_name}: directory already exists")
                    if not manager.ioc_exists(self.name):
                        self._register_missing_record()
                    os.rename(old_dir, new_dir)
                    moved = True
                elif not (
                    force and os.path.isdir(new_dir) and not os.path.islink(new_dir)
                    and manager.ioc_exists(self.name)
                ):
                    raise IocNotFoundError(self.name)
                manager.update_ioc(self.name, name=new_name)
        except BaseException as error:
            if moved:
                with preserve_error(error, f"将 {new_dir} 恢复为 {old_dir}"):
                    os.rename(new_dir, old_dir)
            raise
        old_name = self.name
        self.name = new_name
        self._bind_paths()
        message = f"{old_name} → {new_name}"
        completed = f"IOC {old_name} 已重命名为 {new_name}"
        step = f"读取配置 {self.config_path}"
        try:
            if os.path.lexists(self.config_path):
                self.config.load(raise_on_error=True)
                step = f"同步 {self.config_path} 中的 basic.name"
                self._repair_config_name()
        except (OSError, ValueError, sqlite3.Error) as exc:
            if isinstance(exc, sqlite3.Error):
                step = "写入配置名称修复记录"
            error = IocPartialSuccessError(completed, step, exc)
            with preserve_error(error, "记录重命名结果"):
                self.record_operation(IssueLevel.WARNING, IssueCode.RENAME, str(error))
            raise error from exc
        try:
            self.record_operation(IssueLevel.INFO, IssueCode.RENAME, message)
        except sqlite3.Error as exc:
            raise IocPartialSuccessError(completed, "写入重命名操作记录", exc) from exc
        return self

    @classmethod
    def copy(cls, src_name, dest_name, force=False):
        """复制配置和源文件，目标使用独立 Git 历史。"""
        check_ioc_name(dest_name)
        src = cls(src_name)
        src._require_src()
        if src_name.lower() == dest_name.lower():
            raise IocExistsError("不能将项目复制到自身")
        if os.path.lexists(src.config_path):
            src.config, _ = cls._validate_config_file(src.config_path)
        dest = cls(dest_name)
        with dest._project_staging_dir() as (presence, staged_path):
            if presence != "absent" and not force:
                raise IocExistsError(
                    _PRESENCE_MESSAGES[presence].format(name=dest.name, path=dest.dir_path)
                )
            repository = dest._prepare_directory(staged_path)
            for filename in src._source_names():
                shutil.copy2(
                    os.path.join(src.src_path, filename), staged_path / "src" / filename
                )
            if src.config.is_valid:
                data = src.config.data.model_dump()
                data["basic"]["name"] = dest_name
                atomic_write(staged_path / settings.CONFIG_FILE_NAME, yaml_to_string(data))
            repository.commit(f"copy from {src_name}")
            with dest._project_install_transaction(
                staged_path, presence, completed=f"IOC {src_name} 已复制为 {dest_name}"
            ):
                dest._register_new_project()
                dest.record_operation(IssueLevel.INFO, IssueCode.COPY, f"复制自 {src_name}")
        return dest

    # --- 源文件管理 --------------------------------------------------------------

    def _require_src(self):
        self._validate_project_path()
        if os.path.islink(self.src_path) or not os.path.isdir(self.src_path):
            raise NotADirectoryError(f"源文件目录不可用: {self.src_path}")

    def _source_names(self):
        self._require_src()
        with os.scandir(self.src_path) as entries:
            return sorted(
                e.name for e in entries
                if e.is_file(follow_symlinks=False) and not e.name.startswith(".")
            )

    @staticmethod
    def _src_filename(name):
        name = os.fspath(name)
        if not name or name.startswith(".") or os.path.basename(name) != name or "\0" in name:
            raise ValueError(f"无效的源文件名: {name!r}")
        return name

    def src_list(self):
        files = _Src(db_files=[], protocol_files=[], other_files=[])
        for name in self._source_names():
            if name.endswith(settings.DB_FILE_SUFFIXES):
                files.db_files.append(name)
            elif name.endswith(settings.PROTOCOL_FILE_SUFFIXES):
                files.protocol_files.append(name)
            else:
                files.other_files.append(name)
        return files

    def _change_sources(self, files, code, action):
        """逐个处理源文件，单个失败不影响其余文件。"""
        self._require_src()
        self._require_registration()
        result = {"success": [], "failed": []}
        for file in files:
            try:
                action(file)
            except (OSError, ValueError) as exc:
                result["failed"].append({"file": file, "error": str(exc)})
            else:
                result["success"].append(file)
        level = IssueLevel.INFO
        if result["failed"]:
            level = IssueLevel.WARNING if result["success"] else IssueLevel.ERROR
        self.record_operation(
            level, code, f"成功 {len(result['success'])} 个，失败 {len(result['failed'])} 个"
        )
        return result

    def src_add(self, files, force=False):
        """按文件名添加本地文件，默认拒绝覆盖已有文件。"""
        def add(file):
            if not os.path.isfile(file):
                raise FileNotFoundError(f"源文件不存在: {file}")
            name = self._src_filename(os.path.basename(file))
            dest = os.path.join(self.src_path, name)
            if os.path.lexists(dest) and (
                not force or os.path.islink(dest) or not os.path.isfile(dest)
            ):
                raise FileExistsError(f"目标已存在: {dest}")
            shutil.copy2(file, dest)

        return self._change_sources(files, IssueCode.SRC_ADD, add)

    def src_delete(self, files):
        """只接受 src/ 下的文件名，禁止删除目录、隐藏文件及外部路径。"""
        def delete(file):
            target = os.path.join(self.src_path, self._src_filename(file))
            if not os.path.isfile(target) or os.path.islink(target):
                raise FileNotFoundError(f"src/ 中不存在普通文件: {file}")
            os.remove(target)

        return self._change_sources(files, IssueCode.SRC_DELETE, delete)

    def src_history(self, limit=None):
        self._validate_project_path()
        self.repository.show_history(limit=limit)

    def src_diff(self, commit=None, ref_commit=None):
        self._validate_project_path()
        return self.repository.diff(commit=commit, ref_commit=ref_commit)

    def src_restore(self, commit, files=None, force=False):
        """未指定文件时恢复该版本的全部源文件，保留后来新增的文件。"""
        self._require_src()
        self._require_registration()
        if files is None:
            files = [
                os.path.basename(path)
                for path in self.repository.list_files(commit, "src")
                if os.path.dirname(path) == "src" and not os.path.basename(path).startswith(".")
            ]
        paths = list(dict.fromkeys("src/" + self._src_filename(f) for f in files))
        for path in paths:
            if os.path.isdir(os.path.join(self.dir_path, path)):
                raise IsADirectoryError(path)
        if paths:
            self.repository.restore_files(commit, paths, force=force)
            self.record_operation(
                IssueLevel.INFO, IssueCode.RESTORE, f"从 {commit[:8]} 恢复 {len(paths)} 个源文件"
            )
        return len(paths)

    # --- 配置文件管理 --------------------------------------------------------------

    @staticmethod
    def _validate_config_file(path):
        """内容无效抛出 IocConfigError，文件访问失败保留原始系统异常。"""
        cfg = IocConfig(path=path)
        text = cfg.load(raise_on_error=True)
        return cfg, text

    @staticmethod
    def _resolve_ioc_name_from_config(path):
        """从外部 YAML 配置文件的 basic.name 字段解析 IOC 名称."""
        cfg, _ = IOC._validate_config_file(path)
        return cfg.data.basic.name

    def _require_registration(self):
        if not self.state_manager.ioc_exists(self.name):
            raise IocNotFoundError(f"项目尚未登记: {self.name}")

    def _replace_config(self, path, *, apply=False):
        """先校验配置和项目名，再原子替换，保留 YAML 注释和排版。"""
        self._validate_project_path(allow_missing=apply)
        cfg, text = self._validate_config_file(path)
        mismatch = self._config_name_mismatch(cfg)
        if mismatch:
            raise IocConfigError(path, mismatch)
        if os.path.islink(self.config_path):
            raise ValueError(f"不支持写入符号链接: {self.config_path}")
        action = "应用" if apply else "更新"
        completed = f"IOC {self.name} 的配置已{action}"
        with self._project_staging_dir() as (presence, staged_path):
            existing = presence in ("intact", "record_lost")
            if apply:
                self._prepare_directory(staged_path, repair=existing)
            elif presence != "intact":
                raise IocNotFoundError(f"项目尚未登记或目录已丢失: {self.name}")
            atomic_write(staged_path / settings.CONFIG_FILE_NAME, text)
            with self._project_install_transaction(
                staged_path, presence, completed=completed, in_place=existing
            ):
                if presence == "record_lost":
                    self._register_missing_record()
                elif presence == "absent":
                    self._register_new_project()
                self.record_operation(
                    IssueLevel.INFO, IssueCode.CONFIG_UPDATE, f"{action}配置 {self.config_path}"
                )
        try:
            self.config.load(raise_on_error=True)
        except (OSError, IocConfigError) as exc:
            raise IocPartialSuccessError(
                completed, f"重新读取配置 {self.config_path}", exc
            ) from exc
        print(f"配置已{action}: {self.config_path}")

    def config_show(self):
        """打印配置文件 YAML 内容, 有校验 issues 也一并打印."""
        self._validate_project_path()
        issues = self._check_config()
        if self.config.is_missing:
            print(f"[ERROR] 配置文件不存在: {self.config_path}")
            return False
        if self.config.data is not None:
            sys.stdout.write(self.config.to_string())
        if issues:
            label = "校验错误" if self.config.has_errors else "校验警告"
            print(f"\n[{label}]")
            for issue in issues:
                print(f"  [{issue.level.value}] {issue.message}")
        return self.config.is_valid

    def config_edit(self, editor=None):
        """编辑独立副本。编辑器成功退出且配置通过校验后才替换工作区文件。"""
        self._validate_project_path()
        self._require_registration()
        command = shlex.split(editor or os.environ.get("EDITOR") or "vim")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, settings.CONFIG_FILE_NAME)
            if os.path.isfile(self.config_path):
                shutil.copyfile(self.config_path, path)
            else:
                IocConfig.create_template(path, "", self.name)
            subprocess.run([*command, path], check=True)
            self._replace_config(path)

    def config_update(self, from_path):
        """仅更新已存在项目的工作区配置。"""
        self._replace_config(from_path)

    def config_apply(self, from_path):
        """应用配置，按需创建项目及 src/、Git 仓库。"""
        self._replace_config(from_path, apply=True)
