import errno
import fcntl
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from enum import Enum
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
    IocStateSchema,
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

_project_lock_state = threading.local()
_STATE_UNLOADED = object()


class ScanFlag(str, Enum):
    """本地仓库条目的分类，与数据库中的巡检状态无关。"""

    IOC = "ioc"          # 包括结构不完整的 IOC
    DELETED = "deleted"  # 普通删除后仅保留 .git/ 的 IOC
    OTHER = "other"      # 其他仓库条目


class IOC:

    def __init__(self, name):
        """校验名称并绑定路径，不检查目录是否存在，也不读写数据库。"""
        check_ioc_name(name)
        self._name = name
        self._bind_paths()
        self._state_data = None

    @property
    def name(self):
        """改名必须通过 rename() 同步更新目录、登记和绑定路径。"""
        return self._name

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
    def state_data(self):
        """操作记录写入后，首次访问时再读取登记和消息。"""
        if self._state_data is _STATE_UNLOADED:
            self._state_data = self._read_state()
        return self._state_data

    @property
    def presence(self):
        """根据登记和目录是否存在，返回 intact、dir_lost、record_lost 或 absent。"""
        registered = self.state_manager.ioc_exists(self.name)
        has_dir = os.path.isdir(self.dir_path)
        if registered:
            return "intact" if has_dir else "dir_lost"
        return "record_lost" if has_dir else "absent"

    @staticmethod
    @contextmanager
    def _project_lock(name, *other_names):
        """按名称锁定项目，返回传入的第一个名称，供调用方核对实例是否已改名。

        不访问项目目录或数据库。先取项目锁，再进入 SQLite 事务或 Git 写操作。
        锁文件独立于项目目录，释放时保留文件，避免等待者和新进程锁住不同的 inode。
        所有项目共用一次等待时限，超时抛出 TimeoutError 并释放本次已获取的锁。
        """
        names = (name, *other_names)
        # IOC 命名规则由构造方法校验，这里只保证锁文件位于 .locks 内。
        for item in names:
            if not isinstance(item, str) or not item or os.sep in item or "\0" in item:
                raise ValueError(f"无效的项目锁名称: {item!r}")
        lock_dir = Path(settings.IOC_REPOSITORY_HOME) / ".locks"
        # fork 后子进程不能复用父进程的持锁标记。
        keys = {(os.getpid(), lock_dir, item.lower()) for item in names}
        held = getattr(_project_lock_state, "held", set())
        pending = keys - held
        with ExitStack() as stack:
            if pending:
                lock_dir.mkdir(parents=True, exist_ok=True)
                deadline = time.monotonic() + settings.PROJECT_LOCK_TIMEOUT
                directory = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                stack.callback(os.close, directory)
                # 复制和重命名按相同顺序加锁，避免 A → B 与 B → A 互相等待。
                flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
                for _, _, lock_name in sorted(pending):
                    fd = os.open(f"{lock_name}.lock", flags, 0o600, dir_fd=directory)
                    stack.callback(os.close, fd)
                    while True:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError(f"等待 IOC 项目锁超时: {lock_name}") from None
                            time.sleep(min(0.02, remaining))
                    stack.callback(fcntl.flock, fd, fcntl.LOCK_UN)
                stack.callback(setattr, _project_lock_state, "held", held)
                _project_lock_state.held = held | keys

            yield name

    def _check_locked_name(self, locked_name):
        """共享实例在等锁期间可能已经改名，不能拿着旧名称的锁操作新项目。"""
        if self.name != locked_name:
            raise IocNotFoundError(f"等待项目锁期间 IOC {locked_name} 已重命名")

    @staticmethod
    def _ioc_dir(name):
        return os.path.join(settings.IOC_REPOSITORY_HOME, name)

    @staticmethod
    def _find_case_conflict(name, *, exclude_name=None):
        """所有本地条目和登记记录都占用名称，无需检查目录内容。"""
        lower = name.lower()
        names = set(os.listdir(settings.IOC_REPOSITORY_HOME))
        names.update(row["name"] for row in get_state_manager().read_ioc(fields="name"))
        names.discard(name)
        names.discard(exclude_name)
        return next((n for n in names if n.lower() == lower), None)

    @staticmethod
    def _classify_repository_entry(path):
        """只检查条目类型和项目顶层结构，不跟随符号链接。"""
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            return ScanFlag.OTHER, "符号链接"
        if stat.S_ISREG(mode):
            return ScanFlag.OTHER, "普通文件"
        if not stat.S_ISDIR(mode):
            return ScanFlag.OTHER, "特殊文件"
        if path.name == ".locks" or path.name.startswith(".ioc-"):
            return ScanFlag.OTHER, "系统内部目录"
        try:
            check_ioc_name(path.name)
        except ValueError:
            return ScanFlag.OTHER, "目录名不符合 IOC 命名规则"

        with os.scandir(path) as entries:
            children = {entry.name: entry for entry in entries}
        if not children:
            return ScanFlag.OTHER, "空目录"
        git = children.get(".git")
        src = children.get("src")
        config = children.get(settings.CONFIG_FILE_NAME)
        has_git = git is not None and git.is_dir(follow_symlinks=False)
        has_src = src is not None and src.is_dir(follow_symlinks=False)
        if has_git and len(children) == 1:
            return ScanFlag.DELETED, "已删除的 IOC 项目，仅保留 .git/"
        if has_src and has_git:
            return ScanFlag.IOC, "正常 IOC 项目"
        if has_src:
            return ScanFlag.IOC, "IOC 项目缺少 .git/ 目录"
        if has_git:
            return ScanFlag.IOC, "IOC 项目缺少 src/ 目录"
        if config is not None and config.is_file(follow_symlinks=False):
            return ScanFlag.IOC, "IOC 项目缺少 src/ 和 .git/ 目录"
        return ScanFlag.OTHER, "未发现 IOC 项目结构"

    @classmethod
    def list_repository(cls, *flags, exclude=()) -> dict[str, tuple[ScanFlag, str]]:
        """按名称排序返回本地条目及其 (分类, 说明)，不读取数据库。

        默认列出全部条目。多个分类取并集，最后排除 exclude 中的分类。
        """
        selected = {ScanFlag(flag) for flag in flags} if flags else set(ScanFlag)
        if isinstance(exclude, str):
            exclude = (exclude,)
        selected.difference_update(ScanFlag(flag) for flag in exclude)
        if not selected:
            return {}
        root = Path(settings.IOC_REPOSITORY_HOME)
        try:
            names = os.listdir(root)
        except FileNotFoundError:
            return {}
        result = {}
        for name in sorted(names):
            try:
                flag, message = cls._classify_repository_entry(root / name)
            except FileNotFoundError:
                continue  # 扫描期间项目被删除或重命名
            except OSError as exc:
                flag, message = ScanFlag.OTHER, f"无法访问条目：{exc}"
            if flag in selected:
                result[name] = (flag, message)
        return result

    @classmethod
    def query(cls, filters=(), regex=False, list_from=None, load_config=False, load_state=False):
        """筛选本地项目，按需读取配置和登记状态，不触发巡检或补登记。"""
        conditions = []
        for expression in filters:
            key, sep, value = expression.partition("=")
            key = key.strip()
            if not sep or not key:
                raise ValueError(f"过滤条件应为 key=value: {expression}")
            conditions.append((key, re.compile(value) if regex else value))

        selected = None if list_from is None else set(list_from)
        fields = {key.split(".", 1)[0] for key, _ in conditions} - {"name"}
        state_fields = IocStateSchema.model_fields.keys()
        load_state = load_state or bool(fields & state_fields)
        load_config = load_config or bool(fields - state_fields)
        projects = []
        for name in cls.list_repository(ScanFlag.IOC):
            if selected is not None and name not in selected:
                continue
            ioc = cls(name)
            values = {"name": name}
            if load_state:
                ioc._state_data = ioc.state_manager.read_ioc(name)
                if ioc._state_data is not None:
                    values.update(ioc._state_data.model_dump(mode="json"))
                else:
                    values.update(status=IocStatus.UNKNOWN.value, status_message="未登记")
            if load_config:
                ioc._validate_project_path(allow_missing=True)
                ioc.config.load()
                if ioc.config.is_valid:
                    data = ioc.config.data.model_dump()
                    values.update(data)
                    values.update({k: v for k, v in data["basic"].items() if k != "name"})
            if all(cls._matches(values, key, value) for key, value in conditions):
                projects.append(ioc)
        return projects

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
        """校验项目目录路径，拒绝符号链接。

        allow_missing=True 允许目录尚未创建，已有路径仍须是真实目录。
        此处不检查数据库登记、配置文件或 Git 仓库。
        """
        try:
            mode = os.lstat(self.dir_path).st_mode
        except FileNotFoundError:
            if allow_missing:
                return
            raise IocNotFoundError(f"IOC 项目目录不存在: {self.dir_path}") from None
        if stat.S_ISLNK(mode):
            raise ValueError(f"项目目录不能是符号链接: {self.dir_path}")
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError(f"项目路径不是目录: {self.dir_path}")

    # --- 状态巡检 --------------------------------------------------------------

    @classmethod
    def refresh_all(cls):
        """巡检项目，补建缺失登记，并修正配置名称。"""
        registered = {row["name"] for row in get_state_manager().read_ioc(fields="name")}
        names = sorted(registered | cls.list_repository(ScanFlag.IOC).keys())
        results = {}
        for name in names:
            try:
                ioc = cls(name)
                with cls._project_lock(name):
                    if ioc._refresh():
                        results[name] = None
            except IocNotFoundError:
                continue  # 扫描之后项目已被彻底删除或改名
            except Exception as e:
                results[name] = e
        return results

    def refresh(self):
        """巡检并读取状态。已删除和其他非项目条目跳过并返回 None。"""
        with self._project_lock(self.name) as name:
            self._check_locked_name(name)
            self._state_data = self._read_state() if self._refresh() else None
            return self._state_data

    def _refresh(self):
        """在项目锁内判断是否需要巡检，单项与批量共用补登记规则。"""
        self._validate_project_path(allow_missing=True)
        presence = self.presence
        if presence == "absent":
            raise IocNotFoundError(self.name)
        if presence == "record_lost":
            flag, _ = self._classify_repository_entry(Path(self.dir_path))
            if flag != ScanFlag.IOC:
                return False
        issues = self._collect_check_issues()
        status, message = self._check_status(issues)
        manager = self.state_manager
        with manager.transaction():
            if presence == "record_lost":
                self._register_missing_record()
            manager.update_ioc(
                self.name, status=status, status_message=message, checked_at=get_now_str()
            )
            manager.delete_issues(self.name, IssueSource.CHECK)
            manager.add_issues(
                self.name, IssueSource.CHECK, sort_by_priority(issues)[:settings.MAX_CHECK_ISSUES]
            )
        self._repair_config_name()
        return True

    def _register_missing_record(self):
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
    def _check_status(issues):
        errors = [i for i in issues if i.level is IssueLevel.ERROR]
        warnings = [i for i in issues if i.level is IssueLevel.WARNING]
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
        with self._project_lock(self.name) as name:
            self._check_locked_name(name)
            self.state_manager.add_issues(name, IssueSource.OPERATION, [IssueEntry(
                source=IssueSource.OPERATION, level=level, code=code,
                message=message, time=get_now_str(),
            )])
            self._state_data = _STATE_UNLOADED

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
        ioc = cls(name)
        with cls._project_lock(name), ioc._project_staging_dir() as staged_path:
            ioc._validate_project_path(allow_missing=True)
            allow_replace_dir = force and os.path.isdir(ioc.dir_path)
            ioc._prepare_directory(staged_path)
            with ioc._project_write_transaction(
                staged_path, completed_message=f"IOC {name} 已创建"
            ) as presence:
                ioc._register_new_project(
                    presence, allow_replace_dir=allow_replace_dir, replace_record=force
                )
                ioc.record_operation(IssueLevel.INFO, IssueCode.CREATE, f"创建项目 {name}")
        return ioc

    def _register_new_project(self, presence, *, allow_replace_dir=False, replace_record=False):
        # 强制覆盖仅适用于暂存前已有的目录，不能删除暂存期间新出现的目录。
        has_dir = presence in ("intact", "record_lost")
        registered = presence in ("intact", "dir_lost")
        if (has_dir and not allow_replace_dir) or (registered and not replace_record):
            raise IocExistsError(
                _PRESENCE_MESSAGES[presence].format(name=self.name, path=self.dir_path)
            )
        if registered:
            self.state_manager.delete_ioc(self.name)
        self._insert_registration(created_at=get_now_str())

    def _insert_registration(self, *, created_at):
        """只在新建登记时转换数据库错误，保留其他阶段的异常类型。"""
        other = self._find_case_conflict(self.name)
        if other is not None:
            raise IocExistsError(_CASE_CONFLICT_MESSAGE.format(name=self.name, other=other))
        manager = self.state_manager
        try:
            manager.create_ioc(self.name, created_at=created_at, status_message="尚未检查")
        except (sqlite3.Error, RuntimeError) as exc:
            reason = str(exc) or type(exc).__name__
            raise IocInitError(f"无法登记 IOC {self.name}: {reason}") from exc

    @contextmanager
    def _project_staging_dir(self):
        """在数据库写事务外提供暂存目录，退出时自动清理。"""
        with tempfile.TemporaryDirectory(
            prefix=".ioc-", dir=settings.IOC_REPOSITORY_HOME
        ) as tmp:
            staged_path = Path(tmp) / "new"
            staged_path.mkdir()
            yield staged_path

    @contextmanager
    def _project_write_transaction(
        self,
        staged_path,
        *,
        completed_message,
        update_in_place=False,
    ):
        """在写事务内读取并提供项目状态，安装暂存文件，提交失败时撤销变更。"""
        # 备份留在临时目录之外，回滚失败时仍可手工恢复。
        backup_path = staged_path.parent.with_name(staged_path.parent.name + ".previous")
        target = Path(self.dir_path)
        rollback = ExitStack()
        try:
            with self.state_manager.transaction():
                presence = self.presence
                rollback.callback(setattr, self, "_state_data", self._state_data)
                yield presence

                has_dir = presence in ("intact", "record_lost")
                if update_in_place:
                    self._install_config(staged_path, backup_path, rollback)
                else:
                    if has_dir:
                        target.rename(backup_path)
                        rollback.callback(backup_path.rename, target)
                    try:
                        staged_path.rename(target)
                    except OSError as exc:
                        if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                            raise IocExistsError(f"目标目录已存在: {target}") from exc
                        raise
                    rollback.callback(target.rename, staged_path)
        except BaseException as error:
            with preserve_error(error, f"回滚项目 {self.name}，备份位置 {backup_path}"):
                rollback.close()
            raise
        try:
            if backup_path.is_dir():
                shutil.rmtree(backup_path)
            elif backup_path.exists():
                backup_path.unlink()
        except OSError as exc:
            raise IocPartialSuccessError(
                completed_message, f"清理旧备份 {backup_path}", exc
            ) from exc

    def _prepare_directory(self, target_path):
        """在目标目录中创建新项目的 src/ 和 Git 仓库。"""
        (target_path / "src").mkdir()
        (target_path / "src" / ".gitkeep").touch()
        repository = VersionedDirectory(target_path)
        repository.init()
        return repository

    def _install_config(self, staged_path, backup_path, rollback):
        """仅替换配置文件，事务失败时恢复原配置。"""
        config = staged_path / settings.CONFIG_FILE_NAME
        target = Path(self.config_path)
        if target.is_symlink():
            raise ValueError(f"不支持写入符号链接: {target}")
        if not target.exists():
            config.replace(target)
            rollback.callback(target.unlink, missing_ok=True)
            return

        # 硬链接保留旧内容，替换配置时不会出现原路径短暂消失的窗口。
        config.chmod(target.stat().st_mode & 0o777)
        os.link(target, backup_path)
        try:
            config.replace(target)
        except BaseException as error:
            with preserve_error(error, f"清理配置备份 {backup_path}"):
                backup_path.unlink()
            raise
        rollback.callback(backup_path.replace, target)

    def delete(self, force=False, prune=False):
        """删除 IOC.

        force=True:  丢弃未提交改动直接删
        prune=True:  彻底删除整个目录(包括 .git); 否则保留 .git 以便将来手工恢复

        Raises:
            UncommittedChangesError: 有未提交改动且 force=False
            IocNotFoundError:         数据库无记录且目录不存在
        """
        with self._project_lock(self.name) as name:
            self._check_locked_name(name)
            self._validate_project_path(allow_missing=True)
            presence = self.presence
            if presence == "absent":
                raise IocNotFoundError(f"找不到 IOC 项目 {self.name}")

            has_dir = presence in ("intact", "record_lost")
            if has_dir and not force:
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

            manager = self.state_manager
            with manager.transaction():
                if presence in ("intact", "dir_lost"):
                    manager.delete_ioc(self.name)
                if has_dir and prune:
                    shutil.rmtree(self.dir_path)
                elif has_dir:
                    # 普通删除保留 Git 历史。
                    for entry in os.listdir(self.dir_path):
                        if entry == ".git":
                            continue
                        p = os.path.join(self.dir_path, entry)
                        if os.path.isdir(p) and not os.path.islink(p):
                            shutil.rmtree(p)
                        else:
                            os.remove(p)
            self._state_data = None

    def rename(self, new_name, force=False):
        """Rename directory and registration while preserving project identity.

        force can finish registration after the directory was already renamed.
        """
        dest = type(self)(new_name)
        with self._project_lock(self.name, new_name) as old_name:
            self._check_locked_name(old_name)
            self._validate_project_path(allow_missing=force)
            dest._validate_project_path(allow_missing=True)
            self._require_registration()
            if new_name == self.name:
                return self
            manager = self.state_manager
            old_dir, new_dir = self.dir_path, dest.dir_path
            moved = False
            try:
                with manager.transaction():
                    other = self._find_case_conflict(new_name, exclude_name=self.name)
                    if other is not None:
                        raise IocExistsError(_CASE_CONFLICT_MESSAGE.format(name=new_name, other=other))
                    if (
                        manager.ioc_exists(new_name)
                        and new_name.lower() != self.name.lower()
                    ):
                        raise IocExistsError(f"{new_name}: already registered")
                    if os.path.isdir(old_dir):
                        if os.path.lexists(new_dir):
                            raise IocExistsError(f"{new_name}: directory already exists")
                        os.rename(old_dir, new_dir)
                        moved = True
                    elif not (force and os.path.isdir(new_dir)):
                        raise IocNotFoundError(self.name)
                    manager.update_ioc(self.name, name=new_name)
            except BaseException as error:
                if moved:
                    with preserve_error(error, f"将 {new_dir} 恢复为 {old_dir}"):
                        os.rename(new_dir, old_dir)
                raise
            self._name = new_name
            self._state_data = _STATE_UNLOADED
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
        src = cls(src_name)
        dest = cls(dest_name)
        with cls._project_lock(src_name, dest_name):
            dest._validate_project_path(allow_missing=True)
            if src_name.lower() == dest_name.lower():
                raise IocExistsError("不能将项目复制到自身")
            filenames = src._source_names()
            if os.path.lexists(src.config_path):
                src.config.load(raise_on_error=True)
            with dest._project_staging_dir() as staged_path:
                allow_replace_dir = force and os.path.isdir(dest.dir_path)
                repository = dest._prepare_directory(staged_path)
                for filename in filenames:
                    shutil.copy2(
                        os.path.join(src.src_path, filename), staged_path / "src" / filename
                    )
                if src.config.is_valid:
                    data = src.config.data.model_dump()
                    data["basic"]["name"] = dest_name
                    atomic_write(staged_path / settings.CONFIG_FILE_NAME, yaml_to_string(data))
                repository.commit(f"copy from {src_name}")
                with dest._project_write_transaction(
                    staged_path, completed_message=f"IOC {src_name} 已复制为 {dest_name}"
                ) as presence:
                    dest._register_new_project(
                        presence, allow_replace_dir=allow_replace_dir, replace_record=force
                    )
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
        with self._project_lock(self.name) as name:
            self._check_locked_name(name)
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

    def src_add(self, file_paths, force=False):
        """按路径添加本地文件，默认拒绝覆盖已有文件。"""
        def add(file_path):
            if not os.path.isfile(file_path):
                raise FileNotFoundError(f"源文件不存在: {file_path}")
            name = self._src_filename(os.path.basename(file_path))
            dest = os.path.join(self.src_path, name)
            if os.path.lexists(dest) and (
                not force or os.path.islink(dest) or not os.path.isfile(dest)
            ):
                raise FileExistsError(f"目标已存在: {dest}")
            shutil.copy2(file_path, dest)

        return self._change_sources(file_paths, IssueCode.SRC_ADD, add)

    def src_delete(self, filenames):
        """只接受 src/ 下的文件名，禁止删除目录、隐藏文件及外部路径。"""
        def delete(filename):
            target = os.path.join(self.src_path, self._src_filename(filename))
            if not os.path.isfile(target) or os.path.islink(target):
                raise FileNotFoundError(f"src/ 中不存在普通文件: {filename}")
            os.remove(target)

        return self._change_sources(filenames, IssueCode.SRC_DELETE, delete)

    def src_history(self, limit=None):
        self._validate_project_path()
        return self.repository.history(limit=limit)

    def src_diff(self, commit=None, ref_commit=None):
        self._validate_project_path()
        return self.repository.diff(commit=commit, ref_commit=ref_commit)

    def src_restore(self, commit, filenames=None, force=False):
        """未指定文件时恢复该版本的全部源文件，保留后来新增的文件。"""
        with self._project_lock(self.name) as name:
            self._check_locked_name(name)
            self._require_src()
            self._require_registration()
            if filenames is None:
                filenames = [
                    os.path.basename(path)
                    for path in self.repository.list_files(commit, "src")
                    if os.path.dirname(path) == "src" and not os.path.basename(path).startswith(".")
                ]
            paths = list(dict.fromkeys("src/" + self._src_filename(name) for name in filenames))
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

    @classmethod
    def import_config(cls, path, *, apply=False):
        """按输入配置的 basic.name 选择项目，使用同一次校验得到的原文写入。"""
        cfg, text = cls._validate_config_file(path)
        project = cls(cfg.data.basic.name)
        project._replace_config(path, apply=apply, validated=(cfg, text))
        return project

    def _require_registration(self):
        if not self.state_manager.ioc_exists(self.name):
            raise IocNotFoundError(f"项目尚未登记: {self.name}")

    def _replace_config(self, path, *, apply=False, validated=None):
        """先校验配置和项目名，再原子替换，保留 YAML 注释和排版。"""
        with self._project_lock(self.name) as name:
            self._check_locked_name(name)
            self._validate_project_path(allow_missing=apply)
            cfg, text = self._validate_config_file(path) if validated is None else validated
            mismatch = self._config_name_mismatch(cfg)
            if mismatch:
                raise IocConfigError(path, mismatch)
            if os.path.islink(self.config_path):
                raise ValueError(f"不支持写入符号链接: {self.config_path}")
            action = "应用" if apply else "更新"
            completed_message = f"IOC {self.name} 的配置已{action}"
            create_project = apply and not os.path.isdir(self.dir_path)
            # 在写事务外准备新项目，避免为目录丢失的已登记项目初始化 Git。
            if create_project and self.state_manager.ioc_exists(self.name):
                raise IocNotFoundError(f"已登记的 IOC 项目目录丢失: {self.dir_path}")
            with self._project_staging_dir() as staged_path:
                if create_project:
                    self._prepare_directory(staged_path)
                atomic_write(staged_path / settings.CONFIG_FILE_NAME, text)
                with self._project_write_transaction(
                    staged_path,
                    completed_message=completed_message,
                    update_in_place=not create_project,
                ) as presence:
                    if create_project:
                        self._register_new_project(presence)
                    elif presence != "intact":
                        raise IocNotFoundError(f"项目尚未登记或目录已丢失: {self.name}")
                    self.record_operation(
                        IssueLevel.INFO, IssueCode.CONFIG_UPDATE, f"{action}配置 {self.config_path}"
                    )
            # 原文已原子安装，复用校验结果，后续编辑指向项目内的文件。
            cfg.path = self.config_path
            self.config = cfg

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
        with self._project_lock(self.name) as name:
            self._check_locked_name(name)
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

    def config_update(self, source_path):
        """仅更新已存在项目的工作区配置。"""
        self._replace_config(source_path)

    def config_apply(self, source_path):
        """项目不存在时新建，已有项目只更新配置，不补登记或修复目录。"""
        self._replace_config(source_path, apply=True)
