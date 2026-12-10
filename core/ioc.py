import os
import re
import shutil
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import settings
from core.exceptions import IocExistsError, IocInitError, IocNotFoundError
from core.ioc_config import IocConfig
from core.ioc_schema import (
    IssueCode,
    IssueEntry,
    IssueLevel,
    IssueSource,
    _Src,
    new_state,
    sort_by_priority,
)
from core.ioc_state import get_state_manager
from core.utils import get_now_str
from core.versioned_directory import DirectoryState, VersionedDirectory

NAME_PATTERN = re.compile(r"[a-zA-Z][a-zA-Z0-9]+")
MAX_NAME_LENGTH = 63


def check_ioc_name(name):
    """Raise ValueError unless `name` can be the name of an IOC."""
    if (
        not isinstance(name, str)
        or len(name) > MAX_NAME_LENGTH
        or not NAME_PATTERN.fullmatch(name)
    ):
        raise ValueError(
            f"invalid IOC name {name!r}: use 2 to {MAX_NAME_LENGTH} letters "
            "and digits, starting with a letter"
        )


_PRESENCE_MESSAGES = {
    "intact": "{name}: already exists",
    "dir_lost": "{name}: is in the database, but its directory is missing: {path}",
    "record_lost": "{name}: not in the database, but the directory {path} exists",
}

_CASE_CONFLICT_MESSAGE = "{name}: differs only in case from the existing {other}"


