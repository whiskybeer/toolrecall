# Copyright (c) 2026 Robin Schultka
# SPDX-License-Identifier: MIT
# Source: https://github.com/whiskybeer/toolrecall
"""Per-tool attribution of request-dedup savings.

The forward proxy records one ``dedup_tokens`` figure per billed request (the
usage CSV). That answers "how much did dedup remove" but not "from WHICH tool's
output" — so a question like "does skills_list get stubbed?" had no answer.
This module keeps a cumulative per-tool ledger next to the cache stats.

Same estimator as the usage CSV (chars // 4), so the per-tool sums reconcile
with ``dedup_tokens`` instead of being a second, incompatible number.

**Agent dimension.** The ledger is keyed ``(tool, agent_id)``: one daemon can
serve several agents at once, and without the second key a Hermes stub and an
Antigravity stub of the same tool land in one row — which makes a per-agent
savings claim unverifiable. ``agent_id`` is stats-only metadata exactly as in
``agent_cache_stats``: never part of a cache key, and ``''`` means "unknown
caller" (legacy rows, or traffic that sent neither the header nor
``TOOLRECALL_AGENT_ID``).

The table is created lazily here rather than in ``cache.SCHEMA``: it is written
only by the proxy, only when a request actually had something stubbed (a small
fraction of requests), and keeping it self-contained means it can never block
the main schema migration.

Never raises. A ledger write that fails is logged, not swallowed — "the counter
is broken" and "nothing was stubbed" must not look the same.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List

log = logging.getLogger("toolrecall.dedup_stats")

_TABLE_NAME = "dedup_by_tool"

_TABLE = """
CREATE TABLE IF NOT EXISTS dedup_by_tool (
    tool        TEXT NOT NULL,
    agent_id    TEXT NOT NULL DEFAULT '',
    blocks      INTEGER NOT NULL DEFAULT 0,
    chars_saved INTEGER NOT NULL DEFAULT 0,
    requests    INTEGER NOT NULL DEFAULT 0,
    first_at    REAL,
    last_at     REAL,
    PRIMARY KEY (tool, agent_id)
)
"""

# Pre-agent schema was PRIMARY KEY (tool). SQLite cannot add a column to a
# primary key, so the upgrade is a rebuild. Legacy rows are kept as agent_id ''
# rather than credited to whoever happens to be running at migration time.
_LEGACY_REBUILD = (
    "CREATE TABLE dedup_by_tool_migrate ("
    " tool TEXT NOT NULL,"
    " agent_id TEXT NOT NULL DEFAULT '',"
    " blocks INTEGER NOT NULL DEFAULT 0,"
    " chars_saved INTEGER NOT NULL DEFAULT 0,"
    " requests INTEGER NOT NULL DEFAULT 0,"
    " first_at REAL,"
    " last_at REAL,"
    " PRIMARY KEY (tool, agent_id))",
    "INSERT INTO dedup_by_tool_migrate"
    " (tool, agent_id, blocks, chars_saved, requests, first_at, last_at)"
    " SELECT tool, '', blocks, chars_saved, requests, first_at, last_at"
    " FROM dedup_by_tool",
    "DROP TABLE dedup_by_tool",
    "ALTER TABLE dedup_by_tool_migrate RENAME TO dedup_by_tool",
)

_MAX_AGENT_LEN = 128


def _norm_agent(agent_id: Any) -> str:
    """Free-form identity, trimmed and bounded. Never raises on junk input."""
    if agent_id is None:
        return ""
    try:
        return str(agent_id).strip()[:_MAX_AGENT_LEN]
    except Exception:
        return ""


def _ensure_schema(conn) -> None:
    """Create the ledger, upgrading a legacy single-key table in place."""
    conn.execute(_TABLE)
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({_TABLE_NAME})")}
    if "agent_id" in cols:
        return
    log.info("dedup_by_tool: upgrading legacy per-tool ledger to (tool, agent_id)")
    for stmt in _LEGACY_REBUILD:
        conn.execute(stmt)


def record(by_tool: Dict[str, Dict[str, int]], agent_id: str = "") -> None:
    """Add one request's per-tool dedup savings to the ledger."""
    if not by_tool:
        return
    who = _norm_agent(agent_id)
    try:
        from toolrecall._db import _db

        now = time.time()
        with _db() as conn:
            _ensure_schema(conn)
            for tool, slot in by_tool.items():
                conn.execute(
                    "INSERT INTO dedup_by_tool"
                    " (tool, agent_id, blocks, chars_saved, requests, first_at, last_at)"
                    " VALUES (?, ?, ?, ?, 1, ?, ?)"
                    " ON CONFLICT(tool, agent_id) DO UPDATE SET"
                    "   blocks = blocks + excluded.blocks,"
                    "   chars_saved = chars_saved + excluded.chars_saved,"
                    "   requests = requests + 1,"
                    "   last_at = excluded.last_at",
                    (
                        str(tool),
                        who,
                        int(slot.get("blocks", 0)),
                        int(slot.get("chars_saved", 0)),
                        now,
                        now,
                    ),
                )
    except Exception as e:
        log.warning("dedup_by_tool ledger write failed: %s", e)


