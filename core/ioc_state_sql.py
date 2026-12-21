"""SQLite schema for IOC state; schema upgrades belong to separate scripts."""

from core.ioc_schema import IssueLevel, IssueSource, IocStatus

SCHEMA_VERSION = 1


def _sql_in(enum_cls) -> str:
    return ", ".join(f"'{e.value}'" for e in enum_cls)


SCHEMA_SQL = f"""\
BEGIN;
CREATE TABLE ioc (
    id                  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,
    created_at          TEXT,
    status              TEXT NOT NULL DEFAULT 'unknown'
                        CHECK (status IN ({_sql_in(IocStatus)})),
    status_message      TEXT NOT NULL DEFAULT '',
    checked_at          TEXT,
    built_commit_id     TEXT,
    built_at            TEXT,
    exported_commit_id  TEXT,
    exported_at         TEXT,
    CHECK ((built_commit_id IS NULL) = (built_at IS NULL)),
    CHECK ((exported_commit_id IS NULL) = (exported_at IS NULL))
);
CREATE TABLE issue (
    id        INTEGER PRIMARY KEY,
    ioc_id    INTEGER NOT NULL REFERENCES ioc(id) ON DELETE CASCADE,
    source    TEXT NOT NULL CHECK (source IN ({_sql_in(IssueSource)})),
    level     TEXT NOT NULL CHECK (level IN ({_sql_in(IssueLevel)})),
    code      TEXT NOT NULL,
    message   TEXT NOT NULL,
    prompt    TEXT NOT NULL DEFAULT '',
    time      TEXT NOT NULL
);
CREATE INDEX issue_by_ioc_source ON issue(ioc_id);
CREATE INDEX issue_by_ioc_source ON issue(ioc_id, source);
PRAGMA user_version = {SCHEMA_VERSION};
COMMIT;
"""
