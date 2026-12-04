"""UI tests for local operational metrics in summary, status, stats, and top."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import sys
import time
from contextlib import redirect_stdout
from datetime import datetime, timezone

from toolrecall import tui_top
from toolrecall.cli import stats as cli_stats
from toolrecall.telemetry import local_metrics, usage_lane
from toolrecall.telemetry.summary import _fmt_ms, summary_lines

BANNED_WORDS = ("subscription", "quota", "wave", "lane", "calibration", "eq-work", "chars")


def _seed_full_db(db_path: str) -> None:
    """Create a hermetic SQLite DB with core + operational metrics tables."""
    now = time.time()
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE cache_stats (
            category TEXT PRIMARY KEY,
            hits INTEGER DEFAULT 0,
            misses INTEGER DEFAULT 0,
            tokens_read_from_disk INTEGER DEFAULT 0,
            io_tokens_saved INTEGER DEFAULT 0,
            tokens_saved_to_llm INTEGER DEFAULT 0,
            updated_at REAL DEFAULT 0
        );
        CREATE TABLE agent_cache_stats (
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
        CREATE TABLE access_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            path TEXT,
            hit INTEGER NOT NULL,
            tokens INTEGER DEFAULT 0,
            cached_at REAL NOT NULL,
            agent_id TEXT
        );
        CREATE TABLE security_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            rule TEXT NOT NULL,
            action TEXT NOT NULL DEFAULT 'block',
            agent_id TEXT DEFAULT '',
            surface TEXT DEFAULT '',
            target TEXT DEFAULT ''
        );
        CREATE TABLE mcp_server_metrics (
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
    )
    con.execute(
        "INSERT INTO cache_stats VALUES ('file_cache', 120, 30, 0, 5000, 200, ?)",
        (now - 10,),
    )
    con.execute(
        "INSERT INTO access_log (category, path, hit, tokens, cached_at)"
        " VALUES ('file_cache', '/tmp/a.py', 1, 100, ?)",
        (now - 5,),
    )
    for rule, action, target in (
        ("sensitive_file", "block", "/home/u/.ssh/id_rsa"),
        ("sensitive_file", "block", "/home/u/.env"),
        ("sensitive_file", "block", "/home/u/.aws/credentials"),
        ("path_not_allowed", "block", "/etc/shadow"),
    ):
        con.execute(
            "INSERT INTO security_events (ts, rule, action, agent_id, surface, target)"
            " VALUES (?, ?, ?, 'claude-code', 'file_read', ?)",
            (now - 30, rule, action, target),
        )
    con.execute(
        "INSERT INTO mcp_server_metrics"
        " (server, tool, calls, errors, timeouts, cold_starts, warm_reuses, restarts,"
        "  start_errors, total_ms, max_ms, total_start_ms, updated_at)"
        " VALUES ('github', '', 0, 0, 0, 2, 18, 1, 0, 0, 0, 450.0, ?)",
        (now - 15,),
    )
    con.execute(
        "INSERT INTO mcp_server_metrics"
        " (server, tool, calls, errors, timeouts, cold_starts, warm_reuses, restarts,"
        "  start_errors, total_ms, max_ms, total_start_ms, updated_at)"
        " VALUES ('github', 'get_issue', 20, 1, 0, 0, 0, 0, 0, 1800.0, 240.0, 0, ?)",
        (now - 15,),
    )
    con.commit()
    con.close()


def _write_usage_csv(csv_path, *, include_v6: bool = True) -> None:
    """Write a hermetic proxy_usage.csv using the real usage_lane column layout."""
    now = time.time()
    day_start = (
        datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )
    ts_base = max(day_start + 60.0, now - 120.0)
    fieldnames = (
        list(usage_lane.USAGE_LOG_COLUMNS)
        if include_v6
        else list(usage_lane.USAGE_LOG_COLUMNS[:-6])
    )
    rows = [
        {
            "timestamp": f"{ts_base:.3f}",
            "agent_id": "claude-code",
            "target_host": "api.anthropic.com",
            "model": "claude-sonnet",
            "session": "s1",
            "cache_status": "MISS",
            "prompt_tokens": "1000",
            "completion_tokens": "120",
            "cost_usd": "0.02",
            "dedup_tokens": "50",
            **(
                {
                    "duration_ms": "420.0",
                    "upstream_ms": "410.0",
                    "ttft_ms": "150.0",
                    "overhead_ms": "4.2",
                    "status_code": "200",
                    "retries": "0",
                }
                if include_v6
                else {}
            ),
        },
        {
            "timestamp": f"{ts_base + 5:.3f}",
            "agent_id": "claude-code",
            "target_host": "api.anthropic.com",
            "model": "claude-sonnet",
            "session": "s1",
            "cache_status": "MISS",
            "prompt_tokens": "500",
            "completion_tokens": "0",
            "cost_usd": "0.0",
            "dedup_tokens": "0",
            **(
                {
                    "duration_ms": "1500.0",
                    "upstream_ms": "1490.0",
                    "ttft_ms": "0",
                    "overhead_ms": "6.5",
                    "status_code": "429",
                    "retries": "2",
                }
                if include_v6
                else {}
            ),
        },
        {
            "timestamp": f"{ts_base + 10:.3f}",
            "agent_id": "claude-code",
            "target_host": "api.anthropic.com",
            "model": "claude-sonnet",
            "session": "s1",
            "cache_status": "HIT",
            "prompt_tokens": "1000",
            "completion_tokens": "120",
            "cost_usd": "0.02",
            "dedup_tokens": "0",
            **(
                {
                    "duration_ms": "3.4",
                    "upstream_ms": "0",
                    "ttft_ms": "0",
                    "overhead_ms": "1.2",
                    "status_code": "200",
                    "retries": "0",
                }
                if include_v6
                else {}
            ),
        },
    ]
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, restval="")
        w.writeheader()
        w.writerows(rows)


def test_fmt_ms_formatting():
    assert _fmt_ms(3.44) == "3.4ms"
    assert _fmt_ms(9.9) == "9.9ms"
    assert _fmt_ms(42.3) == "42ms"
    assert _fmt_ms(999.0) == "999ms"
    assert _fmt_ms(1500.0) == "1.5s"


def test_summary_lines_operational_metrics_and_compatibility():
    base_prov = {
        "provider": "anthropic",
        "label": "Anthropic",
        "hosts": ["api.anthropic.com"],
        "requests": 10,
        "replayed": 1,
        "billed": 0.0,
        "sessions": 1,
        "removed": 0,
        "waves_measured": 0,
        "peak_prompt": 0,
        "counterfactual_peak": 0,
        "list_price_saved_usd": None,
    }
    base_agents = [{"agent": "claude-code", "providers": [dict(base_prov)], "reads": None}]
    base_stats = {"file_cache": {"hits": 10, "misses": 5}}

    plain = summary_lines(base_stats, base_agents, daemon_live=True)
    zero_health = summary_lines(
        base_stats,
        base_agents,
        daemon_live=True,
        health={
            "security": {"in_window": 0, "by_rule": {}},
            "mcp": {"totals": {"calls": 0, "restarts": 0, "errors": 0}},
        },
    )
    assert plain == zero_health
    assert plain[2].startswith("WHAT TOOLRECALL DID FOR YOU")

    rich_prov = dict(
        base_prov,
        latency_p50_ms=420.0,
        latency_p95_ms=1500.0,
        ttft_p50_ms=150.0,
        overhead_p50_ms=4.2,
        hit_p50_ms=3.4,
        upstream_errors=3,
        upstream_retries=2,
        upstream_errors_by_status={"429": 2, "503": 1},
    )
    rich_agents = [{"agent": "claude-code", "providers": [rich_prov], "reads": None}]
    rich_lines = summary_lines(
        base_stats,
        rich_agents,
        daemon_live=True,
        health={
            "security": {
                "in_window": 4,
                "by_rule": {"sensitive_file": 3, "path_not_allowed": 1},
            },
            "mcp": {
                "totals": {
                    "calls": 20,
                    "avg_ms": 90.0,
                    "warm_reuses": 18,
                    "cold_starts": 2,
                    "restarts": 1,
                    "errors": 1,
                }
            },
        },
    )
    assert rich_lines[2].startswith("WHAT TOOLRECALL DID FOR YOU")
    rendered = "\n".join(rich_lines)
    assert "Response time" in rendered
    assert "median 420ms · p95 1.5s" in rendered
    assert "first token 150ms" in rendered
    assert "proxy overhead 4.2ms" in rendered
    assert "cache replay 3.4ms" in rendered
    assert "Upstream errors" in rendered
    assert "3 (2× 429, 1× 503) · 2 retries" in rendered
    assert "Security gate: 4 blocked in window (sensitive_file: 3, path_not_allowed: 1)" in rendered
    assert "MCP servers: 20 calls (avg 90ms) · 18 warm / 2 cold · 1 restarts · 1 errors" in rendered
    lowered = rendered.lower()
    for word in BANNED_WORDS:
        assert word not in lowered


def test_cache_internals_snapshot_ipc_and_fallback(monkeypatch):
    class _FakeClient:
        def __init__(self, path):
            self.path = path

        def send(self, payload, timeout=2.0):
            assert payload == {"cmd": "cache_internals"}
            return {
                "result": {
                    "available": True,
                    "lru": {"memory_mb": 1.25, "max_mb": 50.0, "utilization_pct": 2.5},
                    "swr": {"fresh": 4, "serve_stale": 1, "expired": 0},
                    "db_lock": {"acquires": 12, "contended": 1, "max_wait_ms": 2.4},
                }
            }

    monkeypatch.setattr("toolrecall.transport.TransportClient", _FakeClient)
    snap = cli_stats._cache_internals_snapshot()
    assert snap["available"] is True
    assert snap["lru"]["memory_mb"] == 1.25
    assert snap["swr"]["fresh"] == 4

    class _DownClient:
        def __init__(self, path):
            pass

        def send(self, payload, timeout=2.0):
            raise ConnectionRefusedError("no daemon")

    monkeypatch.setattr("toolrecall.transport.TransportClient", _DownClient)
    down = cli_stats._cache_internals_snapshot()
    assert down["available"] is False
    assert "no daemon" in down["reason"]


def test_cmd_status_default_and_details(tmp_path, monkeypatch):
    db_path = str(tmp_path / "cache.db")
    csv_path = tmp_path / "proxy_usage.csv"
    _seed_full_db(db_path)
    _write_usage_csv(csv_path, include_v6=True)

    monkeypatch.setenv("TOOLRECALL_CACHE_DB", db_path)
    monkeypatch.setattr("toolrecall.telemetry.usage_lane.default_usage_csv", lambda: str(csv_path))
    monkeypatch.setattr("toolrecall.telemetry.agent_activity.collect", lambda *a, **k: [])
    monkeypatch.setattr(cli_stats, "_daemon_running", lambda: True)
    monkeypatch.setattr(
        cli_stats,
        "_cache_internals_snapshot",
        lambda: {
            "available": True,
            "lru": {
                "memory_mb": 2.5,
                "max_mb": 64.0,
                "utilization_pct": 3.9,
                "evictions": 1,
                "ram_hits": 15,
                "ram_misses": 3,
            },
            "swr": {"fresh": 10, "serve_stale": 2, "expired": 1},
            "db_lock": {"acquires": 40, "contended": 2, "max_wait_ms": 3.1},
        },
    )
    monkeypatch.setattr(
        "toolrecall.cache.get_stats",
        lambda: {
            "file_cache": {"hits": 120, "misses": 30, "hit_rate": "80.0%"},
        },
    )
    monkeypatch.setattr("toolrecall.cache.get_agent_stats", lambda: [])

    monkeypatch.setattr(sys, "argv", ["toolrecall", "status"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli_stats.cmd_status()
    out_default = buf.getvalue()
    assert (
        "Security gate: 4 blocked in window (sensitive_file: 3, path_not_allowed: 1)" in out_default
    )
    assert (
        "MCP servers: 20 calls (avg 90ms) · 18 warm / 2 cold · 1 restarts · 1 errors" in out_default
    )

    monkeypatch.setattr(sys, "argv", ["toolrecall", "status", "--details"])
    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        cli_stats.cmd_status()
    out_details = buf2.getvalue()
    assert "proxy latency & errors" in out_details
    assert "429" in out_details and "retries=2" in out_details
    assert "security & egress" in out_details
    assert "by_rule:" in out_details and "by_action:" in out_details
    assert "mcp multiplexer" in out_details
    assert "github" in out_details
    assert "cache internals" in out_details
    assert "2.50 / 64.00 MB" in out_details
    assert "fresh=10  stale=2  expired=1" in out_details


def test_cmd_stats_json_includes_operational_metrics(tmp_path, monkeypatch):
    db_path = str(tmp_path / "cache.db")
    csv_path = tmp_path / "proxy_usage.csv"
    _seed_full_db(db_path)
    _write_usage_csv(csv_path, include_v6=True)

    monkeypatch.setenv("TOOLRECALL_CACHE_DB", db_path)
    monkeypatch.setattr("toolrecall.telemetry.usage_lane.default_usage_csv", lambda: str(csv_path))
    monkeypatch.setattr("toolrecall.transport.DEFAULT_PATH", str(tmp_path / "none.sock"))
    monkeypatch.setattr(
        "toolrecall.cache.get_stats",
        lambda: {
            "file_cache": {"hits": 1, "misses": 0},
            "security_events": local_metrics.security_events_summary(days=1.0, db_path=db_path),
            "mcp_health": local_metrics.mcp_health_summary(db_path=db_path),
        },
    )
    monkeypatch.setattr(
        cli_stats,
        "_cache_internals_snapshot",
        lambda: {
            "available": True,
            "lru": {"memory_mb": 1.0, "max_mb": 50.0},
            "swr": {"fresh": 5, "serve_stale": 0, "expired": 0},
            "db_lock": {"acquires": 8, "contended": 0, "max_wait_ms": 0.5},
        },
    )
    monkeypatch.setattr(sys, "argv", ["toolrecall", "stats"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli_stats.cmd_stats()
    data = json.loads(buf.getvalue())
    assert data["proxy_metrics"]["measured_latency_rows"] == 3
    assert data["proxy_metrics"]["upstream_errors"]["total"] == 1
    assert data["proxy_metrics"]["upstream_errors"]["retries"] == 2
    assert data["security_events"]["in_window"] == 4
    assert data["mcp_health"]["totals"]["calls"] == 20
    assert data["cache_internals"]["available"] is True
    assert data["cache_internals"]["lru"]["memory_mb"] == 1.0


def test_tui_top_money_today_and_sqlite_and_render_plain(tmp_path, monkeypatch):
    db_path = str(tmp_path / "cache.db")
    csv_v6 = tmp_path / "usage_v6.csv"
    csv_v4 = tmp_path / "usage_v4.csv"
    _seed_full_db(db_path)
    _write_usage_csv(csv_v6, include_v6=True)
    _write_usage_csv(csv_v4, include_v6=False)

    m_v6 = tui_top.money_today(str(csv_v6))
    assert m_v6 is not None
    assert m_v6["requests"] == 3
    assert m_v6["replays"] == 1
    assert m_v6["miss_p50_ms"] == 960.0
    assert m_v6["miss_p95_ms"] == 1446.0
    assert m_v6["hit_p50_ms"] == 3.4
    assert m_v6["ttft_p50_ms"] == 150.0
    assert m_v6["overhead_p50_ms"] == 4.2
    assert m_v6["upstream_errors"] == 1
    assert m_v6["upstream_retries"] == 2
    assert m_v6["upstream_errors_by_status"] == {"429": 1}

    m_v4 = tui_top.money_today(str(csv_v4))
    assert m_v4 is not None
    assert m_v4["miss_p50_ms"] == 0.0
    assert m_v4["upstream_errors"] == 0

    monkeypatch.setattr(tui_top, "DEFAULT_PATH", str(tmp_path / "none.sock"))
    monkeypatch.setattr(tui_top, "stats_via_daemon", lambda: None)
    monkeypatch.setattr(
        tui_top, "agents_snapshot", lambda db, period="day", block=False: ([], None)
    )
    monkeypatch.setattr(tui_top, "money_today", lambda usage_csv=None: m_v6)

    sq = tui_top.stats_via_sqlite(db_path)
    assert sq is not None
    assert sq["security_events"]["in_window"] == 4
    assert sq["mcp_health"]["totals"]["calls"] == 20

    snap = tui_top.snapshot_factory(db_path)
    assert snap["health"]["security"]["in_window"] == 4
    assert snap["health"]["mcp"]["totals"]["calls"] == 20
    snap["stats"]["cache_internals"] = {
        "available": True,
        "lru": {"memory_mb": 3.2, "max_mb": 64.0, "evictions": 2},
        "swr": {"fresh": 8, "serve_stale": 1},
        "db_lock": {"acquires": 15, "contended": 1, "max_wait_ms": 1.8},
    }

    plain = tui_top.render_plain(snap)
    assert "Security gate: 4 blocked in window" in plain
    assert "MCP servers: 20 calls" in plain
    assert "proxy latency & errors [today]:" in plain
    assert "upstream errors 1 (1× 429)  retries 2" in plain
    assert "security gate & egress [24h]:" in plain
    assert "mcp multiplexer:" in plain
    assert "cache internals:" in plain
    assert "lru 3.20/64.00 MB (evictions 2)" in plain
