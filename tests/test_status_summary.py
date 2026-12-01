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
    assert "No agent activity recorded yet" in out


def test_summary_negative_value_is_explained_not_hidden():
    agents = [dict(CLAUDE, providers=[_prov(list_price_saved_usd=-0.0812)])]
    out = "\n".join(summary_lines({}, agents, daemon_live=True))
    assert "-$0.08 net so far" in out and "$-0" not in out
    near_zero = [dict(CLAUDE, providers=[_prov(list_price_saved_usd=0.001)])]
    assert "about $0 so far" in "\n".join(summary_lines({}, near_zero, daemon_live=True))


def test_cmd_status_prints_summary_and_details(monkeypatch):
    from toolrecall.cli import stats as cli_stats

    monkeypatch.setattr("toolrecall.cache.get_stats", lambda: dict(STATS))
    monkeypatch.setattr("toolrecall.cache.get_agent_stats", lambda: [])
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
