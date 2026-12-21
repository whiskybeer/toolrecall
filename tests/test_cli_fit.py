"""Tests for ``toolrecall fit`` — the workload-fit audit.

The command exists to answer one question with the user's own traffic: does
this workload re-send large file content often enough for stubbing to matter,
and what is the honest money ceiling once prefix caching is accounted for?

These tests pin the arithmetic and the honesty rules:
- ``first_send`` declines are reported, never counted as a loss;
- the money verdict uses the cache-discounted end of the band;
- a missing ledger degrades to zeros and says so, instead of guessing.
"""

import csv
import io
import json
import sqlite3
import time
from contextlib import redirect_stdout

import pytest

from toolrecall.cli.fit import _load_ledger, _load_traffic, _money_verdict, _verdict, cmd_fit


def _make_csv(path, rows):
    fields = [
        "timestamp",
        "prompt_tokens",
        "cache_read_tokens",
        "completion_tokens",
        "cost_usd",
        "cache_status",
    ]
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _make_db(path, ledger_rows):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE access_log (category TEXT, path TEXT, tokens INTEGER, "
        "cached_at REAL, client TEXT, hit INTEGER, agent_id TEXT)"
    )
    con.executemany(
        "INSERT INTO access_log (category, path, tokens, cached_at, client) VALUES (?,?,?,?,?)",
        ledger_rows,
    )
    con.commit()
    con.close()


@pytest.fixture()
def traffic(tmp_path):
    now = time.time()
    csv_path = tmp_path / "proxy_usage.csv"
    _make_csv(
        csv_path,
        [
            # two billed requests, one replay hit that must be ignored
            {
                "timestamp": now - 100,
                "prompt_tokens": 1000,
                "cache_read_tokens": 900,
                "completion_tokens": 100,
                "cost_usd": 0.01,
                "cache_status": "MISS",
            },
            {
                "timestamp": now - 50,
                "prompt_tokens": 3000,
                "cache_read_tokens": 2900,
                "completion_tokens": 200,
                "cost_usd": 0.02,
                "cache_status": "MISS",
            },
            {
                "timestamp": now - 40,
                "prompt_tokens": 9999,
                "cache_read_tokens": 0,
                "completion_tokens": 0,
                "cost_usd": 9.99,
                "cache_status": "HIT",
            },
        ],
    )
    db_path = tmp_path / "cache.db"
    _make_db(
        db_path,
        [
            ("file_cache", "/a.py", 5000, now - 300, ""),
            ("file_cache", "/a.py", 5000, now - 240, ""),  # repeat
            ("file_cache", "/a.py", 5000, now - 180, ""),  # repeat
            ("file_cache", "/b.py", 2000, now - 300, ""),
            ("mcp_dedup", "/a.py", 500, now - 180, "stub:shim"),
            ("stub_declined", "/b.py", 2000, now - 300, "decline:first_send"),
        ],
    )
    return str(csv_path), str(db_path)


def test_traffic_ignores_replay_hits(traffic):
    csv_path, _ = traffic
    t = _load_traffic(csv_path, since=time.time() - 3600)
    assert t["reqs"] == 2
    assert t["prompt"] == 4000
    assert t["cache_read"] == 3800
    assert t["billed"] == pytest.approx(0.03)


def test_ledger_counts_repeats_within_window(traffic):
    _, db_path = traffic
    led = _load_ledger(db_path, since=time.time() - 3600, window_s=300)
    assert led["ok"] is True
    assert led["reads"] == 4
    assert led["paths"] == 2
    assert led["repeats"] == 2
    assert led["repeat_tokens"] == 10000
    assert led["stub_rows"] == 1
    assert led["declines"] == {"first_send": 1}


def test_missing_ledger_degrades_without_guessing(tmp_path):
    led = _load_ledger(str(tmp_path / "nope.db"), since=0, window_s=300)
    assert led["ok"] is False
    assert led["reads"] == 0 and led["repeats"] == 0


def test_money_verdict_bands_on_list_price_cost():
    """The denominator is list-price cost, so a benchmark number and a fit share
    are the same quantity. A cached bill is never the denominator."""
    assert _money_verdict(ceiling_usd=0.02, billed=1.0) == ("LOW", pytest.approx(0.02))
    assert _money_verdict(ceiling_usd=0.20, billed=1.0)[0] == "HIGH"
    assert _money_verdict(ceiling_usd=0.0, billed=0.0) == ("LOW", 0.0)


def test_structure_verdict_bands():
    assert _verdict(0.40, 5000) == "HIGH"
    assert _verdict(0.20, 2000) == "MEDIUM"
    assert _verdict(0.05, 500) == "LOW"


def test_json_output_is_complete(traffic):
    csv_path, db_path = traffic
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cmd_fit(["--proxy-log", csv_path, "--cache-db", db_path, "--days", "1", "--json"])
    assert rc == 0
    facts = json.loads(buf.getvalue())
    for key in (
        "requests",
        "billed_usd",
        "repeat_reads",
        "repeat_density",
        "repeat_pool_tokens",
        "stub_rows",
        "conversion",
        "declines",
        "headroom_tokens",
        "savings_realized_usd",
        "savings_potential_usd",
        "savings_realized_usd_cached",
        "savings_potential_usd_cached",
        "list_cost_usd",
        "fresh_rate_usd_per_mtok",
        "cache_rate_usd_per_mtok",
        "structure",
        "money_ceiling",
    ):
        assert key in facts, key
    assert facts["requests"] == 2
    assert facts["repeat_reads"] == 2
    assert facts["declines"] == {"first_send": 1}
    assert facts["structure"] == "HIGH"
    assert facts["savings_potential_usd_cached"] <= facts["savings_potential_usd"]
    assert facts["savings_realized_usd"] <= facts["savings_potential_usd"]
    # cached tokens are billed at ~1/10, so the two regimes must differ by ~10x
    assert facts["fresh_rate_usd_per_mtok"] == pytest.approx(
        facts["cache_rate_usd_per_mtok"] * 10, rel=0.02
    )


def test_no_traffic_exits_two(tmp_path):
    csv_path = tmp_path / "empty.csv"
    _make_csv(csv_path, [])
    assert cmd_fit(["--proxy-log", str(csv_path), "--cache-db", str(tmp_path / "x.db")]) == 2


def test_text_output_names_the_ceiling(traffic):
    csv_path, db_path = traffic
    buf = io.StringIO()
    with redirect_stdout(buf):
        cmd_fit(["--proxy-log", csv_path, "--cache-db", db_path, "--days", "1"])
    out = buf.getvalue()
    assert "list price" in out
    assert "deployment property" in out
    assert "structure" in out and "money" in out
