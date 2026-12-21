"""Regression tests for Commit 2: access_log.source, provenance, fit, and unified telemetry."""

from __future__ import annotations

import csv
import json
import sqlite3
import time

from toolrecall import _db, cache, provenance, trend
from toolrecall.cli import fit
from toolrecall.telemetry import agent_activity, lane_savings, stats as tstats, summary, usage_lane


def _write_usage_csv(path, rows):
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(usage_lane.USAGE_LOG_COLUMNS)
        w.writerows(rows)


def _usage_row(
    ts,
    *,
    status="STREAM",
    host="api.anthropic.com",
    path="/v1/messages",
    pt=1000,
    ct=50,
    crt=0,
    cwt=0,
    cost=0.0,
    dedup=0,
    agent="claude-code",
    model="claude-sonnet-4-5",
    session="s1",
):
    return [
        ts,
        status,
        host,
        path,
        "h",
        pt,
        ct,
        crt,
        cwt,
        cost,
        dedup,
        0.0,
        "p",
        0,
        agent,
        model,
        session,
    ]


def test_access_log_source_migration_and_plumbing(tmp_path, monkeypatch):
    db_file = tmp_path / "legacy.db"
    con = sqlite3.connect(db_file)
    con.execute(
        "CREATE TABLE access_log (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL, "
        "path TEXT, hit INTEGER NOT NULL, tokens INTEGER DEFAULT 0, cached_at REAL NOT NULL, "
        "client TEXT DEFAULT '', agent_id TEXT DEFAULT NULL)"
    )
    con.commit()
    con.close()

    monkeypatch.setenv("TOOLRECALL_CACHE_DB", str(db_file))
    with _db._db_lock:
        if _db._db_real is not None:
            _db._db_real.close()
            _db._db_real = None
    _db._cached_config = None
    cache._init()

    with _db._db() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(access_log)")}
        assert "source" in cols

    f = tmp_path / "work.py"
    f.write_text("print('hi')\n" * 20)
    cache.cached_read(str(f), source="shim")
    cache.cached_read(str(f), source="agent_tool")
    tstats.record_local_hits([{"path": str(f), "tokens": 42, "source": "agent_tool"}])

    with _db._db() as conn:
        sources = [
            r[0]
            for r in conn.execute(
                "SELECT source FROM access_log WHERE path = ? ORDER BY id ASC", (str(f),)
            )
        ]
    assert sources == ["shim", "agent_tool", "agent_tool"]


def test_expanded_provenance_blocks_harnesses_and_keeps_repo_config():
    for path in (
        "/home/u/.claude/projects/x.jsonl",
        "/home/u/.codex/sessions/rollout.jsonl",
        "/home/u/.cursor/rules/style.mdc",
        "/home/u/.gemini/antigravity-cli/brain/id/note.md",
        "/workspace/bench/tr-arms/arm1/log.txt",
    ):
        assert provenance.classify(path) == provenance.NON_CONTEXT
        assert lane_savings._provenance(path) == "infra"

    assert provenance.classify("/home/user/toolrecall/toolrecall/config.toml") == provenance.CONTEXT


