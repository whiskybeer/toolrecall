"""Regression tests for Commit 3: Working-Set archival, clean re-reads, and wave guards."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from toolrecall import working_set as ws
from toolrecall.proxy import usage, working_set_policy as wsp


def test_file_and_superseded_archival_0600_and_pointer_fallback(tmp_path: Path):
    pre_body = "def v1():\n    return " + ("a" * 2000)
    clean_body = "def stable():\n    return " + ("b" * 2000)
    msgs = [
        {"role": "user", "content": "check"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "r1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"/repo/old.py"}'},
                },
                {
                    "id": "r2",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"/repo/clean.py"}'},
                },
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "r1",
            "tool_name": "read_file",
            "content": json.dumps({"content": pre_body}),
        },
        {
            "role": "tool",
            "tool_call_id": "r2",
            "tool_name": "read_file",
            "content": json.dumps({"content": clean_body}),
        },
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "w1",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": '{"path":"/repo/old.py","content":"x"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "w1",
            "tool_name": "write_file",
            "content": '{"ok": true}',
        },
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": "ok"},
    ]

    clean = ws.transcript_clean_paths(msgs)
    assert clean == {"/repo/clean.py"}
    plan = ws.plan_eviction(
        msgs,
        clean_paths=clean,
        target_tokens=100,
        min_batch_tokens=100,
        protect_last=2,
        expected_turns=5,
        evict_superseded_files=True,
    )
    assert plan.allowed
    evict_dir = tmp_path / "ws_evicted"
    out, stats = ws.apply_eviction(msgs, plan, evict_dir=evict_dir)

    assert "archived at" in out[2]["content"]
    assert "archived at" in out[3]["content"]
    archived_files = list(evict_dir.glob("*.txt"))
    contents = {p.read_text(encoding="utf-8") for p in archived_files}
    assert pre_body in contents
    assert clean_body in contents
    for p in archived_files:
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600


def test_transcript_clean_paths_post_edit_reread_and_relative_collision():
    def _tc_pair(cid: str, tool: str, args: dict, body: str):
        return [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": tool, "arguments": json.dumps(args)},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": cid, "tool_name": tool, "content": body},
        ]

    msgs = (
        [{"role": "user", "content": "start"}]
        # Relative edit matches absolute read of /repo/src/a.py; not re-read yet -> dirty
        + _tc_pair(
            "r_a", "read_file", {"path": "/repo/src/a.py"}, json.dumps({"content": "v1" * 200})
        )
        + _tc_pair(
            "r_other",
            "read_file",
            {"path": "/repo/src/other_a.py"},
            json.dumps({"content": "o" * 200}),
        )
        + _tc_pair("w_rel", "edit_file", {"path": "src/a.py"}, "ok")
    )
    clean_before = ws.transcript_clean_paths(msgs)
    assert "/repo/src/a.py" not in clean_before
    assert "/repo/src/other_a.py" in clean_before

    # Post-edit re-read makes /repo/src/a.py clean again
    msgs2 = msgs + _tc_pair(
        "r_a2", "read_file", {"path": "/repo/src/a.py"}, json.dumps({"content": "v2" * 200})
    )
    clean_after = ws.transcript_clean_paths(msgs2)
    assert "/repo/src/a.py" in clean_after


def test_pointer_overhead_subtracted_in_plan_and_apply(tmp_path: Path):
    big = "line\n" * 600  # 3000 chars = 750 tokens
    raw_tok = ws.estimate_tokens(big)
    msgs = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "r1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"/repo/big.py"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "r1",
            "tool_name": "read_file",
            "content": json.dumps({"content": big}),
        },
        {"role": "user", "content": "tail"},
        {"role": "assistant", "content": "tail"},
    ]
    plan = ws.plan_eviction(
        msgs,
        clean_paths={"/repo/big.py"},
        target_tokens=10,
        min_batch_tokens=100,
        protect_last=2,
        expected_turns=10,
        cache_ratio=0.10,
    )
    assert plan.allowed
    assert 0 < plan.saved_tokens < raw_tok

    _, stats = ws.apply_eviction(msgs, plan, evict_dir=tmp_path / "ws_evicted")
    assert 0 < stats["saved_tokens"] < raw_tok

    # Tiny body whose pointer would be larger than itself is never claimed as savings
    tiny = "small"
    msgs_tiny = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "rt",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"/repo/tiny.py"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "rt",
            "tool_name": "read_file",
            "content": json.dumps({"content": tiny}),
        },
        {"role": "user", "content": "tail"},
        {"role": "assistant", "content": "tail"},
    ]
    tiny_plan = ws.plan_eviction(
        msgs_tiny,
        clean_paths={"/repo/tiny.py"},
        target_tokens=0,
        min_batch_tokens=1,
        protect_last=2,
        cache_ratio=0.10,
    )
    assert tiny_plan.allowed is False
    assert "pointer overhead" in tiny_plan.reason


def test_min_wave_gap_messages_cooldown_blocks_then_allows(tmp_path: Path, monkeypatch):
    dec = tmp_path / "decisions.jsonl"
    monkeypatch.setenv("TOOLRECALL_FORWARD_WORKING_SET", "true")
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_DECISIONS", str(dec))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_CONFIG", str(tmp_path / "cfg.json"))
    (tmp_path / "cfg.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "trigger_tokens": 500,
                "target_tokens": 100,
                "min_batch_tokens": 200,
                "protect_last": 2,
                "expected_turns": 15,
                "min_wave_gap_messages": 6,
            }
        )
    )
    blob = "def fn():\n    return 1\n" * 120

    def _pair(i: int):
        return [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"c{i}",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": f"/repo/f{i}.py"}),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": f"c{i}",
                "content": json.dumps({"content": f"# {i}\n" + blob}),
            },
        ]

    # Turn 1: 7 messages -> Wave 1 fires
    m1 = (
        [{"role": "user", "content": "start"}]
        + _pair(0)
        + _pair(1)
        + [
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "next"},
        ]
    )
    _, st1 = wsp._maybe_working_set_body(
        json.dumps({"model": "openai/gpt-test", "messages": m1}).encode(),
        "/v1/chat/completions",
        run_id="sess-cd",
    )
    assert st1 is not None and st1["evicted_messages"] >= 1

    # Turn 2: +2 messages (gap = 2 < 6) -> blocked by cooldown (replays Wave 1 sticky only)
    m2 = m1 + _pair(2)
    _, st2 = wsp._maybe_working_set_body(
        json.dumps({"model": "openai/gpt-test", "messages": m2}).encode(),
        "/v1/chat/completions",
        run_id="sess-cd",
    )
    assert st2 is not None and st2["evicted_messages"] == 0
    recs = [json.loads(line) for line in dec.read_text().splitlines() if line.strip()]
    assert any("wave cooldown" in r.get("reason", "") for r in recs)

    # Turn 3: +6 messages total since Wave 1 (13 - 7 = 6 >= 6) -> Wave 2 fires
    m3 = m2 + _pair(3) + _pair(4)
    _, st3 = wsp._maybe_working_set_body(
        json.dumps({"model": "openai/gpt-test", "messages": m3}).encode(),
        "/v1/chat/completions",
        run_id="sess-cd",
    )
    assert st3 is not None and st3["evicted_messages"] >= 1


def test_measure_pending_wave_hit_and_cache_write_zero_fallback(tmp_path: Path, monkeypatch):
    with usage._WAVE_STATE_LOCK:
        usage._LAST_PROMPT.clear()
        usage._PENDING_WAVE.clear()
    csv_path = tmp_path / "usage.csv"
    dec_path = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", str(csv_path))
    monkeypatch.setattr(
        "toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec_path
    )

    # Prime session prompt on miss, arm wave, inject HIT with bogus prompt -> HIT must not disturb state
    usage._log_proxy_usage(
        "STREAM",
        "openrouter.ai",
        "/v1/chat/completions",
        "h1",
        usage={"prompt_tokens": 100_000, "completion_tokens": 50},
        session="s-fb",
        model="deepseek/test",
    )
    usage.note_wave("s-fb", 30_000, 10_000)
    usage._log_proxy_usage(
        "HIT",
        "openrouter.ai",
        "/v1/chat/completions",
        "h_hit",
        usage={"prompt_tokens": 999_999, "completion_tokens": 50},
        session="s-fb",
        model="deepseek/test",
    )
    assert usage._LAST_PROMPT["s-fb"] == 100_000
    assert "s-fb" in usage._PENDING_WAVE

    # Next STREAM has cache_write_tokens=0 (OpenAI/OpenRouter style): tail falls back to prompt - cache_read
    usage._log_proxy_usage(
        "STREAM",
        "openrouter.ai",
        "/v1/chat/completions",
        "h2",
        usage={
            "prompt_tokens": 60_000,
            "completion_tokens": 50,
            "prompt_tokens_details": {"cached_tokens": 45_000},
        },
        session="s-fb",
        model="deepseek/test",
    )
    recs = [json.loads(line) for line in dec_path.read_text().splitlines() if line.strip()]
    measured = [r for r in recs if r.get("type") == "wave_measured"]
    assert len(measured) == 1
    assert measured[0]["measured_drop"] == 40_000
    assert measured[0]["measured_tail"] == 15_000
