"""Working-set sticky state must not change what an identical rerun sends.

Regression for the replay conflict found in review (2026-11-29): sticky
evictions were stored globally and replayed into every request carrying the
same tool-call id and content. On an identical rerun of a recorded session,
evictions made by run 1's LATER waves were applied to run 2's EARLIER turns,
so those request bodies differed from run 1 and the forward-proxy replay cache
(keyed on the body after working-set rewriting) missed from that turn on.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from toolrecall.proxy import working_set_policy as ws_policy


@pytest.fixture(autouse=True)
def _ws_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TOOLRECALL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_CONFIG", str(tmp_path / "ws.json"))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_DECISIONS", str(tmp_path / "decisions.jsonl"))
    monkeypatch.setenv("TOOLRECALL_FORWARD_WORKING_SET", "true")
    # Pin the Anthropic opt-in to its shipped default. Without this the test
    # read the developer's own toolrecall.toml: with working_set_anthropic =
    # true there, the /v1/messages body was evicted and the test failed on
    # that machine only. TOOLRECALL_CONFIG is merged last, so it wins.
    monkeypatch.delenv("TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC", raising=False)
    cfg = tmp_path / "toolrecall.toml"
    cfg.write_text("[forward_proxy]\nworking_set_anthropic = false\n")
    monkeypatch.setenv("TOOLRECALL_CONFIG", str(cfg))
    ws_policy._STATE_CACHE.clear()
    ws_policy._LAST_REFUSAL.clear()
    ws_policy._LAST_PRUNE.clear()
    yield


def _openai_turn(n_tools: int, prompt: str = "fix the bug") -> dict:
    msgs: list[dict] = [
        {"role": "system", "content": "You are a coding agent."},
        {"role": "user", "content": prompt},
    ]
    for i in range(n_tools):
        msgs.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {
                            "name": "terminal",
                            "arguments": json.dumps({"command": f"grep -rn sym{i} ."}),
                        },
                    }
                ],
            }
        )
        msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "content": f"hit{i} " * 3000})
    return {"model": "deepseek", "messages": msgs}


def _send(env: dict) -> bytes:
    out, _stats = ws_policy._maybe_working_set_body(json.dumps(env).encode("utf-8"))
    return out


def test_identical_openai_rerun_sends_identical_bodies_every_turn():
    turns = [_openai_turn(n) for n in range(1, 26)]
    run1 = [_send(t) for t in turns]
    assert any(ws_policy.ws.POINTER_MARKER.encode() in b for b in run1), "no wave fired in run 1"
    run2 = [_send(t) for t in turns]
    for idx, (a, b) in enumerate(zip(run1, run2)):
        assert a == b, f"turn {idx + 1}: rerun body differs from run 1"


def test_evictions_do_not_leak_into_another_conversation():
    for n in range(1, 26):
        _send(_openai_turn(n, prompt="task A"))
    # Conversation B reuses the same tool-call ids and outputs, below the trigger.
    env_b = _openai_turn(6, prompt="task B")
    raw_b = json.dumps(env_b).encode("utf-8")
    out_b, stats_b = ws_policy._maybe_working_set_body(raw_b)
    assert stats_b is None
    assert out_b == raw_b


def test_sticky_replay_still_applies_to_later_turns_of_same_conversation():
    bodies = [_send(_openai_turn(n)) for n in range(1, 26)]
    wave_idx = next(i for i, b in enumerate(bodies) if ws_policy.ws.POINTER_MARKER.encode() in b)
    later = json.loads(_send(_openai_turn(26)))
    wave = json.loads(bodies[wave_idx])
    marker = ws_policy.ws.POINTER_MARKER
    evicted = [
        i
        for i, m in enumerate(wave["messages"])
        if isinstance(m.get("content"), str) and marker in m["content"]
    ]
    assert evicted
    # Every pointer the wave sent is resent unchanged on later turns.
    for i in evicted:
        assert later["messages"][i] == wave["messages"][i]


def _anthropic_turn(n_tools: int) -> dict:
    cc = {"type": "ephemeral", "ttl": "1h"}
    msgs: list[dict] = [{"role": "user", "content": [{"type": "text", "text": "Investigate."}]}]
    for i in range(n_tools):
        msgs.append(
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": f"toolu_{i:03d}",
                        "name": "Bash",
                        "input": {"command": f"pytest tests/test_{i}.py"},
                    }
                ],
            }
        )
        msgs.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": f"toolu_{i:03d}",
                        "content": f"PASSED {i}\n" * 400,
                    }
                ],
            }
        )
    env = {
        "model": "claude",
        "system": [{"type": "text", "text": "sys", "cache_control": dict(cc)}],
        "messages": copy.deepcopy(msgs),
    }
    env["messages"][-1]["content"][-1]["cache_control"] = dict(cc)
    if len(env["messages"]) >= 2:
        env["messages"][-2]["content"][-1]["cache_control"] = dict(cc)
    return env


def test_identical_anthropic_rerun_sends_identical_bodies_every_turn(tmp_path: Path):
    (tmp_path / "ws.json").write_text(
        json.dumps(
            {
                "anthropic_enabled": True,
                "trigger_tokens": 3_000,
                "target_tokens": 1_000,
                "min_batch_tokens": 1_000,
                "protect_last": 2,
            }
        ),
        encoding="utf-8",
    )
    turns = [_anthropic_turn(n) for n in range(1, 30)]
    run1 = [_send(t) for t in turns]
    assert sum(ws_policy.ws.POINTER_MARKER.encode() in b for b in run1) > 1
    run2 = [_send(t) for t in turns]
    for idx, (a, b) in enumerate(zip(run1, run2)):
        assert a == b, f"turn {idx + 1}: rerun body differs from run 1"


def test_messages_path_is_anthropic_even_without_anthropic_markers():
    env = _openai_turn(25)
    raw = json.dumps(env).encode("utf-8")
    # Anthropic is opt-in: on /v1/messages the body must be left alone ...
    out, stats = ws_policy._maybe_working_set_body(raw, "/v1/messages")
    assert stats is None and out == raw
    # ... while the same body on chat/completions follows the OpenAI default.
    _, stats = ws_policy._maybe_working_set_body(raw, "/v1/chat/completions")
    assert stats is not None and stats["evicted_messages"] > 0


def test_replay_refreshes_archived_blobs_the_conversation_still_names(tmp_path: Path):
    import os
    import time

    for n in range(1, 26):
        _send(_openai_turn(n))
    blob_dir = tmp_path / "data" / "ws_evicted"
    blobs = sorted(blob_dir.glob("*.txt"))
    assert blobs
    old = time.time() - 6 * 86400
    for b in blobs:
        os.utime(b, (old, old))
    ws_policy._LAST_TOUCH.clear()
    _send(_openai_turn(26))
    refreshed = [b for b in blobs if b.stat().st_mtime > old + 86400]
    assert refreshed, "no referenced blob had its mtime refreshed"