def test_anthropic_lane_isolation_wave_consume_and_compaction_reset(tmp_path):
    now = time.time()
    csv_path = tmp_path / "proxy_usage.csv"
    dec_path = tmp_path / "working_set_decisions.jsonl"

    rows = [
        # Session A: grows then drops via wave 1 & wave 2, plus a HIT that must NOT bill cost/dedup
        _usage_row(now - 500, pt=100_000, cost=1.0, dedup=200, session="A"),
        _usage_row(
            now - 460, status="HIT", pt=100_000, cost=99.0, crt=80_000, dedup=9000, session="A"
        ),
        _usage_row(now - 400, pt=70_000, cost=0.5, session="A"),
        _usage_row(now - 300, pt=90_000, cost=0.6, session="A"),
        _usage_row(now - 200, pt=60_000, cost=0.4, session="A"),
        # Session A natural harness compaction (>35% drop with no wave): resets counterfactual carry
        _usage_row(now - 100, pt=20_000, cost=0.1, session="A"),
        # Session B interleaved: small prompt, never inherits A's evicted carry
        _usage_row(now - 350, pt=50_000, cost=0.2, session="B"),
        _usage_row(now - 250, pt=65_000, cost=0.2, session="B"),
    ]
    _write_usage_csv(csv_path, rows)

    decs = [
        # Aged-out wave belonging to session A (excluded from window waves & waves_measured, counted in headroom)
        {
            "ts": now - 3 * 86400,
            "allowed": True,
            "provider": "anthropic",
            "saved_tokens": 10_000,
            "session": "A",
        },
        {
            "type": "wave_measured",
            "ts": now - 3 * 86400 + 2,
            "session": "A",
            "measured_drop": 12_000,
            "measured_tail": 2_000,
        },
        # Two closely-spaced in-window waves in session A: each consumes nearest wave_measured once
        {
            "ts": now - 450,
            "allowed": True,
            "provider": "anthropic",
            "saved_tokens": 20_000,
            "session": "A",
        },
        {
            "ts": now - 250,
            "allowed": True,
            "provider": "anthropic",
            "saved_tokens": 25_000,
            "session": "A",
        },
        {
            "type": "wave_measured",
            "ts": now - 448,
            "session": "A",
            "measured_drop": 30_000,
            "measured_tail": 5_000,
        },
        {
            "type": "wave_measured",
            "ts": now - 248,
            "session": "A",
            "measured_drop": 35_000,
            "measured_tail": 6_000,
        },
    ]
    dec_path.write_text("\n".join(json.dumps(d) for d in decs) + "\n")

    lane = usage_lane.anthropic_lane(
        1.0, usage_csv=str(csv_path), decisions_path=str(dec_path), measured_only=True
    )
    assert lane["replays"] == 1
    assert lane["replay_tokens"] == 100_000
    assert lane["dedup"] == 200  # HIT's 9000 ignored
    assert lane["cache_read"] == 0  # HIT's 80k ignored
    assert round(lane["cost_usd"], 2) == 3.00  # HIT's $99 ignored
    assert lane["waves"] == 2
    assert lane["waves_measured"] == 2  # aged-out wave not counted in waves_measured
    assert lane["evicted"] == 65_000  # 30k + 35k matched distinctly
    # Peak observed is 100k; at t=-200 A has prompt 60k + carry (12k + 30k + 35k) = 137k; after compaction cum resets
    assert lane["counterfactual_peak"] == 137_000


