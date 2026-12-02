"""Local operational metrics — security events, MCP health, proxy latency, cache internals.

Layer-2 telemetry module: depends ONLY on Python stdlib, ``toolrecall.engine``,
and ``toolrecall.telemetry.usage_lane``. All writers and readers are fail-soft so
observability never breaks a cache, proxy, or MCP request.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import time
from contextlib import contextmanager
from threading import Lock
from typing import Any

from toolrecall.telemetry import usage_lane

log = logging.getLogger("toolrecall.telemetry.local_metrics")

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

_SECURITY_PRUNE_LOCK = Lock()
_LAST_SECURITY_PRUNE = 0.0
_SECURITY_PRUNE_INTERVAL = 60.0
_SECURITY_KEEP_ROWS = 10000
_SECURITY_KEEP_DAYS = 30.0
_SECURITY_TARGET_MAX_LEN = 160

_LIFECYCLE_UPSERT_SQL: dict[str, str] = {
    "cold_start": (
        "INSERT INTO mcp_server_metrics (server, tool, cold_starts, total_start_ms, updated_at)"
        " VALUES (?, '', 1, ?, ?)"
        " ON CONFLICT(server, tool) DO UPDATE SET"
        "   cold_starts = cold_starts + 1,"
        "   total_start_ms = total_start_ms + excluded.total_start_ms,"
        "   updated_at = excluded.updated_at"
    ),
    "warm_reuse": (
        "INSERT INTO mcp_server_metrics (server, tool, warm_reuses, total_start_ms, updated_at)"
        " VALUES (?, '', 1, ?, ?)"
        " ON CONFLICT(server, tool) DO UPDATE SET"
        "   warm_reuses = warm_reuses + 1,"
        "   total_start_ms = total_start_ms + excluded.total_start_ms,"
        "   updated_at = excluded.updated_at"
    ),
    "restart": (
        "INSERT INTO mcp_server_metrics (server, tool, restarts, total_start_ms, updated_at)"
        " VALUES (?, '', 1, ?, ?)"
        " ON CONFLICT(server, tool) DO UPDATE SET"
        "   restarts = restarts + 1,"
        "   total_start_ms = total_start_ms + excluded.total_start_ms,"
        "   updated_at = excluded.updated_at"
    ),
    "start_error": (
        "INSERT INTO mcp_server_metrics (server, tool, start_errors, total_start_ms, updated_at)"
        " VALUES (?, '', 1, ?, ?)"
        " ON CONFLICT(server, tool) DO UPDATE SET"
        "   start_errors = start_errors + 1,"
        "   total_start_ms = total_start_ms + excluded.total_start_ms,"
        "   updated_at = excluded.updated_at"
    ),
}


def percentile(values: list[float], p: float) -> float:
    """Compute percentile ``p`` (clamped to [0, 100]) via sorted linear interpolation."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    clamped = max(0.0, min(100.0, float(p)))
    pos = (clamped / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


@contextmanager
def _read_conn(db_path: str | None):
    """Yield a read-only SQLite connection if ``db_path`` is set, else ``_engine_db._db()``."""
    if db_path is not None:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            yield conn
        finally:
            conn.close()
    else:
        from toolrecall.engine import db as _engine_db

        with _engine_db._db() as conn:
            yield conn


def _sanitize_target(target: str) -> str:
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(target or "")).strip()
    return cleaned[:_SECURITY_TARGET_MAX_LEN]


def _empty_security_summary(days: float) -> dict[str, Any]:
    return {
        "total": 0,
        "in_window": 0,
        "window_days": float(days),
        "by_rule": {},
        "by_action": {},
        "by_agent": {},
        "recent_targets": [],
    }


def _empty_mcp_health() -> dict[str, Any]:
    return {
        "totals": {
            "calls": 0,
            "errors": 0,
            "timeouts": 0,
            "cold_starts": 0,
            "warm_reuses": 0,
            "restarts": 0,
            "start_errors": 0,
            "avg_ms": 0.0,
            "max_ms": 0.0,
            "avg_start_ms": 0.0,
        },
        "servers": {},
        "tools": [],
    }


