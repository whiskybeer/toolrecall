"""SQLite database layer — connection lifecycle, key hashing, sensitive paths.

Owns the process-wide DB singleton: the thread-safe, reentrant ``_db()``
context manager (commit at outermost exit, rollback on error), config-
cached connection reuse across call sites, backend selection via
``toolrecall.storage``, and the ``[cache].hash_algorithm`` pluggable key
hashing. Also hosts the sensitive-path blocklist that keeps credential
and secrets files out of the cache layer.
"""

import os
import re
import sqlite3
import hashlib
import time
import warnings
from threading import RLock
from contextlib import contextmanager
from toolrecall.config import load_config, Config

from toolrecall import storage

config = load_config()


# Module-level config cache for _db() — avoids re-reading TOML from disk
# on every single SQLite entry (38 call sites).  Reloaded only when the
# DB path changes (detected via _db_path_cached in _db()).
_cached_config: Config | None = None


def _get_cached_config() -> Config:
    """Return the cached Config, re-loading only on demand.

    Unlike the hot-path load_config() call that was previously inside _db(),
    this caches the Config instance and only re-reads TOML when the caller
    explicitly requests a reload (e.g. when the DB path changed).
    """
    global _cached_config
    if _cached_config is None:
        _cached_config = load_config()
    return _cached_config


# ─── Hash Helper (pluggable algorithm) ─────────────────────
# Controlled by [cache].hash_algorithm in config.toml.
# "sha256" (default, 2026-09-19) — collision-resistant; external identity
#   derivations (SEP mcp.tool.request_key family) and daemon rows now agree
#   on one algorithm. One-time cost: existing cache-table row keys miss once
#   and re-warm under the new keys (TTL tables age out; mtime invalidation
#   unaffected — file freshness never keyed on this hash).
# "md5" — legacy opt-out for a zero-rewarm rollback; fast, non-cryptographic.
_HASH_ALGORITHM = str(config.get("cache", "hash_algorithm", default="sha256") or "sha256").lower()
if _HASH_ALGORITHM == "md5":
    warnings.warn(
        'ToolRecall: [cache].hash_algorithm = "md5" is deprecated — it was a one-release '
        "rollback aid (0.8.22) and will be removed; cache keys then become sha256-only. "
        "Remove the setting (cache rows re-warm once).",
        FutureWarning,
        stacklevel=2,
    )
elif _HASH_ALGORITHM != "sha256":
    # Any other value used to select md5 SILENTLY — a typo like "sha-256" changed
    # every cache key. Fall back to the default instead, loudly.
    warnings.warn(
        f"ToolRecall: unknown [cache].hash_algorithm {_HASH_ALGORITHM!r} — using sha256 "
        '(valid values: "sha256", deprecated "md5")',
        stacklevel=2,
    )
    _HASH_ALGORITHM = "sha256"


def _hash(value: str) -> str:
    """Hash a string for cache keying using the configured algorithm.
    Algorithm is set via [cache].hash_algorithm in config.toml.
    Default sha256 (2026-09-19): portable cache keys across implementations
    (SEP identity contract) and collision hygiene; md5 selectable via
    [cache].hash_algorithm = "md5" for a zero-rewarm rollback.
    """
    if _HASH_ALGORITHM != "sha256":
        # nosemgrep: insecure-hash-algorithm-md5 — cache-key hashing, not crypto;
        # keys pinned by tests/golden_keys.json; legacy opt-out via [cache].hash_algorithm
        return hashlib.md5(value.encode()).hexdigest()  # nosemgrep
    return hashlib.sha256(value.encode()).hexdigest()


# ─── Sensitive File Blocklist ───────────────────────────────
#
# These patterns block file paths from being cached or read through
# the ToolRecall cache layer.  The blocklist applies at EVERY entry
# point: cached_read() (direct), SecurityGate.check_read_path() (daemon),
# and cache invalidations.
#
# Why not just rely on allowed_paths?
#   - allowed_paths is an allowlist — it requires explicit configuration
#   - When empty, it means NO paths are readable (default-deny)
#   - A blocklist catches the obvious sensitive files EVEN when the
#     user hasn't configured an allowlist yet
#   - Both mechanisms compose: allowlist narrows scope FIRST,
#     blocklist catches slips SECOND
#
# Each pattern is compiled lazily on first use.  A path matching ANY
# entry is rejected from caching/reading.

