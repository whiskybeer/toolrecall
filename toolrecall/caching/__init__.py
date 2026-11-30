"""Layer 2 — domain caches: files and skills, terminal, MCP results, API
responses, browser pages, work ledger.

Each module in this package covers one domain and imports only Layer 1
(``toolrecall.engine``) and telemetry, never a sibling or a runtime shell
(daemon, CLI, proxy, MCP bridge); ``tests/test_architecture_boundaries.py``
enforces this. This ``__init__`` re-exports the public functions so
``toolrecall.cache`` and the daemon handlers have one import point.
"""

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

__all__ = [
    "cached_api_check",
    "cached_api_store",
    "cached_browser_check",
    "cached_browser_store",
    "cached_exec",
    "cached_mcp",
    "cached_mcp_check",
    "cached_mcp_serve",
    "cached_mcp_store",
    "cached_patch",
    "cached_read",
    "cached_run",
    "cached_shell_exec",
    "cached_skill",
    "cached_terminal",
    "cached_write",
    "forget_run",
    "get_mcp_etag",
    "invalidate_api_cache",
    "invalidate_api_host",
    "invalidate_file",
    "invalidate_mcp_server",
    "invalidate_mcp_url",
    "mcp_tool_is_cacheable",
    "refresh_file",
    "refresh_mcp_etag",
    "revalidate_mcp_entry",
    "work_lookup",
    "work_store",
]