def record_security_event(
    rule: str,
    action: str = "block",
    agent_id: str = "",
    surface: str = "",
    target: str = "",
) -> None:
    """Persist one security-gate event and lazily enforce retention. Never raises."""
    global _LAST_SECURITY_PRUNE
    try:
        from toolrecall.engine import db as _engine_db

        now = time.time()
        clean_target = _sanitize_target(target)
        with _engine_db._db() as conn:
            conn.execute(
                "INSERT INTO security_events (ts, rule, action, agent_id, surface, target)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    now,
                    str(rule or ""),
                    str(action or "block"),
                    str(agent_id or ""),
                    str(surface or ""),
                    clean_target,
                ),
            )
            should_prune = False
            with _SECURITY_PRUNE_LOCK:
                if now - _LAST_SECURITY_PRUNE >= _SECURITY_PRUNE_INTERVAL:
                    _LAST_SECURITY_PRUNE = now
                    should_prune = True
            if should_prune:
                cutoff_ts = now - _SECURITY_KEEP_DAYS * 86400.0
                conn.execute("DELETE FROM security_events WHERE ts < ?", (cutoff_ts,))
                row = conn.execute(
                    "SELECT id FROM security_events ORDER BY id DESC LIMIT 1 OFFSET ?",
                    (_SECURITY_KEEP_ROWS,),
                ).fetchone()
                if row is not None:
                    conn.execute("DELETE FROM security_events WHERE id <= ?", (int(row[0]),))
    except Exception as exc:  # noqa: BLE001 — fail-soft observability
        log.debug("record_security_event failed: %s", exc)


def security_events_summary(days: float = 1.0, db_path: str | None = None) -> dict[str, Any]:
    """Summarize security events over the trailing ``days`` window. Fail-soft."""
    empty = _empty_security_summary(days)
    try:
        cutoff = time.time() - float(days) * 86400.0
        with _read_conn(db_path) as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM security_events").fetchone()[0] or 0)
            in_window = int(
                conn.execute(
                    "SELECT COUNT(*) FROM security_events WHERE ts >= ?", (cutoff,)
                ).fetchone()[0]
                or 0
            )
            by_rule = {
                str(r[0]): int(r[1])
                for r in conn.execute(
                    "SELECT rule, COUNT(*) FROM security_events"
                    " WHERE ts >= ? GROUP BY rule ORDER BY COUNT(*) DESC, rule",
                    (cutoff,),
                ).fetchall()
            }
            by_action = {
                str(r[0]): int(r[1])
                for r in conn.execute(
                    "SELECT action, COUNT(*) FROM security_events"
                    " WHERE ts >= ? GROUP BY action ORDER BY COUNT(*) DESC, action",
                    (cutoff,),
                ).fetchall()
            }
            by_agent = {
                str(r[0]): int(r[1])
                for r in conn.execute(
                    "SELECT CASE WHEN agent_id IS NULL OR agent_id = '' THEN 'unattributed'"
                    " ELSE agent_id END AS ag, COUNT(*)"
                    " FROM security_events WHERE ts >= ? GROUP BY ag ORDER BY COUNT(*) DESC, ag",
                    (cutoff,),
                ).fetchall()
            }
            recent_rows = conn.execute(
                "SELECT rule, action, target, COUNT(*) AS cnt, MAX(ts) AS last_ts"
                " FROM security_events"
                " WHERE ts >= ? AND target IS NOT NULL AND target != ''"
                " GROUP BY rule, action, target"
                " ORDER BY cnt DESC, last_ts DESC"
                " LIMIT 8",
                (cutoff,),
            ).fetchall()
        recent_targets = [
            {
                "rule": str(r[0]),
                "action": str(r[1]),
                "target": str(r[2]),
                "count": int(r[3]),
                "last_ts": float(r[4]),
            }
            for r in recent_rows
        ]
        return {
            "total": total,
            "in_window": in_window,
            "window_days": float(days),
            "by_rule": by_rule,
            "by_action": by_action,
            "by_agent": by_agent,
            "recent_targets": recent_targets,
        }
    except Exception as exc:  # noqa: BLE001 — fail-soft reader
        log.debug("security_events_summary failed: %s", exc)
        return empty


