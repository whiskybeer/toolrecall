"""Accounting — what the caches did, and what reached a model.

- ``stats`` — hit/miss counters, token tallies, the access log, per-agent
  statistics, banking of history on reset.
- ``usage_lane`` — read-only accounting over the forward proxy's usage CSV
  and Working Set decision log (the Anthropic lane).

Depends only on Layer 1 (``toolrecall.engine``); never on caching, proxy,
MCP or the daemon.
"""

from toolrecall.telemetry.local_metrics import (  # noqa: F401
    cache_internals_snapshot,
    mcp_health_summary,
    proxy_metrics_summary,
    record_mcp_call,
    record_mcp_lifecycle,
    record_security_event,
    security_events_summary,
)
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

__all__ = [
    "TOOL_USAGE_TRACKED",
    "cache_internals_snapshot",
    "get_agent_stats",
    "get_stats",
    "mcp_health_summary",
    "proxy_metrics_summary",
    "record_local_hits",
    "record_mcp_call",
    "record_mcp_lifecycle",
    "record_security_event",
    "record_tool_call",
    "reset_stats",
    "security_events_summary",
    "tool_usage_counts",
]
