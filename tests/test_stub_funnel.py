# Copyright (c) 2026 Robin Schultka
# SPDX-License-Identifier: MIT
# Source: https://github.com/whiskybeer/toolrecall
"""Tests: the stub funnel — decline ledger end to end.

Why this file exists (2026-12-02): live traffic re-read 83% of its file tokens
within 300 s, yet only ~2% of those repeats became measured stubs. The gap is
not "no repeats" — it is the rails in ``stub_core`` withholding the stub (TTL,
session budgets, compaction armor, rewrite size, byte floor). Those losses were
invisible: a decline and a first read both looked like "served full content".

These tests pin the three pieces that make the loss visible:

  1. ``FileStubSession`` reports every decidable decline with a stable reason
  2. ``record_stub_decline`` lands it in ``access_log`` WITHOUT touching
     ``cache_stats`` (a decline is not a hit/miss/disk-read — folding it in
     would inflate the counters savings claims are built on)
  3. the daemon handler batches them and skips malformed entries
"""

from __future__ import annotations

import sqlite3

import pytest

from toolrecall.daemon_handlers.cache import CacheHandlersMixin
from toolrecall.stub_core import FileStubSession

BODY = "x = 1\n" + "# pad " + "y" * 4000 + "\n"


def _session(tmp_path, **kw):
    """A session with a recording decline hook; returns (session, declines)."""
    declines: list[tuple[str, str, int]] = []
    defaults = dict(
        ttl_s=300.0,
        max_consecutive=5,
        min_chars=800,
        decline_fn=lambda reason, key, tokens: declines.append((reason, key, tokens)),
    )
    defaults.update(kw)
    return FileStubSession(**defaults), declines


def _reasons(declines):
    return [r for r, _k, _t in declines]


# ── 1. stub_core reports the rail that withheld the stub ─────────────────────


def test_first_read_reports_first_send_then_stubs_without_declining(tmp_path):
    sess, declines = _session(tmp_path)
    path = str(tmp_path / "a.py")

    assert sess.maybe_stub(path, BODY, is_agent=True) is None
    assert _reasons(declines) == ["first_send"]
    assert declines[0][2] > 0  # tokens, not chars

    note = sess.maybe_stub(path, BODY, is_agent=True)
    assert note and "unchanged" in note.lower()
    # The stub itself is not a decline — the ledger must not double-count.
    assert _reasons(declines) == ["first_send"]


def test_ttl_expiry_declines_with_stale_ttl_then_rearms(tmp_path):
    sess, declines = _session(tmp_path, ttl_s=0.01)
    path = str(tmp_path / "b.py")

    sess.maybe_stub(path, BODY, is_agent=True)
    import time

    time.sleep(0.02)
    assert sess.maybe_stub(path, BODY, is_agent=True) is None
    assert _reasons(declines) == ["first_send", "stale:ttl"]
    # A stale window re-arms: the next read inside the window stubs again.
    assert sess.maybe_stub(path, BODY, is_agent=True) is not None
    assert _reasons(declines) == ["first_send", "stale:ttl"]


def test_session_call_budget_declines_with_stale_calls(tmp_path):
    sess, declines = _session(tmp_path, max_calls=2)
    path = str(tmp_path / "c.py")

    sess.maybe_stub(path, BODY, is_agent=True)
    sess.tick("a")
    sess.tick("b")
    sess.tick("c")  # 3 calls since the full send > max_calls
    assert sess.maybe_stub(path, BODY, is_agent=True) is None
    assert _reasons(declines) == ["first_send", "stale:calls"]


def test_consecutive_armor_declines_then_allows_one_full_send(tmp_path):
    sess, declines = _session(tmp_path, max_consecutive=1)
    path = str(tmp_path / "d.py")

    sess.maybe_stub(path, BODY, is_agent=True)  # first_send
    assert sess.maybe_stub(path, BODY, is_agent=True) is not None  # 1 stub
    assert sess.maybe_stub(path, BODY, is_agent=True) is None  # armor
    assert _reasons(declines) == ["first_send", "armor"]


def test_byte_floor_declines_floor(tmp_path):
    sess, declines = _session(tmp_path)
    path = str(tmp_path / "tiny.py")
    sess.maybe_stub(path, "x = 1\n", is_agent=True)
    assert _reasons(declines) == ["floor"]


