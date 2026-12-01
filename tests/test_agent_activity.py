"""Per-agent 24h activity: any agent, any provider, measured numbers only."""

import csv
import json
import time

import pytest

from toolrecall.telemetry import agent_activity, usage_lane

HEADER = [
    "timestamp",
    "cache_status",
    "target_host",
    "target_path",
    "request_hash",
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
    "dedup_tokens",
    "cache_discount_usd",
    "prefix_hash",
    "cache_bust_tokens",
    "agent_id",
    "model",
    "session",
]


def _row(ts, host, agent, pt=1000, cost=0.0, status="STREAM", session="s1", model="m"):
    r = dict.fromkeys(HEADER, 0)
    r.update(
        timestamp=ts,
        cache_status=status,
        target_host=host,
        target_path="/v1/x",
        request_hash="h",
        prompt_tokens=pt,
        cost_usd=cost,
        agent_id=agent,
        model=model,
        session=session,
        prefix_hash="",
    )
    return r


@pytest.fixture
def logs(tmp_path):
    def write(rows, waves=()):
        csv_path = tmp_path / "proxy_usage.csv"
        with open(csv_path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=HEADER)
            w.writeheader()
            w.writerows(rows)
        dec = tmp_path / "decisions.jsonl"
        dec.write_text("".join(json.dumps(o) + "\n" for o in waves))
        return str(csv_path), str(dec)

    return write


def _collect(logs, rows, waves=(), agent_stats=None):
    csv_path, dec = logs(rows, waves)
    return {
        e["agent"]: e
        for e in agent_activity.collect(
            1.0, usage_csv=csv_path, decisions_path=dec, agent_stats=agent_stats
        )
    }


def test_agent_key_groups_one_product():
    k = usage_lane.agent_key
    assert k("antigravity:swarm_worker") == "antigravity"
    assert k("hermes-agent") == "hermes"
    assert k("claude-code") == "claude-code"
    assert k("") == k("-") == k(None) == k("(none)") == "unattributed"


def test_each_agent_gets_its_own_provider_and_traffic(logs):
    now = time.time()
    rows = [
        _row(now - 100, "api.anthropic.com", "claude-code", session="a"),
        _row(now - 90, "api.anthropic.com", "claude-code", session="a"),
        _row(now - 80, "openrouter.ai", "hermes", cost=0.25, session="h"),
        _row(now - 70, "openrouter.ai", "hermes", cost=0.25, session="h"),
        # a third, unknown provider: still listed, never silently dropped
        _row(now - 60, "generativelanguage.googleapis.com", "agy", session="g"),
        # replay: answered from api_cache, never reached the provider
        _row(now - 50, "openrouter.ai", "hermes", status="HIT", session="h"),
    ]
    got = _collect(logs, rows)
    cc = got["claude-code"]["providers"][0]
    assert (cc["provider"], cc["requests"], cc["billed"], cc["sessions"]) == (
        "anthropic",
        2,
        0.0,
        1,
    )
    h = got["hermes"]["providers"][0]
    assert (h["provider"], h["requests"], h["replayed"]) == ("openai", 2, 1)
    assert h["billed"] == pytest.approx(0.5)
    agy = got["agy"]["providers"][0]
    assert agy["provider"] == "generativelanguage.googleapis.com"
    assert agy["removed"] == 0 and agy["list_price_saved_usd"] is None


def test_removal_is_attributed_per_agent_and_provider(logs):
    now = time.time()
    rows = [
        _row(now - 300, "openrouter.ai", "hermes", pt=100_000, session="h1"),
        _row(now - 100, "openrouter.ai", "hermes", pt=40_000, session="h1"),
        # another agent on the SAME provider must not inherit hermes's wave
        _row(now - 300, "openrouter.ai", "codex", pt=100_000, session="c1"),
        _row(now - 100, "openrouter.ai", "codex", pt=101_000, session="c1"),
    ]
    waves = [
        {
            "ts": now - 200,
            "allowed": True,
            "provider": "openai",
            "agent": "hermes",
            "session": "h1",
            "saved_tokens": 30_000,
        }
    ]
    got = _collect(logs, rows, waves)
    assert got["hermes"]["providers"][0]["removed"] == 60_000  # measured 100K -> 40K
    assert got["hermes"]["providers"][0]["waves_measured"] == 1
    assert got["codex"]["providers"][0]["removed"] == 0


