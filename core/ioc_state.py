import os
import sqlite3
import threading
from contextlib import contextmanager

from pydantic import AwareDatetime, TypeAdapter

from core import settings
from core.ioc_state_sql import SCHEMA_SQL, SCHEMA_VERSION
from core.ioc_schema import (
    IocStatus,
    IocStateSchema,
    IssueCode,
    IssueLevel,
    IssueEntry,
    IssueSource,
    sort_by_priority,
)


class IocStateManager:
    """Persist IOC state without filesystem inspection or automatic registration.

    Construction is inert; connect() requires an existing, compatible database.
    A connection is reused and protected by an RLock. Create a new manager after
    fork; SQLite lock contention exceeding timeout is reported as TimeoutError.
    """

    SCHEMA_VERSION = SCHEMA_VERSION
    SCHEMA_SQL = SCHEMA_SQL

    @classmethod
    def initialize(cls, db_path=None):
        path = os.path.abspath(db_path or settings.DEFAULT_DB_PATH)
        if os.path.exists(path):
            raise FileExistsError(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.executescript(cls.SCHEMA_SQL)
        except BaseException:
            conn.close()
            os.remove(path)
            raise
        conn.close()

    def __init__(self, db_path=None, timeout=10):
        self.db_path = os.path.abspath(db_path or settings.DEFAULT_DB_PATH)
        self.timeout = timeout
        self._lock = threading.RLock()
        self._in_tx = False
        self._savepoint_id = 0
        self._conn = None
        self._ident = None

    def connect(self):
        with self._lock:
            if self._conn is None:
                self._conn, self._ident = self._open()

    def _open(self):
        path = self.db_path
        st = os.stat(path)  # a missing database raises FileNotFoundError
        conn = sqlite3.connect(
            path, timeout=self.timeout, isolation_level=None, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        try:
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
        except sqlite3.DatabaseError as e:
            conn.close()
            translated = self._translate_error(e)
            if translated is not e:
                raise translated from e
            raise sqlite3.DatabaseError(f"{path}: {e}") from e
        except BaseException:
            conn.close()
            raise
        return conn, (st.st_dev, st.st_ino)

    def _ensure_open(self):
        if self._conn is None:
            raise RuntimeError(f"state database is not connected: {self.db_path}")
        st = os.stat(self.db_path)
        if (st.st_dev, st.st_ino) != self._ident:
            conn, ident = self._open()
            self._conn.close()
            self._conn, self._ident = conn, ident

    def close(self):
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @staticmethod
    def _is_database_busy(error):
        code = getattr(error, "sqlite_errorcode", None)
        if code is not None:
            return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        return isinstance(error, sqlite3.OperationalError) and any(
            word in str(error).lower() for word in ("locked", "busy")
        )

    def _translate_error(self, error):
        if self._is_database_busy(error):
            return TimeoutError(
                f"state database is busy for more than {self.timeout}s: {self.db_path}"
            )
        return error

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

    @contextmanager
    def _txn(self, write):
        """Reads join an outer transaction; writes retain independent rollback."""
        with self._lock:
            conn = self._conn
            point = None
            if self._in_tx:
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
                conn.execute(f"RELEASE SAVEPOINT {point}" if point else "COMMIT")
            except BaseException as e:
                if started:
                    try:
                        conn.execute(
                            f"ROLLBACK TO SAVEPOINT {point}" if point else "ROLLBACK"
                        )
                        if point:
                            conn.execute(f"RELEASE SAVEPOINT {point}")
                    except sqlite3.Error:
                        pass  # Cleanup must not hide the operation's original error.
                translated = self._translate_error(e)
                if translated is not e:
                    raise translated from e
                raise

    @contextmanager
    def transaction(self):
        """Commit several operations together. Public transactions cannot nest."""
        with self._lock:
            if self._in_tx:
                raise RuntimeError("a transaction cannot be nested in another one")
            with self._txn(True):
                self._in_tx = True
                try:
                    yield self
                finally:
                    self._in_tx = False

    _IOC_COLUMNS = ", ".join(
        field for field in IocStateSchema.model_fields if field != "issues"
    )
    _ISSUE_COLUMNS = ", ".join(IssueEntry.model_fields)
    _TIME_ADAPTER = TypeAdapter(AwareDatetime)
    _COMMIT_ADAPTER = TypeAdapter(str)
    _STATUS_ADAPTER = TypeAdapter(IocStatus)
    _MUTABLE_FIELDS = {
        "name",
        "status",
        "status_message",
        "checked_at",
        "built_commit_id",
        "built_at",
        "exported_commit_id",
        "exported_at",
    }

    def _select_by_name(self, conn, name):
        row = conn.execute(
            f"SELECT {self._IOC_COLUMNS} FROM ioc WHERE name = ?", (name,)
        ).fetchone()
        if row is None:
            raise KeyError(name)
        return row

    def _select_id_by_name(self, conn, name):
        row = conn.execute("SELECT id FROM ioc WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise KeyError(name)
        return row["id"]

    def _decode_record(self, row):
        try:
            return IocStateSchema.model_validate(dict(row))
        except ValueError as e:
            raise sqlite3.DatabaseError(
                f"invalid IOC record in {self.db_path}: {e}"
            ) from e

    def _decode_issue(self, row):
        try:
            return IssueEntry.model_validate(
                {field: row[field] for field in IssueEntry.model_fields}
            )
        except ValueError as e:
            raise sqlite3.DatabaseError(f"invalid issue in {self.db_path}: {e}") from e

    def _read_state(self, conn, row):
        record = self._decode_record(row)
        issues = conn.execute(
            f"SELECT {self._ISSUE_COLUMNS} FROM issue WHERE ioc_id = ? ORDER BY id",
            (record.id,),
        ).fetchall()
        return record.model_copy(
            update={"issues": [self._decode_issue(i) for i in issues]}
        )

    def read_ioc(self, name):
        """只读取项目概要与三类消息；不存在时抛出 KeyError。"""
        with self._txn(False) as conn:
            return self._read_state(conn, self._select_by_name(conn, name))

    def read_issues(self, name, source=None):
        """读取指定类别；source=None 时读取三类消息。"""
        source = None if source is None else IssueSource(source)
        with self._txn(False) as conn:
            ioc_id = self._select_id_by_name(conn, name)
            sql = f"SELECT {self._ISSUE_COLUMNS} FROM issue WHERE ioc_id = ?"
            params = [ioc_id]
            if source is not None:
                sql += " AND source = ?"
                params.append(source.value)
            rows = conn.execute(sql + " ORDER BY id", params).fetchall()
            return [self._decode_issue(i) for i in rows]

    def list_iocs(self):
        with self._txn(False) as conn:
            rows = conn.execute(
                f"SELECT {self._IOC_COLUMNS} FROM ioc ORDER BY name COLLATE NOCASE"
            ).fetchall()
            return [self._decode_record(row) for row in rows]

    def exists(self, name):
        with self._txn(False) as conn:
            return (
                conn.execute("SELECT 1 FROM ioc WHERE name = ?", (name,)).fetchone()
                is not None
            )

    @staticmethod
    def prepare_issues(issues):
        """校验消息；保留重复记录，转义 SQLite 无法编码的孤立代理字符。"""
        entries = []
        for issue in issues:
            entry = IssueEntry.model_validate(issue)
            entries.append(
                entry.model_copy(
                    update={
                        field: getattr(entry, field)
                        .encode("utf-8", "backslashreplace")
                        .decode("utf-8")
                        for field in ("target", "message", "prompt")
                    }
                )
            )
        return entries

    def _event_entry(self, issue):
        entry = self.prepare_issues([issue])[0]
        if entry.source is IssueSource.CHECK:
            raise ValueError(
                "CHECK messages must be written with replace_check_result()"
            )
        return entry

    def create_ioc(self, name, *, created_at=None, issue=None):
        """Write registration only and return its ID; IOC decides when to register."""
        time = (
            None
            if created_at is None
            else self._TIME_ADAPTER.validate_python(created_at)
        )
        entry = None if issue is None else self._event_entry(issue)
        with self._txn(True) as conn:
            ioc_id = conn.execute(
                "INSERT INTO ioc (name, created_at) VALUES (?, ?)",
                (name, None if time is None else time.isoformat()),
            ).lastrowid
            if entry is not None:
                self._insert_event(conn, ioc_id, entry)
            return ioc_id

    def rename_ioc(self, name, new_name, *, issue=None):
        entry = None if issue is None else self._event_entry(issue)
        if entry is not None and entry.code is not IssueCode.RENAME:
            raise ValueError("rename_ioc() requires a RENAME issue")
        with self._txn(True) as conn:
            ioc_id = self._select_id_by_name(conn, name)
            self._update_record(conn, ioc_id, name=new_name)
            if entry is not None:
                self._insert_event(conn, ioc_id, entry)

    def delete_ioc(self, name):
        with self._txn(True) as conn:
            ioc_id = self._select_id_by_name(conn, name)
            conn.execute("DELETE FROM ioc WHERE id = ?", (ioc_id,))

    def append_issue(self, name, issue):
        entry = self._event_entry(issue)
        with self._txn(True) as conn:
            self._insert_event(conn, self._select_id_by_name(conn, name), entry)

    def _prepare_check(self, name, issues, checked_at, status, status_message):
        time = self._TIME_ADAPTER.validate_python(checked_at)
        status = self._STATUS_ADAPTER.validate_python(status)
        status_message = self._text(status_message)
        entries = self.prepare_issues(issues)
        if any(i.source is not IssueSource.CHECK for i in entries):
            raise ValueError("replace_check_result() accepts only CHECK messages")
        entries = [i.model_copy(update={"time": time}) for i in entries]
        entries = sort_by_priority(entries)[: self._limit(IssueSource.CHECK)]
        return name, entries, time, status, status_message

    def replace_check_result(self, name, issues, checked_at, *, status, status_message):
        """Replace the latest check; IOC supplies status and its explanation."""
        report = self._prepare_check(name, issues, checked_at, status, status_message)
        with self._txn(True) as conn:
            self._replace_check(conn, *report)

    def replace_check_results(self, reports, *, batch_size=100):
        """Persist {name: (issues, checked_at, status, status_message)} in batches.

        Validate before locking. Return {name: None or exception}, isolating each
        IOC with a savepoint. A failure to begin/commit a batch is raised, so no
        rolled-back batch can be reported as successful. Filesystem scans belong
        to the caller and must finish before this method is called.
        """
        if type(batch_size) is not int or batch_size <= 0:
            raise ValueError("batch_size must be a positive integer")
        results, prepared = {}, []
        for name, report in reports.items():
            try:
                prepared.append(self._prepare_check(name, *report))
            except Exception as e:
                results[name] = e
        for offset in range(0, len(prepared), batch_size):
            with self.transaction():
                for report in prepared[offset : offset + batch_size]:
                    name = report[0]
                    try:
                        with self._txn(True) as conn:
                            self._replace_check(conn, *report)
                    except Exception as e:
                        results[name] = e
                    else:
                        results[name] = None
        return results

    def _replace_check(self, conn, name, entries, time, status, status_message):
        ioc_id = self._select_id_by_name(conn, name)
        self._update_record(
            conn,
            ioc_id,
            status=status.value,
            status_message=status_message,
            checked_at=time.isoformat(),
        )
        self._delete_issues(conn, ioc_id, IssueSource.CHECK)
        self._insert_entries(conn, ioc_id, entries)

    def _success_payload(self, code, commit_id, time, message):
        commit_id = self._COMMIT_ADAPTER.validate_python(commit_id)
        if not commit_id.strip():
            raise ValueError("commit_id cannot be empty")
        time = self._TIME_ADAPTER.validate_python(time)
        entry = self._event_entry(
            IssueEntry(
                source=IssueSource.OPERATION,
                level=IssueLevel.INFO,
                code=code,
                message=message,
                time=time,
            )
        )
        return commit_id, time, entry

    def record_build_success(
        self, name, commit_id, time, message="build succeeded", *, status_message
    ):
        commit_id, time, entry = self._success_payload(
            IssueCode.BUILD, commit_id, time, message
        )
        status_message = self._text(status_message)
        with self._txn(True) as conn:
            ioc_id = self._select_id_by_name(conn, name)
            self._update_record(
                conn,
                ioc_id,
                built_commit_id=commit_id,
                built_at=time.isoformat(),
                status=IocStatus.NORMAL.value,
                status_message=status_message,
            )
            self._delete_issues(conn, ioc_id, IssueSource.CHECK, IssueSource.REPAIR)
            self._insert_event(conn, ioc_id, entry)

    def record_export_success(self, name, commit_id, time, message="export succeeded"):
        commit_id, time, entry = self._success_payload(
            IssueCode.EXPORT, commit_id, time, message
        )
        with self._txn(True) as conn:
            ioc_id = self._select_id_by_name(conn, name)
            self._update_record(
                conn, ioc_id, exported_commit_id=commit_id, exported_at=time.isoformat()
            )
            self._insert_event(conn, ioc_id, entry)

    @staticmethod
    def _text(value):
        return (
            IocStateManager._COMMIT_ADAPTER.validate_python(value)
            .encode("utf-8", "backslashreplace")
            .decode("utf-8")
        )

    def _update_record(self, conn, ioc_id, **fields):
        if not fields or fields.keys() - self._MUTABLE_FIELDS:
            raise ValueError("invalid IOC update fields")
        assignments = ", ".join(f"{field} = ?" for field in fields)
        conn.execute(
            f"UPDATE ioc SET {assignments} WHERE id = ?", (*fields.values(), ioc_id)
        )

    @staticmethod
    def _delete_issues(conn, ioc_id, *sources):
        placeholders = ", ".join("?" for _ in sources)
        conn.execute(
            f"DELETE FROM issue WHERE ioc_id = ? AND source IN ({placeholders})",
            (ioc_id, *(source.value for source in sources)),
        )

    def _insert_entries(self, conn, ioc_id, entries):
        conn.executemany(
            f"INSERT INTO issue (ioc_id, {self._ISSUE_COLUMNS})"
            f" VALUES (?{', ?' * len(IssueEntry.model_fields)})",
            [
                (ioc_id, *(data[field] for field in IssueEntry.model_fields))
                for data in (entry.model_dump(mode="json") for entry in entries)
            ],
        )

    def _insert_event(self, conn, ioc_id, entry):
        limit = self._limit(entry.source)
        self._insert_entries(conn, ioc_id, [entry])
        conn.execute(
            "DELETE FROM issue WHERE ioc_id = ? AND source = ? AND id NOT IN"
            " (SELECT id FROM issue WHERE ioc_id = ? AND source = ? ORDER BY id DESC LIMIT ?)",
            (ioc_id, entry.source.value, ioc_id, entry.source.value, limit),
        )

    @staticmethod
    def _limit(source):
        setting = {
            IssueSource.CHECK: "MAX_CHECK_ISSUES",
            IssueSource.REPAIR: "MAX_REPAIR_ISSUES",
            IssueSource.OPERATION: "MAX_OPERATION_ISSUES",
        }[source]
        value = getattr(settings, setting)
        if type(value) is not int or value < 0:
            raise ValueError(f"{setting} must be a non-negative integer")
        return value


# The IocStateManager shared by everything in this process. It is connected the first
# time get_state_manager() is called, not when this module is imported, so importing
# it needs no database (scripts/init_state_db.py relies on that), and a process that
# forks gets its own connection instead of the parent's.
_shared = None
_shared_pid = None
_shared_lock = threading.Lock()


def get_state_manager():
    """The process-wide IocStateManager, connected on first use. A missing or broken
    database raises here, with the errors of IocStateManager.connect()."""
    global _shared, _shared_pid
    with _shared_lock:
        if _shared is None or _shared_pid != os.getpid():
            manager = IocStateManager()
            manager.connect()
            _shared, _shared_pid = manager, os.getpid()
        return _shared
