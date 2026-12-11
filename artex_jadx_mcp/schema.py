"""SQL DDL for the per-jar SQLite index.

One database per decompiled archive, keyed by `jar_sha256`. The jar's sha appears
in the fingerprint table but not in every row — mixing archives across one DB is
not supported (and would defeat the point of per-jar caching).

Schema version is bumped in SCHEMA_VERSION whenever a migration is needed; the
indexer checks the stored version on open and refuses to use a stale DB. Stale
DBs are safe to delete and re-build from the decompiled tree.
"""
from __future__ import annotations

SCHEMA_VERSION = 1

DDL = r"""
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS packages (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    class_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS classes (
    id              INTEGER PRIMARY KEY,
    fqn             TEXT NOT NULL UNIQUE,
    simple_name     TEXT NOT NULL,
    package_id      INTEGER NOT NULL REFERENCES packages(id),
    kind            TEXT NOT NULL,
    modifiers       TEXT NOT NULL DEFAULT '',
    extends_fqn     TEXT,
    implements_json TEXT NOT NULL DEFAULT '[]',
    file_path       TEXT NOT NULL,
    start_line      INTEGER NOT NULL,
    end_line        INTEGER NOT NULL,
    loc             INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_classes_pkg    ON classes(package_id);
CREATE INDEX IF NOT EXISTS idx_classes_name   ON classes(simple_name);
CREATE INDEX IF NOT EXISTS idx_classes_extend ON classes(extends_fqn);

CREATE TABLE IF NOT EXISTS methods (
    id          INTEGER PRIMARY KEY,
    class_id    INTEGER NOT NULL REFERENCES classes(id),
    name        TEXT NOT NULL,
    signature   TEXT NOT NULL,
    return_type TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL DEFAULT '[]',
    modifiers   TEXT NOT NULL DEFAULT '',
    is_ctor     INTEGER NOT NULL DEFAULT 0,
    is_static   INTEGER NOT NULL DEFAULT 0,
    start_line  INTEGER NOT NULL,
    end_line    INTEGER NOT NULL,
    loc         INTEGER NOT NULL DEFAULT 0,
    cyclomatic  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_methods_class ON methods(class_id);
CREATE INDEX IF NOT EXISTS idx_methods_name  ON methods(name);
CREATE INDEX IF NOT EXISTS idx_methods_sig   ON methods(signature);

CREATE TABLE IF NOT EXISTS fields (
    id          INTEGER PRIMARY KEY,
    class_id    INTEGER NOT NULL REFERENCES classes(id),
    name        TEXT NOT NULL,
    type        TEXT NOT NULL DEFAULT '',
    modifiers   TEXT NOT NULL DEFAULT '',
    initializer TEXT,
    line        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fields_class ON fields(class_id);
CREATE INDEX IF NOT EXISTS idx_fields_name  ON fields(name);

CREATE TABLE IF NOT EXISTS calls (
    id              INTEGER PRIMARY KEY,
    caller_id       INTEGER NOT NULL REFERENCES methods(id),
    callee_name     TEXT NOT NULL,
    callee_sig_hint TEXT,
    receiver_type   TEXT,
    callee_id       INTEGER REFERENCES methods(id),
    line            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calls_caller ON calls(caller_id);
CREATE INDEX IF NOT EXISTS idx_calls_callee ON calls(callee_id);
CREATE INDEX IF NOT EXISTS idx_calls_cname  ON calls(callee_name);

CREATE TABLE IF NOT EXISTS field_accesses (
    id         INTEGER PRIMARY KEY,
    method_id  INTEGER NOT NULL REFERENCES methods(id),
    field_id   INTEGER REFERENCES fields(id),
    field_name TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('read','write')),
    line       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fa_method ON field_accesses(method_id);
CREATE INDEX IF NOT EXISTS idx_fa_field  ON field_accesses(field_id);

CREATE TABLE IF NOT EXISTS strings (
    id        INTEGER PRIMARY KEY,
    method_id INTEGER NOT NULL REFERENCES methods(id),
    value     TEXT NOT NULL,
    line      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_strings_method ON strings(method_id);
CREATE INDEX IF NOT EXISTS idx_strings_value  ON strings(value);

CREATE TABLE IF NOT EXISTS annotations (
    id          INTEGER PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('class','method','field','param')),
    target_id   INTEGER NOT NULL,
    name        TEXT NOT NULL,
    value_json  TEXT NOT NULL DEFAULT '{}',
    line        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ann_target ON annotations(target_kind, target_id);
CREATE INDEX IF NOT EXISTS idx_ann_name   ON annotations(name);

CREATE TABLE IF NOT EXISTS entry_points (
    id         INTEGER PRIMARY KEY,
    method_id  INTEGER NOT NULL REFERENCES methods(id),
    category   TEXT NOT NULL,
    reason     TEXT NOT NULL,
    confidence REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ep_category ON entry_points(category);
CREATE INDEX IF NOT EXISTS idx_ep_method   ON entry_points(method_id);

CREATE TABLE IF NOT EXISTS app_fingerprint (
    jar_sha256        TEXT PRIMARY KEY,
    main_class        TEXT,
    java_version      TEXT,
    size_bytes        INTEGER NOT NULL DEFAULT 0,
    class_count       INTEGER NOT NULL DEFAULT 0,
    method_count      INTEGER NOT NULL DEFAULT 0,
    signed            INTEGER NOT NULL DEFAULT 0,
    obfuscation_score REAL NOT NULL DEFAULT 0.0,
    frameworks_json   TEXT NOT NULL DEFAULT '[]',
    built_at_iso      TEXT,
    partial_decompile INTEGER NOT NULL DEFAULT 0
);
"""


def ensure_schema(conn) -> None:
    """Apply DDL and stamp SCHEMA_VERSION if missing.

    Raises RuntimeError if an existing DB has a different version — the caller
    is expected to delete the file and rebuild in that case.
    """
    conn.executescript(DDL)
    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
        return
    stored = int(row[0])
    if stored != SCHEMA_VERSION:
        raise RuntimeError(
            f"index schema version mismatch: file={stored} expected={SCHEMA_VERSION} — rebuild required"
        )
