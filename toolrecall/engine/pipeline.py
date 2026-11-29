"""ToolRecall Engine Pipeline — shared SWR lookup, adaptive TTL, and size-cap helpers.

Layer-1 storage pipeline primitives shared across domain caching facades
(``api``, ``mcp``, ``terminal``, ``browser``) without introducing any dependency
on Layer-2 caching or telemetry modules.
"""

from toolrecall import ttl_policy
from toolrecall.engine import ttl as _engine_ttl

# Literal SQL statements keyed by allowlisted (table, key_col) tuples so no
# caller-provided string is ever interpolated into SQL.
_FRESH_TOUCH_SQL: dict[tuple[str, str], str] = {
    (
        "api_cache",
        "request_hash",
    ): "UPDATE api_cache SET hits = hits + 1, hit_streak = hit_streak + 1 WHERE request_hash = ?",
    (
        "mcp_cache",
        "request_hash",
    ): "UPDATE mcp_cache SET hits = hits + 1, hit_streak = hit_streak + 1 WHERE request_hash = ?",
    (
        "terminal_cache",
        "command_hash",
    ): "UPDATE terminal_cache SET hits = hits + 1, hit_streak = hit_streak + 1 WHERE command_hash = ?",
}

_STALE_TOUCH_SQL: dict[tuple[str, str], str] = {
    ("api_cache", "request_hash"): "UPDATE api_cache SET hits = hits + 1 WHERE request_hash = ?",
    ("mcp_cache", "request_hash"): "UPDATE mcp_cache SET hits = hits + 1 WHERE request_hash = ?",
    (
        "terminal_cache",
        "command_hash",
    ): "UPDATE terminal_cache SET hits = hits + 1 WHERE command_hash = ?",
}

_ADAPTIVE_SELECT_SQL: dict[tuple[str, str, str], str] = {
    (
        "api_cache",
        "request_hash",
        "response_body",
    ): "SELECT response_body, hit_streak FROM api_cache WHERE request_hash = ?",
    (
        "mcp_cache",
        "request_hash",
        "data",
    ): "SELECT data, hit_streak FROM mcp_cache WHERE request_hash = ?",
    (
        "terminal_cache",
        "command_hash",
        "output",
    ): "SELECT output, hit_streak FROM terminal_cache WHERE command_hash = ?",
}


def classify_and_touch_row(
    conn,
    *,
    table: str,
    key_col: str,
    key_val: str,
    expires_at: float,
    now: float,
    bump_hits_on_stale: bool = False,
) -> str:
    """Classify a cached row via SWR policy and update hit counters accordingly.

    Args:
        conn: Active SQLite connection inside a transaction context.
        table: Allowlisted cache table name.
        key_col: Allowlisted primary key column name.
        key_val: Lookup key value.
        expires_at: Row expiration epoch timestamp.
        now: Current epoch timestamp.
        bump_hits_on_stale: When True, increment ``hits`` on ``SWR_SERVE_STALE``.

    Returns:
        One of ``ttl_policy.SWR_FRESH``, ``SWR_SERVE_STALE``, or ``SWR_EXPIRED``.
    """
    spec = (table, key_col)
    if spec not in _FRESH_TOUCH_SQL:
        raise ValueError(f"Unsupported cache table/key_col for classify_and_touch_row: {spec!r}")

    tier = ttl_policy.classify_expiry(expires_at, now, _engine_ttl._swr_window())
    if tier == ttl_policy.SWR_FRESH:
        conn.execute(_FRESH_TOUCH_SQL[spec], (key_val,))
        return ttl_policy.SWR_FRESH
    if tier == ttl_policy.SWR_SERVE_STALE:
        if bump_hits_on_stale:
            conn.execute(_STALE_TOUCH_SQL[spec], (key_val,))
        return ttl_policy.SWR_SERVE_STALE
    return ttl_policy.SWR_EXPIRED


def resolve_adaptive_ttl(
    conn,
    *,
    table: str,
    key_col: str,
    key_val: str,
    content_col: str,
    new_content: str | bytes | bytearray,
    base_ttl: int,
) -> int:
    """Compute effective TTL on re-store by checking if existing content matches."""
    spec = (table, key_col, content_col)
    sql = _ADAPTIVE_SELECT_SQL.get(spec)
    if sql is None:
        raise ValueError(f"Unsupported cache table/columns for resolve_adaptive_ttl: {spec!r}")

    old = conn.execute(sql, (key_val,)).fetchone()
    return _engine_ttl._next_ttl(base_ttl, old if old and old[content_col] == new_content else None)


def check_body_size_cap(
    payload: str | bytes | bytearray,
    max_bytes: int,
) -> tuple[bool, int]:
    """Return ``(is_too_large, byte_count)`` for a string or bytes payload."""
    n_bytes = (
        len(payload)
        if isinstance(payload, (bytes, bytearray))
        else len(payload.encode("utf-8", "replace"))
    )
    return n_bytes > max_bytes, n_bytes
