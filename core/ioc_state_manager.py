import os
import sqlite3
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

from pydantic import AwareDatetime, TypeAdapter

from core import settings
from core.ioc_state_sql import SCHEMA_SQL, SCHEMA_VERSION
from core.ioc_schema import (
    IocStateSchema,
    IssueEntry,
    IssueSource,
)


class IocStateManager:

    SCHEMA_VERSION = SCHEMA_VERSION
    SCHEMA_SQL = SCHEMA_SQL
    _IOC_FIELDS = tuple(
        field for field in IocStateSchema.model_fields if field != "issues"
    )
    _ISSUE_COLUMNS = ", ".join(IssueEntry.model_fields)
    _TIME_ADAPTER = TypeAdapter(AwareDatetime)
    _IOC_WRITABLE_FIELDS = set(_IOC_FIELDS) - {"id"}

    @classmethod
    def initialize(cls, db_path=None) -> None:
        path = os.path.abspath(db_path or settings.DEFAULT_DB_PATH)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "xb"):
            pass
        conn = None
        try:
            conn = sqlite3.connect(path, isolation_level=None)
            conn.executescript(cls.SCHEMA_SQL)
        except BaseException:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error as e:
                    print(
                        f"failed to close the state database {path}: {e}",
                        file=sys.stderr,
                    )
            try:
                os.remove(path)
            except OSError as e:
                print(
                    f"failed to remove the incomplete state database {path}: {e}",
                    file=sys.stderr,
                )
            raise
        else:
            conn.close()

    # --- 连接管理 ---

    def __init__(self, db_path=None, timeout=10):
        self.db_path = os.path.abspath(db_path or settings.DEFAULT_DB_PATH)
        self.timeout = timeout
        self._lock = threading.RLock()
        self._in_tx = False
        self._savepoint_id = 0
        self._conn = None
        self._ident = None

    def connect(self) -> None:
        with self._lock:
            if self._conn is None:
                if self._in_tx:
                    raise RuntimeError("cannot reconnect during a transaction")
                self._conn, self._ident = self._open()

    def close(self) -> None:
        with self._lock:
            if self._in_tx:
                raise RuntimeError(
                    "cannot close the state database during a transaction"
                )
            try:
                if self._conn is not None:
                    self._conn.close()
            finally:
                self._conn = self._ident = None

    def _open(self):
        path = self.db_path
        st = os.stat(path)  # a missing database raises FileNotFoundError
        conn = None
        try:
            conn = sqlite3.connect(
                f"{Path(path).as_uri()}?mode=rw",
                uri=True,
                timeout=self.timeout,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = FULL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != self.SCHEMA_VERSION:
                raise RuntimeError(
                    f"state database {path} is version {version}, "
                    f"this code reads version {self.SCHEMA_VERSION}"
                )
            result = conn.execute("PRAGMA quick_check").fetchone()[0]
            if result != "ok":
                raise sqlite3.DatabaseError(f"integrity check failed: {result}")
            self._validate_schema(conn)
        except BaseException:
            if conn is not None:
                self._close_connection(conn)
            raise
        return conn, (st.st_dev, st.st_ino)

    def _ensure_open(self):
        if self._conn is None:
            raise RuntimeError(f"state database is not connected: {self.db_path}")
        st = os.stat(self.db_path)
        if (st.st_dev, st.st_ino) != self._ident:
            conn, ident = self._open()
            try:
                self.close()
            except BaseException:
                self._close_connection(conn)
                raise
            self._conn, self._ident = conn, ident

    def _close_connection(self, conn):
        """Close during cleanup without hiding the original error."""
        try:
            conn.close()
        except sqlite3.Error as e:
            print(
                f"failed to close the state database {self.db_path}: {e}",
                file=sys.stderr,
            )

    def _validate_schema(self, conn):
        required = {
            "ioc": set(IocStateSchema.model_fields) - {"issues"},
            "issue": {"id", "ioc_id", *IssueEntry.model_fields},
        }
        for table, fields in required.items():
            columns = {
                row["name"]: row for row in conn.execute(f"PRAGMA table_info({table})")
            }
            missing = fields - columns.keys()
            if missing:
                raise sqlite3.DatabaseError(
                    f"invalid {table} table: missing columns {', '.join(sorted(missing))}"
                )
            if columns["id"]["pk"] != 1 or columns["id"]["type"].upper() != "INTEGER":
                raise sqlite3.DatabaseError(f"invalid {table} primary key")
        foreign_keys = conn.execute("PRAGMA foreign_key_list(issue)").fetchall()
        if not any(
            row["table"] == "ioc"
            and row["from"] == "ioc_id"
            and row["to"] == "id"
            and row["on_delete"].upper() == "CASCADE"
            for row in foreign_keys
        ):
            raise sqlite3.DatabaseError(
                "issue.ioc_id must reference ioc.id with ON DELETE CASCADE"
            )

    # --- 事务管理 ---

    @contextmanager
    def transaction(self, write=True):
        """组合多个操作; 写事务不能嵌套, write=False 可加入已有事务读取同一快照."""
        with self._lock:
            outer = self._in_tx
            if outer and write:
                raise RuntimeError("a transaction cannot be nested in another one")
            with self._txn(write):
                self._in_tx = True
                try:
                    yield self
                finally:
                    self._in_tx = outer

    @contextmanager
    def _txn(self, write):
        """Reads join an outer transaction; writes retain independent rollback."""
        with self._lock:
            conn = self._conn
            point = None
            if self._in_tx:
                if conn is None:
                    raise RuntimeError("state database connection is not available")
                if not conn.in_transaction:
                    raise RuntimeError("state database is not in an active transaction")
                if not write:
                    yield conn
                    return
                self._savepoint_id += 1
                point = f"ioc_operation_{self._savepoint_id}"
            else:
                self._ensure_open()
                conn = self._conn
            started = False
            try:
                conn.execute(
                    f"SAVEPOINT {point}"
                    if point
                    else ("BEGIN IMMEDIATE" if write else "BEGIN")
                )
                started = True
                yield conn
                if conn is not self._conn:
                    raise RuntimeError("state database connection mismatch")
                if not conn.in_transaction:
                    raise RuntimeError("state database is not in an active transaction")
                conn.execute(f"RELEASE SAVEPOINT {point}" if point else "COMMIT")
            except BaseException:
                if started and conn is self._conn and conn.in_transaction:
                    try:
                        conn.execute(
                            f"ROLLBACK TO SAVEPOINT {point}" if point else "ROLLBACK"
                        )
                        if point:
                            conn.execute(f"RELEASE SAVEPOINT {point}")
                    except sqlite3.Error as cleanup_error:
                        print(
                            f"failed to roll back the state database {self.db_path}: {cleanup_error}",
                            file=sys.stderr,
                        )
                        self._conn = self._ident = None
                        self._close_connection(conn)
                raise

    # --- 读写操作 ---

    def ioc_exists(self, name) -> bool:
        """判断指定名称的 IOC 是否存在, 忽略名称大小写."""
        with self._txn(False) as conn:
            return conn.execute(
                "SELECT 1 FROM ioc WHERE name = ?", (name,)
            ).fetchone() is not None

    def read_ioc(self, name=None, fields=None):
        """仅查询 ioc 表, name=None 查询全部, 指定名称不存在时返回 None.

        fields 可指定单个字段或字段列表, 返回所选字段的数据字典; 未指定时读取 ioc 表全部字段, 返回 IocStateSchema 对象.
        """
        columns = self._IOC_FIELDS if fields is None else (
            (fields,) if isinstance(fields, str) else tuple(fields)
        )
        if not columns:
            raise ValueError("IOC query fields cannot be empty")
        invalid_fields = set(columns) - set(self._IOC_FIELDS)
        if invalid_fields:
            invalid_names = ", ".join(sorted(map(repr, invalid_fields)))
            raise ValueError(f"invalid IOC query fields: {invalid_names}")
        with self._txn(False) as conn:
            sql = f"SELECT {', '.join(columns)} FROM ioc"
            params = () if name is None else (name,)
            if name is not None:
                sql += " WHERE name = ?"
            rows = conn.execute(sql + " ORDER BY name COLLATE NOCASE", params).fetchall()
            records = [
                IocStateSchema.model_validate(dict(row))
                if fields is None
                else dict(row)
                for row in rows
            ]
            return records if name is None else (records[0] if records else None)

    def delete_ioc(self, name):
        """按名称删除 IOC 记录, 关联日志由外键级联删除; 不存在时抛出 KeyError."""
        with self._txn(True) as conn:
            if conn.execute("DELETE FROM ioc WHERE name = ?", (name,)).rowcount == 0:
                raise KeyError(name)

    def create_ioc(self, name, **fields):
        """新增 IOC 及指定字段, 返回记录 ID; 同名记录由 SQLite 报错."""
        values = self._normalize_ioc_fields({"name": name, **fields})
        with self._txn(True) as conn:
            return conn.execute(
                f"INSERT INTO ioc ({', '.join(values)})"
                f" VALUES ({', '.join('?' for _ in values)})",
                tuple(values.values()),
            ).lastrowid

    def update_ioc(self, ioc_name, **fields):
        """按名称修改指定字段, 可修改 name; 不存在时抛出 KeyError."""
        values = self._normalize_ioc_fields(fields)
        if not values:
            raise ValueError("no IOC fields to update")
        with self._txn(True) as conn:
            cursor = conn.execute(
                f"UPDATE ioc SET {', '.join(f'{field} = ?' for field in values)}"
                " WHERE name = ?",
                (*values.values(), ioc_name),
            )
            if cursor.rowcount == 0:
                raise KeyError(ioc_name)

    def read_issues(self, name, source=None):
        """按 IOC 名称和 source 查询日志, source=None 查询该 IOC 的全部日志."""
        source = None if source is None else IssueSource(source).value
        with self._txn(False) as conn:
            ioc_id = self._select_id_by_name(conn, name)
            sql = f"SELECT {self._ISSUE_COLUMNS} FROM issue WHERE ioc_id = ?"
            params = [ioc_id]
            if source is not None:
                sql += " AND source = ?"
                params.append(source)
            return [
                IssueEntry.model_validate(dict(row))
                for row in conn.execute(sql + " ORDER BY id", params).fetchall()
            ]

    def delete_issues(self, name, source):
        """按 IOC 名称和 source 删除日志, 返回删除条数."""
        source = IssueSource(source).value
        with self._txn(True) as conn:
            ioc_id = self._select_id_by_name(conn, name)
            return conn.execute(
                "DELETE FROM issue WHERE ioc_id = ? AND source = ?", (ioc_id, source)
            ).rowcount

    def add_issues(self, name, source, issues):
        """按 IOC 名称和 source 批量追加日志, 条目必须属于指定 source, 返回新增条数."""
        source = IssueSource(source)
        entries = self._prepare_issues(issues)
        if any(entry.source != source for entry in entries):
            raise ValueError("issue source does not match the requested source")
        with self._txn(True) as conn:
            ioc_id = self._select_id_by_name(conn, name)
            conn.executemany(
                f"INSERT INTO issue (ioc_id, {self._ISSUE_COLUMNS})"
                f" VALUES (?{', ?' * len(IssueEntry.model_fields)})",
                [(ioc_id, *entry.model_dump(mode="json").values()) for entry in entries],
            )
        return len(entries)

    def _normalize_ioc_fields(self, fields):
        if fields.keys() - self._IOC_WRITABLE_FIELDS:
            raise ValueError("invalid IOC write fields")
        return {
            field: (
                self._TIME_ADAPTER.validate_python(value).isoformat()
                if field.endswith("_at") and value is not None else value
            )
            for field, value in fields.items()
        }

    def _select_id_by_name(self, conn, name):
        row = conn.execute("SELECT id FROM ioc WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise KeyError(name)
        return row["id"]

    @staticmethod
    def _prepare_issues(issues):
        """校验日志条目并转义 SQLite 无法编码的孤立代理字符."""
        return [
            entry.model_copy(
                update={
                    field: getattr(entry, field)
                    .encode("utf-8", "backslashreplace")
                    .decode("utf-8")
                    for field in ("message", "prompt")
                }
            )
            for entry in (IssueEntry.model_validate(issue) for issue in issues)
        ]


# --- 连接管理: 进程共享实例 ---

# The IocStateManager shared by everything in this process. It is connected the first
# time get_state_manager() is called, not when this module is imported, so importing
# it needs no database (scripts/init_state_db.py relies on that), and a process that
# forks gets its own connection instead of the parent's.
_shared = None
_shared_pid = None
_shared_lock = threading.Lock()
_inherited_managers = []


def _after_fork():
    global _shared, _shared_pid, _shared_lock
    # Keep inherited SQLite connections dormant instead of closing them in the child.
    if _shared is not None:
        _inherited_managers.append(_shared)
    _shared = _shared_pid = None
    _shared_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def get_state_manager():
    """The process-wide IocStateManager, connected on first use. A missing or broken
    database raises here, with the errors of IocStateManager.connect()."""
    global _shared, _shared_pid
    with _shared_lock:
        if _shared is None or _shared_pid != os.getpid():
            manager = IocStateManager()
            manager.connect()
            _shared, _shared_pid = manager, os.getpid()
        manager = _shared
    manager.connect()
    return manager