def record_mcp_lifecycle(server: str, event: str, start_ms: float = 0.0) -> None:
    """Record one MCP server lifecycle event (``cold_start``, ``warm_reuse``, ``restart``, ``start_error``)."""
    sql = _LIFECYCLE_UPSERT_SQL.get(event)
    if sql is None or not server:
        return
    try:
        from toolrecall.engine import db as _engine_db

        srv = str(server).strip().lower()
        if not srv:
            return
        dur_ms = (
            float(start_ms)
            if event in ("cold_start", "restart") and float(start_ms or 0.0) > 0.0
            else 0.0
        )
        now = time.time()
        with _engine_db._db() as conn:
            conn.execute(sql, (srv, dur_ms, now))
    except Exception as exc:  # noqa: BLE001 — fail-soft observability
        log.debug("record_mcp_lifecycle failed: %s", exc)


def record_mcp_call(
    server: str,
    tool: str,
    duration_ms: float,
    error: bool = False,
    timeout: bool = False,
) -> None:
    """Record one MCP tool invocation's latency and error/timeout outcome. Never raises."""
    if not server:
        return
    try:
        from toolrecall.engine import db as _engine_db

        srv = str(server).strip().lower()
        if not srv:
            return
        tool_name = str(tool or "").strip()
        dur = max(0.0, float(duration_ms or 0.0))
        err_i = 1 if error else 0
        to_i = 1 if timeout else 0
        now = time.time()
        with _engine_db._db() as conn:
            conn.execute(
                "INSERT INTO mcp_server_metrics"
                " (server, tool, calls, errors, timeouts, total_ms, max_ms, updated_at)"
                " VALUES (?, ?, 1, ?, ?, ?, ?, ?)"
                " ON CONFLICT(server, tool) DO UPDATE SET"
                "   calls = calls + 1,"
                "   errors = errors + excluded.errors,"
                "   timeouts = timeouts + excluded.timeouts,"
                "   total_ms = total_ms + excluded.total_ms,"
                "   max_ms = MAX(max_ms, excluded.max_ms),"
                "   updated_at = excluded.updated_at",
                (srv, tool_name, err_i, to_i, dur, dur, now),
            )
    except Exception as exc:  # noqa: BLE001 — fail-soft observability
        log.debug("record_mcp_call failed: %s", exc)


