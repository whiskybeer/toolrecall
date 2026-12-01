"""`toolrecall status` / shared 24h summary — plain words, measured numbers only."""

import io
import sys
from contextlib import redirect_stdout

from toolrecall.telemetry.summary import summary_lines


def _prov(**over):
    p = {
        "provider": "anthropic",
        "label": "Anthropic",
        "hosts": ["api.anthropic.com"],
        "requests": 1_204,
        "replayed": 0,
        "billed": 0.0,
        "sessions": 4,
        "removed": 157_800,
        "waves_measured": 3,
        "peak_prompt": 546_500,
        "counterfactual_peak": 705_000,
        "list_price_saved_usd": 18.22,
    }
    p.update(over)
    return p


CLAUDE = {"agent": "claude-code", "providers": [_prov()], "reads": {"hits": 320, "misses": 680}}
STATS = {"file_cache": {"hits": 320, "misses": 680, "hit_rate": "32.0%"}}


def test_summary_plain_words_per_agent():
    out = "\n".join(summary_lines(STATS, [CLAUDE], daemon_live=True))
    assert out.startswith("ToolRecall  ● running")
    assert "  claude-code\n" in out
    assert "Anthropic — 1,204 requests in 4 sessions · no cost reported" in out
    assert "Removed from prompts   157.8K tokens, measured by the provider (3 clean-ups)" in out
    assert "546.5K — would have been 705.0K without ToolRecall (22% smaller)" in out
    assert "$18.22 — the removed tokens at API list prices" in out
    assert "320 of 1,000 answered from cache (32%)  [since stats reset]" in out
    # no vendor plan is claimed, and no jargon leaks
    for word in ("subscription", "quota", "wave", "lane", "calibration", "eq-work", "chars"):
        assert word not in out


def test_summary_is_not_tied_to_one_vendor_or_agent():
    agents = [
        CLAUDE,
        {
            "agent": "hermes",
            "providers": [
                _prov(provider="openai", label="OpenAI-compatible", billed=0.62, removed=0)
            ],
            "reads": None,
        },
        {"agent": "agy", "providers": [], "reads": {"hits": 5, "misses": 5}},
        {"agent": "stub", "providers": [], "reads": {"hits": 9, "misses": 0}},
    ]
    out = "\n".join(summary_lines({}, agents, daemon_live=True))
    assert "  hermes\n" in out and "  agy\n" in out
    assert "$0.62 billed by the provider" in out
    assert "no model traffic through the ToolRecall proxy" in out
    assert "file-read shim (serves every agent)" in out


def test_summary_daemon_down_says_how_to_start():
    out = "\n".join(summary_lines({}, [], daemon_live=False))
    assert "daemon not running" in out and "toolrecall daemon" in out
    assert "No agent activity in the last 24h" in out


def test_summary_negative_value_is_explained_not_hidden():
    agents = [dict(CLAUDE, providers=[_prov(list_price_saved_usd=-0.0812)])]
    out = "\n".join(summary_lines({}, agents, daemon_live=True))
    assert "-$0.08 net so far" in out and "$-0" not in out
    near_zero = [dict(CLAUDE, providers=[_prov(list_price_saved_usd=0.001)])]
    assert "about $0 so far" in "\n".join(summary_lines({}, near_zero, daemon_live=True))


def test_cmd_status_prints_summary_and_details(monkeypatch):
    from toolrecall.cli import stats as cli_stats

    monkeypatch.setattr("toolrecall.cache.get_stats", lambda: dict(STATS))
    monkeypatch.setattr("toolrecall.telemetry.light_stats.resolve_db", lambda *a: "/nonexistent.db")
    monkeypatch.setattr("toolrecall.telemetry.light_stats.agent_stats", lambda db: [])
    monkeypatch.setattr(
        "toolrecall.telemetry.light_stats.file_cache_totals", lambda db: dict(STATS)
    )
    monkeypatch.setattr(
        "toolrecall.telemetry.agent_activity.collect", lambda *a, **k: [dict(CLAUDE)]
    )
    monkeypatch.setattr(cli_stats, "_daemon_running", lambda: True)

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["toolrecall", "status", *args])
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli_stats.cmd_status()
        return buf.getvalue()

    out = run()
    assert "WHAT TOOLRECALL DID FOR YOU (last 24h)" in out
    assert "157.8K tokens" in out
    assert "More: toolrecall status --details" in out
    assert "DETAILS" not in out and "sync_url" not in out and "context_estimate" not in out

    out = run("--details")
    assert "DETAILS" in out and "file_cache" in out and "32.0%" in out


