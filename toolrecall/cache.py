"""ToolRecall Cache Facade — backwards-compatible re-exports.

The cache implementation is modularized into:
  - ``toolrecall.engine``    (RAM LRU, SQLite/libSQL DB init/recovery, TTL, GC)
  - ``toolrecall.telemetry`` (hit/miss accounting, agent stats, banking)
  - ``toolrecall.caching``   (files, terminal, MCP, browser, API, work ledger)

This module preserves the historical ``toolrecall.cache.*`` import surface.
"""

import sqlite3  # noqa: F401 — kept for legacy monkeypatch callers
import sys
import types

from toolrecall.caching import api as _caching_api
from toolrecall.caching import files as _caching_files
from toolrecall.caching import mcp as _caching_mcp
from toolrecall.caching import terminal as _caching_terminal
from toolrecall.config import load_config  # noqa: F401
from toolrecall.engine import db as _engine_db
from toolrecall.engine import gc as _engine_gc
from toolrecall.engine import lru as _engine_lru
from toolrecall.engine import ttl as _engine_ttl
from toolrecall.telemetry import stats as _telemetry_stats

from toolrecall.caching.api import (  # noqa: F401
    API_CACHE_MAX_BODY_MB,
    API_CACHE_TTL,
    _is_plain_trace_name,
    _resolve_trace_file,
    _trace_root,
    cached_api_check,
    cached_api_store,
    forget_run,
    invalidate_api_cache,
    invalidate_api_host,
)
from toolrecall.caching.browser import (  # noqa: F401
    _browser_row_expired,
    cached_browser_check,
    cached_browser_store,
)
from toolrecall.caching.files import (  # noqa: F401
    WRITE_CACHE_MAX_BYTES,
    _persist_file_to_sqlite,
    _resolve_cache_path,
    cached_patch,
    cached_read,
    cached_skill,
    cached_write,
    invalidate_file,
    refresh_file,
)
from toolrecall.caching.mcp import (  # noqa: F401
    MCP_DEFAULT_TTL,
    _MCP_READ_VERBS,
    _MCP_WRITE_VERBS,
    _heal_poisoned_mcp_row,
    _mcp_request_key,
    _require_validator,
    cached_mcp,
    cached_mcp_check,
    cached_mcp_serve,
    cached_mcp_store,
    get_mcp_etag,
    invalidate_mcp_server,
    invalidate_mcp_url,
    mcp_tool_is_cacheable,
    refresh_mcp_etag,
    revalidate_mcp_entry,
)
from toolrecall.caching.terminal import (  # noqa: F401
    DEFAULT_CACHEABLE,
    SCRIPT_CACHEABLE_EXTENSIONS,
    _INFRA_PREFIXES,
    _LOG_SHELL_FALLBACK,
    _SHELL_METACHARS,
    _log_shell_fallback,
    _match_terminal,
    _maybe_revalidate_terminal,
    _revalidate_inflight,
    _revalidate_lock,
    _run_terminal_subprocess,
    _strip_shell_wrapper,
    _terminal_coalescer,
    cached_exec,
    cached_run,
    cached_shell_exec,
    cached_terminal,
)
from toolrecall.caching.work_ledger import (  # noqa: F401
    _work_key_guard,
    work_lookup,
    work_store,
)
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
    log,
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
from toolrecall.engine.ttl import (  # noqa: F401
    BROWSER_CACHE_TTL,
    _POSIX_MODE,
    _adaptive_cfg,
    _max_file_bytes,
    _next_ttl,
    _swr_window,
)
from toolrecall.normalizer import canonical_command, normalize_command  # noqa: F401
from toolrecall.telemetry.stats import (  # noqa: F401
    TOOL_USAGE_TRACKED,
    _ACCESS_LOG_KEEP,
    _ACCESS_LOG_MONEY_KEEP_DAYS,
    _ACCESS_PRUNE_INTERVAL,
    _BANKED_COUNTERS,
    _LAST_ACCESS_PRUNE,
    _MONEY_CATEGORIES,
    _bank_access_log,
    _bank_access_log_range,
    _bank_and_zero_cache_stats,
    _ensure_cache_stats_banked,
    _estimate_tokens,
    _prune_access_log,
    _record,
    _record_tokens_read_from_disk,
    _upsert_agent_stats,
    get_agent_stats,
    get_stats,
    record_local_hits,
    record_tool_call,
    reset_stats,
    tool_usage_counts,
)

# Forward reads/writes of mutable module-level state to the canonical owning
# submodule so legacy callers and monkeypatches against ``toolrecall.cache.*``
# stay synchronized with ``toolrecall.engine.*`` and ``toolrecall.telemetry.*``.
_FORWARDED_ATTRS: dict[str, types.ModuleType] = {
    "config": _engine_db,
    "_db": _engine_db,
    "_LAST_INTEGRITY_CHECK": _engine_db,
    "_INTEGRITY_CHECK_INTERVAL": _engine_db,
    "_INTEGRITY_CHECK_IN_PROGRESS": _engine_db,
    "_run_integrity_check": _engine_db,
    "_recover_database": _engine_db,
    "_ensure_db_integrity": _engine_db,
    "_LAST_ACCESS_PRUNE": _telemetry_stats,
    "_ACCESS_PRUNE_INTERVAL": _telemetry_stats,
    "_ACCESS_LOG_KEEP": _telemetry_stats,
    "_ACCESS_LOG_MONEY_KEEP_DAYS": _telemetry_stats,
    "_MONEY_CATEGORIES": _telemetry_stats,
    "_VACUUM_MIN_FREE_MB": _engine_gc,
    "_VACUUM_MIN_FREE_RATIO": _engine_gc,
    "garbage_collect": _engine_gc,
    "MAX_MEMORY_MB": _engine_lru,
    "MAX_MEMORY_BYTES": _engine_lru,
    "_file_cache": _engine_lru,
    "_skill_cache": _engine_lru,
    "_skill_cache_lock": _engine_lru,
    "BROWSER_CACHE_TTL": _engine_ttl,
    "_swr_window": _engine_ttl,
    "API_CACHE_TTL": _caching_api,
    "API_CACHE_MAX_BODY_MB": _caching_api,
    "WRITE_CACHE_MAX_BYTES": _caching_files,
    "MCP_DEFAULT_TTL": _caching_mcp,
    "DEFAULT_CACHEABLE": _caching_terminal,
    "_revalidate_inflight": _caching_terminal,
    "_revalidate_lock": _caching_terminal,
    "_terminal_coalescer": _caching_terminal,
    "_run_terminal_subprocess": _caching_terminal,
}


class _CacheFacadeModule(types.ModuleType):
    def __getattribute__(self, name: str):
        forwarded = super().__getattribute__("_FORWARDED_ATTRS")
        target = forwarded.get(name)
        if target is not None:
            return getattr(target, name)
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value):
        forwarded = super().__getattribute__("_FORWARDED_ATTRS")
        target = forwarded.get(name)
        if target is not None:
            setattr(target, name, value)
            return
        super().__setattr__(name, value)


# Preserve ``importlib.reload(toolrecall.cache)`` semantics: reload config &
# ensure schema is initialized on the active DB path.
_engine_db.config = load_config()
_engine_db._init()

sys.modules[__name__].__class__ = _CacheFacadeModule
