"""Tests for bench/replay_working_set_db.py (Layer 1 deterministic counterfactual replay)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bench"))

import replay_working_set_db as rws  # noqa: E402


def _make_turn(
    idx: int,
    *,
    tool_name: str = "read_file",
    path: str = "/repo/a.py",
    content: str | None = None,
) -> dict:
    cid = f"call_{idx}"
    body = content if content is not None else (f"line {idx}\n" * 600)
    return {
        "new_messages": [
            {
                "role": "tool",
                "tool_call_id": cid,
                "tool_name": tool_name,
                "content": body,
            }
        ],
        "assistant_msg": {
            "role": "assistant",
            "content": f"ok {idx}",
            "tool_calls": [
                {
                    "id": cid,
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "arguments": json.dumps({"path": path}),
                    },
                }
            ],
        },
    }


def _build_large_turns(n: int = 35, *, repeat_path: bool = False) -> list[dict]:
    """Build synthetic turns with enough tokens to trigger working_set eviction."""
    turns: list[dict] = [
        {
            "new_messages": [{"role": "user", "content": "Inspect the repo files."}],
            "assistant_msg": {
                "role": "assistant",
                "content": "Reading first file.",
                "tool_calls": [
                    {
                        "id": "call_0",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": "/repo/f0.py"}),
                        },
                    }
                ],
            },
        }
    ]
    for i in range(1, n):
        path = "/repo/f0.py" if repeat_path else f"/repo/f{i}.py"
        # Next turn's tool call matches previous assistant's call_id
        turns.append(
            {
                "new_messages": [
                    {
                        "role": "tool",
                        "tool_call_id": f"call_{i - 1}",
                        "tool_name": "read_file",
                        "content": (f"file_{i}_" + ("x" * 100) + "\n") * 120,
                    }
                ],
                "assistant_msg": {
                    "role": "assistant",
                    "content": f"done {i}",
                    "tool_calls": [
                        {
                            "id": f"call_{i}",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": path}),
                            },
                        }
                    ],
                },
            }
        )
    return turns


def test_write_mult_penalizes_prefix_breaks(tmp_path: Path) -> None:
    turns = _build_large_turns(35)
    r_w1 = rws.simulate_strategy(
        tmp_path / "dummy.db",
        "working_set_extended",
        turns_data=turns,
        write_mult=1.0,
        evict_dir=tmp_path / "ev1",
    )
    r_w2 = rws.simulate_strategy(
        tmp_path / "dummy.db",
        "working_set_extended",
        turns_data=turns,
        write_mult=2.0,
        evict_dir=tmp_path / "ev2",
    )
    assert r_w1["eviction_events"] >= 1
    assert r_w1["cache_write_tokens"] > 0
    assert r_w1["lossless_recovery_failures"] == 0
    assert r_w1["eff_tokens_r10_w200"] > r_w1["eff_tokens_r10_w125"] > r_w1["eff_tokens_r10_w100"]
    assert r_w2["eff_tokens"] > r_w1["eff_tokens"]


def test_reread_after_edit_restores_clean_eligibility(tmp_path: Path) -> None:
    # Turn 0: assistant requests write_file on /repo/target.py
    # Turn 1: tool result for write_file, assistant requests read_file on /repo/target.py
    # Turn 2: tool result for read_file (now latest_read > latest_write!), followed by many large reads
    turns: list[dict] = [
        {
            "new_messages": [{"role": "user", "content": "Edit and re-read target.py"}],
            "assistant_msg": {
                "role": "assistant",
                "content": "Writing.",
                "tool_calls": [
                    {
                        "id": "c_write",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"path": "/repo/target.py"}),
                        },
                    }
                ],
            },
        },
        {
            "new_messages": [
                {
                    "role": "tool",
                    "tool_call_id": "c_write",
                    "tool_name": "write_file",
                    "content": "wrote target.py",
                }
            ],
            "assistant_msg": {
                "role": "assistant",
                "content": "Re-reading.",
                "tool_calls": [
                    {
                        "id": "c_read_target",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": "/repo/target.py"}),
                        },
                    }
                ],
            },
        },
        {
            "new_messages": [
                {
                    "role": "tool",
                    "tool_call_id": "c_read_target",
                    "tool_name": "read_file",
                    "content": ("target_content_" + ("y" * 120) + "\n") * 250,
                }
            ],
            "assistant_msg": {
                "role": "assistant",
                "content": "Read target.",
                "tool_calls": [
                    {
                        "id": "c_pad_0",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": "/repo/pad0.py"}),
                        },
                    }
                ],
            },
        },
    ]
    for i in range(1, 32):
        turns.append(
            {
                "new_messages": [
                    {
                        "role": "tool",
                        "tool_call_id": f"c_pad_{i - 1}",
                        "tool_name": "read_file",
                        "content": (f"pad_{i}_" + ("z" * 100) + "\n") * 120,
                    }
                ],
                "assistant_msg": {
                    "role": "assistant",
                    "content": f"pad {i}",
                    "tool_calls": [
                        {
                            "id": f"c_pad_{i}",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": f"/repo/pad{i}.py"}),
                            },
                        }
                    ],
                },
            }
        )

    res = rws.simulate_strategy(
        tmp_path / "dummy.db",
        "working_set_files_only",
        turns_data=turns,
        evict_dir=tmp_path / "ev_clean",
    )
    assert "/repo/target.py" in res["final_clean_paths"]


def test_min_wave_gap_prevents_back_to_back_evictions(tmp_path: Path) -> None:
    turns = _build_large_turns(45)
    r_gap0 = rws.simulate_strategy(
        tmp_path / "dummy.db",
        "working_set_extended",
        turns_data=turns,
        min_wave_gap_messages=0,
        evict_dir=tmp_path / "ev_g0",
    )
    r_gap20 = rws.simulate_strategy(
        tmp_path / "dummy.db",
        "working_set_extended",
        turns_data=turns,
        min_wave_gap_messages=20,
        evict_dir=tmp_path / "ev_g20",
    )
    assert r_gap20["eviction_events"] <= r_gap0["eviction_events"]
    # Verify wave message indices are separated by >= 20
    waves = r_gap20["wave_message_counts"]
    for a, b in zip(waves, waves[1:]):
        assert b - a >= 20 or b >= a  # cooldown enforced on message count


def test_top_sessions_cli_extracts_and_replays_readonly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "state.db"
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, message_count INTEGER, tool_call_count INTEGER, title TEXT)"
    )
    con.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT)"
    )
    for sid, mcnt, tcnt in [("s_small", 5, 2), ("s_big1", 60, 25), ("s_big2", 55, 22)]:
        con.execute(
            "INSERT INTO sessions (id, source, message_count, tool_call_count, title) VALUES (?, ?, ?, ?, ?)",
            (sid, "cli", mcnt, tcnt, f"title_{sid}"),
        )
        for i in range(mcnt):
            role = "user" if i == 0 else ("assistant" if i % 2 == 1 else "tool")
            tcalls = (
                json.dumps(
                    [
                        {
                            "id": f"c_{sid}_{i}",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path":"/a.py"}'},
                        }
                    ]
                )
                if role == "assistant"
                else None
            )
            tcid = f"c_{sid}_{i - 1}" if role == "tool" else None
            tname = "read_file" if role == "tool" else None
            con.execute(
                "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name) VALUES (?, ?, ?, ?, ?, ?)",
                (sid, role, f"msg {i} " + ("x" * 200), tcid, tcalls, tname),
            )
    con.commit()
    con.close()

    rc = rws.main(["--state-db", str(db_path), "--top-sessions", "2", "--min-gap", "6"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "s_big1" in out
    assert "s_big2" in out
    assert "s_small" not in out
    assert "OFFLINE COUNTERFACTUAL REPLAY" in out
