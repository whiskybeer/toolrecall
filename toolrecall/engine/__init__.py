"""Layer 1 — the local caching engine.

- ``db`` — SQLite/libSQL schema, the shared connection and ``config``
  handle, off-path integrity checks, dump/restore recovery, the
  sensitive-path check.
- ``lru`` — in-memory LRU tiers in front of SQLite.
- ``pipeline`` — shared lookup helpers (stale-while-revalidate, adaptive TTL,
  size caps) for the Layer-2 caches.
- ``ttl`` — TTL and size-limit readers.
- ``gc`` — ``invalidate_all`` and the periodic ``garbage_collect``.

Must not import telemetry, caching or any runtime shell (enforced by
``tests/test_architecture_boundaries.py``).
"""

from toolrecall.engine.db import (  # noqa: F401
    SCHEMA,
    _INTEGRITY_CHECK_IN_PROGRESS,
    _INTEGRITY_CHECK_INTERVAL,
    _LAST_INTEGRITY_CHECK,
    _db,
    _ensure_db_integrity,
    _hash,
    _init,
    _is_sensitive_path,
    _recover_database,
    _run_integrity_check,
    config,
    db_lock_stats,
    reset_db_lock_stats,
)
from toolrecall.engine.gc import (  # noqa: F401
    _VACUUM_MIN_FREE_MB,
    _VACUUM_MIN_FREE_RATIO,
    garbage_collect,
    invalidate_all,
)
from toolrecall.engine.lru import (  # noqa: F401
    LRUCache,
    MAX_MEMORY_BYTES,
    MAX_MEMORY_MB,
    _bump_file_hits,
    _file_cache,
    _skill_cache,
    _skill_cache_lock,
)
from toolrecall.engine.pipeline import (  # noqa: F401
    check_body_size_cap,
    classify_and_touch_row,
    reset_swr_stats,
    resolve_adaptive_ttl,
    swr_stats,
)
from toolrecall.engine.ttl import (  # noqa: F401
    BROWSER_CACHE_TTL,
    _POSIX_MODE,
    _adaptive_cfg,
    _max_file_bytes,
    _next_ttl,
    _swr_window,
)

__all__ = [
    "BROWSER_CACHE_TTL",
    "LRUCache",
    "MAX_MEMORY_BYTES",
    "MAX_MEMORY_MB",
    "SCHEMA",
    "check_body_size_cap",
    "classify_and_touch_row",
    "config",
    "db_lock_stats",
    "garbage_collect",
    "invalidate_all",
    "reset_db_lock_stats",
    "reset_swr_stats",
    "resolve_adaptive_ttl",
    "swr_stats",
]
