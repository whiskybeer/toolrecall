"""Tests for bench/ab_antigravity_swebench.py staging, JSON parsing, dry-run, and live gates."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import ab_antigravity_swebench as agy_ab  # noqa: E402


def test_prepare_agy_arm_env_and_json_parser(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()

    ctx_base = agy_ab.prepare_agy_arm_env("baseline", tmp_path / "r_base", ws)
    assert ctx_base["hooks_file"] is None
    assert not (ws / ".agents" / "hooks.json").exists()
    assert ctx_base["env"]["TOOLRECALL_AGY_COMPACT"] == "0"

    ctx_trt = agy_ab.prepare_agy_arm_env("agy_compact", tmp_path / "r_trt", ws)
    hooks_path = ws / ".agents" / "hooks.json"
    assert hooks_path.is_file()
    hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert "toolrecall" in hooks_data
    assert set(hooks_data["toolrecall"].keys()) == {
        "PreToolUse",
        "PostToolUse",
        "PreInvocation",
    }
    assert "SessionStart" not in hooks_data["toolrecall"]
    assert "PYTHONPATH=" in ctx_trt["env"]["TOOLRECALL_AGY_COMPACT_RUNNER"]
    assert ctx_trt["env"]["TOOLRECALL_AGY_COMPACT"] == "1"
    assert ctx_trt["env"]["TOOLRECALL_AGY_HOOK_DIR"] == str(tmp_path / "r_trt" / "agy_state")

    sample_out = "debug line\n" + json.dumps(
        {
            "conversation_id": "conv-123",
            "num_turns": 12,
            "usage": {"input_tokens": 100_000, "cache_read_tokens": 80_000, "output_tokens": 2_000},
            "total_cost_usd": 0.045,
        }
    )
    parsed = agy_ab.parse_agy_json_output(sample_out)
    assert parsed["fresh_input_tokens"] == 20_000
    assert parsed["weighted_tokens"] == 20_000 + 8_000 + 8_000
    assert parsed["cost_usd"] == 0.045


def test_analyse_agy_conversation_tree_disjoint_and_recursive_children(tmp_path: Path):
    brain = tmp_path / "brain"
    parent_id = "11111111-1111-1111-1111-111111111111"
    child_id = "22222222-2222-2222-2222-222222222222"

    p_logs = brain / parent_id / ".system_generated" / "logs"
    c_logs = brain / child_id / ".system_generated" / "logs"
    p_logs.mkdir(parents=True)
    c_logs.mkdir(parents=True)

    (p_logs / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 5000,
                        "cache_read_tokens": 15000,
                        "output_tokens": 300,
                        "tool_calls": [{"name": "invoke_subagent", "args": {}}],
                    }
                ),
                json.dumps(
                    {
                        "type": "GENERIC",
                        "content": f'Created subagent: {{"conversationId": "{child_id}"}}',
                    }
                ),
                json.dumps({"type": "SYSTEM_MESSAGE", "content": "<CONTEXT_SUMMARY>summary"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (c_logs / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "PLANNER_RESPONSE",
                "input_tokens": 2000,
                "cache_read_tokens": 8000,
                "output_tokens": 200,
                "tool_calls": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    tree = agy_ab.analyse_agy_conversation_tree([parent_id, parent_id], brain_dir=brain)
    assert tree["child_conversations"] == 1
    assert tree["turns"] == 2
    assert tree["fresh_input_tokens"] == 7000
    assert tree["cache_read_tokens"] == 23000
    assert tree["input_tokens"] == 30000
    assert tree["output_tokens"] == 500
    assert tree["subagent_calls"] == 1
    assert tree["compactions"] == 1
    assert tree["weighted_tokens"] == round(7000 + 0.1 * 23000 + 4.0 * 500, 2)


def test_agy_swebench_dry_run_and_live_gate(tmp_path: Path, capsys):
    swe_dir = tmp_path / "swe_dj"
    repo_dir = swe_dir / "django"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.invalid"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True)
    (repo_dir / "mod.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "mod.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    sha = subprocess.check_output(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
    ).strip()

    inst = swe_dir / "inst" / "django__django-99999"
    inst.mkdir(parents=True)
    (inst / "base_commit").write_text(sha + "\n", encoding="utf-8")
    (inst / "problem_statement").write_text("x() should return 2", encoding="utf-8")
    (inst / "labels.json").write_text('{"f2p": ["test_x"], "p2p": []}', encoding="utf-8")
    (inst / "patch").write_text(
        "diff --git a/mod.py b/mod.py\n--- a/mod.py\n+++ b/mod.py\n@@ -1,2 +1,2 @@\n"
        " def x():\n-    return 1\n+    return 2\n",
        encoding="utf-8",
    )
    (swe_dir / "grade_dj.py").write_text(
        "import pathlib, sys\n"
        "ok = 'return 2' in (pathlib.Path(sys.argv[2]) / 'mod.py').read_text()\n"
        "print(f'f2p={0 if ok else 1} p2p=0')\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "agy_out"
    rc = agy_ab.main(
        ["--runs", "1", "--dry-run", "--swe-dir", str(swe_dir), "--out-dir", str(out_dir)]
    )
    assert rc == 0
    summary_md = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS" in summary_md
    assert "agy_compact" in summary_md

    # --live without --confirm-spend must refuse
    rc_live = agy_ab.main(["--live", "--out-dir", str(tmp_path / "refused")])
    assert rc_live != 0
    assert "confirm-spend" in capsys.readouterr().err
