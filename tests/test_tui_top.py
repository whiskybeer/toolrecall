"""Tests for toolrecall top (TUI dashboard): data layer + plain rendering.

Hermetic: never touches the real daemon socket or the live cache.db —
uses tmp_path DBs seeded with the real schema, and monkeypatches the
daemon transport.
"""

import sqlite3
import time

import pytest

from toolrecall import tui_top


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
    # Dashboard tests must not read the prod Anthropic-lane logs; tests that need
    # numbers re-patch this with a fixture dict.
    monkeypatch.setattr(
        tui_top,
        "anthropic_lane_snapshot",
        lambda: {
            "requests": 0,
            "sent": 0,
            "cache_read": 0,
            "cache_write": 0,
            "completion": 0,
            "evicted": 0,
            "waves": 0,
            "sessions": 0,
            "unattributed": 0,
            "share_pct": 0.0,
            "agents": {},
            "models": {},
        },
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


@pytest.fixture(autouse=True)
def _no_paid_lane_reads(monkeypatch):
    """Dashboard tests must not read the prod cache.db for paid-lane savings."""
    monkeypatch.setattr(tui_top, "paid_lane_snapshot", lambda: {})


# ─── Anthropic lane (24h): billed prompt vs kept off wire ────


def _lane(monkeypatch, **over):
    lane = {
        "requests": 12,
        "sent": 1_204_332,
        "cache_read": 1_100_000,
        "cache_write": 90_000,
        "completion": 8_000,
        "evicted": 64_003,
        "waves": 1,
        "sessions": 1,
        "unattributed": 0,
        "share_pct": 5.0,
        "agents": {"claude-code": 12},
        "models": {"claude-sonnet-4-5": 12},
    }
    lane.update(over)
    monkeypatch.setattr(tui_top, "anthropic_lane_snapshot", lambda: dict(lane))
    return lane


def test_render_plain_shows_what_the_lane_saved(seeded_db, monkeypatch):
    _stub_money(monkeypatch)
    _lane(
        monkeypatch,
        evicted_estimated=36_000,
        calibration=1.78,
        waves_measured=1,
        dedup=12_345,
        peak_prompt=400_000,
        counterfactual_peak=464_003,
        headroom_pct=13.8,
        list_price_saved_usd=12.84,
    )
    out = tui_top.render_plain(tui_top.snapshot_factory(seeded_db))
    assert "Claude Code — subscription, billed in quota, not dollars" in out
    assert "Removed from prompts   64.0K tokens, measured by Anthropic (1 clean-up)" in out
    assert "Deepest prompt         400.0K — would have been 464.0K without ToolRecall" in out
    assert "(14% smaller)" in out
    assert "$12.84 — what the removed tokens would cost on an API key" in out
    assert "12 requests in 1 sessions" in out
    # diagnostics stay out of the summary
    assert "36.0K" not in out and "1.78" not in out and "12.3K" not in out


def test_status_and_top_share_the_summary(seeded_db, monkeypatch):
    """One implementation: top prints exactly the lines summary_lines builds."""
    from toolrecall.telemetry.summary import summary_lines

    lane = _lane(monkeypatch, waves_measured=1, peak_prompt=400_000, counterfactual_peak=464_003)
    snap = tui_top.snapshot_factory(seeded_db)
    out = tui_top.render_plain(snap)
    want = summary_lines(snap["stats"], lane, {}, tui_top.daemon_running())
    assert "\n".join(want) in out


def test_render_plain_paid_lane_shows_bill_not_estimated_saving(seeded_db, monkeypatch):
    _stub_money(monkeypatch)
    monkeypatch.setattr(
        tui_top,
        "paid_lane_snapshot",
        lambda: {
            "requests": 12,
            "sent": 900_000,
            "billed": 0.8512,
            "equal": 2_000_000,
            "avoided_usd": 0.3124,
            "share_pct": 27.7,
            "rate_source": "blended",
            "capacity": 2,
        },
    )
    out = tui_top.render_plain(tui_top.snapshot_factory(seeded_db))
    assert "Billed by provider     $0.85 for 12 requests" in out
    assert "0.3124" not in out and "27.7%" not in out  # avoided $ is a chars/4 model


def test_render_plain_lane_without_measured_removal_says_so(seeded_db, monkeypatch):
    _stub_money(monkeypatch)
    _lane(monkeypatch, evicted=0, list_price_saved_usd=None, headroom_pct=0.0)
    out = tui_top.render_plain(tui_top.snapshot_factory(seeded_db))
    assert "Removed from prompts   nothing measured yet" in out
    assert "Value at API prices" not in out


def test_render_plain_anthropic_lane_empty_is_honest(seeded_db, monkeypatch):
    _stub_money(monkeypatch)
    out = tui_top.render_plain(tui_top.snapshot_factory(seeded_db))
    assert "Claude Code — no requests through the ToolRecall proxy" in out
    assert "Removed from prompts" not in out


def test_anthropic_lane_snapshot_never_raises(seeded_db, monkeypatch):
    import toolrecall.proxy.usage as _usage

    def boom(days=1.0):
        raise RuntimeError("log unreadable")

    monkeypatch.setattr(_usage, "anthropic_lane", boom)
    lane = tui_top.anthropic_lane_snapshot()
    assert lane["requests"] == 0 and lane["share_pct"] == 0.0