def mcp_health_summary(db_path: str | None = None) -> dict[str, Any]:
    """Aggregate MCP lifecycle and tool-call metrics per server, per tool, and overall."""
    try:
        with _read_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT server, tool, calls, errors, timeouts,"
                " cold_starts, warm_reuses, restarts, start_errors,"
                " total_ms, max_ms, total_start_ms, updated_at"
                " FROM mcp_server_metrics"
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 — fail-soft reader
        log.debug("mcp_health_summary failed: %s", exc)
        return _empty_mcp_health()

    servers_acc: dict[str, dict[str, Any]] = {}
    tools: list[dict[str, Any]] = []
    tot_calls = 0
    tot_errors = 0
    tot_timeouts = 0
    tot_cold = 0
    tot_warm = 0
    tot_restarts = 0
    tot_start_err = 0
    tot_ms = 0.0
    tot_max_ms = 0.0
    tot_start_ms = 0.0

    for r in rows:
        srv = str(r[0])
        tool = str(r[1] or "")
        calls = int(r[2] or 0)
        errors = int(r[3] or 0)
        timeouts = int(r[4] or 0)
        cold_starts = int(r[5] or 0)
        warm_reuses = int(r[6] or 0)
        restarts = int(r[7] or 0)
        start_errors = int(r[8] or 0)
        row_total_ms = float(r[9] or 0.0)
        row_max_ms = float(r[10] or 0.0)
        row_start_ms = float(r[11] or 0.0)
        updated_at = float(r[12] or 0.0)

        acc = servers_acc.get(srv)
        if acc is None:
            acc = {
                "calls": 0,
                "errors": 0,
                "timeouts": 0,
                "cold_starts": 0,
                "warm_reuses": 0,
                "restarts": 0,
                "start_errors": 0,
                "_total_ms": 0.0,
                "max_ms": 0.0,
                "_total_start_ms": 0.0,
                "updated_at": 0.0,
            }
            servers_acc[srv] = acc

        acc["calls"] += calls
        acc["errors"] += errors
        acc["timeouts"] += timeouts
        acc["cold_starts"] += cold_starts
        acc["warm_reuses"] += warm_reuses
        acc["restarts"] += restarts
        acc["start_errors"] += start_errors
        acc["_total_ms"] += row_total_ms
        acc["max_ms"] = max(acc["max_ms"], row_max_ms)
        acc["_total_start_ms"] += row_start_ms
        acc["updated_at"] = max(acc["updated_at"], updated_at)

        tot_calls += calls
        tot_errors += errors
        tot_timeouts += timeouts
        tot_cold += cold_starts
        tot_warm += warm_reuses
        tot_restarts += restarts
        tot_start_err += start_errors
        tot_ms += row_total_ms
        tot_max_ms = max(tot_max_ms, row_max_ms)
        tot_start_ms += row_start_ms

        if tool != "":
            tools.append(
                {
                    "server": srv,
                    "tool": tool,
                    "calls": calls,
                    "errors": errors,
                    "timeouts": timeouts,
                    "avg_ms": round(row_total_ms / calls, 2) if calls > 0 else 0.0,
                    "max_ms": round(row_max_ms, 2),
                }
            )

    servers: dict[str, dict[str, Any]] = {}
    for srv, acc in sorted(servers_acc.items()):
        s_calls = acc["calls"]
        s_starts = acc["cold_starts"] + acc["restarts"]
        servers[srv] = {
            "calls": s_calls,
            "errors": acc["errors"],
            "timeouts": acc["timeouts"],
            "cold_starts": acc["cold_starts"],
            "warm_reuses": acc["warm_reuses"],
            "restarts": acc["restarts"],
            "start_errors": acc["start_errors"],
            "avg_ms": round(acc["_total_ms"] / s_calls, 2) if s_calls > 0 else 0.0,
            "max_ms": round(acc["max_ms"], 2),
            "avg_start_ms": round(acc["_total_start_ms"] / s_starts, 2) if s_starts > 0 else 0.0,
            "updated_at": acc["updated_at"],
        }

    tools.sort(key=lambda t: (-t["calls"], t["server"], t["tool"]))
    tot_starts = tot_cold + tot_restarts
    return {
        "totals": {
            "calls": tot_calls,
            "errors": tot_errors,
            "timeouts": tot_timeouts,
            "cold_starts": tot_cold,
            "warm_reuses": tot_warm,
            "restarts": tot_restarts,
            "start_errors": tot_start_err,
            "avg_ms": round(tot_ms / tot_calls, 2) if tot_calls > 0 else 0.0,
            "max_ms": round(tot_max_ms, 2),
            "avg_start_ms": round(tot_start_ms / tot_starts, 2) if tot_starts > 0 else 0.0,
        },
        "servers": servers,
        "tools": tools,
    }