def test_heading_names_the_window():
    def head(period, since=None):
        return summary_lines({}, [], True, period, since)[2]

    assert head("day") == "WHAT TOOLRECALL DID FOR YOU (last 24h)"
    assert head("week") == "WHAT TOOLRECALL DID FOR YOU (last 7 days)"
    assert head("month") == "WHAT TOOLRECALL DID FOR YOU (last 30 days)"
    assert head("total", 1_784_469_056.0).endswith("(all recorded history, since 2026-07-19)")
    assert head("total").endswith("(all recorded history)")  # no records: no date claimed


def test_empty_window_hint_points_at_longer_windows():
    day = "\n".join(summary_lines({}, [], True, "day"))
    assert "No agent activity in the last 24h. Try: toolrecall status --week" in day
    week = "\n".join(summary_lines({}, [], True, "week"))
    assert "No agent activity recorded in this period." in week


def _status(monkeypatch, *args):
    from toolrecall.cli import stats as cli_stats

    seen = {}

    def fake_collect(days, **kw):
        seen.update(days=days, max_bytes=kw.get("max_bytes"))
        kw["info"]["since"] = 1_784_469_056.0
        return [dict(CLAUDE)]

    monkeypatch.setattr("toolrecall.cache.get_stats", lambda: dict(STATS))
    monkeypatch.setattr("toolrecall.telemetry.light_stats.resolve_db", lambda *a: "/nonexistent.db")
    monkeypatch.setattr("toolrecall.telemetry.light_stats.agent_stats", lambda db: [])
    monkeypatch.setattr(
        "toolrecall.telemetry.light_stats.file_cache_totals", lambda db: dict(STATS)
    )
    monkeypatch.setattr("toolrecall.telemetry.agent_activity.collect", fake_collect)
    monkeypatch.setattr(cli_stats, "_daemon_running", lambda: True)
    monkeypatch.setattr(sys, "argv", ["toolrecall", "status", *args])
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli_stats.cmd_status()
    return buf.getvalue(), seen


def test_status_period_option_and_shortcuts(monkeypatch):
    for args, days, label in (
        ((), 1.0, "last 24h"),
        (("--period", "week"), 7.0, "last 7 days"),
        (("--period=monthly",), 30.0, "last 30 days"),
        (("--week",), 7.0, "last 7 days"),
        (("--total",), 36500.0, "all recorded history, since 2026-07-19"),
    ):
        out, seen = _status(monkeypatch, *args)
        assert seen["days"] == days, args
        assert label in out, args
    # wider windows may parse more of the usage log than the 24h default
    assert _status(monkeypatch, "--total")[1]["max_bytes"] > _status(monkeypatch)[1]["max_bytes"]


def test_status_rejects_an_unknown_period(monkeypatch, capsys):
    import pytest

    with pytest.raises(SystemExit) as e:
        _status(monkeypatch, "--period", "fortnight")
    assert e.value.code == 2
    assert "unknown period 'fortnight' (use: day, week, month, total)" in capsys.readouterr().err


def test_longer_window_hint_only_on_the_default_view(monkeypatch):
    assert "--week | --month | --total" in _status(monkeypatch)[0]
    assert "--week | --month | --total" not in _status(monkeypatch, "--week")[0]


def test_period_parsing_is_forgiving_and_last_flag_wins():
    from toolrecall.telemetry import periods

    assert periods.parse_args([])[0].key == "day"
    assert periods.parse_args(["--details", "--MONTH".lower()])[0].key == "month"
    assert periods.parse_args(["--week", "--period", "all"])[0].key == "total"
    assert periods.parse_args(["--period"])[1] is not None  # missing value
    assert periods.next_period("total") == "day" and periods.next_period("bogus") == "day"


def test_single_request_is_not_pluralised():
    out = "\n".join(
        summary_lines({}, [dict(CLAUDE, providers=[_prov(requests=1, sessions=1)])], True)
    )
    assert "Anthropic — 1 request in 1 session ·" in out
