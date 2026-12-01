"""Tests for toolrecall top (TUI dashboard): data layer + plain rendering.

Hermetic: never touches the real daemon socket or the live cache.db —
uses tmp_path DBs seeded with the real schema, and monkeypatches the
daemon transport.
"""

import sqlite3
import time

import pytest

from toolrecall import tui_top

_REAL_AGENTS_SNAPSHOT = tui_top.agents_snapshot  # the autouse fixture stubs the attribute


@pytest.fixture
def seeded_db(tmp_path, monkeypatch):
    """Minimal cache.db with the real schema + a few rows."""
    db = str(tmp_path / "cache.db")
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE cache_stats (
            category TEXT PRIMARY KEY, hits INTEGER DEFAULT 0,
            misses INTEGER DEFAULT 0, tokens_read_from_disk INTEGER DEFAULT 0,
            io_tokens_saved INTEGER DEFAULT 0, tokens_saved_to_llm INTEGER DEFAULT 0,
            updated_at REAL DEFAULT 0);
        CREATE TABLE access_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL,
            path TEXT, hit INTEGER NOT NULL, tokens INTEGER DEFAULT 0,
            cached_at REAL NOT NULL);
        """
    )
    con.execute(
        "INSERT INTO cache_stats VALUES ('file_cache', 80, 20, 0, 123456789, 3, ?)",
        (time.time() - 30,),
    )
    con.execute(
        "INSERT INTO access_log (category, path, hit, tokens, cached_at)"
        " VALUES ('file_cache', '/tmp/x.py', 1, 500, ?)",
        (time.time() - 5,),
    )
    con.commit()
    con.close()
    monkeypatch.setattr(tui_top, "DEFAULT_PATH", str(tmp_path / "no-sock.sock"))
    # Dashboard tests must not read the prod usage logs or cache.db; tests that
    # need agent activity re-patch this with fixture entries.
    monkeypatch.setattr(
        tui_top, "agents_snapshot", lambda db, period="day", block=False: ([], None)
    )
    return db


def _stub_daemon(monkeypatch, enabled):
    monkeypatch.setattr(
        tui_top, "stats_via_daemon", (lambda: None) if not enabled else (lambda: {"_daemon": True})
    )


def test_sqlite_fallback_parses_stats(seeded_db, monkeypatch):
    _stub_daemon(monkeypatch, enabled=False)
    stats = tui_top.stats_via_sqlite(seeded_db)
    assert stats is not None
    assert stats["_daemon"] is False
    fc = stats["file_cache"]
    assert fc["hits"] == 80 and fc["misses"] == 20
    assert fc["hit_rate"] == "80%"


def test_snapshot_falls_back_when_daemon_down(seeded_db, monkeypatch):
    _stub_daemon(monkeypatch, enabled=False)
    snap = tui_top.snapshot_factory(seeded_db)
    assert snap["stats"]["_daemon"] is False


def test_access_rows_reads_log(seeded_db, monkeypatch):
    monkeypatch.setattr(tui_top, "DEFAULT_PATH", seeded_db + ".nonexistent")
    rows = tui_top.access_rows(seeded_db, limit=10)
    assert rows, "access tail should have rows"
    cat, path, hit, tokens, _ts = rows[-1]
    assert cat == "file_cache" and path == "/tmp/x.py" and hit == 1


# ─── Day-scoped stub accounting (2026-09-18 umbrella headline) ───


def test_stubbed_today_splits_day_and_window(seeded_db, monkeypatch):
    from datetime import datetime, timezone

    con = sqlite3.connect(seeded_db)
    now = time.time()
    day_start = (
        datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    )
    today_ts = day_start + 60  # just after UTC midnight
    old_ts = now - 2 * 86400  # two days ago
    for ts, toks in ((today_ts, 4000), (old_ts, 11_000)):
        con.execute(
            "INSERT INTO access_log (category, path, hit, tokens, cached_at)"
            " VALUES ('mcp_dedup', '/tmp/f', 0, ?, ?)",
            (toks, ts),
        )
    con.commit()
    con.close()
    monkeypatch.setattr(tui_top, "DEFAULT_PATH", seeded_db + ".nonexistent")
    today, window = tui_top.stubbed_today(seeded_db)
    assert today == 4000 and window == 15000


def test_stubbed_today_empty_db_is_zero_tuple(seeded_db, monkeypatch):
    monkeypatch.setattr(tui_top, "DEFAULT_PATH", seeded_db + ".nonexistent")
    assert tui_top.stubbed_today(seeded_db) == (0, 0)
    assert tui_top.stubbed_today(seeded_db + ".missing") == (0, 0)


def _stub_money(monkeypatch, prompt=100_000, dedup=50_000, requests=3):
    """Hermetic money_today: render tests must not read the prod usage CSV
    (money_today() defaults to ~/.toolrecall/proxy_usage.csv — CSV parsing
    itself is covered in test_usage_dedup_column.py)."""
    money = {
        "requests": requests,
        "prompt": prompt,
        "completion": 500,
        "replays": 0,
        "median": 0,
        "dedup_tokens": dedup,
        "cost_usd": 0.1234,
    }
    monkeypatch.setattr(tui_top, "money_today", lambda usage_csv=None: dict(money))


def test_render_plain_never_shows_estimates(seeded_db, monkeypatch):
    """No chars/4 figure reaches the summary (2026-12-01): the stub/dedup
    not-sent tier and the session replay were estimates and are gone."""
    _stub_daemon(monkeypatch, enabled=False)
    _stub_money(monkeypatch, prompt=100_000, dedup=50_000)
    monkeypatch.setattr(tui_top, "DEFAULT_PATH", seeded_db + ".nonexistent")
    out = tui_top.render_plain(tui_top.snapshot_factory(seeded_db))
    assert "WHAT TOOLRECALL DID FOR YOU (last 24h)" in out
    for gone in (
        "SAVED TO LLM TODAY",
        "context windows",
        "Without ToolRecall:",
        "Biggest single message",
        "log estimate",
        "eq-work",
        "IO saved",
    ):
        assert gone not in out


def test_render_plain_contains_tables_and_tail(seeded_db, monkeypatch):
    _stub_daemon(monkeypatch, enabled=False)
    snap = tui_top.snapshot_factory(seeded_db)
    snap["log"] = tui_top.access_rows(seeded_db, limit=10)
    out = tui_top.render_plain(snap)
    assert "toolrecall top" in out
    assert "file_cache" in out and "80" in out
    assert "123.5M" not in out  # served-from-cache tokens are chars/4 — not shown
    assert "80 of 100 answered from cache (80%)" in out
    assert "/tmp/x.py" in out and "hit" in out


def test_daemon_path_flagged_live(seeded_db, monkeypatch):
    _stub_daemon(monkeypatch, enabled=True)
    snap = tui_top.snapshot_factory(seeded_db)
    assert snap["stats"]["_daemon"] is True


def test_human_tokens_and_age():
    assert tui_top.human_tokens(999) == "999"
    assert tui_top.human_tokens(12_400) == "12.4K"
    assert tui_top.human_tokens(6_337_264_909) == "6.3B"
    assert tui_top.age_str(0) == "-"
    assert tui_top.age_str(time.time() - 90) == "1m"


def test_main_once_prints_snapshot(seeded_db, monkeypatch):
    # NOTE: no capsys here — works regardless of capture mode (`--capture=sys` or `-p no:capture`), which
    # disables the capture plugin that provides capsys/capfd.
    import io
    from contextlib import redirect_stdout

    _stub_daemon(monkeypatch, enabled=False)
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = tui_top.main(["--once", "--db", seeded_db])
    assert rc == 0
    assert "file_cache" in buf.getvalue()


# ─── Interactive layer ───────────────────────────────────────


def test_view_names_and_context_view_exist():
    # 2026-09-16: view order swapped for end users — 1 = saved (money +
    # measured), 4 = per-cache IO stats (tech).
    assert tui_top.VIEW_NAMES == ["context", "log", "trend", "stats", "help"]
    assert tui_top.context_via_daemon is not None
    assert tui_top.action_refresh_file is not None
    assert tui_top.action_set_checkpoint is not None


def test_context_via_daemon_unreachable_returns_none(seeded_db, monkeypatch):
    # DEFAULT_PATH points at a nonexistent socket (fixture) -> None, no raise
    assert tui_top.context_via_daemon() is None


def test_render_plain_shows_context_when_daemon_up(seeded_db, monkeypatch):
    _stub_daemon(monkeypatch, enabled=True)
    monkeypatch.setattr(
        tui_top,
        "context_via_daemon",
        lambda: {
            "checkpoint": 3,
            "total_dirty": 1,
            "total_clean": 5,
            "total_stale": 1,
            "est_reclaimable_tokens": 2048,
            "stale": [{"path": "/tmp/stale.py", "est_tokens": 2048}],
        },
    )
    out = tui_top.render_plain(tui_top.snapshot_factory(seeded_db))
    # Contract since 2026-09-16: the banked "ctx dropped" ledger is NOT
    # rendered for end users; stale-file warnings still are.
    assert "/tmp/stale.py" in out
    assert "ctx dropped" not in out


def test_action_error_paths_are_soft(seeded_db, monkeypatch):
    # Daemon unreachable -> (False, msg), never raises
    ok, msg = tui_top.action_refresh_file("/tmp/nope.txt")
    assert ok is False and ("unavailable" in msg or "fail" in msg.lower())
    ok2, msg2 = tui_top.action_set_checkpoint()
    assert ok2 is False and msg2


# ─── Per-agent 24h summary ───────────────────────────────────


def _prov(**over):
    p = {
        "provider": "anthropic",
        "label": "Anthropic",
        "hosts": ["api.anthropic.com"],
        "requests": 12,
        "replayed": 0,
        "billed": 0.0,
        "sessions": 1,
        "removed": 64_003,
        "waves_measured": 1,
        "peak_prompt": 400_000,
        "counterfactual_peak": 464_003,
        "list_price_saved_usd": 12.84,
    }
    p.update(over)
    return p


def _agents(monkeypatch, *entries):
    monkeypatch.setattr(
        tui_top,
        "agents_snapshot",
        lambda db, period="day", block=False: ([dict(e) for e in entries], None),
    )


def test_render_plain_shows_each_agent_with_its_provider(seeded_db, monkeypatch):
    _stub_money(monkeypatch)
    _agents(
        monkeypatch,
        {"agent": "claude-code", "providers": [_prov()], "reads": {"hits": 10, "misses": 0}},
        {
            "agent": "hermes",
            "providers": [
                _prov(
                    provider="openai",
                    label="OpenAI-compatible",
                    hosts=["openrouter.ai"],
                    requests=403,
                    billed=0.62,
                    sessions=11,
                    removed=258_800,
                    waves_measured=9,
                    peak_prompt=248_800,
                    counterfactual_peak=507_600,
                    list_price_saved_usd=None,
                )
            ],
            "reads": None,
        },
        {"agent": "antigravity", "providers": [], "reads": {"hits": 678, "misses": 1235}},
    )
    out = tui_top.render_plain(tui_top.snapshot_factory(seeded_db))
    assert "WHAT TOOLRECALL DID FOR YOU (last 24h)" in out
    assert "  claude-code\n" in out and "  hermes\n" in out and "  antigravity\n" in out
    assert "Anthropic — 12 requests in 1 session · no cost reported" in out
    assert "OpenAI-compatible — 403 requests in 11 sessions · $0.62 billed by the provider" in out
    assert "258.8K tokens, measured by the provider (9 clean-ups)" in out
    assert "$12.84 — the removed tokens at API list prices" in out
    assert "no model traffic through the ToolRecall proxy" in out
    assert "678 of 1,913 answered from cache (35%)  [since stats reset]" in out
    # Value-at-API-prices only appears where a price exists (hermes has none)
    assert out.count("Value at API prices") == 1


def test_status_and_top_share_the_summary(seeded_db, monkeypatch):
    """One implementation: top prints exactly the lines summary_lines builds."""
    from toolrecall.telemetry.summary import summary_lines

    entry = {"agent": "claude-code", "providers": [_prov()], "reads": None}
    _agents(monkeypatch, entry)
    snap = tui_top.snapshot_factory(seeded_db)
    out = tui_top.render_plain(snap)
    want = summary_lines(snap["stats"], [entry], tui_top.daemon_running())
    assert "\n".join(want) in out


def test_render_plain_agent_without_measured_removal_says_so(seeded_db, monkeypatch):
    _stub_money(monkeypatch)
    _agents(
        monkeypatch,
        {
            "agent": "codex",
            "providers": [_prov(removed=0, list_price_saved_usd=None)],
            "reads": None,
        },
        {
            "agent": "gemini-cli",
            "providers": [
                _prov(
                    provider="generativelanguage.googleapis.com",
                    label="generativelanguage.googleapis.com",
                    removed=0,
                    list_price_saved_usd=None,
                )
            ],
            "reads": None,
        },
    )
    out = tui_top.render_plain(tui_top.snapshot_factory(seeded_db))
    assert "Removed from prompts   none measured in this window" in out
    assert "Removed from prompts   not measurable for this provider" in out
    assert "Value at API prices" not in out


def test_render_plain_no_agents_is_honest(seeded_db, monkeypatch):
    _stub_money(monkeypatch)
    out = tui_top.render_plain(tui_top.snapshot_factory(seeded_db))
    assert "No agent activity in the last 24h" in out


def test_agents_snapshot_never_raises(seeded_db, monkeypatch):
    from toolrecall.telemetry import agent_activity

    def boom(*a, **k):
        raise RuntimeError("log unreadable")

    monkeypatch.setattr(agent_activity, "collect", boom)
    assert _REAL_AGENTS_SNAPSHOT(seeded_db) == ([], None)


def test_period_flows_into_the_summary_and_snapshot(seeded_db, monkeypatch):
    seen = {}

    def fake(db, period="day", block=False):
        seen["period"] = period
        return [{"agent": "codex", "providers": [_prov()], "reads": None}], 1_784_469_056.0

    monkeypatch.setattr(tui_top, "agents_snapshot", fake)
    snap = tui_top.snapshot_factory(seeded_db, "total")
    assert seen["period"] == "total" and snap["period"] == "total"
    out = tui_top.render_plain(snap)
    assert "WHAT TOOLRECALL DID FOR YOU (all recorded history, since 2026-07-19)" in out


def test_main_once_accepts_period_flags(seeded_db, monkeypatch, capsys):
    got = []

    def fake_snapshot(db, period="day", block=False):
        got.append(period)
        return {"stats": {}, "agents": [], "period": period, "since": None}

    monkeypatch.setattr(tui_top, "snapshot_factory", fake_snapshot)
    monkeypatch.setattr(tui_top, "access_rows", lambda db, limit=20: [])
    for argv, want in (
        (["--once", "--db", seeded_db], "day"),
        (["--once", "--db", seeded_db, "--period", "weekly"], "week"),
        (["--once", "--db", seeded_db, "--month"], "month"),
        (["--once", "--db", seeded_db, "--total"], "total"),
    ):
        assert tui_top.main(argv) == 0
        assert got[-1] == want
    with pytest.raises(SystemExit):
        tui_top.main(["--once", "--db", seeded_db, "--period", "fortnight"])


def _join_agent_threads():
    for t in list(tui_top._agents_threads.values()):
        t.join(5)


def _fresh_cache(monkeypatch):
    monkeypatch.setattr(tui_top, "_agents_cache", {})
    monkeypatch.setattr(tui_top, "_agents_threads", {})


def test_day_view_is_inline_and_always_fresh(seeded_db, monkeypatch):
    from toolrecall.telemetry import agent_activity

    calls = []

    def fake_collect(days, **kw):
        calls.append(days)
        kw["info"]["since"] = 1.0
        return [{"agent": "a", "providers": [], "reads": None}]

    monkeypatch.setattr(agent_activity, "collect", fake_collect)
    _fresh_cache(monkeypatch)
    for _ in range(3):
        agents, _since = _REAL_AGENTS_SNAPSHOT(seeded_db, "day")
    assert calls == [1.0, 1.0, 1.0] and agents[0]["agent"] == "a"
    assert not tui_top._agents_threads  # no background work for the cheap window


def test_wider_windows_compute_in_the_background_and_never_block(seeded_db, monkeypatch):
    import threading

    from toolrecall.telemetry import agent_activity

    gate = threading.Event()
    calls = []

    def slow_collect(days, **kw):
        calls.append(days)
        gate.wait(5)
        kw["info"]["since"] = 1.0
        return [{"agent": "codex", "providers": [], "reads": None}]

    monkeypatch.setattr(agent_activity, "collect", slow_collect)
    _fresh_cache(monkeypatch)
    t0 = time.time()
    # first call returns at once with nothing, and says it is loading
    assert _REAL_AGENTS_SNAPSHOT(seeded_db, "week") == ([], None)
    assert time.time() - t0 < 1.0
    assert tui_top.agents_loading("week") is True
    snap = tui_top.snapshot_factory(seeded_db, "week")
    assert snap["agents"] == [] and snap["loading"] is True
    assert "Loading last 7 days" in tui_top.render_plain(snap)
    # repeated calls while it runs do not start more work
    _REAL_AGENTS_SNAPSHOT(seeded_db, "week")
    gate.set()
    _join_agent_threads()
    assert calls == [7.0]
    # now the result is served from the cache (within the TTL: no recompute)
    agents, since = _REAL_AGENTS_SNAPSHOT(seeded_db, "week")
    assert agents[0]["agent"] == "codex" and since == 1.0
    assert tui_top.agents_loading("week") is False
    assert calls == [7.0]


def test_stale_window_is_served_while_it_refreshes(seeded_db, monkeypatch):
    from toolrecall.telemetry import agent_activity

    results = iter([["old"], ["new"]])

    def fake_collect(days, **kw):
        kw["info"]["since"] = 2.0
        return next(results)

    monkeypatch.setattr(agent_activity, "collect", fake_collect)
    _fresh_cache(monkeypatch)
    _REAL_AGENTS_SNAPSHOT(seeded_db, "month")
    _join_agent_threads()
    assert _REAL_AGENTS_SNAPSHOT(seeded_db, "month")[0] == ["old"]
    # age the entry past the TTL: the stale value is returned immediately
    ts, val = tui_top._agents_cache["month"]
    tui_top._agents_cache["month"] = (ts - 10_000, val)
    assert _REAL_AGENTS_SNAPSHOT(seeded_db, "month")[0] == ["old"]
    _join_agent_threads()
    assert _REAL_AGENTS_SNAPSHOT(seeded_db, "month")[0] == ["new"]


def test_block_true_computes_inline_for_once_mode(seeded_db, monkeypatch):
    from toolrecall.telemetry import agent_activity

    def fake_collect(days, **kw):
        kw["info"]["since"] = 3.0
        return [{"agent": "x", "providers": [], "reads": None}]

    monkeypatch.setattr(agent_activity, "collect", fake_collect)
    _fresh_cache(monkeypatch)
    agents, since = _REAL_AGENTS_SNAPSHOT(seeded_db, "total", block=True)
    assert agents[0]["agent"] == "x" and since == 3.0
    assert not tui_top._agents_threads
    assert tui_top.snapshot_factory(seeded_db, "total", block=True)["loading"] is False


def test_a_failing_background_collect_is_not_fatal(seeded_db, monkeypatch):
    from toolrecall.telemetry import agent_activity

    def boom(days, **kw):
        raise RuntimeError("log unreadable")

    monkeypatch.setattr(agent_activity, "collect", boom)
    _fresh_cache(monkeypatch)
    assert _REAL_AGENTS_SNAPSHOT(seeded_db, "week") == ([], None)
    _join_agent_threads()
    assert _REAL_AGENTS_SNAPSHOT(seeded_db, "week") == ([], None)
    assert tui_top.agents_loading("week") is False


# ─── Lazy per-view refresh ────────────────────────────────────


def _state(view="context", **over):
    st = {
        "view": view,
        "period": "day",
        "last": 0.0,
        "trend_ts": 0.0,
        "snap": None,
        "stats": None,
        "ctx": None,
        "log": [],
        "trend": None,
    }
    st.update(over)
    return st


@pytest.fixture
def probes(monkeypatch):
    """Count which data sources a refresh touches (nothing real is read)."""
    hits = {"snap": 0, "log": 0, "ctx": 0, "money": 0, "trend": 0}
    monkeypatch.setattr(
        tui_top, "context_via_daemon", lambda: hits.__setitem__("ctx", hits["ctx"] + 1)
    )
    monkeypatch.setattr(
        tui_top, "money_today", lambda usage_csv=None: hits.__setitem__("money", hits["money"] + 1)
    )
    import toolrecall.trend as trend

    def _t(*a, **k):
        hits["trend"] += 1
        return []

    for name in ("daily_trend", "miss_classes", "coverage", "savings_trend"):
        monkeypatch.setattr(trend, name, _t)

    def snap(period):
        hits["snap"] += 1
        return {"stats": {"file_cache": {}}, "period": period}

    def log():
        hits["log"] += 1
        return []

    return hits, snap, log


def test_each_view_loads_only_its_own_data(probes):
    hits, snap, log = probes
    for view, want in (
        ("context", {"snap": 1, "ctx": 1}),
        ("stats", {"snap": 1, "money": 1}),
        ("log", {"log": 1}),
        ("help", {}),
    ):
        for k in hits:
            hits[k] = 0
        tui_top.refresh_view_data(_state(view), snap, log, 2.0)
        assert {k: v for k, v in hits.items() if v} == want, view


def test_trend_is_cached_and_only_loaded_in_its_view(probes):
    hits, snap, log = probes
    st = _state("trend")
    tui_top.refresh_view_data(st, snap, log, 2.0)
    first = hits["trend"]
    assert first > 0 and hits["snap"] == 0 and hits["log"] == 0
    st["last"] = 0.0  # next pass is due, but the trend data is still fresh
    tui_top.refresh_view_data(st, snap, log, 2.0)
    assert hits["trend"] == first
    st["trend_ts"] -= tui_top.TREND_TTL + 1
    st["last"] = 0.0
    tui_top.refresh_view_data(st, snap, log, 2.0)
    assert hits["trend"] == 2 * first
    st["last"] = 0.0
    tui_top.refresh_view_data(st, snap, log, 2.0, force=True)  # `r` always reloads
    assert hits["trend"] == 3 * first


def test_refresh_is_throttled_from_the_end_of_the_work(probes):
    hits, snap, log = probes
    st = _state("log")
    tui_top.refresh_view_data(st, snap, log, 2.0)
    assert hits["log"] == 1 and st["last"] > 0
    tui_top.refresh_view_data(st, snap, log, 2.0)  # too soon
    assert hits["log"] == 1
    st["last"] = 0.0  # what a view switch does
    tui_top.refresh_view_data(st, snap, log, 2.0)
    assert hits["log"] == 2


def test_refresh_passes_the_current_period(probes):
    hits, snap, log = probes
    seen = []
    st = _state("context", period="month")
    tui_top.refresh_view_data(st, lambda p: seen.append(p) or {"stats": {}}, log, 2.0)
    assert seen == ["month"]
