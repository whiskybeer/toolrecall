"""Tests for fixed/extended working_set, chunk dedup, and offline state.db replay."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import replay_working_set_db as replay  # noqa: E402
from toolrecall import dedup, working_set as ws  # noqa: E402


def test_native_hermes_read_file_resolution_and_ephemeral_eviction(tmp_path: Path):
    big_file = "def f():\n    return " + "x" * 20_000
    big_term = "PASSED test_case\n" * 6_000
    dirty_file = "def dirty():\n    return " + "y" * 20_000

    msgs = [
        {"role": "system", "content": "You are Hermes."},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_r1",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "/repo/a.py"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_r1",
            "tool_name": "read_file",
            "content": json.dumps(
                {"content": big_file, "total_lines": 2, "file_size": len(big_file)}
            ),
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_t1",
                    "type": "function",
                    "function": {
                        "name": "terminal",
                        "arguments": json.dumps({"command": "pytest -q"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_t1",
            "tool_name": "terminal",
            "content": json.dumps({"output": big_term, "exit_code": 0}),
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_r2",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "/repo/b.py"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_r2",
            "tool_name": "read_file",
            "content": json.dumps(
                {"content": dirty_file, "total_lines": 2, "file_size": len(dirty_file)}
            ),
        },
        {"role": "assistant", "content": "Done."},
        {"role": "user", "content": "Next question"},
    ]

    # Trigger gate holds below threshold
    below = ws.plan_eviction(
        msgs,
        clean_paths={"/repo/a.py"},
        trigger_tokens=100_000,
        target_tokens=5_000,
        min_batch_tokens=1_000,
        evict_ephemeral=True,
    )
    assert below.allowed is False
    assert "below trigger_tokens" in below.reason

    # Above trigger: evicts clean /repo/a.py and stale terminal, leaves dirty /repo/b.py alone
    plan = ws.plan_eviction(
        msgs,
        clean_paths={"/repo/a.py"},
        trigger_tokens=10_000,
        target_tokens=5_000,
        min_batch_tokens=10_000,
        cache_ratio=0.10,
        expected_turns=5,
        protect_last=2,
        evict_ephemeral=True,
    )
    assert plan.allowed is True
    assert 2 in plan.evict
    assert 4 in plan.evict
    assert 6 not in plan.evict

    evict_dir = tmp_path / "evicted"
    new_msgs, stats = ws.apply_eviction(msgs, plan, evict_dir=evict_dir)
    assert stats["evicted_messages"] == 2
    assert "/repo/a.py" in new_msgs[2]["content"]
    assert "Stale terminal output evicted" in new_msgs[4]["content"]
    assert list(evict_dir.glob("*.txt"))
    assert json.loads(new_msgs[6]["content"])["content"] == dirty_file

    # Idempotency: re-running find_file_bodies finds zero evictable bodies on already-evicted msgs
    cands_after = ws.find_file_bodies(new_msgs, clean_paths={"/repo/a.py"}, evict_ephemeral=True)
    assert [c for c in cands_after if c.clean] == []


def test_chunk_dedup_on_hermes_line_numbered_json():
    chunk_a = "\n".join(
        f"{i}|    row_{i:02d} = value_{i:02d} + offset_calculation" for i in range(1, 26)
    )
    chunk_b = "\n".join(
        f"{i + 40}|    row_{i:02d} = value_{i:02d} + offset_calculation" for i in range(1, 26)
    )
    extra = "\n".join(f"50| unique_tail_line_{k} = {k}" for k in range(1, 10))
    msgs = [
        {"role": "user", "content": "go"},
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": json.dumps({"content": chunk_a, "total_lines": 25}),
        },
        {
            "role": "tool",
            "tool_call_id": "c2",
            "content": json.dumps({"content": chunk_b + "\n" + extra, "total_lines": 34}),
        },
    ]
    out, stats = dedup.dedup_messages(
        msgs,
        min_chars=800,
        protect_last=0,
        chunk_dedup=True,
        chunk_min_chars=400,
        chunk_lines=25,
    )
    assert stats["blocks"] == 1
    assert stats["chars_saved"] > 400
    assert "[toolrecall dedup chunk:" in out[2]["content"]
    assert "unique_tail_line_1" in out[2]["content"]


def test_replay_working_set_db_synthetic(tmp_path: Path):
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, role TEXT, content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT)"
    )
    big_log = "\n".join(f"test_{i:03d} PASSED assertion_check_{i:03d}" for i in range(400))
    big_file = "\n".join(f"{i}| line_{i:03d} = {'x' * 60}" for i in range(1, 350))
    rows = [
        (1, "user", "Fix bugs", None, None, None),
        (
            2,
            "assistant",
            "",
            None,
            json.dumps(
                [{"id": "c1", "function": {"name": "read_file", "arguments": '{"path":"/r/a.py"}'}}]
            ),
            None,
        ),
        (3, "tool", json.dumps({"content": big_file}), "c1", None, "read_file"),
        (
            4,
            "assistant",
            "",
            None,
            json.dumps(
                [
                    {
                        "id": "c2",
                        "function": {"name": "terminal", "arguments": '{"command":"pytest"}'},
                    }
                ]
            ),
            None,
        ),
        (5, "tool", json.dumps({"output": big_log}), "c2", None, "terminal"),
        (
            6,
            "assistant",
            "",
            None,
            json.dumps(
                [
                    {
                        "id": "c3",
                        "function": {"name": "terminal", "arguments": '{"command":"pytest 2"}'},
                    }
                ]
            ),
            None,
        ),
        (7, "tool", json.dumps({"output": big_log + "\nFAILED x"}), "c3", None, "terminal"),
        (8, "assistant", "Final answer", None, None, None),
    ]
    con.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()

    res = replay.replay_db_all_strategies(db)
    by_strat = {r["strategy"]: r for r in res}
    assert by_strat["chunk_dedup_only"]["dedup_blocks"] >= 1
    assert by_strat["combined"]["spilled_count"] >= 1
    md = replay.format_replay_markdown({"synthetic": res})
    assert "OFFLINE COUNTERFACTUAL REPLAY (NOT LIVE BILLED)" in md


def test_ephemeral_web_search_and_web_extract_eviction(tmp_path: Path):
    search_body = '<untrusted_tool_result source="web_search">\n' + ("hit\n" * 600)
    extract_body = '<untrusted_tool_result source="web_extract">\n' + ("diff line\n" * 600)
    fetch_body = "docs content " * 300
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Fix django issue " + ("x" * 300)},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "w1",
                    "function": {
                        "name": "web_search",
                        "arguments": '{"query": "django ticket 12345"}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "w1", "tool_name": "web_search", "content": search_body},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "w2",
                    "function": {
                        "name": "web_extract",
                        "arguments": '{"urls": ["https://example.com/pr/1.diff"]}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "w2", "tool_name": "web_extract", "content": extract_body},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "w3",
                    "function": {
                        "name": "WebFetch",
                        "arguments": '{"url": "https://docs.example.com"}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "w3", "tool_name": "WebFetch", "content": fetch_body},
        {"role": "user", "content": "Recent follow-up"},
        {"role": "assistant", "content": "Working on it"},
    ]

    cands = ws.find_file_bodies(msgs, evict_ephemeral=True, min_ephemeral_chars=1024)
    assert [c.kind for c in cands] == ["web", "web", "web"]
    assert [c.label for c in cands] == [
        "django ticket 12345",
        "https://example.com/pr/1.diff",
        "https://docs.example.com",
    ]

    plan = ws.plan_eviction(
        msgs,
        protect_last=2,
        target_tokens=500,
        min_batch_tokens=200,
        evict_ephemeral=True,
        min_ephemeral_chars=1024,
    )
    assert plan.allowed
    assert plan.evict == (3, 5, 7)

    evict_dir = tmp_path / "evicted"
    out, stats = ws.apply_eviction(msgs, plan, evict_dir=evict_dir)
    assert stats["evicted_messages"] == 3
    assert stats["saved_tokens"] > 2000
    for idx, expected_label, orig_body in (
        (3, "django ticket 12345", search_body),
        (5, "https://example.com/pr/1.diff", extract_body),
        (7, "https://docs.example.com", fetch_body),
    ):
        assert "[toolrecall working-set] Stale web output evicted" in out[idx]["content"]
        assert expected_label in out[idx]["content"]
        archived = sorted(evict_dir.glob("*"))
        assert any(p.read_text(encoding="utf-8") == orig_body for p in archived)


def test_superseded_files_patch_results_and_tool_calls_accounting(tmp_path: Path):
    pre_edit = "def old():\n    return " + ("a" * 4_000)
    post_edit = "def new():\n    return " + ("b" * 4_000)
    patch_diff = json.dumps({"success": True, "diff": "+added line\n" * 60})
    big_exec_args = json.dumps({"code": "print(" + ("1+" * 400) + "0)"})

    msgs = [
        {"role": "system", "content": "sys"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "r_old",
                    "function": {"name": "read_file", "arguments": '{"path":"/repo/mod.py"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "r_old",
            "tool_name": "read_file",
            "content": json.dumps({"content": pre_edit}),
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "p1",
                    "function": {
                        "name": "patch",
                        "arguments": '{"path":"/repo/mod.py","old_string":"a","new_string":"b"}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "p1", "tool_name": "patch", "content": patch_diff},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "r_new",
                    "function": {"name": "read_file", "arguments": '{"path":"/repo/mod.py"}'},
                },
                {"id": "ex1", "function": {"name": "execute_code", "arguments": big_exec_args}},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "r_new",
            "tool_name": "read_file",
            "content": json.dumps({"content": post_edit}),
        },
        {"role": "user", "content": "Continue"},
        {"role": "assistant", "content": "Done"},
    ]

    # resident_tokens includes assistant tool_calls arguments
    assert ws.resident_tokens([msgs[5]]) > ws.estimate_tokens(big_exec_args)

    # Without evict_superseded_files: pre-edit snapshot stays dirty (superseded),
    # while post-edit re-read is clean once latest_read > latest_write.
    cands_default = ws.find_file_bodies(
        msgs, clean_paths=ws.transcript_clean_paths(msgs), evict_superseded_files=False
    )
    assert [c.clean for c in cands_default] == [False, True]

    # With evict_superseded_files + evict_ephemeral: pre-edit read becomes
    # file_superseded, patch result becomes ephemeral edit, and post-edit read is clean.
    cands_ext = ws.find_file_bodies(
        msgs,
        clean_paths=ws.transcript_clean_paths(msgs),
        evict_ephemeral=True,
        min_ephemeral_chars=384,
        evict_superseded_files=True,
    )
    assert [(c.index, c.kind, c.clean) for c in cands_ext] == [
        (2, "file_superseded", True),
        (4, "edit", True),
        (6, "file", True),
    ]
    assert cands_ext[1].label == "/repo/mod.py [ok]"

    plan = ws.plan_eviction(
        msgs,
        clean_paths=ws.transcript_clean_paths(msgs),
        target_tokens=500,
        min_batch_tokens=100,
        protect_last=2,
        expected_turns=5,
        evict_ephemeral=True,
        min_ephemeral_chars=384,
        evict_superseded_files=True,
    )
    assert plan.allowed
    assert plan.evict == (2, 4, 6)

    evict_dir = tmp_path / "evict"
    out, stats = ws.apply_eviction(msgs, plan, evict_dir=evict_dir)
    assert stats["evicted_messages"] == 3
    assert len(stats["evicted_map"]) == 3
    assert "[toolrecall working-set] Superseded file snapshot evicted" in out[2]["content"]
    assert "/repo/mod.py" in out[2]["content"]
    assert "archived at" in out[2]["content"]
    assert "[toolrecall working-set] Stale edit output evicted" in out[4]["content"]
    assert "/repo/mod.py [ok]" in out[4]["content"]
    assert "[toolrecall working-set] File body evicted" in out[6]["content"]
    assert "archived at" in out[6]["content"]
    assert any(p.read_text(encoding="utf-8") == "+added line\n" * 60 for p in evict_dir.glob("*"))
    assert any(p.read_text(encoding="utf-8") == pre_edit for p in evict_dir.glob("*"))
    assert any(p.read_text(encoding="utf-8") == post_edit for p in evict_dir.glob("*"))


def test_anthropic_tool_result_eviction_media_safety_and_sticky(tmp_path: Path):
    clean_text = "def helper():\n    return " + ("c" * 3_500)
    pre_edit = "def v1():\n    return " + ("x" * 3_500)
    post_edit = "def v2():\n    return " + ("y" * 3_500)
    bash_out = "PASSED test_something\n" * 80
    edit_out = "Updated /repo/edited.py cleanly\n" * 20
    glob_out = "\n".join(f"/repo/pkg/mod_{i:02d}.py" for i in range(40))
    web_out = "Documentation page contents " * 40
    big_b64 = "A" * 4_000

    msgs = [
        {"role": "user", "content": [{"type": "text", "text": "Inspect the repo."}]},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_clean",
                    "name": "Read",
                    "input": {"file_path": "/repo/clean.py"},
                },
                {
                    "type": "tool_use",
                    "id": "tu_pre",
                    "name": "Read",
                    "input": {"file_path": "/repo/edited.py"},
                },
                {
                    "type": "tool_use",
                    "id": "tu_bash",
                    "name": "Bash",
                    "input": {"command": "pytest -q"},
                },
                {
                    "type": "tool_use",
                    "id": "tu_glob",
                    "name": "Glob",
                    "input": {"pattern": "**/*.py", "path": "/repo/pkg"},
                },
                {
                    "type": "tool_use",
                    "id": "tu_web",
                    "name": "WebFetch",
                    "input": {"url": "https://docs.example.com"},
                },
                {
                    "type": "tool_use",
                    "id": "tu_img",
                    "name": "Read",
                    "input": {"file_path": "/repo/diagram.png"},
                },
                {
                    "type": "tool_use",
                    "id": "tu_dirty_read",
                    "name": "Read",
                    "input": {"file_path": "/repo/dirty_only.py"},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "tu_clean",
                    "content": [{"type": "text", "text": clean_text}],
                    "cache_control": {"type": "ephemeral"},
                },
                {"type": "tool_result", "tool_use_id": "tu_pre", "content": pre_edit},
                {"type": "tool_result", "tool_use_id": "tu_bash", "content": bash_out},
                {"type": "tool_result", "tool_use_id": "tu_glob", "content": glob_out},
                {"type": "tool_result", "tool_use_id": "tu_web", "content": web_out},
                {
                    "type": "tool_result",
                    "tool_use_id": "tu_img",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": big_b64,
                            },
                        }
                    ],
                },
                {"type": "tool_result", "tool_use_id": "tu_dirty_read", "content": pre_edit},
                {"type": "text", "text": "Sibling user note must survive."},
            ],
        },
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_edit",
                    "name": "Edit",
                    "input": {"file_path": "/repo/edited.py", "old_string": "x", "new_string": "y"},
                },
                {
                    "type": "tool_use",
                    "id": "tu_dirty_edit",
                    "name": "Edit",
                    "input": {
                        "file_path": "/repo/dirty_only.py",
                        "old_string": "x",
                        "new_string": "z",
                    },
                },
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "tu_edit", "content": edit_out}],
        },
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tu_post",
                    "name": "Read",
                    "input": {"file_path": "/repo/edited.py"},
                }
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "tu_post", "content": post_edit}],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
        {"role": "user", "content": [{"type": "text", "text": "Final check?"}]},
    ]

    # resident_tokens counts Anthropic tool_use input + tool_result blocks
    assert ws.resident_tokens([msgs[1]]) > 50

    clean = ws.transcript_clean_paths(msgs)
    assert clean == {"/repo/clean.py", "/repo/edited.py"}

    cands = ws.find_file_bodies(
        msgs,
        clean_paths=clean,
        evict_ephemeral=True,
        min_ephemeral_chars=384,
        evict_superseded_files=True,
    )
    # tu_img must NOT appear as a candidate because its content includes an image block
    uids_found = []
    for c in cands:
        if c.block_index is not None:
            uids_found.append(msgs[c.index]["content"][c.block_index]["tool_use_id"])
    assert "tu_img" not in uids_found
    assert uids_found == [
        "tu_clean",
        "tu_pre",
        "tu_bash",
        "tu_glob",
        "tu_web",
        "tu_dirty_read",
        "tu_edit",
        "tu_post",
    ]
    by_uid = {uids_found[k]: cands[k] for k in range(len(uids_found))}
    assert (by_uid["tu_clean"].kind, by_uid["tu_clean"].clean) == ("file", True)
    assert (by_uid["tu_pre"].kind, by_uid["tu_pre"].clean) == ("file_superseded", True)
    assert (by_uid["tu_glob"].kind, by_uid["tu_glob"].clean) == ("search", True)
    assert (by_uid["tu_web"].kind, by_uid["tu_web"].clean) == ("web", True)
    assert (by_uid["tu_dirty_read"].kind, by_uid["tu_dirty_read"].clean) == (
        "file_superseded",
        True,
    )
    assert (by_uid["tu_edit"].kind, by_uid["tu_edit"].clean) == ("edit", True)
    assert (by_uid["tu_post"].kind, by_uid["tu_post"].clean) == ("file", True)

    # Also verify un-reread dirty_only.py stays clean=False when evict_superseded_files=False
    cands_nosup = ws.find_file_bodies(msgs, clean_paths=clean, evict_superseded_files=False)
    nosup_by_uid = {
        msgs[c.index]["content"][c.block_index]["tool_use_id"]: c
        for c in cands_nosup
        if c.block_index is not None
    }
    assert nosup_by_uid["tu_dirty_read"].clean is False
    assert nosup_by_uid["tu_pre"].clean is False
    assert nosup_by_uid["tu_post"].clean is True

    plan = ws.plan_eviction(
        msgs,
        clean_paths=clean,
        target_tokens=500,
        min_batch_tokens=100,
        protect_last=2,
        expected_turns=10,
        evict_ephemeral=True,
        min_ephemeral_chars=384,
        evict_superseded_files=True,
    )
    assert plan.allowed
    assert plan.evict_blocks == ((2, 0), (2, 1), (2, 2), (2, 3), (2, 4), (2, 6), (4, 0), (6, 0))

    evict_dir = tmp_path / "ws_evicted"
    out, stats = ws.apply_eviction(msgs, plan, evict_dir=evict_dir)
    assert stats["evicted_messages"] == 8
    assert out[2]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert out[2]["content"][0]["tool_use_id"] == "tu_clean"
    assert "[toolrecall working-set] File body evicted" in out[2]["content"][0]["content"]
    assert "archived at" in out[2]["content"][0]["content"]
    assert (
        "[toolrecall working-set] Superseded file snapshot evicted"
        in out[2]["content"][1]["content"]
    )
    assert "archived at" in out[2]["content"][1]["content"]
    assert "Stale glob/search" not in out[2]["content"][3]["content"]
    assert "Stale search output evicted" in out[2]["content"][3]["content"]
    assert "Stale web output evicted" in out[2]["content"][4]["content"]
    assert "Superseded file snapshot evicted" in out[2]["content"][6]["content"]
    assert "Stale edit output evicted" in out[4]["content"][0]["content"]
    assert "[toolrecall working-set] File body evicted" in out[6]["content"][0]["content"]
    # Media & sibling text survive untouched
    assert out[2]["content"][5]["content"][0]["source"]["data"] == big_b64
    assert out[2]["content"][7]["text"] == "Sibling user note must survive."

    # Sticky replay on unmutated canonical copy
    replayed_msgs, replayed_cnt = ws.apply_sticky_evictions(msgs, stats["evicted_map"])
    assert replayed_cnt == 8
    assert replayed_msgs[2] == out[2]
    assert replayed_msgs[4] == out[4]
    assert replayed_msgs[6] == out[6]
    assert (
        ws.find_file_bodies(
            out,
            clean_paths=ws.transcript_clean_paths(out),
            evict_ephemeral=True,
            min_ephemeral_chars=384,
            evict_superseded_files=True,
        )
        == []
    )


def test_tool_input_eviction_anthropic_and_openai_preserves_thinking_and_paths(tmp_path: Path):
    big_cmd = "python3 - << 'EOF'\n" + ("print('step line')\n" * 60) + "EOF"
    big_patch_old = "def foo():\n" + ("    x = 1\n" * 80)
    big_patch_new = "def foo():\n" + ("    x = 2\n" * 80)
    thinking_sig = "sig_opaque_123"
    thinking_txt = "Need to inspect the migration bug carefully."

    anth_msgs = [
        {"role": "user", "content": [{"type": "text", "text": "Fix ticket."}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": thinking_txt, "signature": thinking_sig},
                {
                    "type": "tool_use",
                    "id": "tu_bash",
                    "name": "Bash",
                    "input": {"command": big_cmd},
                },
                {
                    "type": "tool_use",
                    "id": "tu_edit",
                    "name": "Edit",
                    "input": {
                        "file_path": "/repo/mod.py",
                        "old_string": big_patch_old,
                        "new_string": big_patch_new,
                    },
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "tu_bash", "content": "ok"},
                {"type": "tool_result", "tool_use_id": "tu_edit", "content": "edited"},
            ],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "Done"}]},
        {"role": "user", "content": [{"type": "text", "text": "Next"}]},
    ]

    plan = ws.plan_eviction(
        anth_msgs,
        clean_paths=ws.transcript_clean_paths(anth_msgs),
        target_tokens=50,
        min_batch_tokens=200,
        cache_ratio=0.10,
        expected_turns=30,
        protect_last=2,
        evict_tool_inputs=True,
        min_tool_input_chars=384,
    )
    assert plan.allowed
    assert plan.evicted_count == 3
    evict_dir = tmp_path / "ti_archive"
    out_a, st_a = ws.apply_eviction(anth_msgs, plan, evict_dir=evict_dir)
    assert st_a["evicted_messages"] == 3
    # Thinking block & signature and Edit.file_path MUST stay verbatim
    asst_blks = out_a[1]["content"]
    assert asst_blks[0] == {"type": "thinking", "thinking": thinking_txt, "signature": thinking_sig}
    assert ws.POINTER_MARKER in asst_blks[1]["input"]["command"]
    assert "Full verbatim input archived at" in asst_blks[1]["input"]["command"]
    assert asst_blks[2]["input"]["file_path"] == "/repo/mod.py"
    assert ws.POINTER_MARKER in asst_blks[2]["input"]["old_string"]
    assert ws.POINTER_MARKER in asst_blks[2]["input"]["new_string"]
    # Sticky replay reproduces exact same assistant message
    rep_a, rep_cnt_a = ws.apply_sticky_evictions(anth_msgs, st_a["evicted_map"])
    assert rep_cnt_a == 3
    assert rep_a[1] == out_a[1]

    # OpenAI tool_calls format with multiple fields in one tool_call
    oai_msgs = [
        {"role": "user", "content": "Fix ticket."},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_bash_1",
                    "type": "function",
                    "function": {
                        "name": "terminal",
                        "arguments": json.dumps({"command": big_cmd}),
                    },
                },
                {
                    "id": "call_patch_1",
                    "type": "function",
                    "function": {
                        "name": "patch",
                        "arguments": json.dumps(
                            {
                                "path": "/repo/mod.py",
                                "old_string": big_patch_old,
                                "new_string": big_patch_new,
                            }
                        ),
                    },
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_bash_1", "content": "ok"},
        {"role": "tool", "tool_call_id": "call_patch_1", "content": "ok"},
        {"role": "assistant", "content": "Done"},
        {"role": "user", "content": "Next"},
    ]
    plan_o = ws.plan_eviction(
        oai_msgs,
        clean_paths=ws.transcript_clean_paths(oai_msgs),
        target_tokens=50,
        min_batch_tokens=200,
        cache_ratio=0.10,
        expected_turns=30,
        protect_last=2,
        evict_tool_inputs=True,
        min_tool_input_chars=384,
    )
    assert plan_o.allowed
    out_o, st_o = ws.apply_eviction(oai_msgs, plan_o, evict_dir=evict_dir)
    assert st_o["evicted_messages"] == 3
    patch_args = json.loads(out_o[1]["tool_calls"][1]["function"]["arguments"])
    assert patch_args["path"] == "/repo/mod.py"
    assert ws.POINTER_MARKER in patch_args["old_string"]
    assert ws.POINTER_MARKER in patch_args["new_string"]
    rep_o, rep_cnt_o = ws.apply_sticky_evictions(oai_msgs, st_o["evicted_map"])
    assert rep_cnt_o == 3
    assert rep_o[1] == out_o[1]


def test_plan_eviction_cache_write_ratio_and_prefix_breakpoint_index():
    # Two waves worth of content; pin sits at index 3 so post-pin slice [5] avoids full bust.
    big_early = "def early():\n    return " + ("e" * 8_000)
    big_late = "def late():\n    return " + ("l" * 8_000)
    big_tail = "tail line " * 400
    msgs = [
        {"role": "user", "content": "Start"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "/r/e.py"}}
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "r1", "content": big_early}],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "Early note."}]},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "r2", "name": "Read", "input": {"file_path": "/r/l.py"}}
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "r2", "content": big_late}],
        },
        {"role": "assistant", "content": [{"type": "text", "text": big_tail}]},
        {"role": "user", "content": [{"type": "text", "text": "Continue"}]},
    ]
    clean = ws.transcript_clean_paths(msgs)

    # With prefix_breakpoint_index=3, planner selects index 5 (strictly after pin) instead of 2!
    pinned_plan = ws.plan_eviction(
        msgs,
        clean_paths=clean,
        target_tokens=500,
        min_batch_tokens=1_000,
        cache_ratio=0.10,
        cache_write_ratio=2.0,
        expected_turns=25,
        protect_last=2,
        prefix_breakpoint_index=3,
    )
    assert pinned_plan.allowed
    assert pinned_plan.evict == (5,)
    # tail counts only post-pin remaining messages (~1k + ~45 pointer tokens), NOT pre-pin index 2 (~2k)!
    assert pinned_plan.tail_tokens < ws.resident_tokens(msgs[6:]) + 100

    # When tail stays big and cache_write_ratio=2.0 (1h TTL), small payback is refused!
    refused = ws.plan_eviction(
        msgs,
        clean_paths=clean,
        target_tokens=500,
        min_batch_tokens=1_000,
        cache_ratio=0.10,
        cache_write_ratio=2.0,
        expected_turns=2,
        protect_last=2,
        prefix_breakpoint_index=-1,
    )
    assert refused.allowed is False
    assert "cache-unprofitable" in refused.reason
    assert "2.00-r" in refused.reason


def test_prune_evicted_blobs_age_quota_and_safety(tmp_path: Path):
    import os
    import time

    evict_dir = tmp_path / "ws_evicted"
    evict_dir.mkdir()

    # Valid 16-hex blob archived fresh, plus re-archive refreshes mtime
    p_keep = Path(ws._archive_evicted_text(evict_dir, "keep-me-payload") or "")
    assert p_keep.is_file()
    old_mtime = time.time() - 10 * 86400
    os.utime(p_keep, (old_mtime, old_mtime))
    # Re-archiving the same text refreshes mtime so it survives age pruning
    p_keep2 = Path(ws._archive_evicted_text(evict_dir, "keep-me-payload") or "")
    assert p_keep2 == p_keep
    assert p_keep.stat().st_mtime > old_mtime + 8 * 86400

    # Expired 16-hex blob (10 days old)
    p_old = Path(ws._archive_evicted_text(evict_dir, "expired-blob-payload") or "")
    os.utime(p_old, (old_mtime, old_mtime))

    # Three newer blobs to exercise count and size quotas
    b1 = Path(ws._archive_evicted_text(evict_dir, "b1_" + ("a" * 800)) or "")
    b2 = Path(ws._archive_evicted_text(evict_dir, "b2_" + ("b" * 800)) or "")
    b3 = Path(ws._archive_evicted_text(evict_dir, "b3_" + ("c" * 800)) or "")
    now = time.time()
    os.utime(b1, (now - 300, now - 300))
    os.utime(b2, (now - 200, now - 200))
    os.utime(b3, (now - 100, now - 100))
    os.utime(p_keep, (now - 50, now - 50))

    # Unrelated files, subdirectories, and symlinks must NEVER be touched
    unrelated = evict_dir / "notes.txt"
    unrelated.write_text("user notes", encoding="utf-8")
    subdir = evict_dir / "0123456789abcdef.txt"
    subdir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("do not delete", encoding="utf-8")
    symlink = evict_dir / "fedcba9876543210.txt"
    try:
        symlink.symlink_to(outside)
    except OSError:
        symlink = None

    # 1. Age pass drops p_old; max_files=3 drops oldest quota victim b1; max_total_bytes=1000 drops b2
    res = ws.prune_evicted_blobs(
        evict_dir,
        max_age_days=7.0,
        max_files=3,
        max_total_bytes=1000,
        now=now,
    )
    assert res["removed_age"] == 1
    assert not p_old.exists()
    assert res["removed_quota"] == 2
    assert not b1.exists()
    assert not b2.exists()
    assert b3.exists()
    assert p_keep.exists()
    assert res["kept_files"] == 2
    assert res["kept_bytes"] <= 1000
    assert unrelated.exists()
    assert subdir.is_dir()
    if symlink is not None:
        assert symlink.is_symlink()
        assert outside.exists()
