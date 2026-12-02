"""ToolRecall Engine DB — schema, initialization, integrity checks, and recovery.

Layer-1 storage coordination over ``toolrecall._db``. Owns the SQLite schema,
shared ``config`` handle, periodic off-path integrity checks, and dump/restore
database recovery.
"""

import logging
import os
import sqlite3
import threading
import time
import warnings

from toolrecall import _db as _db_mod
from toolrecall._db import (  # noqa: F401 — re-exported via toolrecall.engine.db
    _hash as _hash,
    _is_sensitive_path as _is_sensitive_path,
    db_lock_stats as db_lock_stats,
    reset_db_lock_stats as reset_db_lock_stats,
)
from toolrecall.config import load_config

log = logging.getLogger("toolrecall.cache")

config = load_config()


def _db():
    """Return the active DB context manager from ``toolrecall._db`` (reload-safe)."""
    return _db_mod._db()


# Re-export for test compatibility: toolrecall.cache._init() calls _db_init with SCHEMA
def _init():
    _db_mod._init(schema=SCHEMA)


# DB integrity check: run every N seconds to catch corruption early.
# Reset on each successful check so a single bad access doesn't cascade.
_LAST_INTEGRITY_CHECK = 0.0
_INTEGRITY_CHECK_INTERVAL = 600  # 10 minutes
_INTEGRITY_CHECK_IN_PROGRESS = False  # only one background check at a time


def _ensure_db_integrity():
    """Schedule the periodic DB integrity check OFF the request path.

    Called from _record() on every cache access, but only schedules work
    every _INTEGRITY_CHECK_INTERVAL seconds. If the check reveals a
    malformed database, recovery is attempted via:
      1. Dumping the DB content to a backup
      2. Deleting and recreating the DB
      3. Re-running schema init

    Why it is off-path (2026-09-25): the check used to run inline here, on the
    caller's thread and on the shared ``_db()`` connection. On a 1.1 GB DB
    ``PRAGMA integrity_check`` measured 15.6-20.0 s, so the unlucky read that
    triggered it froze the whole daemon request loop for that long (live log:
    ``cached_read`` peaks at 30.5 s). It now runs in a daemon thread on its OWN
    read-only connection, which (a) never blocks a caller, (b) never holds the
    shared connection lock — WAL readers do not block writers — and (c) runs at
    most one check at a time.

    This is intentionally conservative — it only acts when the DB itself
    reports corruption, not on transient SQL errors.
    """
    global _LAST_INTEGRITY_CHECK, _INTEGRITY_CHECK_IN_PROGRESS
    now = time.time()
    if now - _LAST_INTEGRITY_CHECK < _INTEGRITY_CHECK_INTERVAL:
        return
    if _INTEGRITY_CHECK_IN_PROGRESS:
        return
    # Only the local sqlite backend has a file we can open read-only; a remote
    # backend (libsql) must not be checked by path, and its recovery path
    # differs. Read it via .get(): on Config, `storage_backend` is a plain
    # string attribute (the same-named *method* lives on another class), so
    # `config.storage_backend()` is a TypeError.
    backend = config.get("storage", "backend", default="sqlite")
    if str(backend or "sqlite").lower() != "sqlite":
        _LAST_INTEGRITY_CHECK = now
        return
    db_path = config.get("storage", "db_path", default="") or getattr(config, "cache_db", "")
    if not db_path:
        return

    _LAST_INTEGRITY_CHECK = now
    _INTEGRITY_CHECK_IN_PROGRESS = True
    threading.Thread(
        target=_run_integrity_check,
        args=(str(db_path),),
        name="toolrecall-db-integrity",
        daemon=True,
    ).start()


def _run_integrity_check(db_path: str):
    """Background worker: PRAGMA integrity_check on a private read-only conn.

    Must not use the shared ``_db()`` connection: the check runs for seconds and
    would hold the singleton lock for its whole duration.
    """
    global _INTEGRITY_CHECK_IN_PROGRESS
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
        if row and row[0] != "ok":
            warnings.warn(
                f"ToolRecall: DB integrity check FAILED: {row[0]}. Attempting recovery..."
            )
            _recover_database(db_path)
    except Exception as e:
        msg = str(e)
        if "malformed" in msg:
            warnings.warn(
                "ToolRecall: DB access triggered corruption detection. Attempting recovery..."
            )
            _recover_database(db_path)
        else:
            warnings.warn(f"ToolRecall: DB integrity check failed: {e}")
    finally:
        _INTEGRITY_CHECK_IN_PROGRESS = False


