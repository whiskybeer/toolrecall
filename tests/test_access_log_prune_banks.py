"""access_log prune: bank what it drops, protect the money tier, expose coverage.

Background (2026-11-29): the prune was a bare
``DELETE FROM access_log WHERE id <= max(id) - keep``. ``access_log_banked``
(the durable (day, category, path) rollup) was only ever written by
``reset_stats()``, so the prune destroyed per-day history outright. On the live
DB the 50,000-row window covered 26 minutes of swe-bench reads, and every
consumer that prices a stub against a request (trend, TUI money replay, the
daily savings report) lost the history it reads.

These tests pin the replacement contract:

1. the prune MOVES the rows it drops into ``access_log_banked`` (tokens kept);
2. the money tier (mcp_dedup/mcp_delta/incremental_reads) is not subject to the
   row cap — it is dropped only past a time horizon;
3. the prune stays bounded (no table sort) and banks before it deletes;
4. ``get_stats()`` exposes the window's time coverage, so a consumer can tell
   "0 savings" from "the rows were deleted".
"""

import time

import pytest

from toolrecall import cache
from toolrecall.telemetry import stats as tstats


class _Cfg:
    """Minimal config stub: isolates these tests from env/import-time config."""

    def __init__(self, keep=10, money_days=30, backend="sqlite"):
        self.keep = keep
        self.money_days = money_days
        self.backend = backend

    def get(self, section, key, default=None, **kw):
        if (section, key) == ("cache", "access_log_keep"):
            return self.keep
        if (section, key) == ("cache", "access_log_money_keep_days"):
            return self.money_days
        if (section, key) == ("storage", "backend"):
            return self.backend
        return default

    def storage_backend(self):
        return self.backend


@pytest.fixture
def hermetic(monkeypatch):
    """Point cache at a stub config and a fresh schema; keep the gates open."""
    cfg = _Cfg()
    monkeypatch.setattr(cache, "config", cfg)
    monkeypatch.setattr(cache, "_LAST_INTEGRITY_CHECK", time.time())
    cache._init()
    with cache._db() as conn:
        conn.execute("DELETE FROM access_log")
        conn.execute("DELETE FROM access_log_banked")
    return cfg


def _fill(n, category="file_cache", start=0, age_s=0.0, tokens=10):
    """Insert ``n`` rows; ``age_s`` backdates them (for horizon tests)."""
    now = time.time() - age_s
    with cache._db() as conn:
        conn.executemany(
            "INSERT INTO access_log (category, path, hit, tokens, cached_at, client)"
            " VALUES (?, ?, 1, ?, ?, 'test')",
            [(category, f"/tmp/f{start + i}", tokens, now) for i in range(n)],
        )


def _count(where="1=1", params=()):
    with cache._db() as conn:
        return conn.execute(f"SELECT count(*) FROM access_log WHERE {where}", params).fetchone()[0]


def _banked(category):
    with cache._db() as conn:
        return conn.execute(
            "SELECT coalesce(sum(reads), 0), coalesce(sum(tokens), 0)"
            " FROM access_log_banked WHERE category = ?",
            (category,),
        ).fetchone()


def _prune():
    with cache._db() as conn:
        tstats._prune_access_log(conn)


def test_prune_banks_dropped_rows(hermetic):
    """Dropped rows must survive as (day, category, path) counts, tokens intact."""
    _fill(25)
    _prune()
    reads, tokens = _banked("file_cache")
    assert _count() == hermetic.keep, "the row cap must still bound the window"
    assert reads == 15, f"expected 15 banked reads (25 inserted - 10 kept), got {reads}"
    assert tokens == 15 * 10, f"expected the token mass preserved, got {tokens}"


def test_banking_is_idempotent(hermetic):
    """A second prune with nothing new to drop must not double-count."""
    _fill(25)
    _prune()
    before = _banked("file_cache")
    _prune()
    assert _banked("file_cache") == before


def test_money_rows_survive_the_row_cap(hermetic):
    """The cap is a file-read volume guard; savings evidence is never evicted by it."""
    _fill(5, category="mcp_dedup", age_s=6 * 3600)  # oldest rows in the table
    _fill(30, category="file_cache")
    _prune()
    assert _count("category = 'file_cache'") == hermetic.keep
    assert _count("category = 'mcp_dedup'") == 5, "money rows must outlive the row cap"


def test_money_rows_banked_past_the_horizon(hermetic):
    """Past the horizon the money tier is banked too — MOVE, never destroy."""
    _fill(4, category="mcp_dedup", age_s=40 * 86400)
    _fill(2, category="mcp_dedup")  # fresh, must survive
    _prune()
    assert _count("category = 'mcp_dedup'") == 2
    assert _banked("mcp_dedup")[0] == 4


