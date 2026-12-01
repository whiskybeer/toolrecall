"""`toolrecall status` / shared 24h summary — plain words, measured numbers only."""

import io
import sys
from contextlib import redirect_stdout

from toolrecall.telemetry.summary import summary_lines

LANE = {
    "requests": 1_204,
    "sessions": 4,
    "evicted": 157_800,
    "waves_measured": 3,
    "evicted_estimated": 91_000,
    "calibration": 1.73,
    "peak_prompt": 546_500,
    "counterfactual_peak": 705_000,
    "list_price_saved_usd": 18.22,
}
STATS = {"file_cache": {"hits": 320, "misses": 680, "hit_rate": "32.0%"}}


def test_summary_plain_words_and_one_number_per_question():
    out = "\n".join(summary_lines(STATS, LANE, {}, daemon_live=True))
    assert out.startswith("ToolRecall  ● running")
    assert "Removed from prompts   157.8K tokens, measured by Anthropic (3 clean-ups)" in out
    assert "546.5K — would have been 705.0K without ToolRecall (22% smaller)" in out
    assert "$18.22 — what the removed tokens would cost on an API key" in out
    assert "1,204 requests in 4 sessions" in out
    assert "320 of 1,000 answered from cache (32%)" in out
    # diagnostics and jargon stay out
    for word in ("91.0K", "1.73", "wave", "lane", "calibration", "eq-work", "kept_off_wire"):
        assert word not in out


def test_summary_daemon_down_says_how_to_start():
    out = "\n".join(summary_lines({}, {}, {}, daemon_live=False))
    assert "daemon not running" in out and "toolrecall daemon" in out
    assert "no requests through the ToolRecall proxy" in out
    assert "File reads" not in out  # no reads -> no line, not "0 of 0"


def test_cmd_status_prints_summary_and_details(monkeypatch):
    from toolrecall.cli import stats as cli_stats

    monkeypatch.setattr("toolrecall.cache.get_stats", lambda: dict(STATS))
    monkeypatch.setattr("toolrecall.cache.get_agent_stats", lambda: [])
    monkeypatch.setattr(
        "toolrecall.telemetry.usage_lane.anthropic_lane",
        lambda hours, measured_only=False: dict(LANE) if measured_only else {"evicted": 1},
    )
    monkeypatch.setattr(
        "toolrecall.telemetry.lane_savings.lane_savings", lambda *a, **k: {"hermes": {}}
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
    assert "157.8K tokens" in out  # measured_only lane was requested
    assert "More: toolrecall status --details" in out
    assert "DETAILS" not in out and "sync_url" not in out and "context_estimate" not in out

    out = run("--details")
    assert "DETAILS" in out and "file_cache" in out and "32.0%" in out


def test_summary_negative_value_is_explained_not_hidden():
    lane = dict(LANE, list_price_saved_usd=-0.0812)
    out = "\n".join(summary_lines({}, lane, {}, daemon_live=True))
    assert "-$0.08 net so far" in out and "$-0" not in out