def _recover_database(db_path: str):
    """Attempt to recover a malformed SQLite database.

    Strategy:
      1. Dump recoverable content via ``.dump`` to a temp file.
      2. Under the shared DB lock: drop the daemon's open connection, rename the
         corrupt DB to ``.corrupt-<ts>.bak`` (kept, never deleted).
      3. Replay the dump into an EMPTY file — the dump carries its own
         ``CREATE TABLE`` statements, so pre-creating ``SCHEMA`` first made the
         very first statement fail.
      4. Apply ``SCHEMA`` (``IF NOT EXISTS``) to add whatever the dump lacked.

    ``sqlite3 .dump`` of a damaged file ends in ``ROLLBACK; -- due to errors``;
    replayed verbatim that discards every row it just emitted, so the trailer is
    turned into a COMMIT to keep what was readable.
    """
    import subprocess
    import sqlite3 as _sqlite3
    from toolrecall import _db as _db_mod

    backup_path = db_path + f".corrupt-{int(time.time())}.bak"
    # Need the module-level config's db_path — resolve relative paths
    if not os.path.isabs(db_path):
        toolrecall_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        db_path = os.path.join(toolrecall_dir, db_path)
    dump_path = db_path + ".dump"

    dump_ok = False
    try:
        # 1. Dump what's recoverable
        with open(dump_path, "w") as dump_f:
            subprocess.run(
                ["sqlite3", db_path, ".dump"],
                stdout=dump_f,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        dump_ok = True
    except Exception as e:
        warnings.warn(f"ToolRecall: DB dump during recovery failed: {e}")
        # Continue anyway — we'll create a fresh DB

    def _remove(*paths: str) -> None:
        for p in paths:
            if os.path.exists(p):
                os.remove(p)

    try:
        # Hold the shared lock across the whole swap so no other thread reopens
        # the corrupt file between the rename and the recreate.
        with _db_mod._db_lock:
            # 2. Release the daemon's connection (it would keep writing to the
            #    renamed inode), then back up the corrupt DB.
            _db_mod.db_reset_connection()
            if os.path.exists(db_path):
                os.rename(db_path, backup_path)
            _remove(db_path + "-wal", db_path + "-shm")

            # 3. Re-import the dump into an empty file.
            dump_sql = ""
            if dump_ok and os.path.exists(dump_path):
                with open(dump_path) as f:
                    dump_sql = f.read().rstrip()
            trailer = "ROLLBACK; -- due to errors"
            if dump_sql.endswith(trailer):
                dump_sql = dump_sql[: -len(trailer)] + "COMMIT;"
            imported = False
            if dump_sql.strip():
                conn2 = _sqlite3.connect(db_path, timeout=30.0)
                try:
                    conn2.executescript(dump_sql)
                    conn2.commit()
                    imported = True
                except Exception as e:
                    warnings.warn(f"ToolRecall: DB dump re-import failed (starting clean): {e}")
                finally:
                    conn2.close()
                if not imported:
                    _remove(db_path, db_path + "-wal", db_path + "-shm")

            # 4. Make sure every table of the current schema exists.
            conn = _sqlite3.connect(db_path, timeout=30.0)
            try:
                conn.executescript(SCHEMA)
                conn.commit()
            finally:
                conn.close()

        if imported:
            warnings.warn(f"ToolRecall: DB recovery complete. Original kept at {backup_path}")
        else:
            warnings.warn(f"ToolRecall: DB recreated empty. Original kept at {backup_path}")
    except Exception as e:
        warnings.warn(f"ToolRecall: DB recovery failed: {e}")
    finally:
        try:
            _remove(dump_path)
        except OSError as e:
            log.debug("could not remove recovery dump %s: %s", dump_path, e)


# ─── SQLite Schema ──────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS file_cache (
    path_hash TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    cached_at REAL NOT NULL,
    hits INTEGER DEFAULT 1,
    client TEXT DEFAULT '',
    ns TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS skill_cache (
    skill_name TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    file_count INTEGER DEFAULT 0,
    cached_at REAL NOT NULL,
    hits INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS terminal_cache (
    command_hash TEXT PRIMARY KEY,
    command TEXT NOT NULL,
    output TEXT NOT NULL,
    stderr TEXT NOT NULL DEFAULT '',
    exit_code INTEGER NOT NULL,
    cwd TEXT DEFAULT '',
    cached_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    hits INTEGER DEFAULT 1,
    hit_streak INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS script_cache (
    script_hash TEXT PRIMARY KEY,
    script_path TEXT NOT NULL,
    args TEXT,
    output TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    cached_at REAL NOT NULL,
    hits INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS code_cache (
    code_hash TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    output TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    cached_at REAL NOT NULL,
    hits INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS cache_stats (
    category TEXT PRIMARY KEY,
    hits INTEGER DEFAULT 0,
    misses INTEGER DEFAULT 0,
    tokens_read_from_disk INTEGER DEFAULT 0,
    tokens_read_uncacheable INTEGER DEFAULT 0,
    io_tokens_saved INTEGER DEFAULT 0,
    tokens_saved_to_llm INTEGER DEFAULT 0,
    tokens_not_sent_measured INTEGER DEFAULT 0,
    updated_at REAL DEFAULT 0
);
-- Lifetime counters the GC's idle-category reset moved aside. The GC zeroes
-- hits/misses/tokens_read_from_disk/io_tokens_saved for categories idle >24 h
-- (so the status view is not dominated by dead categories); it used to do that
-- by DELETING the totals, which destroyed 2.02 B io_tokens_saved on the live DB
-- (found 2026-10-03). Totals are now banked here and stay readable as
-- live + banked (get_stats lifetime_*). A caller banks exactly the columns it
-- zeroes, so a lifetime sum can never double-count:
--   * the GC resets five for categories idle >24 h (see garbage_collect);
--   * reset_stats moves all seven, including the measured bridge-stub axis
--     and the uncacheable-read denominator, because it zeroes the whole row.
-- tokens_saved_to_llm joined the banked set on 2026-10-22: it is reset by the
-- same statement as io_tokens_saved, so leaving it out made the display claim
-- MORE context savings than IO offload after every reset — ctx > io, which is
-- impossible (context savings are a subset of IO offload; seen live at
-- ctx 74.2M vs io 65.0M).
CREATE TABLE IF NOT EXISTS cache_stats_banked (
    category              TEXT PRIMARY KEY,
    hits                  INTEGER NOT NULL DEFAULT 0,
    misses                INTEGER NOT NULL DEFAULT 0,
    tokens_read_from_disk INTEGER NOT NULL DEFAULT 0,
    io_tokens_saved       INTEGER NOT NULL DEFAULT 0,
    tokens_saved_to_llm   INTEGER NOT NULL DEFAULT 0,
    tokens_read_uncacheable INTEGER NOT NULL DEFAULT 0,
    tokens_not_sent_measured INTEGER NOT NULL DEFAULT 0,
    banked_at             REAL,
    bank_count            INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS access_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    path TEXT,
    hit INTEGER NOT NULL,
    tokens INTEGER DEFAULT 0,
    cached_at REAL NOT NULL,
    client TEXT DEFAULT '',
    agent_id TEXT DEFAULT NULL,
    source TEXT DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_access_log_time ON access_log(cached_at DESC);
-- Compacted remainders of access_log windows that reset_stats() moved aside.
-- `toolrecall trend` aggregates access_log at query time and has no other
-- source, so a reset used to blank the trend silently. Per day/category/path
-- counts keep every read and hit counted at a fraction of the rows; the infra
-- filter stays in trend.py (applied to live and banked rows alike), so the
-- two sources remain comparable.
CREATE TABLE IF NOT EXISTS access_log_banked (
    day        TEXT NOT NULL,
    category   TEXT NOT NULL,
    path       TEXT NOT NULL DEFAULT '',
    reads      INTEGER NOT NULL DEFAULT 0,
    hits       INTEGER NOT NULL DEFAULT 0,
    misses     INTEGER NOT NULL DEFAULT 0,
    tokens     INTEGER NOT NULL DEFAULT 0,
    banked_at  REAL,
    bank_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, category, path)
);
CREATE TABLE IF NOT EXISTS work_ledger (
    key TEXT PRIMARY KEY,
    metrics_json TEXT NOT NULL,
    eval_time REAL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    ttl REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_work_ledger_updated ON work_ledger(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_file_mtime ON file_cache(mtime);
CREATE INDEX IF NOT EXISTS idx_terminal_expires ON terminal_cache(expires_at);
CREATE INDEX IF NOT EXISTS idx_file_path ON file_cache(path);
CREATE TABLE IF NOT EXISTS mcp_cache (
    request_hash TEXT PRIMARY KEY,
    mcp_server TEXT NOT NULL,
    mcp_tool TEXT NOT NULL,
    arguments TEXT,
    data TEXT NOT NULL,
    cached_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    hits INTEGER DEFAULT 1,
    hit_streak INTEGER DEFAULT 0,
    etag TEXT
);
CREATE INDEX IF NOT EXISTS idx_mcp_expires ON mcp_cache(expires_at);
CREATE TABLE IF NOT EXISTS browser_cache (
    cache_key TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'snapshot',
    content TEXT NOT NULL,
    title TEXT,
    content_hash TEXT,
    cached_at REAL NOT NULL,
    hits INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS api_cache (
request_hash TEXT PRIMARY KEY,
method TEXT NOT NULL DEFAULT 'POST',
host TEXT NOT NULL,
path TEXT NOT NULL,
request_body_hash TEXT NOT NULL,
request_body_preview TEXT,
response_status INTEGER,
response_headers TEXT,
response_body TEXT NOT NULL,
cached_at REAL NOT NULL,
expires_at REAL NOT NULL,
hits INTEGER DEFAULT 1,
hit_streak INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_api_expires ON api_cache(expires_at);
CREATE TABLE IF NOT EXISTS api_cache_runs (
    run_id TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    cached_at REAL NOT NULL,
    PRIMARY KEY (run_id, request_hash)
);
CREATE INDEX IF NOT EXISTS idx_api_cache_runs_id ON api_cache_runs(run_id);
CREATE TABLE IF NOT EXISTS recall_cache (
    node_id        TEXT PRIMARY KEY,
    fingerprint    TEXT NOT NULL,
    content        TEXT NOT NULL,
    content_type   TEXT NOT NULL,
    reproducible   INTEGER NOT NULL,
    summary        TEXT DEFAULT '',
    tokens         INTEGER DEFAULT 0,
    cached_at      REAL NOT NULL,
    expires_at     REAL
);
CREATE INDEX IF NOT EXISTS idx_recall_type ON recall_cache(content_type);
-- Agent-facing tool usage. Filled by the daemon's request dispatch for the
-- tools agents actually call; the file/shim commands are deliberately NOT
-- counted (their volume — every read in every agent process — is a different
-- question and would bury this one: "is the knowledge/MCP surface used at all".
CREATE TABLE IF NOT EXISTS tool_usage (
    tool     TEXT PRIMARY KEY,
    calls    INTEGER NOT NULL DEFAULT 0,
    errors   INTEGER NOT NULL DEFAULT 0,
    first_at REAL,
    last_at  REAL
);
CREATE TABLE IF NOT EXISTS agent_cache_stats (
    agent_id TEXT NOT NULL,
    category TEXT NOT NULL,
    hits INTEGER DEFAULT 0,
    misses INTEGER DEFAULT 0,
    tokens_read_from_disk INTEGER DEFAULT 0,
    tokens_saved INTEGER DEFAULT 0,
    context_tokens_saved INTEGER DEFAULT 0,
    updated_at REAL DEFAULT 0,
    PRIMARY KEY (agent_id, category)
);
CREATE INDEX IF NOT EXISTS idx_agent_stats_agent ON agent_cache_stats(agent_id);
CREATE TABLE IF NOT EXISTS security_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    rule TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT 'block',
    agent_id TEXT DEFAULT '',
    surface TEXT DEFAULT '',
    target TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_security_events_ts ON security_events(ts DESC);
CREATE INDEX IF NOT EXISTS idx_security_events_rule ON security_events(rule);
CREATE TABLE IF NOT EXISTS mcp_server_metrics (
    server TEXT NOT NULL,
    tool TEXT NOT NULL DEFAULT '',
    calls INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    timeouts INTEGER NOT NULL DEFAULT 0,
    cold_starts INTEGER NOT NULL DEFAULT 0,
    warm_reuses INTEGER NOT NULL DEFAULT 0,
    restarts INTEGER NOT NULL DEFAULT 0,
    start_errors INTEGER NOT NULL DEFAULT 0,
    total_ms REAL NOT NULL DEFAULT 0,
    max_ms REAL NOT NULL DEFAULT 0,
    total_start_ms REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (server, tool)
);
"""

_init()  # Initialize DB on import using SCHEMA
