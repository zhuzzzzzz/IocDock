"""SQLite schema for IOC state; schema upgrades belong to separate scripts."""

SCHEMA_VERSION = 1
SCHEMA_SQL = f"""\
BEGIN;
CREATE TABLE ioc (
    id                  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL COLLATE NOCASE UNIQUE,
    created_at          TEXT,
    status              TEXT NOT NULL DEFAULT 'unknown'
                        CHECK (status IN ('unknown', 'normal', 'warning', 'error')),
    status_message      TEXT NOT NULL DEFAULT '尚未检查',
    checked_at          TEXT,
    built_commit_id     TEXT,
    built_at            TEXT,
    exported_commit_id  TEXT,
    exported_at         TEXT,
    CHECK ((built_commit_id IS NULL) = (built_at IS NULL)),
    CHECK ((exported_commit_id IS NULL) = (exported_at IS NULL))
);
CREATE TABLE issue (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ioc_id    INTEGER NOT NULL REFERENCES ioc(id) ON DELETE CASCADE,
    source    TEXT NOT NULL CHECK (source IN ('check', 'repair', 'operation')),
    level     TEXT NOT NULL CHECK (level IN ('info', 'warning', 'error')),
    code      TEXT NOT NULL,
    target    TEXT NOT NULL DEFAULT '',
    message   TEXT NOT NULL,
    prompt    TEXT NOT NULL DEFAULT '',
    time      TEXT NOT NULL
);
CREATE INDEX issue_by_ioc_source ON issue(ioc_id, source, id);
PRAGMA user_version = {SCHEMA_VERSION};
COMMIT;
"""