# Compiled lazily on first call to _is_sensitive_path()
_SENSITIVE_PATTERNS = None

# Pattern definitions (raw strings — compiled on first use)
SENSITIVE_FILE_PATTERNS = [
    # Shell configs / credentials
    r"(^|/)\.bashrc($|/)",  # .bashrc
    r"(^|/)\.zshrc($|/)",
    r"(^|/)\.profile($|/)",  # .profile
    r"(^|/)\.env(\.[a-zA-Z]+)?$",  # .env, .env.local, .env.production
    r"(^|/)\.gitconfig$",  # git config (may hold tokens)
    r"(^|/)\.netrc$",  # machine credentials
    r"(^|/)\.npmrc$",  # npm registry tokens
    r"(^|/)\.dockercfg$",  # Docker registry auth
    r"(^|/)\.docker/config\.json$",  # Docker config (may hold creds)
    # SSH
    r"(^|/)\.ssh/",  # SSH keys, config, authorized_keys
    # Token / key files
    r"(^|/)\.token$",  # Generic token file
    r"(^|/)\.secret$",  # Generic secret file
    r"(^|/)credentials\.json$",  # GCP / service account keys
    r"(^|/)credentials\.ini$",  # AWS / generic
    r"(^|/)(id_rsa|id_ecdsa|id_ed25519)($|/|\.)",  # SSH private keys by name
    # Common config dirs that hold secrets
    r"(^|/)\.config/gcloud/",  # GCP service account keys
    r"(^|/)\.config/gh/",  # GitHub CLI tokens
    r"(^|/)\.aws/",  # AWS credentials + config
    r"(^|/)\.azure/",  # Azure CLI credentials
    # Session/cookies
    r"(^|/)cookie\.txt$",  # session cookies
    # ToolRecall's OWN secrets — the config may contain the Turso sync
    # token, and the cache DBs contain everything ever cached. Reading
    # them back through the cache layer would let an agent exfiltrate
    # both. (The daemon accesses the DB directly, not via cached_read,
    # so this does not break normal operation.)
    r"(^|/)\.config/toolrecall/",  # toolrecall.toml (sync token), .env
    r"(^|/)\.toolrecall/.*\.db(-wal|-shm)?$",  # cache.db, cache-libsql.db + sidecars
    # Credential stores of other agents and tools that live in $HOME — found
    # readable through an allowlist of "~" (review 2026-11-18). The allowlist is
    # the real boundary; these are the slips it must not make.
    r"(^|/)\.claude/\.credentials\.json$",  # Claude Code OAuth tokens
    r"(^|/)\.claude\.json$",  # Claude Code state: account + per-server MCP env/tokens
    r"(^|/)\.hermes/auth\.json$",  # Hermes provider logins
    r"(^|/)\.codex/auth\.json$",  # Codex CLI login
    r"(^|/)\.gemini/(oauth_creds|google_accounts)\.json$",  # Gemini CLI login
    r"(^|/)\.copilot/(config|hosts|apps)\.json$",  # Copilot CLI login
    r"(^|/)opencode/auth\.json$",  # OpenCode provider logins (~/.local/share/opencode/)
    r"(^|/)\.git-credentials$",  # git credential store (plaintext tokens)
    r"(^|/)\.pgpass$",  # PostgreSQL passwords
    r"(^|/)\.pypirc$",  # PyPI upload tokens
    r"(^|/)\.vault-token$",  # HashiCorp Vault token
    r"(^|/)\.kube/config$",  # cluster credentials
    r"(^|/)\.config/rclone/",  # cloud storage credentials
    r"(^|/)\.gnupg/",  # GPG private keys
    r"(^|/)\.password-store/",  # pass(1) store
    r"(^|/)\.local/share/keyrings/",  # GNOME keyring
    r"(^|/)\.config/(google-chrome|chromium|BraveSoftware|microsoft-edge)/",  # browser profiles: cookies, saved logins
    r"(^|/)\.mozilla/",  # Firefox profiles
    # Shell/REPL history routinely contains pasted tokens and `export KEY=...` lines
    r"(^|/)\.[A-Za-z_]*history$",  # .bash_history, .zsh_history, .python_history, ...
]

# Sensitive file extensions (checked on splitext basename)
SENSITIVE_FILE_EXTENSIONS = {".pem", ".key", ".cert", ".p12", ".pfx"}

