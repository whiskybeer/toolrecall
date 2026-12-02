"""The few cache counters ``toolrecall status`` needs, read straight from cache.db.

``telemetry.stats.get_stats`` assembles everything ``toolrecall stats`` prints
(75 queries, ~0.5 s, and it drags in the whole cache/engine import chain). The
default ``status`` summary needs one row and the per-agent table, so it reads
those directly: read-only, ~1 ms, stdlib only. ``status --details`` still uses
``get_stats``.
"""

from __future__ import annotations

import os
import sqlite3


def resolve_db(explicit: str | None = None) -> str:
    """cache.db path: explicit > ``TOOLRECALL_CACHE_DB`` > config > ``~/.toolrecall``."""
    if explicit:
        return os.path.expanduser(explicit)
    env = os.environ.get("TOOLRECALL_CACHE_DB")
    if env:
        return env
    try:
        from toolrecall.config import load_config

        return load_config().cache_db
    except Exception:  # noqa: BLE001 — a status line must not die on config
        return os.path.join(os.path.expanduser("~"), ".toolrecall", "cache.db")


def _ro(db: str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row
    return con


def agent_stats(db: str) -> list[dict]:
    """Per-agent cache counters (``agent_cache_stats`` rows); ``[]`` on any error."""
    try:
        con = _ro(db)
        try:
            return [dict(r) for r in con.execute("SELECT * FROM agent_cache_stats")]
        finally:
            con.close()
    except sqlite3.Error:
        return []


def file_cache_totals(db: str) -> dict:
    """``{"file_cache": {"hits", "misses"}}`` — the shape the summary reads.

    ``{}`` when the database or the row is missing.
    """
    try:
        con = _ro(db)
        try:
            row = con.execute(
                "SELECT hits, misses FROM cache_stats WHERE category = 'file_cache'"
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return {}
    if row is None:
        return {}
    return {"file_cache": {"hits": int(row["hits"] or 0), "misses": int(row["misses"] or 0)}}


def security_summary(db: str, days: float = 1.0) -> dict:
    """Read-only security event summary from ``db``."""
    from toolrecall.telemetry.local_metrics import security_events_summary

    return security_events_summary(days=days, db_path=db)


def mcp_health(db: str) -> dict:
    """Read-only MCP server and tool health summary from ``db``."""
    from toolrecall.telemetry.local_metrics import mcp_health_summary

    return mcp_health_summary(db_path=db)