def test_prune_banks_before_it_deletes(hermetic):
    """Ordering matters: the INSERT..SELECT must run before the DELETE."""
    seen = []
    with cache._db() as conn:
        conn.set_trace_callback(seen.append)
        _fill(25)
        tstats._prune_access_log(conn)
        conn.set_trace_callback(None)

    opens = next(
        i
        for i, s in enumerate(seen)
        if s.strip().upper().startswith("INSERT INTO ACCESS_LOG_BANKED")
    )
    deletes = [
        i for i, s in enumerate(seen) if s.strip().upper().startswith("DELETE FROM ACCESS_LOG")
    ]
    assert deletes and opens < min(deletes), "banking must precede the delete"


def test_prune_is_primary_key_bounded_and_does_not_sort(hermetic):
    """Regression guard: the 2026-09-25 cost was a per-read table sort."""
    seen = []
    with cache._db() as conn:
        conn.set_trace_callback(seen.append)
        _fill(30)
        tstats._prune_access_log(conn)
        conn.set_trace_callback(None)

    deletes = [s for s in seen if s.strip().upper().startswith("DELETE FROM ACCESS_LOG")]
    assert deletes, "expected the prune DELETE to be executed"
    for stmt in deletes:
        upper = stmt.upper()
        assert "ORDER BY" not in upper, f"prune must not sort: {stmt!r}"
        assert "SELECT" not in upper, f"prune must not scan a subquery: {stmt!r}"
    assert any("ID <=" in s.upper() for s in deletes), f"expected a primary-key bound: {deletes!r}"


def test_stats_reports_window_coverage(hermetic):
    """Coverage is the fact a consumer needs to refuse a false zero."""
    _fill(25, age_s=3 * 3600)
    _prune()
    cov = tstats.get_stats()["access_log"]
    assert cov["rows"] == hermetic.keep
    assert cov["window_start_ts"] is not None
    assert cov["window_start_ts"] > time.time() - 4 * 3600, "window start must reflect survivors"
    assert cov["banked_days"] >= 1, "the banked rollup must be visible"
    assert cov["keep"] == hermetic.keep


def test_prune_with_banking_at_full_window_is_cheap(hermetic, monkeypatch):
    """Banking must not reintroduce the 2026-09-25 slow-read class.

    A full window (50k rows, keep=40k). The prune runs on the caller's thread,
    so the drop is chunked at _ACCESS_PRUNE_MAX_ROWS: one call is bounded, and
    repeated calls converge on the cap. The bound is loose (shared CI boxes) but
    far below the old 45-86 ms per-read sort.
    """
    import time as _time

    monkeypatch.setattr(cache, "_ACCESS_LOG_KEEP", 40000)
    hermetic.keep = 40000
    _fill(50000)

    with cache._db() as conn:
        t0 = _time.perf_counter()
        moved = tstats._prune_access_log(conn)
        elapsed_ms = (_time.perf_counter() - t0) * 1000

    assert moved is None  # accounting function, no return contract
    assert _count() == 50000 - tstats._ACCESS_PRUNE_MAX_ROWS, "one call must be bounded"
    assert _banked("file_cache")[0] == tstats._ACCESS_PRUNE_MAX_ROWS

    # Repeated calls converge on the cap; nothing is lost on the way.
    for _ in range(10):
        _prune()
    assert _count() == hermetic.keep
    assert _banked("file_cache")[0] == 10000

    print(
        f"chunked prune ({tstats._ACCESS_PRUNE_MAX_ROWS} rows) at a 50k window: {elapsed_ms:.1f} ms"
    )
    # Bound the WORK, not the wall clock: this VM shares disk with a running
    # benchmark and identical work measured 28-147 ms across runs. The contract
    # that matters is "at most N rows banked+dropped per call"; a full-table
    # rewrite or sort regression still trips the loose ceiling below.
    assert elapsed_ms < 1000, f"one chunk took {elapsed_ms:.0f} ms — pathological, investigate"


def test_prune_breaks_money_head_deadlock(hermetic):
    """Oldest rows belonging to the money tier must not deadlock work-row pruning."""
    _fill(tstats._ACCESS_PRUNE_MAX_ROWS + 200, category="mcp_dedup", age_s=3600)
    _fill(25, category="file_cache")
    _prune()
    _prune()
    assert _count("category = 'file_cache'") == hermetic.keep
    assert _count("category = 'mcp_dedup'") == tstats._ACCESS_PRUNE_MAX_ROWS + 200


def test_spill_survives_row_cap(hermetic):
    """Spill rows belong to the money tier and are retained across row-cap prunes."""
    _fill(5, category="spill", age_s=3600)
    _fill(30, category="file_cache")
    _prune()
    assert _count("category = 'spill'") == 5
    assert _count("category = 'file_cache'") == hermetic.keep