# Sensitive basenames — checked on os.path.basename only
SENSITIVE_BASENAMES = frozenset(
    {
        ".env",
        ".token",
        ".secret",
        "credentials.json",
        "credentials.ini",
        ".netrc",
        ".gitconfig",
        ".npmrc",
        ".dockercfg",
    }
)


def _compile_sensitive_patterns():
    """Compile regex patterns lazily (avoids import-time cost)."""
    global _SENSITIVE_PATTERNS
    if _SENSITIVE_PATTERNS is None:
        _SENSITIVE_PATTERNS = [re.compile(p) for p in SENSITIVE_FILE_PATTERNS]
    return _SENSITIVE_PATTERNS


def _is_sensitive_path(path: str) -> bool:
    """Check if a file path matches any sensitive-file pattern.

    Returns True if the path SHOULD BE BLOCKED from caching/reading.
    Used by cached_read() and SecurityGate.check_read_path().

    Note: This is a path-name check, not a content scan.  Renaming a
    sensitive file to 'my-config.txt' bypasses it — but that's an
    intentional choice by the user (they removed the protection by
    moving the file). For stronger guarantees, combine with
    allowed_paths allowlisting.
    """
    import os as _os

    # Normalize: expand ~, resolve symlinks, collapse /./ and ///
    expanded = _os.path.realpath(_os.path.expanduser(path))

    # Check regex patterns
    patterns = _compile_sensitive_patterns()
    for pat in patterns:
        if pat.search(expanded):
            import logging

            logging.getLogger("toolrecall.db").warning(
                "Blocked read of sensitive file: %s (matched pattern: %s)", path, pat.pattern
            )
            return True

    # Check extension on basename
    import os.path as _osp

    base, ext = _osp.splitext(_osp.basename(expanded))
    if ext and ext.lower() in SENSITIVE_FILE_EXTENSIONS:
        import logging

        logging.getLogger("toolrecall.db").warning(
            "Blocked read of sensitive file: %s (matched extension: %s)", path, ext
        )
        return True

    # Check basename
    if _osp.basename(expanded) in SENSITIVE_BASENAMES:
        import logging

        logging.getLogger("toolrecall.db").warning(
            "Blocked read of sensitive file: %s (matched basename)", path
        )
        return True

    return False


# ─── DB Connection Factory (delegates to toolrecall.storage) ──────
#
# All backend-specific code lives in toolrecall/storage/ (see
# docs/ARCHITECTURE.md §5b). This module keeps ONLY what the docs say
# it owns: the singleton connection, the RLock, and the blocklist.
# The names below are re-exported for backward compatibility — tests
# and older call sites import them from toolrecall._db.

from toolrecall.storage import (  # noqa: E402, F401  (re-exported)
    active_db_path as _active_db_path,
    open_backend as _open_db_backend,
)
from toolrecall.storage.libsql import (  # noqa: E402, F401  (re-exported — tests import these)
    _LibSQLConnection,
    _LibSQLCursor,
    _LibSQLRow,
    _LibSQLRowIter,
)


def _open_db(cfg):
    """Factory: return a connection for the configured backend.

    Kept as a thin shim over toolrecall.storage.open_backend() for
    backward compatibility (tests and external callers import it here).
    """
    return _open_db_backend(cfg)


# ─── Singleton SQLite Connection (thread-safe, context-managed) ────

_db_lock = RLock()
_db_lock_acquires: int = 0
_db_lock_contended: int = 0
_db_lock_wait_total_ms: float = 0.0
_db_lock_wait_max_ms: float = 0.0
_db_real: sqlite3.Connection | None = None
_db_refcount: int = 0  # Reentrancy counter: commit only at outermost exit
_db_path_cached: str | None = None  # Track DB path to detect env var changes
_last_env_db: str | None = (
    os.environ.get("TOOLRECALL_CACHE_DB") or ""
)  # Raw TOOLRECALL_CACHE_DB at last _db(); initialized AT IMPORT so
# the first _db() call doesn't count the import-time env as a "change"
# (that would rebuild the config and discard test-time cfg mutations like
# IsolatedDB/_point_db — the 2026-09-13 TestFailSoft breakage).


def db_lock_stats() -> dict:
    """Return SQLite singleton lock acquisition and contention counters."""
    with _db_lock:
        return {
            "acquires": int(_db_lock_acquires),
            "contended": int(_db_lock_contended),
            "total_wait_ms": round(_db_lock_wait_total_ms, 2),
            "max_wait_ms": round(_db_lock_wait_max_ms, 2),
        }


