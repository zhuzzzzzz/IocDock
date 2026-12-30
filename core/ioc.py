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
from datetime import datetime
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
    IocRollbackError,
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
_STAGING_PREFIX = ".ioc-"
_DATABASE_WRITE_ERRORS = (
    sqlite3.Error,
    IocInitError,
    RuntimeError,
    OSError,
    KeyError,
    ValueError,
)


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

    IOC = "ioc"  # 包括结构不完整的 IOC
    DELETED = "deleted"  # 普通删除后仅保留 .git/ 的 IOC
    OTHER = "other"  # 其他仓库条目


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
        has_dir = self._check_project_dir(self.name, allow_missing=True)
        registered = self.state_manager.ioc_exists(self.name)
        if registered:
            return "intact" if has_dir else "dir_lost"
        return "record_lost" if has_dir else "absent"

    @staticmethod
    @contextmanager
    def _project_lock(name, *other_names):
        """按名称锁定一个或多个项目。加锁时不区分大小写。

        涉及多个项目时，应在最外层一次传入所有名称，各项目共用一个等待时限。
        嵌套调用只应复用当前线程已持有的锁。
        持锁期间不要通过 fork 创建子进程。

        加锁成功时，返回传入的第一个项目名。
        加锁失败时，释放本次已获取的锁并抛出异常。
        退出 with 代码块时，自动释放本次获取的锁，保留锁文件。
        """
        names = (name, *other_names)
        for item in names:
            check_ioc_name(item)
        held = getattr(_project_lock_state, "held", set())
        pending = {item.lower() for item in names} - held
        with ExitStack() as stack:
            if pending:
                lock_dir = Path(settings.IOC_REPOSITORY_HOME) / ".locks"
                lock_dir.mkdir(parents=True, exist_ok=True)
                deadline = time.monotonic() + settings.PROJECT_LOCK_TIMEOUT
                directory = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW) # fmt: skip
                stack.callback(os.close, directory)
                flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
                # 排序只对本次申请的锁生效，嵌套申请新锁仍可能导致相互等待。
                for lock_name in sorted(pending):
                    fd = os.open(f"{lock_name}.lock", flags, 0o600, dir_fd=directory)
                    stack.callback(os.close, fd)
                    while True:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError(f"等待 IOC 项目锁超时: {lock_name}") from None # fmt: skip
                            time.sleep(min(0.02, remaining))
                    stack.callback(fcntl.flock, fd, fcntl.LOCK_UN)
                stack.callback(setattr, _project_lock_state, "held", held)
                _project_lock_state.held = held | pending

            yield name

    def _require_project_lock(self):
        """检查当前线程是否已持有本项目的锁。"""
        if self.name.lower() not in getattr(_project_lock_state, "held", ()):
            raise RuntimeError(f"当前线程未持有 IOC 项目锁: {self.name}")

    def _check_locked_name(self, locked_name):
        """共享实例在等锁期间可能已经改名，不能拿着旧名称的锁操作新项目。"""
        if self.name != locked_name:
            raise IocNotFoundError(f"等待项目锁期间 IOC {locked_name} 已重命名")

    @staticmethod
    def _ioc_dir(name):
        return os.path.join(settings.IOC_REPOSITORY_HOME, name)

    @staticmethod
    def _check_case_conflict(name, *, exclude_name=None):
        """拒绝仅大小写不同的条目或登记。完全同名由各操作按项目状态处理。"""
        lower = name.lower()
        try:
            names = set(os.listdir(settings.IOC_REPOSITORY_HOME))
        except FileNotFoundError:
            names = set()
        names.update(row["name"] for row in get_state_manager().read_ioc(fields="name"))
        names.discard(name)
        names.discard(exclude_name)
        for other in names:
            if other.lower() == lower:
                raise IocExistsError(
                    _CASE_CONFLICT_MESSAGE.format(name=name, other=other)
                )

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
        if path.name in (".locks", ".backup") or path.name.startswith(_STAGING_PREFIX):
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
    def query(
        cls,
        filters=(),
        regex=False,
        list_from=None,
        load_config=False,
        load_state=False,
    ):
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
                    values.update(
                        status=IocStatus.UNKNOWN.value, status_message="未登记"
                    )
            if load_config:
                cls._check_project_dir(name, allow_missing=True)
                ioc.config.load()
                if ioc.config.is_valid:
                    data = ioc.config.data.model_dump()
                    values.update(data)
                    values.update(
                        {k: v for k, v in data["basic"].items() if k != "name"}
                    )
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

    @classmethod
    def _check_project_dir(cls, name, *, allow_missing=False) -> bool:
        """按 IOC 名称检查正式项目目录是否存在。

        目录缺失时默认抛出 IocNotFoundError，allow_missing=True 时返回 False。
        已有路径必须是真实目录，拒绝符号链接。
        此处不检查数据库登记、配置文件或 Git 仓库。
        """
        check_ioc_name(name)
        path = cls._ioc_dir(name)
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            if allow_missing:
                return False
            raise IocNotFoundError(f"IOC 项目目录不存在: {path}") from None
        if stat.S_ISLNK(mode):
            raise ValueError(f"项目目录不能是符号链接: {path}")
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError(f"项目路径不是目录: {path}")
        return True

    # --- 状态巡检 --------------------------------------------------------------

    @classmethod
    def refresh_all(cls):
        """巡检项目，补建缺失登记，并修正配置名称。"""
        registered = {
            row["name"] for row in get_state_manager().read_ioc(fields="name")
        }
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
        presence = self.presence
        if presence == "absent":
            raise IocNotFoundError(self.name)
        if presence == "record_lost":
            flag, _ = self._classify_repository_entry(Path(self.dir_path))
            if flag != ScanFlag.IOC:
                return False
        issues = self._collect_check_issues(presence)
        status, message = self._check_status(issues)
        manager = self.state_manager
        with manager.transaction():
            if presence == "record_lost":
                self._register_missing_record()
            manager.update_ioc(
                self.name,
                status=status,
                status_message=message,
                checked_at=get_now_str(),
            )
            manager.delete_issues(self.name, IssueSource.CHECK)
            manager.add_issues(
                self.name,
                IssueSource.CHECK,
                sort_by_priority(issues)[: settings.MAX_CHECK_ISSUES],
            )
        self._repair_config_name()
        return True

    def _register_missing_record(self):
        self._check_case_conflict(self.name)
        self._insert_registration(created_at=None)
        self.state_manager.add_issues(
            self.name,
            IssueSource.REPAIR,
            [
                IssueEntry(
                    source=IssueSource.REPAIR,
                    level=IssueLevel.INFO,
                    code=IssueCode.RECORD_RESET,
                    message=f"补建项目登记: {self.name}",
                    time=get_now_str(),
                )
            ],
        )

    def _read_state(self):
        manager = self.state_manager
        with manager.transaction(write=False):
            record = manager.read_ioc(self.name)
            if record is None:
                raise IocNotFoundError(f"项目尚未登记: {self.name}")
            return record.model_copy(update={"issues": manager.read_issues(self.name)})

    def _collect_check_issues(self, presence):
        if presence == "dir_lost":
            return [
                IssueEntry(
                    source=IssueSource.CHECK,
                    level=IssueLevel.ERROR,
                    code=IssueCode.DIR_MISSING,
                    message=_PRESENCE_MESSAGES["dir_lost"].format(
                        name=self.name, path=self.dir_path
                    ),
                    time=get_now_str(),
                )
            ]
        issues = self._check_config()
        if not os.path.isdir(self.src_path):
            issues.append(
                IssueEntry(
                    source=IssueSource.CHECK,
                    level=IssueLevel.ERROR,
                    code=IssueCode.STRUCTURE_INVALID,
                    message=f"source directory not found: {self.src_path}",
                    time=get_now_str(),
                )
            )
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
        brief = next(
            (line.strip() for line in primary.message.splitlines() if line.strip()), ""
        )
        if brief:
            message += f"：{brief}"
        return status, message if len(message) <= 200 else message[:197] + "..."

    def record_operation(self, level, code, message):
        with self._project_lock(self.name) as name:
            self._check_locked_name(name)
            self.state_manager.add_issues(
                name,
                IssueSource.OPERATION,
                [
                    IssueEntry(
                        source=IssueSource.OPERATION,
                        level=level,
                        code=code,
                        message=message,
                        time=get_now_str(),
                    )
                ],
            )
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
            issues.append(
                IssueEntry(
                    source=IssueSource.CHECK,
                    level=IssueLevel.WARNING,
                    code=IssueCode.CONFIG_INVALID,
                    message=mismatch,
                    time=get_now_str(),
                )
            )
        return issues

    def _repair_config_name(self):
        """修正配置名称并记录结果，失败时由调用方决定是否继续。"""
        if not self._config_name_mismatch(self.config) or not os.path.isdir(
            self.dir_path
        ):
            return
        message = f"basic.name: {self.config.data.basic.name!r} → {self.name!r}"
        try:
            changed = self.config.update_fields(
                {"basic.name": self.name}, raise_on_error=True
            )
        except Exception as error:
            with preserve_error(error, "记录配置名称修复结果"):
                self._record_name_repair(
                    IssueLevel.ERROR, f"修正失败，{message}，原因是 {error}"
                )
            raise
        if changed:
            self._record_name_repair(IssueLevel.INFO, message)

    def _record_name_repair(self, level, message):
        self.state_manager.add_issues(
            self.name,
            IssueSource.REPAIR,
            [
                IssueEntry(
                    source=IssueSource.REPAIR,
                    level=level,
                    code=IssueCode.CONFIG_NAME_REPAIR,
                    message=message,
                    time=get_now_str(),
                )
            ],
        )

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
        with cls._project_lock(name):
            presence = ioc.presence
            if presence != "absent" and not force:
                raise IocExistsError(
                    _PRESENCE_MESSAGES[presence].format(name=name, path=ioc.dir_path)
                )
            cls._check_case_conflict(name)
            with tempfile.TemporaryDirectory(
                prefix=_STAGING_PREFIX, dir=settings.IOC_REPOSITORY_HOME
            ) as tmp:
                staged_path = Path(tmp)
                ioc._prepare_directory(staged_path)
                backup_path = ioc._apply_staged_changes(staged_path)

            completed = f"IOC {name} 的项目目录已创建: {ioc.dir_path}"
            try:
                with ioc.state_manager.transaction():
                    ioc._register_new_project(presence)
                    ioc.record_operation(
                        IssueLevel.INFO, IssueCode.CREATE, f"创建项目 {name}"
                    )
            except _DATABASE_WRITE_ERRORS as exc:
                raise IocPartialSuccessError(
                    completed, "更新数据库", exc, backup_path=backup_path
                ) from exc
            ioc._cleanup_backup(backup_path, completed)
        return ioc

    def _register_new_project(self, presence):
        if presence in ("intact", "dir_lost"):
            self.state_manager.delete_ioc(self.name)
        self._insert_registration(created_at=get_now_str())

    def _insert_registration(self, *, created_at):
        """只在新建登记时转换数据库错误，保留其他阶段的异常类型。"""
        manager = self.state_manager
        try:
            manager.create_ioc(
                self.name, created_at=created_at, status_message="尚未检查"
            )
        except (sqlite3.Error, RuntimeError) as exc:
            reason = str(exc) or type(exc).__name__
            raise IocInitError(f"无法登记 IOC {self.name}: {reason}") from exc

    def _backup_path(self):
        """按需创建仓库备份目录，避开同一秒内遗留的备份。"""
        directory = Path(self.dir_path).parent / ".backup"
        directory.mkdir(exist_ok=True)
        if directory.is_symlink():
            raise ValueError(f"备份目录不能是符号链接: {directory}")
        name = f".{self.name}.{datetime.now():%Y%m%d-%H%M%S}"
        path = directory / name
        number = 1
        while os.path.lexists(path):
            number += 1
            path = directory / f"{name}-{number}"
        return path

    def _apply_staged_changes(self, staged_path, *, config_only=False):
        """将暂存项目目录中的变更应用到本地项目目录。config_only=True 时仅替换配置文件。

        调用前必须持有对应的项目锁。
        若目标已存在，先将其移到备份路径，再将暂存内容移到正式路径。
        成功时，新内容生效，返回备份路径。没有备份时返回 None。
        失败时，尝试撤销已执行的变更，并抛出异常。
        """
        self._require_project_lock()
        # 1. 校验暂存路径和目标路径，设置权限，按需生成备份路径
        if not stat.S_ISDIR(staged_path.lstat().st_mode):
            raise NotADirectoryError(f"暂存路径不是目录: {staged_path}")
        backup_path = None
        if config_only:
            target = Path(self.config_path)
            if target.is_symlink():
                raise ValueError(f"不支持写入符号链接: {target}")
            staged_path = staged_path / settings.CONFIG_FILE_NAME
            if not stat.S_ISREG(staged_path.lstat().st_mode):
                raise ValueError(f"暂存配置不是普通文件: {staged_path}")
            staged_path.chmod(0o664)
            if target.exists():
                if not target.is_file():
                    raise ValueError(f"配置路径不是普通文件: {target}")
                backup_path = self._backup_path()
        else:
            target = Path(self.dir_path)
            staged_path.chmod(0o775)
            if self._check_project_dir(self.name, allow_missing=True):
                backup_path = self._backup_path()
        rollback = ExitStack()
        try:
            # 2. 注册撤销备份的回调，再创建备份
            if backup_path is not None:
                rollback.callback(
                    lambda: backup_path.rename(target) if not target.exists() else None
                )
                target.rename(backup_path)
            # 3. 注册撤销变更的回调
            rollback.callback(
                lambda: target.rename(staged_path) if not staged_path.exists() else None
            )
            # 4. 应用变更
            staged_path.rename(target)
        except BaseException as error:
            # 5. 异常时逆序执行回滚
            try:
                rollback.close()
            except Exception as rollback_error:
                raise IocRollbackError(
                    f"IOC {self.name}", error, rollback_error, backup_path=backup_path
                ) from rollback_error
            error.add_note("项目回滚成功")
            raise
        return backup_path

    @staticmethod
    def _cleanup_backup(backup_path, completed_message):
        """仅在数据库事务提交后清理本次备份。"""
        if backup_path is None:
            return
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
            presence = self.presence
            if presence == "absent":
                raise IocNotFoundError(f"找不到 IOC 项目 {self.name}")

            has_dir = presence in ("intact", "record_lost")
            if has_dir and not force:
                head, _, changes = self.repository.read_state()
                if head is None:
                    changes["added"] = [
                        p for p in changes["added"] if p != "src/.gitkeep"
                    ]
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
        with self._project_lock(self.name, new_name) as old_name:
            self._check_locked_name(old_name)
            old_dir, new_dir = self.dir_path, self._ioc_dir(new_name)
            has_source = self._check_project_dir(old_name, allow_missing=force)
            has_target = self._check_project_dir(new_name, allow_missing=True)
            self._require_registration()
            if new_name == self.name:
                return self
            manager = self.state_manager
            moved = False
            try:
                with manager.transaction():
                    self._check_case_conflict(new_name, exclude_name=old_name)
                    if manager.ioc_exists(new_name):
                        raise IocExistsError(f"{new_name}: already registered")
                    if has_source:
                        if has_target:
                            raise IocExistsError(
                                f"{new_name}: directory already exists"
                            )
                        os.rename(old_dir, new_dir)
                        moved = True
                    elif not (force and has_target):
                        raise IocNotFoundError(self.name)
                    manager.update_ioc(self.name, name=new_name)
            except BaseException as error:
                if moved:
                    try:
                        os.rename(new_dir, old_dir)
                    except OSError as rollback_error:
                        raise IocRollbackError(
                            f"重命名 {old_dir} → {new_dir}", error, rollback_error
                        ) from rollback_error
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
                    self.record_operation(
                        IssueLevel.WARNING, IssueCode.RENAME, str(error)
                    )
                raise error from exc
            try:
                self.record_operation(IssueLevel.INFO, IssueCode.RENAME, message)
            except sqlite3.Error as exc:
                raise IocPartialSuccessError(
                    completed, "写入重命名操作记录", exc
                ) from exc
            return self

    @classmethod
    def copy(cls, src_name, dest_name, force=False):
        """复制配置和源文件，目标使用独立 Git 历史。"""
        src = cls(src_name)
        dest = cls(dest_name)
        with cls._project_lock(src_name, dest_name):
            if src_name.lower() == dest_name.lower():
                raise IocExistsError("不能将项目复制到自身")
            presence = dest.presence
            if presence != "absent" and not force:
                raise IocExistsError(
                    _PRESENCE_MESSAGES[presence].format(
                        name=dest_name, path=dest.dir_path
                    )
                )
            cls._check_case_conflict(dest_name)

            filenames = src._source_names()
            if os.path.lexists(src.config_path):
                src.config.load(raise_on_error=True)
            with tempfile.TemporaryDirectory(
                prefix=_STAGING_PREFIX, dir=settings.IOC_REPOSITORY_HOME
            ) as tmp:
                staged_path = Path(tmp)
                repository = dest._prepare_directory(staged_path)
                for filename in filenames:
                    shutil.copy2(
                        os.path.join(src.src_path, filename),
                        staged_path / "src" / filename,
                    )
                if src.config.is_valid:
                    data = src.config.data.model_dump()
                    data["basic"]["name"] = dest_name
                    atomic_write(
                        staged_path / settings.CONFIG_FILE_NAME, yaml_to_string(data)
                    )
                repository.commit(f"copy from {src_name}")
                backup_path = dest._apply_staged_changes(staged_path)

            completed = f"IOC {src_name} 已复制到 {dest.dir_path}"
            try:
                with dest.state_manager.transaction():
                    dest._register_new_project(presence)
                    dest.record_operation(
                        IssueLevel.INFO, IssueCode.COPY, f"复制自 {src_name}"
                    )
            except _DATABASE_WRITE_ERRORS as exc:
                raise IocPartialSuccessError(
                    completed, "更新数据库", exc, backup_path=backup_path
                ) from exc
            dest._cleanup_backup(backup_path, completed)
            return dest

    # --- 源文件管理 --------------------------------------------------------------

    def _require_src(self):
        self._check_project_dir(self.name)
        if os.path.islink(self.src_path) or not os.path.isdir(self.src_path):
            raise NotADirectoryError(f"源文件目录不可用: {self.src_path}")

    def _source_names(self):
        self._require_src()
        with os.scandir(self.src_path) as entries:
            return sorted(
                e.name
                for e in entries
                if e.is_file(follow_symlinks=False) and not e.name.startswith(".")
            )

    @staticmethod
    def _src_filename(name):
        name = os.fspath(name)
        if (
            not name
            or name.startswith(".")
            or os.path.basename(name) != name
            or "\0" in name
        ):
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
                level,
                code,
                f"成功 {len(result['success'])} 个，失败 {len(result['failed'])} 个",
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
        self._check_project_dir(self.name)
        return self.repository.history(limit=limit)

    def src_diff(self, commit=None, ref_commit=None):
        self._check_project_dir(self.name)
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
                    if os.path.dirname(path) == "src"
                    and not os.path.basename(path).startswith(".")
                ]
            paths = list(
                dict.fromkeys("src/" + self._src_filename(name) for name in filenames)
            )
            for path in paths:
                if os.path.isdir(os.path.join(self.dir_path, path)):
                    raise IsADirectoryError(path)
            if paths:
                self.repository.restore_files(commit, paths, force=force)
                self.record_operation(
                    IssueLevel.INFO,
                    IssueCode.RESTORE,
                    f"从 {commit[:8]} 恢复 {len(paths)} 个源文件",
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
        """先校验配置和项目名，再替换配置文件，保留 YAML 注释和排版。"""
        with self._project_lock(self.name) as name:
            self._check_locked_name(name)
            presence = self.presence
            if not apply and presence in ("absent", "dir_lost"):
                raise IocNotFoundError(f"IOC 项目目录不存在: {self.dir_path}")
            cfg, text = (
                self._validate_config_file(path) if validated is None else validated
            )
            mismatch = self._config_name_mismatch(cfg)
            if mismatch:
                raise IocConfigError(path, mismatch)
            if os.path.islink(self.config_path):
                raise ValueError(f"不支持写入符号链接: {self.config_path}")
            action = "应用" if apply else "更新"
            completed = f"IOC {self.name} 的配置已{action}: {self.config_path}"
            create_project = apply and presence == "absent"
            if create_project:
                self._check_case_conflict(self.name)
            elif presence == "dir_lost":
                raise IocNotFoundError(f"已登记的 IOC 项目目录丢失: {self.dir_path}")
            elif presence != "intact":
                raise IocNotFoundError(f"项目尚未登记或目录已丢失: {self.name}")
            with tempfile.TemporaryDirectory(
                prefix=_STAGING_PREFIX, dir=settings.IOC_REPOSITORY_HOME
            ) as tmp:
                staged_path = Path(tmp)
                if create_project:
                    self._prepare_directory(staged_path)
                atomic_write(staged_path / settings.CONFIG_FILE_NAME, text)
                backup_path = self._apply_staged_changes(
                    staged_path, config_only=not create_project
                )

            # 配置已生效，后续数据库操作失败也应保留新配置。
            cfg.path = self.config_path
            self.config = cfg
            previous_state = self._state_data
            try:
                with self.state_manager.transaction():
                    if create_project:
                        self._register_new_project(presence)
                    self.record_operation(
                        IssueLevel.INFO,
                        IssueCode.CONFIG_UPDATE,
                        f"{action}配置 {self.config_path}",
                    )
            except _DATABASE_WRITE_ERRORS as exc:
                self._state_data = previous_state
                raise IocPartialSuccessError(
                    completed, "更新数据库", exc, backup_path=backup_path
                ) from exc
            self._cleanup_backup(backup_path, completed)

    def config_show(self):
        """打印配置文件 YAML 内容, 有校验 issues 也一并打印."""
        self._check_project_dir(self.name)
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
            self._check_project_dir(name)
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
