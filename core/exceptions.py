class IocError(Exception):
    """IOC 项目操作中可预期的业务错误。"""


class IocNotFoundError(IocError):
    """操作所需的 IOC 不存在。"""


class IocInitError(IocError):
    """无法初始化 IOC 项目登记。"""


class IocExistsError(IocError):
    """目标项目已存在或名称冲突。"""


class IocConfigError(ValueError):
    """配置内容有误。文件访问失败仍由 OSError 及其子类表示。"""

    def __init__(self, path, detail):
        self.path = path
        super().__init__(f"配置文件 {path} 无效: {detail}")


class IocRollbackError(IocError):
    """撤销 IOC 项目目录、配置或实例状态变更时失败。"""

    def __init__(self, action, original_error, rollback_error, *, backup_path=None):
        self.action = action
        self.original_error = original_error
        self.rollback_error = rollback_error
        self.backup_path = backup_path
        message = (
            f"项目回滚失败（{action}），请检查实际状态"
            f"\n  - 原始错误: {type(original_error).__name__}: {original_error}"
            f"\n  - 回滚错误: {type(rollback_error).__name__}: {rollback_error}"
        )
        if backup_path is not None:
            message += f"\n  - 备份位置: {backup_path}"
        super().__init__(message)


class DatabaseRollbackError(Exception):
    """数据库事务或保存点回滚失败，原连接已弃用。"""

    def __init__(self, db_path, original_error, rollback_error, *, savepoint=None):
        self.db_path = db_path
        self.savepoint = savepoint
        self.original_error = original_error
        self.rollback_error = rollback_error
        scope = f"保存点 {savepoint}" if savepoint else "事务"
        super().__init__(
            f"数据库回滚失败（{db_path}，{scope}），请检查数据库状态"
            f"\n  - 原始错误: {type(original_error).__name__}: {original_error}"
            f"\n  - 回滚错误: {type(rollback_error).__name__}: {rollback_error}"
        )


class IocPartialSuccessError(IocError):
    """主要操作已生效, 指明失败的后续步骤及原因. 不应直接重试整个操作."""

    def __init__(self, completed, failed_step, cause, *, backup_path=None):
        self.completed = completed
        self.failed_step = failed_step
        self.backup_path = backup_path
        self.reason = str(cause) or type(cause).__name__
        detail = self.reason.replace("\n", "\n          ")
        if backup_path is not None:
            completed += f"\n  - 已保留旧备份: {backup_path}"
        super().__init__(f"{completed}\n  - 失败步骤: {failed_step}\n    原因: {detail}")


class VersionedDirectoryError(Exception):
    pass


class RepositoryExistsError(VersionedDirectoryError):
    """There is a repository in the directory already, and one was to be made."""


class GitTimeoutError(VersionedDirectoryError):
    """A git command took longer than it was given, and was stopped. Nothing is known
    about the repository then, and it is not known to be broken."""


class UncommittedChangesError(VersionedDirectoryError):
    """The directory has changes that were not committed, and what was asked would
    throw them away. `changes` is what VersionedDirectory.status() says about them."""

    def __init__(self, message, changes):
        super().__init__(message)
        self.changes = changes