def reset_db_lock_stats() -> None:
    """Zero SQLite singleton lock acquisition and contention counters."""
    global _db_lock_acquires, _db_lock_contended, _db_lock_wait_total_ms, _db_lock_wait_max_ms
    with _db_lock:
        _db_lock_acquires = 0
        _db_lock_contended = 0
        _db_lock_wait_total_ms = 0.0
        _db_lock_wait_max_ms = 0.0


@contextmanager
def _db():
    """Context manager: acquire DB lock, yield singleton connection, commit+release on exit.

    Thread-safe via RLock. Reentrant-safe via refcount — inner nested calls
    do NOT prematurely commit the outer transaction.

    Bug fixes applied:
    - If connection init fails, _db_real stays None; finally guards against
      calling .commit() on None (previously crashed with AttributeError,
      leaving refcount at -1 and breaking all future commits).
    - Commit only fires on the success path (else clause). Previously the
      finally block always committed when refcount hit 0, even after a
      rollback in the except branch — committing rolled-back state.
    - Removed the second yield inside except. A context manager body can
      only be entered once; the retry yield was a no-op that didn't re-run
      the caller's queries. Callers must retry by re-entering the context.

    Usage:
        with _db() as conn:
            conn.execute("INSERT ...")
            row = conn.execute("SELECT ...").fetchone()
        # auto-commits and releases lock

    On exception: rollback + release (no lock leak).
    """
    global _db_real, _db_refcount, _db_path_cached, _last_env_db, _cached_config
    global _db_lock_acquires, _db_lock_contended, _db_lock_wait_total_ms, _db_lock_wait_max_ms
    t0 = time.perf_counter()
    _db_lock.acquire()
    wait_ms = (time.perf_counter() - t0) * 1000.0
    _should_commit = False  # Initialize before try — always in scope
    try:
        if _db_refcount == 0:
            _db_lock_acquires += 1
            if wait_ms >= 1.0:
                _db_lock_contended += 1
                _db_lock_wait_total_ms += wait_ms
                _db_lock_wait_max_ms = max(_db_lock_wait_max_ms, wait_ms)
        cfg = _get_cached_config()
        db_path = _active_db_path(cfg)
        # Env-var change detection (2026-09-13, tr-mcp-keys wipe forensics):
        # the cached Config was built at import time — if TOOLRECALL_CACHE_DB
        # is set/changed AFTER import (test-module pin, conftest ordering
        # race), the cached cfg still resolves the OLD db AND
        # _active_db_path(cfg) keeps returning it, so the db_path-change
        # check below can NEVER fire and every write (reset_stats!) goes to
        # the old — possibly production — DB.
        # Rule: reload only when the RAW env CHANGED since the last _db()
        # call (last-seen comparison). Deliberately NOT compared against
        # _db_path_cached: tests repoint the connection via direct cfg
        # mutation (IsolatedDB/_point_db) without touching env — comparing
        # against the connection path would swap the connection mid-test
        # and destroy their isolation (broke 6 tests). env pop + re-set
        # between tests counts as a change (unset != value). Cheap: one
        # os.environ.get per _db() call; zero reloads while env is stable.
        _env_now = os.environ.get("TOOLRECALL_CACHE_DB") or ""
        if _env_now != _last_env_db:
            _last_env_db = _env_now
            _cached_config = None
            cfg = _get_cached_config()
            db_path = _active_db_path(cfg)
        # Detect DB path change (e.g. tests switching TOOLRECALL_CACHE_DB or
        # TOOLRECALL_LIBSQL_DB_PATH). If the path changed, close the old
        # connection AND reload config so the new db path is picked up.
        # _active_db_path() tracks the path of the ACTIVE backend, so
        # switching backends also triggers a clean reconnect.
        if _db_real is not None:
            try:
                if _db_path_cached != db_path:
                    _db_real.close()
                    _db_real = None
                    # Force config reload on DB path change — env var or
                    # test fixture may have changed the path or backend.
                    _cached_config = None
                    cfg = _get_cached_config()
                    db_path = _active_db_path(cfg)
            except Exception:
                pass
        if _db_real is None:
            # Unknown-backend warning + fallback handled in storage.resolve_backend_name()
            _db_real = _open_db(cfg)
            _db_path_cached = db_path
        _db_refcount += 1
        try:
            yield _db_real
        except sqlite3.OperationalError as _db_err:
            _db_real.rollback()
            raise
        except Exception:
            _db_real.rollback()
            raise
        else:
            _should_commit = True
    finally:
        # Only decrement if we successfully incremented
        if _db_refcount > 0:
            _db_refcount -= 1
        # Commit only when outermost context exits, body succeeded,
        # and connection exists
        if _db_refcount == 0 and _db_real is not None and _should_commit:
            _db_real.commit()
        _db_lock.release()