def per_tool(agent_id: str | None = None) -> List[Dict[str, Any]]:
    """Ledger rows, largest saving first. ``tokens_saved`` = chars // 4.

    Without ``agent_id`` the rows are summed *across* agents, so the totals
    still reconcile with the usage CSV's request-level ``dedup_tokens`` — which
    has no agent dimension either. Pass ``agent_id`` to isolate one agent, or
    use :func:`per_agent` for the full breakdown.
    """
    try:
        from toolrecall._db import _db

        who = None if agent_id is None else _norm_agent(agent_id)
        with _db() as conn:
            _ensure_schema(conn)
            if who is None:
                rows = conn.execute(
                    "SELECT tool, SUM(blocks), SUM(chars_saved), SUM(requests),"
                    "       MIN(first_at), MAX(last_at)"
                    " FROM dedup_by_tool GROUP BY tool ORDER BY SUM(chars_saved) DESC, tool"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT tool, blocks, chars_saved, requests, first_at, last_at"
                    " FROM dedup_by_tool WHERE agent_id = ?"
                    " ORDER BY chars_saved DESC, tool",
                    (who,),
                ).fetchall()
    except Exception as e:
        log.warning("dedup_by_tool ledger read failed: %s", e)
        return []
    return [_row(who, r) for r in rows]


def per_agent(agent_id: str | None = None) -> List[Dict[str, Any]]:
    """Rows grouped by (agent_id, tool) — the attributable view.

    ``agent_id == ''`` means the caller sent no identity (legacy rows, or a
    harness that sets neither the header nor ``TOOLRECALL_AGENT_ID``).
    """
    try:
        from toolrecall._db import _db

        who = None if agent_id is None else _norm_agent(agent_id)
        with _db() as conn:
            _ensure_schema(conn)
            if who is None:
                rows = conn.execute(
                    "SELECT agent_id, tool, blocks, chars_saved, requests, first_at, last_at"
                    " FROM dedup_by_tool ORDER BY chars_saved DESC, agent_id, tool"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT agent_id, tool, blocks, chars_saved, requests, first_at, last_at"
                    " FROM dedup_by_tool WHERE agent_id = ?"
                    " ORDER BY chars_saved DESC, tool",
                    (who,),
                ).fetchall()
    except Exception as e:
        log.warning("dedup_by_tool ledger read failed: %s", e)
        return []
    return [_row(r[0], r[1:]) for r in rows]


def agents() -> List[Dict[str, Any]]:
    """Per-agent totals, largest saving first (for ``dedup-stats --by-agent``)."""
    try:
        from toolrecall._db import _db

        with _db() as conn:
            _ensure_schema(conn)
            rows = conn.execute(
                "SELECT agent_id, SUM(blocks), SUM(chars_saved), SUM(chars_saved / 4),"
                "       SUM(requests), MIN(first_at), MAX(last_at)"
                " FROM dedup_by_tool GROUP BY agent_id ORDER BY SUM(chars_saved) DESC, agent_id"
            ).fetchall()
    except Exception as e:
        log.warning("dedup_by_tool ledger read failed: %s", e)
        return []
    # No tool column here — per-agent totals only, so this shapes its own rows.
    # tokens is SUM(chars/4), i.e. the same per-row rounding the per-tool rows
    # use, so an agent's total always equals the sum of the rows shown under it
    # (chars//4 on the aggregate differs by up to one token per row).
    return [
        {
            "agent_id": r[0],
            "blocks": int(r[1] or 0),
            "chars_saved": int(r[2] or 0),
            "tokens_saved": int(r[3] or 0),
            "requests": int(r[4] or 0),
            "first_at": r[5],
            "last_at": r[6],
        }
        for r in rows
    ]


def _row(agent_id: str | None, r) -> Dict[str, Any]:
    """Shared row shaper. Every caller passes (tool, blocks, chars, reqs, first, last)."""
    tool, blocks, chars, reqs, first, last = r
    return {
        "tool": tool,
        "agent_id": agent_id,
        "blocks": int(blocks or 0),
        "chars_saved": int(chars or 0),
        "tokens_saved": int(chars or 0) // 4,
        "requests": int(reqs or 0),
        "first_at": first,
        "last_at": last,
    }