def test_rewrite_beyond_diff_ratio_declines_rewrite(tmp_path):
    sess, declines = _session(tmp_path, diff_ratio=0.0, max_consecutive=10)
    path = str(tmp_path / "e.py")

    sess.maybe_stub(path, BODY, is_agent=True)
    changed = BODY.replace("x = 1", "x = 2")
    # diff_ratio 0 → any diff is "too big" → full send.
    assert sess.maybe_stub(path, changed, is_agent=True) is None
    assert _reasons(declines) == ["first_send", "rewrite"]


def test_a_raising_hook_never_breaks_the_read(tmp_path):
    def boom(reason, key, tokens):
        raise RuntimeError("ledger down")

    sess = FileStubSession(ttl_s=300.0, min_chars=800, decline_fn=boom)
    path = str(tmp_path / "f.py")
    assert sess.maybe_stub(path, BODY, is_agent=True) is None  # no raise
    assert sess.maybe_stub(path, BODY, is_agent=True) is not None


# ── 2. the ledger row lands in access_log, not in cache_stats ───────────────


class _FakeEngine:
    """Minimal stand-in for toolrecall.engine.db (context-manager connection)."""

    def __init__(self, conn):
        self._conn = conn
        # Not used while the prune gate is closed (see the fixture), but a
        # faithful engine exposes it — record_stub_decline must not depend on
        # the fake's shape to stay silent.
        self.config = {"cache": {"access_log_keep": 50000}}

    def _db(self):
        conn = self._conn

        class _Ctx:
            def __enter__(self):
                return conn

            def __exit__(self, *exc):
                conn.commit()
                return False

        return _Ctx()


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    from toolrecall.telemetry import stats

    conn = sqlite3.connect(str(tmp_path / "ledger.db"))
    conn.execute(
        "CREATE TABLE access_log (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT,"
        " path TEXT, hit INTEGER, tokens INTEGER, cached_at REAL, client TEXT, agent_id TEXT)"
    )
    conn.execute("CREATE TABLE cache_stats (category TEXT PRIMARY KEY, hits INT, misses INT)")
    monkeypatch.setattr(stats, "_engine_db", _FakeEngine(conn))
    monkeypatch.setattr(stats, "_ensure_db_integrity", lambda: None)
    monkeypatch.setattr(stats, "_LAST_ACCESS_PRUNE", 1e18)  # prune gate closed
    return stats, conn


def test_record_stub_decline_writes_one_row_and_leaves_cache_stats_alone(ledger):
    stats, conn = ledger
    stats.record_stub_decline("/repo/toolrecall/pkg/main.py", "stale:ttl", 1500, agent_id="hermes")

    rows = conn.execute(
        "SELECT category, path, hit, tokens, client, agent_id FROM access_log"
    ).fetchall()
    assert rows == [
        ("stub_declined", "/repo/toolrecall/pkg/main.py", 0, 1500, "decline:stale:ttl", "hermes")
    ]
    assert conn.execute("SELECT count(*) FROM cache_stats").fetchone()[0] == 0


def test_record_stub_decline_ignores_empty_path_and_zero_tokens(ledger):
    stats, conn = ledger
    stats.record_stub_decline("", "ttl", 100)
    stats.record_stub_decline("/x.py", "ttl", 0)
    assert conn.execute("SELECT count(*) FROM access_log").fetchone()[0] == 0


# ── 3. the daemon handler batches and validates ─────────────────────────────


def test_handler_counts_valid_entries_and_skips_malformed(monkeypatch):
    calls: list[tuple[str, str, int, str | None]] = []
    monkeypatch.setattr(
        "toolrecall.daemon_handlers.cache._record_stub_decline",
        lambda path, reason, tokens, agent_id=None: calls.append((path, reason, tokens, agent_id)),
    )
    handler = CacheHandlersMixin._handle_stub_declined
    req = {
        "agent_id": "hermes",
        "entries": [
            {"path": "/a.py", "reason": "stale:ttl", "tokens": 10},
            {"path": "", "reason": "ttl", "tokens": 10},  # no path
            {"path": "/b.py", "reason": "armor", "tokens": 0},  # no tokens
            {"path": "/c.py", "reason": "armor", "tokens": "7"},  # coerced
            "not-a-dict",
            {"path": "/d.py", "reason": "x" * 200, "tokens": 5},  # reason truncated
        ],
    }
    out = handler(object(), req)
    assert out == {"ok": True, "counted": 3}
    assert [c[0] for c in calls] == ["/a.py", "/c.py", "/d.py"]
    assert calls[0][3] == "hermes"  # agent id inherited from the request
    assert len(calls[2][1]) == 40  # reason capped


def test_handler_rejects_non_list_entries():
    out = CacheHandlersMixin._handle_stub_declined(object(), {"entries": "nope"})
    assert "error" in out