def db_reset_connection() -> None:
    """Close the singleton connection so the next ``_db()`` reopens the file on disk.

    For DB recovery, which renames the live file away: a connection kept open
    across that rename keeps serving (and writing to) the renamed, corrupt
    inode. RLock, so callers may already hold ``_db_lock`` to keep other
    threads out for the whole swap.
    """
    global _db_real, _db_path_cached
    with _db_lock:
        if _db_real is not None:
            try:
                _db_real.close()
            except Exception as e:  # noqa: BLE001 — a corrupt handle may refuse to close cleanly
                import logging

                logging.getLogger("toolrecall.db").debug(
                    "closing the shared connection failed: %s", e
                )
        _db_real = None
        _db_path_cached = None


def db_checkpoint(truncate: bool = True) -> bool:
    """Checkpoint the WAL into the main DB file (durability on shutdown).

    SQLite WAL mode keeps committed transactions in the ``-wal`` sidecar
    until a checkpoint merges them into the main ``.db`` file. A direct
    reader (or the next daemon) sees only what has been merged. If the
    daemon exits without a checkpoint — abnormal shutdown, SIGKILL, or
    ``-wal``/``-shm`` sidecars unlinked by a competing connection — every
    entry still in the WAL is lost.

    The daemon calls this on shutdown (lossless normal stop) and the
    background checkpoint worker calls it periodically, so a crash loses
    at most the last interval of writes.

    Returns True on success, False on failure (callers should not raise).
    """
    try:
        with _db() as conn:
            mode = "TRUNCATE" if truncate else "PASSIVE"
            conn.execute(f"PRAGMA wal_checkpoint({mode});")
        return True
    except Exception as e:
        warnings.warn(f"ToolRecall: WAL checkpoint failed: {e}")
        return False


def db_sync() -> bool:
    """Sync the shared libSQL embedded replica with Turso Cloud.

    Preconditions (checked via storage.sync_configured() — callers can
    invoke unconditionally):
      - the active backend supports sync at all
      - sync is explicitly enabled (opt-in, default False)
      - credentials are configured

    Runs against the SAME singleton connection used for all reads/writes,
    under _db_lock — no second file handle, no WAL contention with the
    daemon's own writes.

    Returns True if a sync was performed, False if skipped (not configured).
    Raises on actual sync errors so the caller can log/backoff.
    """
    cfg = _get_cached_config()
    if not storage.sync_configured(cfg):
        return False
    with _db() as conn:
        conn.sync()
    return True