def test_unified_mechanisms_and_source_filtering(tmp_path):
    now = time.time()
    csv_path = tmp_path / "proxy_usage.csv"
    dec_path = tmp_path / "working_set_decisions.jsonl"
    db_path = tmp_path / "cache.db"

    _write_usage_csv(
        csv_path,
        [
            _usage_row(
                now - 120,
                host="openrouter.ai",
                path="/v1/chat/completions",
                pt=40_000,
                crt=30_000,
                ct=200,
                cost=0.05,
                dedup=1_500,
                agent="hermes",
                session="h1",
            ),
            _usage_row(
                now - 60,
                status="HIT",
                host="openrouter.ai",
                path="/v1/chat/completions",
                pt=12_000,
                cost=0.05,
                agent="hermes",
                session="h1",
            ),
        ],
    )
    dec_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": now - 90,
                        "allowed": True,
                        "provider": "openai",
                        "saved_tokens": 5_000,
                        "session": "h1",
                    }
                ),
                json.dumps(
                    {
                        "type": "wave_measured",
                        "ts": now - 88,
                        "session": "h1",
                        "measured_drop": 8_000,
                        "measured_tail": 1_000,
                    }
                ),
            ]
        )
        + "\n"
    )

    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE access_log (id INTEGER PRIMARY KEY, category TEXT, path TEXT, "
        "hit INT, tokens INT, cached_at REAL, client TEXT, agent_id TEXT, source TEXT)"
    )
    con.executemany(
        "INSERT INTO access_log (category, path, hit, tokens, cached_at, client, source) VALUES (?,?,?,?,?,?,?)",
        [
            ("mcp_dedup", "/workspace/app.py", 1, 2_000, now - 150, "", "agent_tool"),
            (
                "mcp_dedup",
                "/workspace/lib.py",
                1,
                9_000,
                now - 140,
                "",
                "shim",
            ),  # excluded by source
            (
                "mcp_dedup",
                "/home/u/.claude/settings.json",
                1,
                7_000,
                now - 130,
                "",
                "agent_tool",
            ),  # excluded by provenance
            ("incremental_reads", "/workspace/app.log", 1, 3_000, now - 120, "", "agent_tool"),
            # Ledger repeats for fit test: 10s apart for /workspace/app.py, plus shim noise
            ("file_cache", "/workspace/app.py", 1, 4_000, now - 200, "", "agent_tool"),
            ("file_cache", "/workspace/app.py", 1, 4_000, now - 180, "", "agent_tool"),
            ("file_cache", "/workspace/shimmed.py", 1, 9_000, now - 200, "", "shim"),
            ("file_cache", "/workspace/shimmed.py", 1, 9_000, now - 180, "", "shim"),
        ],
    )
    con.commit()
    con.close()

    mech = usage_lane.summarize_mechanisms(
        1.0,
        usage_csv=str(csv_path),
        decisions_path=str(dec_path),
        db_path=str(db_path),
        measured_only=True,
    )
    assert mech["working_set"]["tokens"] == 8_000
    assert mech["proxy_dedup"]["tokens"] == 1_500
    assert mech["agent_stubs"]["mcp_dedup_tokens"] == 2_000
    assert mech["agent_stubs"]["delta_incremental_tokens"] == 3_000
    assert mech["agent_stubs"]["tokens"] == 5_000
    assert mech["api_replay"] == {"hits": 1, "tokens": 12_000}

    ls_out = lane_savings.lane_savings(
        1.0, usage_csv=str(csv_path), include_claude=False, db_path=str(db_path)
    )
    assert ls_out["hermes"]["mechanisms"]["proxy_dedup"]["tokens"] == 1_500
    assert ls_out["hermes"]["mechanisms"]["agent_stubs"]["tokens"] == 2_000
    assert ls_out["hermes"]["mechanisms"]["api_replay"] == {"hits": 1, "tokens": 12_000}

    agents = agent_activity.collect(
        1.0, usage_csv=str(csv_path), decisions_path=str(dec_path), agent_stats=[]
    )
    hermes_prov = agents[0]["providers"][0]
    assert hermes_prov["dedup"] == 1_500
    text = "\n".join(summary.summary_lines({}, agents, daemon_live=True))
    assert "Repeated blocks skipped" in text

    rep_json = json.loads(
        trend.trend_report(1, as_json=True, usage_csv=str(csv_path), db_path=str(db_path))
    )
    assert rep_json["mechanisms"]["agent_stubs"]["tokens"] == 5_000
    assert rep_json["mechanisms"]["working_set"]["tokens"] == 8_000

    # fit exclusions: shim rows ignored in ledger; zero-cost quota rows ignored in rate solve
    led = fit._load_ledger(str(db_path), since=now - 3600, window_s=300)
    assert led["reads"] == 2 and led["repeats"] == 1 and led["repeat_tokens"] == 4_000
    assert led["stub_rows"] == 1 and led["stub_tokens"] == 2_000

    csv_mixed = tmp_path / "mixed.csv"
    _write_usage_csv(
        csv_mixed,
        [
            _usage_row(now - 50, host="openrouter.ai", pt=10_000, crt=0, ct=0, cost=0.10),
            _usage_row(
                now - 40, host="api.anthropic.com", pt=990_000, crt=0, ct=0, cost=0.0
            ),  # quota row
        ],
    )
    traf = fit._load_traffic(str(csv_mixed), since=now - 3600)
    fresh_r, _ = fit._rates(traf)
    assert abs(fresh_r - (0.10 / 10_000)) < 1e-9