def _safe_float(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    try:
        parsed = float(val)
        return parsed if math.isfinite(parsed) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _safe_int(val: Any) -> int:
    if val is None or val == "":
        return 0
    try:
        parsed = float(val)
        return int(parsed) if math.isfinite(parsed) else 0
    except (TypeError, ValueError):
        return 0


def proxy_metrics_summary(
    days: float = 1.0,
    usage_csv: str | None = None,
    rows: list[dict] | None = None,
    max_bytes: int = 16 << 20,
) -> dict[str, Any]:
    """Summarize proxy latency percentiles and upstream error/retry counts over ``days``."""
    requests = 0
    replays = 0
    measured_latency_rows = 0
    miss_durations: list[float] = []
    hit_durations: list[float] = []
    upstream_durations: list[float] = []
    ttft_values: list[float] = []
    overhead_values: list[float] = []
    error_total = 0
    retries_total = 0
    by_status: dict[str, int] = {}
    by_host: dict[str, int] = {}

    try:
        cut = time.time() - float(days) * 86400.0
        source_rows = (
            rows
            if rows is not None
            else usage_lane.iter_usage_rows_tail(
                usage_csv or usage_lane.default_usage_csv(), days, max_bytes=max_bytes
            )
        )
        for row in source_rows:
            if not isinstance(row, dict):
                continue
            ts = _safe_float(row.get("timestamp"))
            if ts < cut:
                continue

            status = str(row.get("cache_status") or "").strip().upper()
            is_hit = status == "HIT"
            if is_hit:
                replays += 1
            else:
                requests += 1

            dur = _safe_float(row.get("duration_ms"))
            if dur > 0.0:
                measured_latency_rows += 1
                if is_hit:
                    hit_durations.append(dur)
                else:
                    miss_durations.append(dur)

            up = _safe_float(row.get("upstream_ms"))
            if up > 0.0:
                upstream_durations.append(up)

            ttft = _safe_float(row.get("ttft_ms"))
            if ttft > 0.0:
                ttft_values.append(ttft)

            ovh = _safe_float(row.get("overhead_ms"))
            if ovh > 0.0:
                overhead_values.append(ovh)

            sc = _safe_int(row.get("status_code"))
            if sc >= 400:
                error_total += 1
                sc_key = str(sc)
                by_status[sc_key] = by_status.get(sc_key, 0) + 1
                host = str(row.get("target_host") or "").strip().lower()
                if host:
                    by_host[host] = by_host.get(host, 0) + 1

            ret = _safe_int(row.get("retries"))
            if ret > 0:
                retries_total += ret
    except Exception as exc:  # noqa: BLE001 — fail-soft reader
        log.debug("proxy_metrics_summary failed: %s", exc)

    return {
        "window_days": float(days),
        "requests": requests,
        "replays": replays,
        "measured_latency_rows": measured_latency_rows,
        "latency_ms": {
            "miss_p50": round(percentile(miss_durations, 50.0), 2),
            "miss_p95": round(percentile(miss_durations, 95.0), 2),
            "hit_p50": round(percentile(hit_durations, 50.0), 2),
            "hit_p95": round(percentile(hit_durations, 95.0), 2),
            "upstream_p50": round(percentile(upstream_durations, 50.0), 2),
            "upstream_p95": round(percentile(upstream_durations, 95.0), 2),
            "ttft_p50": round(percentile(ttft_values, 50.0), 2),
            "ttft_p95": round(percentile(ttft_values, 95.0), 2),
            "overhead_p50": round(percentile(overhead_values, 50.0), 2),
            "overhead_p95": round(percentile(overhead_values, 95.0), 2),
        },
        "upstream_errors": {
            "total": error_total,
            "retries": retries_total,
            "by_status": by_status,
            "by_host": by_host,
        },
    }


def cache_internals_snapshot() -> dict[str, Any]:
    """Return a fail-soft snapshot of LRU, SWR, and DB lock internals."""
    try:
        from toolrecall.engine import db as _engine_db
        from toolrecall.engine import lru as _engine_lru
        from toolrecall.engine import pipeline as _engine_pipeline

        return {
            "available": True,
            "lru": _engine_lru._file_cache.stats(),
            "swr": _engine_pipeline.swr_stats(),
            "db_lock": _engine_db.db_lock_stats(),
        }
    except Exception as exc:  # noqa: BLE001 — fail-soft snapshot
        log.debug("cache_internals_snapshot failed: %s", exc)
        return {
            "available": False,
            "lru": {},
            "swr": {},
            "db_lock": {},
        }