def _init(schema: str = ""):
    """Initialize DB schema. Pass SCHEMA from cache.py.

    The schema script and the migration ladder are *derived* state: a crash
    part-way through leaves a fresh, re-initialisable database, so the
    per-commit fsync SQLite performs by default buys nothing here. The test
    suite pays this function once per test (``tests/conftest.py`` pins a new
    DB and calls ``_init`` eagerly), where that fsync — not the statements —
    was what made setup cost 109-134 ms on a loaded machine versus ~31 ms
    idle.

    So: ``synchronous`` is lowered for the duration and restored in
    ``finally`` (also when the script raises — leaving durability off would be
    a production bug). The statements, their order and the resulting schema are
    unchanged; only their durability is. Deliberately NO "already initialised,
    skip the ladder" fast path: the ladder is what heals a database whose
    tables were replaced or written by an older build, and a stamp cannot tell
    that apart from a database that is still current.
    """

    def _add_column(conn, table: str, ddl: str) -> None:
        """Idempotent ADD COLUMN — checks PRAGMA table_info instead of
        catching OperationalError, so no exception is swallowed (the
        silent-swallow audit freezes the except-pass inventory).

        ``ddl`` is the full column definition, e.g. "updated_at REAL DEFAULT 0".
        """
        column = ddl.split()[0]
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")

    def _rename_column(conn, table: str, old: str, new: str) -> None:
        """Idempotent RENAME COLUMN — no-ops when the source is absent (fresh
        DBs already carry the new name) or the target already exists. SQLite
        ≥3.25 moves the data in place; no table copy, no value loss.
        """
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if old in cols and new not in cols:
            conn.execute(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}")

    with _db() as conn:
        # Derived state: no fsync needed for it. `synchronous` is
        # per-connection, restored in `finally`, and the real commit happens
        # inside this window.
        _prev_sync = int(conn.execute("PRAGMA synchronous").fetchone()[0])
        conn.execute("PRAGMA synchronous = OFF")
        try:
            if schema:
                conn.executescript(schema)
                conn.commit()
            # Migration: v0.3.x → v0.4.0 — rename tokens_intercepted to tokens_read_from_disk
            existing_cache_stats = {
                row[1] for row in conn.execute("PRAGMA table_info(cache_stats)")
            }
            if "tokens_intercepted" in existing_cache_stats:
                try:
                    conn.execute(
                        "ALTER TABLE cache_stats RENAME COLUMN tokens_intercepted TO tokens_read_from_disk"
                    )
                except sqlite3.OperationalError as e:
                    warnings.warn(f"ToolRecall: cache_stats column rename failed: {e}")
            # Migration: v0.8.x → v0.8.20 — recall_cache.expires_at (GC purges
            # expired recall entries; DBs created before the column existed made
            # every GC run fail with "no such column", which also skipped VACUUM)
            # NOTE: kept FIRST among table-specific migrations — it only depends
            # on recall_cache existing, so it lands even on partial legacy DBs
            # where later migrations (stderr/cwd on terminal_cache etc.) would
            # abort on a missing table.
            _add_column(conn, "recall_cache", "expires_at REAL")
            # Migration: v0.7.5 → v0.8.0 — add tokens_saved column. Renamed to
            # io_tokens_saved below; skipped when the post-rename column is
            # already present (fresh DBs carry it from the schema).
            _cs_cols = {row[1] for row in conn.execute("PRAGMA table_info(cache_stats)")}
            if "io_tokens_saved" not in _cs_cols:
                _add_column(conn, "cache_stats", "tokens_saved INTEGER DEFAULT 0")
            # Migration: v0.9.0 — add tokens_read_uncacheable (ttl=0 reads, which
            # no cache could ever serve; previously they inflated the
            # tokens_read_from_disk denominator and produced bogus "2% savings")
            _add_column(conn, "cache_stats", "tokens_read_uncacheable INTEGER DEFAULT 0")
            # Migration: v0.8.x → v0.9.0 — add updated_at column for cache_stats freshness
            _add_column(conn, "cache_stats", "updated_at REAL DEFAULT 0")
            # Migration: v0.9.4 → v0.10.0 — add context_tokens_saved column
            # (renamed to tokens_saved_to_llm below; same skip rule as above).
            if "tokens_saved_to_llm" not in _cs_cols:
                _add_column(conn, "cache_stats", "context_tokens_saved INTEGER DEFAULT 0")
            # Migration: 2026-09-26 — split the ambiguous "tokens_saved" into the
            # two concepts the ledger actually needs, named the same in the DB as
            # in the stats JSON:
            #   io_tokens_saved     — IO offload: disk/subprocess work avoided.
            #   tokens_saved_to_llm — tokens that never entered the LLM context.
            # SQLite RENAME COLUMN keeps the accumulated values in place.
            _rename_column(conn, "cache_stats", "tokens_saved", "io_tokens_saved")
            _rename_column(conn, "cache_stats", "context_tokens_saved", "tokens_saved_to_llm")
            # Migration: v0.8.21 → v0.8.22 — MEASURED not-sent tokens (bridge
            # dedup stubs; wire-verified, never an estimate)
            _add_column(conn, "cache_stats", "tokens_not_sent_measured INTEGER DEFAULT 0")
            # Migration: v0.x → v0.y — add stderr column to terminal_cache
            _add_column(conn, "terminal_cache", "stderr TEXT NOT NULL DEFAULT ''")
            # Migration: v0.8.x → v0.9.0 — add cwd column to terminal_cache
            # (cwd-scoped terminal cache keys; see toolrecall.cache.cached_terminal)
            _add_column(conn, "terminal_cache", "cwd TEXT DEFAULT ''")
            # Migration: v0.10.x → v0.11.0 — add embedding column for vector search (libSQL)
            _add_column(conn, "file_cache", "embedding BLOB")
            _add_column(conn, "terminal_cache", "embedding BLOB")
            # Migration: v0.11.x → v0.12.0 — hit_streak columns for adaptive TTL
            # (hit-streak tracking; see toolrecall.ttl_policy.adaptive_ttl)
            _add_column(conn, "terminal_cache", "hit_streak INTEGER DEFAULT 0")
            _add_column(conn, "mcp_cache", "hit_streak INTEGER DEFAULT 0")
            _add_column(conn, "api_cache", "hit_streak INTEGER DEFAULT 0")
            # Migration: v0.12.x — mcp_cache.etag: HTTP validator for conditional
            # revalidation (If-None-Match). NULL/'' = row is not ETag-validated;
            # revalidation treats it as a plain expired row (live refetch).
            _add_column(conn, "mcp_cache", "etag TEXT")
            # Migration: A6-7 (2026-09-13) — access_log.client: which identity
            # performed the cached operation (NULL/'' = local/unknown). Remote
            # requests stamp their token-id; enables "who wrote this entry"
            # audit on shared network daemons (SECURITY.md §9.4).
            _add_column(conn, "access_log", "client TEXT DEFAULT ''")
            # A6-7: write provenance + namespacing on file_cache. `client` =
            # last writer identity ('' = local); `ns` = scope-namespace hash
            # ('' = global ns). Both default '' so legacy rows and local
            # traffic keep their keys/hits untouched.
            _add_column(conn, "file_cache", "client TEXT DEFAULT ''")
            _add_column(conn, "file_cache", "ns TEXT DEFAULT ''")
            # Migration: 2026-10-22 — bank tokens_saved_to_llm alongside
            # io_tokens_saved. The GC resets both columns for idle categories, but
            # only four of them had a bank column, so every reset dropped io to 0
            # while tokens_saved_to_llm kept accumulating: the display then showed
            # MORE context savings than IO offload (ctx > io), which is impossible
            # because context savings are a subset of IO offload. Reproduced live
            # (ctx 74.2M vs io 65.0M). Guarded on the table's existence because
            # _init(schema="") can run before any table exists.
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cache_stats_banked'"
            ).fetchone():
                _add_column(conn, "cache_stats_banked", "tokens_saved_to_llm INTEGER DEFAULT 0")
                # Migration: 2026-10-22 — reset_stats() moves ALL seven counter
                # columns (it zeroes the whole row), so the bank needs the two the
                # GC deliberately leaves alone. Without them a reset would drop the
                # measured bridge-stub total and the uncacheable denominator from
                # the lifetime view — the same silent-loss class as above.
                _add_column(conn, "cache_stats_banked", "tokens_read_uncacheable INTEGER DEFAULT 0")
                _add_column(
                    conn, "cache_stats_banked", "tokens_not_sent_measured INTEGER DEFAULT 0"
                )
            # Migration: add agent_cache_stats table
            try:
                conn.execute("""CREATE TABLE IF NOT EXISTS agent_cache_stats (
                    agent_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    hits INTEGER DEFAULT 0,
                    misses INTEGER DEFAULT 0,
                    tokens_read_from_disk INTEGER DEFAULT 0,
                    tokens_saved INTEGER DEFAULT 0,
                    context_tokens_saved INTEGER DEFAULT 0,
                    updated_at REAL DEFAULT 0,
                    PRIMARY KEY (agent_id, category)
                )""")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agent_stats_agent ON agent_cache_stats(agent_id)"
                )
            except (sqlite3.OperationalError, ValueError, Exception):
                pass
            # Migration: add agent_id and source columns to access_log (nullable, backward compat)
            _add_column(conn, "access_log", "agent_id TEXT DEFAULT NULL")
            _add_column(conn, "access_log", "source TEXT DEFAULT NULL")
            # Migration: security_events & mcp_server_metrics tables (local operational metrics)
            conn.execute(
                """CREATE TABLE IF NOT EXISTS security_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    rule TEXT NOT NULL,
                    action TEXT NOT NULL DEFAULT 'block',
                    agent_id TEXT DEFAULT '',
                    surface TEXT DEFAULT '',
                    target TEXT DEFAULT ''
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_security_events_ts ON security_events(ts DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_security_events_rule ON security_events(rule)"
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS mcp_server_metrics (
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
                )"""
            )
            conn.commit()
        finally:
            conn.execute(f"PRAGMA synchronous = {_prev_sync}")