def _is_utf8(path):
    """Whether `path` can be stored: a name from the file system that is not valid UTF-8
    has its odd bytes as lone surrogates (see VersionedDirectory._git()), which neither the
    JSON nor the database take."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _content(issue):
    """What of an issue says that it changed: its time is not part of it, the time
    a problem was first seen does not change with it."""
    return (issue.level, issue.code, issue.target, issue.message, issue.prompt)


class IOC:

    def __init__(self, name):
        check_ioc_name(name)
        self.name = name
        self.dir_path = self._ioc_dir(name)
        self.config_path = os.path.join(self.dir_path, settings.CONFIG_FILE_NAME)
        self.src_path = os.path.join(self.dir_path, "src")
        self.state_manager = get_state_manager()
        self.status = self.check_presence(name)
        self.config = IocConfig(path=self.config_path)
        self.repository = VersionedDirectory(self.dir_path)
        try:
            self.state_data = self.state_manager.read_ioc(name)
        except KeyError:
            self.state_data = None

    # --- 基础工具 --------------------------------------------------------------

    @staticmethod
    def _ioc_dir(name):
        return os.path.join(settings.IOC_REPOSITORY_HOME, name)

    @classmethod
    def _find_case_conflict(cls, name):
        lower = name.lower()
        return next(
            (n for n in cls.list_all_iocs() if n != name and n.lower() == lower), None
        )

    @classmethod
    def list_all_iocs(cls):
        os.makedirs(settings.IOC_REPOSITORY_HOME, exist_ok=True)
        with os.scandir(settings.IOC_REPOSITORY_HOME) as entries:
            return sorted(e.name for e in entries if e.is_dir())

    @classmethod
    def check_presence(cls, name):
        """Check how much of the IOC `name` is present.
        Returns one of four strings:
        "absent"       nothing: no record in the database, no directory
        "intact"       both present: a record in the database and its directory
        "dir_lost"     database record exists, but the directory is gone
        "record_lost"  directory exists, but no record in the database"""
        check_ioc_name(name)
        registered = get_state_manager().exists(name)
        has_dir = os.path.isdir(cls._ioc_dir(name))
        if registered:
            return "intact" if has_dir else "dir_lost"
        return "record_lost" if has_dir else "absent"

    # --- 状态巡检 --------------------------------------------------------------

    @classmethod
    def refresh_all(cls):
        """refresh() every IOC, for a service that runs it every few seconds.
        Returns {name: None or the exception it raised}: one IOC that cannot be
        refreshed does not stop the others. list_all_iocs() is the source, so a
        directory without a database record is also refreshed and gets its record
        written."""
        results = {}
        for name in cls.list_all_iocs():
            try:
                cls(name).refresh()
                results[name] = None
            except Exception as e:
                results[name] = e
        return results

    def refresh(self):
        """Bring the record of the IOC up to date with what is on disk now, and
        return it (also in self.state_data):
          - issues: the directory being gone, the config file (missing, unreadable,
            invalid), a missing src/ or git repository, and every file that differs
            from the latest snapshot. All of those are worked out again and replace
            the earlier ones, so what was fixed is gone and what stays is not added
            twice (it keeps the time it was first seen). Nothing is written when
            nothing changed.
        Nothing on disk is touched. A directory that is gone only gets its issue."""
        issues = []
        if not os.path.isdir(self.dir_path):
            issues.append(
                IssueEntry(
                    source=IssueSource.CHECK,
                    level=IssueLevel.ERROR,
                    code=IssueCode.DIR_MISSING,
                    target="",
                    message=_PRESENCE_MESSAGES["dir_lost"].format(
                        name=self.name, path=self.dir_path
                    ),
                    prompt="",
                    time=get_now_str(),
                )
            )
        else:
            issues += self._check_config()
            self._scan_src()  # 仅触发扫描, 结果不存 DB
            issues += self._check_repository()
        with self.state_manager.transaction():
            self._replace_issues(issues)
        self.state_data = self.state_manager.read_ioc(self.name)
        return self.state_data

    def record_operation(self, level, code, message, target=""):
        """Record the result of an operation the user did (a build, an export, ...),
        as an issue of the source OPERATION. `code` is the operation (one of the
        OPERATION_CODES of IssueCode) and `level` how it went: IssueLevel.INFO it
        worked, WARNING it worked but with problems, ERROR it failed. `target` is
        what it is about, for instance what it made. refresh() leaves it alone. Only
        the newest settings.MAX_OPERATION_RECORDS of them are kept, the state manager
        drops the oldest."""
        entry = IssueEntry(
            source=IssueSource.OPERATION,
            level=level,
            code=code,
            target=target,
            message=message,
            prompt="",
            time=get_now_str(),
        )
        self.state_manager.write_issues(self.name, [entry], append=True)
        self.state_data = self.state_manager.read_ioc(self.name)

    def _check_config(self):
        try:
            self.config.load()
        except FileNotFoundError:
            return [
                IssueEntry(
                    source=IssueSource.CHECK,
                    level=IssueLevel.INFO,
                    code=IssueCode.CONFIG_MISSING,
                    target=settings.CONFIG_FILE_NAME,
                    message=f"config file not found: {self.config_path}",
                    prompt="",
                    time=get_now_str(),
                )
            ]
        return list(self.config.issues)

    def _check_repository(self):
        report = self.repository.check()
        state = report["state"]
        if state is DirectoryState.NO_REPOSITORY:
            return [
                IssueEntry(
                    source=IssueSource.CHECK,
                    level=IssueLevel.WARNING,
                    code=IssueCode.REPO_MISSING,
                    target="",
                    message=f"no git repository in {self.dir_path}, its history is not kept",
                    prompt="",
                    time=get_now_str(),
                )
            ]
        if state in (
            DirectoryState.UNREADABLE,
            DirectoryState.TIMEOUT,
            DirectoryState.NO_GIT,
            DirectoryState.NO_DIRECTORY,
        ):
            return [
                IssueEntry(
                    source=IssueSource.CHECK,
                    level=IssueLevel.ERROR,
                    code=IssueCode.REPO_UNREADABLE,
                    target="",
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
                if _is_utf8(path):
                    issues.append(
                        IssueEntry(
                            source=IssueSource.CHECK,
                            level=IssueLevel.WARNING,
                            code=IssueCode.FILE_CHANGED,
                            target=path,
                            message=f"{path}: {kind} since the snapshot {head[:8]}",
                            prompt="",
                            time=get_now_str(),
                        )
                    )
                elif kind != "deleted":
                    pass  # non-UTF-8 path, skip
        return issues

    def _replace_issues(self, found):
        """Make `found` the check issues of the IOC, and leave the repair and
        operation records alone. An issue that was there before and is found again,
        told by (code, target), keeps the time it was first seen, even when its
        message changed. An issue found twice (the same file by two scans) is one. Of `found` no more than settings.MAX_CHECK_ISSUES stay, the
        ones that matter most (sort_by_priority()), and they are cut before they are
        compared with what is there, or a `found` that is too long would never equal
        it. Nothing is written when nothing changed. Run inside a transaction."""
        old = self.state_manager.read_issues(self.name)
        ours = [i for i in old if i.source is IssueSource.CHECK]
        kept = [i for i in old if i.source is not IssueSource.CHECK]
        found = list(
            {_content(i): i for i in found}.values()
        )  # found twice is one issue
        first_seen = {}
        for i in ours:
            first_seen.setdefault((i.code, i.target), i.time)
        found = [
            i.model_copy(update={"time": first_seen.get((i.code, i.target), i.time)})
            for i in found
        ]
        found = sort_by_priority(found)[: settings.MAX_CHECK_ISSUES]
        if [_content(i) for i in ours] == [_content(i) for i in found]:
            return
        self.state_manager.write_issues(self.name, kept + found)

    # --- 生命周期管理 --------------------------------------------------------------

    @classmethod
    def create(cls, name, force=False):
        check_ioc_name(name)
        state_manager = get_state_manager()
        dir_path = cls._ioc_dir(name)
        src_path = os.path.join(dir_path, "src")
        made = []  # what this call made, so that it can be taken away again
        try:
            with state_manager.transaction():
                try:
                    other = cls._find_case_conflict(name)
                    if other is not None:
                        raise IocExistsError(
                            _CASE_CONFLICT_MESSAGE.format(name=name, other=other)
                        )
                    presence = cls.check_presence(name)
                    if presence == "intact" or (presence != "absent" and not force):
                        raise IocExistsError(
                            _PRESENCE_MESSAGES[presence].format(
                                name=name, path=dir_path
                            )
                        )
                    os.makedirs(settings.IOC_REPOSITORY_HOME, exist_ok=True)
                    if presence != "record_lost":
                        try:
                            os.mkdir(dir_path)  # fails if there is one, whoever made it
                        except FileExistsError:
                            raise IocExistsError(
                                _PRESENCE_MESSAGES["record_lost"].format(
                                    name=name, path=dir_path
                                )
                            ) from None
                        made.append(dir_path)
                    if not os.path.isdir(src_path):
                        os.makedirs(src_path)
                        made.append(src_path)
                        # git records files, not directories: without one in it, a src/ that
                        # is empty is gone after restoring a version made while it was empty
                        open(os.path.join(src_path, ".gitkeep"), "a").close()
                    repository = VersionedDirectory(dir_path)
                    if not repository.is_initialized():
                        repository.init()
                        made.append(os.path.join(dir_path, ".git"))
                    state_manager.write_ioc(
                        name, new_state().model_dump(exclude={"issues"})
                    )
                    state_manager.write_issues(
                        name,
                        [
                            IssueEntry(
                                source=IssueSource.OPERATION,
                                level=IssueLevel.INFO,
                                code=IssueCode.CREATE,
                                target="",
                                message=(
                                    "created"
                                    if presence != "record_lost"
                                    else "created on the existing directory"
                                ),
                                prompt="",
                                time=get_now_str(),
                            )
                        ],
                    )  # replaces the issues there were, which were about files that are gone
                except BaseException:
                    # undone before the lock is let go, so nobody sees the half
                    for path in [dir_path] if dir_path in made else made:
                        shutil.rmtree(path, ignore_errors=True)
                    raise
        except IocExistsError:
            raise
        except Exception as e:
            raise IocInitError(f"{name}: {e}") from e
        return cls(name)

    def delete(self, force=False, prune=False):
        """删除 IOC.

        force=True:  丢弃未提交改动直接删
        prune=True:  彻底删除整个目录(包括 .git); 否则保留 .git 以便将来手工恢复

        Raises:
            UncommittedChangesError: 有未提交改动且 force=False
            IocNotFoundError:         数据库无记录且目录不存在
        """
        presence = self.check_presence(self.name)
        if presence == "absent":
            raise IocNotFoundError(self.name)

        # 有目录时检查未提交改动
        if os.path.isdir(self.dir_path):
            changes = self.repository.check()["changes"]
            if not force and any(changes.values()):
                raise UncommittedChangesError(
                    f"{self.name} 有未提交改动: "
                    + ", ".join(
                        changes[k]
                        for k in ("modified", "added", "deleted")
                        if changes[k]
                    )
                    + ". 使用 force=True 强制删除",
                    changes,
                )

        with self.state_manager.transaction():
            if self.state_manager.exists(self.name):
                self.state_manager.delete_ioc(self.name)
            if prune:
                shutil.rmtree(self.dir_path, ignore_errors=True)
            else:
                # 只删目录下除 .git 以外的所有东西, 保留 git 历史
                if os.path.isdir(self.dir_path):
                    for entry in os.listdir(self.dir_path):
                        p = os.path.join(self.dir_path, entry)
                        if entry == ".git":
                            continue
                        if os.path.isdir(p):
                            shutil.rmtree(p)
                        else:
                            os.remove(p)

    def rename(self, new_name, force=False):
        """重命名 IOC (目录 + 数据库记录).

        Raises:
            ValueError: new_name 非法
            IocExistsError: 目标名已存在且 force=False
        """
        check_ioc_name(new_name)
        if new_name == self.name:
            return self

        state_manager = get_state_manager()
        new_dir = self._ioc_dir(new_name)

        with state_manager.transaction():
            other = self._find_case_conflict(new_name)
            if other is not None:
                raise IocExistsError(
                    _CASE_CONFLICT_MESSAGE.format(name=new_name, other=other)
                )
            presence = self.check_presence(new_name)
            if presence != "absent" and not force:
                raise IocExistsError(
                    _PRESENCE_MESSAGES[presence].format(name=new_name, path=new_dir)
                )

            # 1. 重命名磁盘目录
            if os.path.isdir(self.dir_path):
                # 先把旧目录的 .git 移到新目录路径
                os.rename(self.dir_path, new_dir)
                self.dir_path = new_dir
            elif os.path.isdir(new_dir):
                # force 模式下新目录已存在, 跳过 rename
                pass
            else:
                raise IocNotFoundError(self.name)

            # 2. 重新绑定路径相关属性
            self.config_path = os.path.join(self.dir_path, settings.CONFIG_FILE_NAME)
            self.src_path = os.path.join(self.dir_path, "src")
            self.repository = VersionedDirectory(self.dir_path)
            self.config = IocConfig(path=self.config_path)

            # 3. 迁移数据库: 读旧记录 → 删旧记录 → 写新记录
            if state_manager.exists(self.name):
                old = state_manager.read_ioc(self.name)
                issues = state_manager.read_issues(self.name)
                state_manager.delete_ioc(self.name)
                state_manager.write_ioc(
                    new_name,
                    {k: v for k, v in old.model_dump(exclude={"issues"}).items()},
                )
                state_manager.write_issues(new_name, issues)

            self.name = new_name
            self.state_data = state_manager.read_ioc(new_name)
            return self

    @classmethod
    def copy(cls, src_name, dest_name, force=False):
        """复制 src IOC 为一个全新的 dest IOC (独立 git 历史, 不是 fork).

        Raises:
            IocNotFoundError: 源 IOC 不存在
            IocExistsError: 目标已存在且 force=False
            ValueError: dest_name 非法
        """
        src = cls(src_name)
        check_ioc_name(dest_name)

        # 1. 用 create() 造一个干净的新骨架
        dest = cls.create(dest_name, force=force)

        # 2. 拷贝 src/src/ 下的真实源文件 (跳过 .gitkeep)
        if os.path.isdir(src.src_path):
            os.makedirs(dest.src_path, exist_ok=True)
            for fname in os.listdir(src.src_path):
                if fname == ".gitkeep":
                    continue
                s = os.path.join(src.src_path, fname)
                if os.path.isfile(s) and not fname.startswith("."):
                    shutil.copy2(s, os.path.join(dest.src_path, fname))

        # 3. 拷贝 config, 把 basic.name 改成 dest_name
        if src.config.file_exists():
            src.config.load()
            if src.config.data is not None:
                src.config.data.basic.name = dest_name
                src.config.save(dest.config_path)

        # 4. dest 首次提交
        dest.repository.commit(f"copy from {src_name}")
        return dest

    # --- 源文件管理 --------------------------------------------------------------

    def _scan_src(self):
        with os.scandir(self.src_path) as entries:
            names = sorted(
                e.name for e in entries if e.is_file() and not e.name.startswith(".")
            )
        db = [n for n in names if n.endswith(settings.DB_FILE_SUFFIXES)]
        protocol = [n for n in names if n.endswith(settings.PROTOCOL_FILE_SUFFIXES)]
        other = [n for n in names if n not in db and n not in protocol]
        return _Src(db_files=db, protocol_files=protocol, other_files=other)

    def src_list(self):
        """列出 src/ 下的文件, 按后缀分类. 返回 state_data.src_files."""
        self.refresh()
        return self.state_data.src_files

    def src_add(self, files, force=False):
        """把本地文件拷贝进 src/, 并提交 git.

        files: list[str] — 本地绝对路径
        force=True: 目标已存在时覆盖, 否则抛 FileExistsError
        """
        copied = []
        for f in files:
            if not os.path.isfile(f):
                raise FileNotFoundError(f"源文件不存在: {f}")
            dest = os.path.join(self.src_path, os.path.basename(f))
            if os.path.exists(dest) and not force:
                raise FileExistsError(f"{dest} 已存在, 使用 force=True 覆盖")
            shutil.copy2(f, dest)
            copied.append(os.path.basename(f))
        self.repository.commit(f"add src files: {', '.join(copied)}")

    def src_delete(self, files):
        """从 src/ 删除指定文件 (文件名, 不是完整路径), 并提交 git."""
        removed = []
        for f in files:
            target = os.path.join(self.src_path, f)
            if not os.path.isfile(target):
                raise FileNotFoundError(f"src/ 中不存在: {f}")
            os.remove(target)
            removed.append(f)
        self.repository.commit(f"delete src files: {', '.join(removed)}")

    # --- 配置文件管理 --------------------------------------------------------------

    @staticmethod
    def _validate_config_file(path):
        """加载并校验一个外部 YAML 配置文件, 返回 IocConfig 对象.

        Raises ValueError 当文件不存在或内容无效."""
        cfg = IocConfig(path=path)
        cfg.load()
        if not cfg.file_exists():
            raise ValueError(f"配置文件不存在: {path}")
        if cfg.data is None:
            errors = [
                e
                for e in cfg.issues
                if e.level in (IssueLevel.ERROR, IssueLevel.WARNING)
            ]
            raise ValueError(
                f"配置文件无效: {path}\n"
                + "\n".join(
                    f"  [{e.level.value}] {e.target}: {e.message}" for e in errors
                )
            )
        return cfg

    @staticmethod
    def _resolve_ioc_name_from_config(path):
        """从外部 YAML 配置文件的 basic.name 字段解析 IOC 名称."""
        cfg = IOC._validate_config_file(path)
        return cfg.data.basic.name

    def config_show(self):
        """打印配置文件 YAML 内容, 有校验 issues 也一并打印."""
        self.config.load()
        if not self.config.file_exists():
            print(f"[INFO] 配置文件不存在: {self.config_path}")
            return
        try:
            self.config.show()
        except RuntimeError:
            pass
        if self.config.issues:
            has_errors = any(i.level == IssueLevel.ERROR for i in self.config.issues)
            label = "校验错误" if has_errors else "校验警告"
            print(f"\n[{label}]")
            for issue in self.config.issues:
                print(f"  [{issue.level.value}] {issue.target}: {issue.message}")

    def config_edit(self, editor=None):
        """编辑配置文件 — 创建临时副本, 用户编辑临时文件, 校验通过才替换.

        流程:
          1. 在 IOC 目录下创建临时 .yaml 文件, 预填当前配置 (不存在则空)
          2. 用户退出编辑器后加载临时文件 + 校验
          3. 校验通过 → 覆盖原文件 + git commit + 清理
          4. 校验失败 → 丢弃临时文件 + 打印错误, 原文件不动

        Raises ValueError 校验失败."""
        import tempfile

        editor = editor or os.environ.get("EDITOR", "vim")

        fd, tmp_path = tempfile.mkstemp(
            suffix=".yaml", prefix="ioc-config-", dir=self.dir_path
        )
        os.close(fd)
        try:
            if self.config.file_exists():
                shutil.copy2(self.config_path, tmp_path)

            subprocess.call([editor, tmp_path])

            self._validate_config_file(tmp_path)

            shutil.copy2(tmp_path, self.config_path)
            self.config.load()
            self.repository.commit(f"edit config: {os.path.basename(self.config_path)}")
            print(f"配置已更新: {self.config_path}")
        except ValueError as e:
            print(f"配置校验失败, 编辑结果未保留:\n{e}")
            raise
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    def config_update(self, from_path):
        """从外部 YAML 文件更新 IOC 配置. 校验通过才替换."""
        if not os.path.isfile(from_path):
            raise FileNotFoundError(from_path)

        self._validate_config_file(from_path)
        shutil.copy2(from_path, self.config_path)
        self.config.load()
        self.repository.commit(f"update config from {os.path.basename(from_path)}")
        print(f"配置已更新: {self.config_path}")

    def config_apply(self, from_path):
        """从外部 YAML 文件应用 IOC 配置. 和 update 的区别是:
          update: 从外部文件同步到 IOC 目录
          apply:  从外部文件生成完整 IOC 项目骨架 (确保 src/ 存在)

        校验通过才写入."""
        if not os.path.isfile(from_path):
            raise FileNotFoundError(from_path)

        self._validate_config_file(from_path)
        shutil.copy2(from_path, self.config_path)
        self.config.load()

        if not os.path.isdir(self.src_path):
            os.makedirs(self.src_path)
            open(os.path.join(self.src_path, ".gitkeep"), "a").close()

        self.repository.commit(f"apply config from {os.path.basename(from_path)}")
        print(f"配置已应用: {self.config_path}")