def _stat(agent, category, hits, misses, age_h=1.0):
    return {
        "agent_id": agent,
        "category": category,
        "hits": hits,
        "misses": misses,
        "updated_at": time.time() - age_h * 3600,
    }


def test_cache_reads_exclude_llm_passthrough_and_cover_agents_without_traffic(logs):
    stats = [
        _stat("antigravity:swarm_worker", "file_cache", 600, 1200),
        _stat("antigravity", "file_cache", 10, 0),
        _stat("antigravity", "llm_passthrough", 0, 9999),
        _stat("hermes-agent", "mcp_dedup", 3, 0),
        _stat("toolrecall-probe", "file_cache", 0, 2),
    ]
    got = _collect(logs, [], agent_stats=stats)
    assert got["antigravity"]["reads"] == {"hits": 610, "misses": 1200}
    assert got["antigravity"]["providers"] == []
    assert got["hermes"]["reads"] == {"hits": 3, "misses": 0}
    assert "toolrecall-probe" not in got  # internal caller, not an agent


def test_idle_agents_are_omitted_automatically(logs):
    """Only agents with proxy requests or tool reads inside the window appear."""
    now = time.time()
    rows = [
        _row(now - 100, "api.anthropic.com", "claude-code"),
        _row(now - 3 * 86400, "api.anthropic.com", "old-proxy-agent"),
    ]
    stats = [
        _stat("antigravity", "file_cache", 668, 1235, age_h=283),  # last read 12 days ago
        _stat("codex", "file_cache", 4, 1, age_h=2),  # read 2 hours ago
        {"agent_id": "no-timestamp", "category": "file_cache", "hits": 1, "misses": 0},
    ]
    got = _collect(logs, rows, agent_stats=stats)
    assert set(got) == {"claude-code", "codex"}


def test_stale_read_counters_are_not_shown_for_an_active_agent(logs):
    """claude-code is active via the proxy, but its tool-read counters are a month
    old: the block must not present them under a "last 24h" heading."""
    now = time.time()
    rows = [_row(now - 100, "api.anthropic.com", "claude-code")]
    got = _collect(logs, rows, agent_stats=[_stat("claude-code", "file_cache", 10, 0, age_h=617)])
    assert got["claude-code"]["reads"] is None
    assert got["claude-code"]["providers"][0]["requests"] == 1


def test_an_idle_agent_returns_when_it_works_again(logs):
    idle = _collect(logs, [], agent_stats=[_stat("agy", "file_cache", 5, 5, age_h=100)])
    assert "agy" not in idle
    busy = _collect(logs, [], agent_stats=[_stat("agy", "file_cache", 6, 5, age_h=0.01)])
    assert busy["agy"]["reads"] == {"hits": 6, "misses": 5}


def test_busiest_agent_first_and_old_rows_ignored(logs):
    now = time.time()
    rows = [
        _row(now - 100, "api.anthropic.com", "a"),
        _row(now - 90, "api.anthropic.com", "b"),
        _row(now - 80, "api.anthropic.com", "b"),
        _row(now - 3 * 86400, "api.anthropic.com", "old"),
    ]
    csv_path, dec = logs(rows)
    out = agent_activity.collect(1.0, usage_csv=csv_path, decisions_path=dec, agent_stats=[])
    assert [e["agent"] for e in out] == ["b", "a"]


def test_unreadable_logs_give_empty_not_an_exception(tmp_path):
    out = agent_activity.collect(
        1.0, usage_csv=str(tmp_path / "missing.csv"), decisions_path=str(tmp_path / "m.jsonl")
    )
    assert out == []


def test_agent_filter_survives_rows_of_other_agents(logs):
    """Regression: the row loop once overwrote the ``agent`` filter with each
    row's own agent, so wave attribution followed whichever row came last."""
    now = time.time()
    rows = [
        _row(now - 300, "api.anthropic.com", "claude-code", pt=100_000, session="c"),
        _row(now - 100, "api.anthropic.com", "claude-code", pt=40_000, session="c"),
        # the LAST row belongs to another agent
        _row(now - 50, "api.anthropic.com", "codex", pt=10_000, session="x"),
    ]
    waves = [
        {
            "ts": now - 200,
            "allowed": True,
            "provider": "anthropic",
            "agent": "claude-code",
            "session": "c",
            "saved_tokens": 30_000,
        }
    ]
    got = _collect(logs, rows, waves)
    assert got["claude-code"]["providers"][0]["removed"] == 60_000
    assert got["codex"]["providers"][0]["removed"] == 0
