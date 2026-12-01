"""The lean cache.db reads behind `toolrecall status` (no get_stats, no heavy imports)."""

import sqlite3

import pytest

from toolrecall.telemetry import light_stats


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "cache.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE cache_stats (category TEXT PRIMARY KEY, hits INT, misses INT)")
    con.execute(
        "CREATE TABLE agent_cache_stats (agent_id TEXT, category TEXT, hits INT, misses INT,"
        " updated_at REAL)"
    )
    con.execute("INSERT INTO cache_stats VALUES ('file_cache', 256413, 544798)")
    con.execute("INSERT INTO cache_stats VALUES ('api_cache', 5, 6)")
    con.execute("INSERT INTO agent_cache_stats VALUES ('hermes', 'file_cache', 1, 9, 100.0)")
    con.commit()
    con.close()
    return path


def test_file_cache_totals_has_the_shape_the_summary_reads(db):
    assert light_stats.file_cache_totals(db) == {"file_cache": {"hits": 256413, "misses": 544798}}


def test_agent_stats_rows_are_plain_dicts(db):
    rows = light_stats.agent_stats(db)
    assert rows == [
        {
            "agent_id": "hermes",
            "category": "file_cache",
            "hits": 1,
            "misses": 9,
            "updated_at": 100.0,
        }
    ]


def test_missing_database_or_row_is_empty_not_an_error(tmp_path, db):
    gone = str(tmp_path / "nope.db")
    assert light_stats.file_cache_totals(gone) == {}
    assert light_stats.agent_stats(gone) == []
    con = sqlite3.connect(db)
    con.execute("DELETE FROM cache_stats WHERE category = 'file_cache'")
    con.commit()
    con.close()
    assert light_stats.file_cache_totals(db) == {}


def test_reads_never_write(db):
    """Opened read-only: a status line must not be able to modify the cache."""
    before = open(db, "rb").read()
    light_stats.file_cache_totals(db)
    light_stats.agent_stats(db)
    assert open(db, "rb").read() == before


def test_resolve_db_precedence(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLRECALL_CACHE_DB", str(tmp_path / "env.db"))
    assert light_stats.resolve_db(str(tmp_path / "x.db")) == str(tmp_path / "x.db")
    assert light_stats.resolve_db() == str(tmp_path / "env.db")


def test_default_status_does_not_run_the_heavy_get_stats(monkeypatch, db):
    """get_stats is 75 queries (~0.5 s) + a large import chain; only --details needs it."""
    import io
    import sys
    from contextlib import redirect_stdout

    from toolrecall.cli import stats as cli_stats

    def boom():
        raise AssertionError("get_stats must not run for the default status")

    monkeypatch.setattr("toolrecall.cache.get_stats", boom)
    monkeypatch.setenv("TOOLRECALL_CACHE_DB", db)
    monkeypatch.setattr("toolrecall.telemetry.agent_activity.collect", lambda *a, **k: [])
    monkeypatch.setattr(cli_stats, "_daemon_running", lambda: True)
    monkeypatch.setattr(sys, "argv", ["toolrecall", "status"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli_stats.cmd_status()
    assert "256,413 of 801,211 answered from cache (32%)" in buf.getvalue()