def test_local_io_vs_llm_savings_labels_across_cli_and_stats(tmp_path, monkeypatch):
    import io
    import sys
    from contextlib import redirect_stdout

    from toolrecall import dedup_stats
    from toolrecall.cli import stats as cli_stats

    db_file = tmp_path / "labels.db"
    monkeypatch.setenv("TOOLRECALL_CACHE_DB", str(db_file))
    with _db._db_lock:
        if _db._db_real is not None:
            _db._db_real.close()
            _db._db_real = None
    _db._cached_config = None
    cache._init()

    tstats._record(
        "file_cache",
        hit=True,
        path="/workspace/app.py",
        io_tokens_saved=120,
        context_tokens=80,
        agent_id="hermes",
    )
    tstats._record("api_cache", hit=True, io_tokens_saved=250)
    tstats._record("mcp_delta", hit=True, tokens_not_sent_measured=300, path="/workspace/app.py")
    tstats._record("spill", hit=False, tokens_not_sent_measured=400, path="terminal")
    tstats._record("llm_passthrough", hit=False)

    st = tstats.get_stats()
    assert st["file_cache"]["savings_scope"] == "local_io"
    assert st["api_cache"]["savings_scope"] == "llm_replay_and_io"
    assert st["mcp_delta"]["savings_scope"] == "llm_wire_verified"
    assert st["spill"]["savings_scope"] == "llm_wire_verified"
    assert st["llm_passthrough"]["savings_scope"] == "non_replayable_passthrough"
    assert set(st["metric_tiers"]) == {"local_io", "llm_estimate", "llm_wire_verified"}

    lines = summary.summary_lines(
        {"file_cache": {"hits": 5, "misses": 5}},
        [
            {
                "agent": "hermes",
                "providers": [
                    {
                        "provider": "openai",
                        "label": "OpenRouter",
                        "requests": 10,
                        "replayed": 0,
                        "billed": 0.1,
                        "sessions": 1,
                        "removed": 0,
                        "dedup": 500,
                    }
                ],
                "reads": {"hits": 3, "misses": 2},
            }
        ],
        daemon_live=True,
    )
    sum_text = "\n".join(lines)
    assert "LLM tokens (inline dedup)" in sum_text
    assert "Tool reads (local I/O)" in sum_text
    assert "All agents, file reads (local I/O, since stats reset):" in sum_text

    def _run_cli(fn, *argv):
        monkeypatch.setattr(sys, "argv", ["toolrecall", *argv])
        buf = io.StringIO()
        with redirect_stdout(buf):
            fn()
        return buf.getvalue()

    by_agent_txt = _run_cli(cli_stats.cmd_stats, "stats", "--by-agent")
    assert "local I/O — not wire-verified LLM savings" in by_agent_txt
    assert "io_tokens_saved=120" in by_agent_txt
    assert "agent_read_est=80" in by_agent_txt

    ls_txt = _run_cli(cli_stats.cmd_agent, "agent", "ls")
    assert "local cache I/O — not wire-verified LLM savings" in ls_txt
    assert "io_tokens_saved=120" in ls_txt

    show_txt = _run_cli(cli_stats.cmd_agent, "agent", "show", "hermes")
    assert "local I/O vs agent-read estimate" in show_txt
    assert "io_tokens_saved=120" in show_txt
    assert "agent_read_est=80" in show_txt

    # JSON output shape preserved
    show_json = json.loads(_run_cli(cli_stats.cmd_agent, "agent", "show", "hermes", "--json"))
    assert show_json["totals"]["tokens_saved"] == 120
    assert show_json["totals"]["context_tokens_saved"] == 80

    dedup_stats.record({"read_file": {"blocks": 1, "chars_saved": 800}}, agent_id="hermes")
    dd_txt = _run_cli(cli_stats.cmd_dedup_stats, "dedup-stats")
    assert "LLM tok (est.)" in dd_txt
    dd_agent_txt = _run_cli(cli_stats.cmd_dedup_stats, "dedup-stats", "--by-agent")
    assert "LLM prompt blocks skipped" in dd_agent_txt
    assert "LLM tok (est.)" in dd_agent_txt
