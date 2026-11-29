"""Tests for the Docker-free DeepSWE v1.1 paired benchmark harness."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import ab_deepswe as ds  # noqa: E402


def _make_mock_deepswe_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    """Create a tiny local git repo + official-shaped DeepSWE task dir."""
    upstream = tmp_path / "upstream_repo"
    upstream.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=upstream, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=upstream, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@local"],
        cwd=upstream,
        check=True,
        capture_output=True,
    )
    pkg = upstream / "mini_mod"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    tests = upstream / "tests"
    tests.mkdir()
    (tests / "__init__.py").write_text("", encoding="utf-8")
    (tests / "test_base.py").write_text(
        "def test_sanity():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "-A"], cwd=upstream, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=upstream, check=True, capture_output=True)
    base_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=upstream, text=True
    ).strip()

    # Build solution.patch on a throwaway branch
    subprocess.run(["git", "checkout", "-b", "sol"], cwd=upstream, check=True, capture_output=True)
    (pkg / "__init__.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=upstream, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "fix"], cwd=upstream, check=True, capture_output=True)
    sol_patch = subprocess.check_output(["git", "diff", "--binary", base_sha, "HEAD"], cwd=upstream)
    subprocess.run(["git", "checkout", "main"], cwd=upstream, check=True, capture_output=True)
    subprocess.run(["git", "branch", "-D", "sol"], cwd=upstream, check=True, capture_output=True)

    # Build test.patch introducing test.sh and held-out tests/test_new.py
    subprocess.run(
        ["git", "checkout", "-b", "tpatch"], cwd=upstream, check=True, capture_output=True
    )
    (upstream / "test.sh").write_text(
        '#!/bin/bash\nset -e\ncase "$1" in\n'
        f"  base) {sys.executable} -m pytest tests/test_base.py ;;\n"
        f"  new) {sys.executable} -m pytest tests/test_new.py ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    (tests / "test_new.py").write_text(
        "from mini_mod import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=upstream, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "tests"], cwd=upstream, check=True, capture_output=True)
    test_patch = subprocess.check_output(
        ["git", "diff", "--binary", base_sha, "HEAD"], cwd=upstream
    )
    subprocess.run(["git", "checkout", "main"], cwd=upstream, check=True, capture_output=True)
    subprocess.run(["git", "branch", "-D", "tpatch"], cwd=upstream, check=True, capture_output=True)

    # Tiny official-style grader.py implementing prepare & grade CLI contract
    grader_src = """#!/usr/bin/env python3
import json, os, subprocess, xml.etree.ElementTree as ET
from pathlib import Path
import sys

TESTS = Path(os.environ["TESTS_DIR"])
VERIFIER = Path(os.environ["VERIFIER_DIR"])
APP = Path(os.environ["APP_DIR"])
ARTIFACTS = Path(os.environ["ARTIFACTS_DIR"])
cmd = sys.argv[1]
cfg = json.loads((TESTS / "config.json").read_text())
VERIFIER.mkdir(parents=True, exist_ok=True)
if cmd == "prepare":
    mp = ARTIFACTS / "model.patch"
    if mp.exists() and mp.stat().st_size > 0:
        r = subprocess.run(["git", "apply", str(mp)], cwd=APP)
        if r.returncode != 0:
            (VERIFIER / "reward.json").write_text(json.dumps({"reward": 0, "apply_failed": 1}))
            sys.exit(0)
    subprocess.run(["git", "apply", str(TESTS / "test.patch")], cwd=APP, check=True)
elif cmd == "grade":
    passed = set()
    for rep in cfg["grade"]["reports"]:
        root = ET.parse(rep).getroot()
        for tc in root.iter("testcase"):
            if tc.find("failure") is None and tc.find("error") is None:
                passed.add(f"{tc.attrib['classname']}.{tc.attrib['name']}")
    f2p = cfg["f2p_node_ids"]
    p2p = cfg["p2p_node_ids"]
    f2p_ok = sum(1 for n in f2p if n in passed)
    p2p_ok = sum(1 for n in p2p if n in passed)
    rew = 1 if (f2p and f2p_ok == len(f2p) and p2p_ok == len(p2p)) else 0
    (VERIFIER / "reward.json").write_text(json.dumps({
        "reward": rew,
        "f2p_passed": f2p_ok, "f2p_total": len(f2p),
        "p2p_passed": p2p_ok, "p2p_total": len(p2p),
        "partial": (f2p_ok + p2p_ok) / max(1, len(f2p) + len(p2p)),
    }))
"""

    ds_dir = tmp_path / "deep-swe"
    tdir = ds_dir / "tasks" / "mock-python-task"
    (tdir / "tests").mkdir(parents=True)
    (tdir / "solution").mkdir(parents=True)
    (tdir / "task.toml").write_text(
        f'[metadata]\ndisplay_title = "Mock Add"\nlanguage = "python"\n'
        f'repository_url = "{upstream}"\nbase_commit_hash = "{base_sha}"\n',
        encoding="utf-8",
    )
    (tdir / "instruction.md").write_text(
        "Fix mini_mod.add(a, b) to return a + b.\n", encoding="utf-8"
    )
    (tdir / "tests" / "grader.py").write_text(grader_src, encoding="utf-8")
    (tdir / "tests" / "test.patch").write_bytes(test_patch)
    (tdir / "solution" / "solution.patch").write_bytes(sol_patch)
    (tdir / "tests" / "config.json").write_text(
        json.dumps(
            {
                "base_commit": base_sha,
                "f2p_node_ids": ["tests.test_new.test_add"],
                "p2p_node_ids": ["tests.test_base.test_sanity"],
                "grade": {
                    "format": "junit",
                    "reports": ["/logs/verifier/base.xml", "/logs/verifier/new.xml"],
                },
            }
        ),
        encoding="utf-8",
    )
    return ds_dir, upstream, base_sha


def test_load_task_and_local_grader_base_vs_solution(tmp_path: Path):
    ds_dir, upstream, _ = _make_mock_deepswe_repo(tmp_path)
    task = ds.load_deepswe_task(ds_dir, "mock-python-task")
    assert task.language == "python"
    assert task.f2p_total == 1
    assert task.p2p_total == 1

    nop = ds.grade_deepswe_task(task, upstream, None, None, tmp_path / "grade_nop")
    assert nop["reward"] == 0
    assert nop["f2p_passed"] == 0
    assert nop["p2p_passed"] == 1

    ora = ds.grade_deepswe_task(
        task, upstream, None, task.solution_patch_path, tmp_path / "grade_ora"
    )
    assert ora["reward"] == 1
    assert ora["f2p_passed"] == 1
    assert ora["p2p_passed"] == 1


def test_prepare_arm_env_uses_default_on_without_ws_json_override(tmp_path: Path):
    h_base = ds.prepare_deepswe_arm_env("hermes", "baseline", tmp_path / "h_base", proxy_port=19401)
    assert h_base["ws_on"] is False
    assert h_base["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET"] == "false"
    assert h_base["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC"] == "false"
    assert "working_set = false" in Path(h_base["toolrecall_config"]).read_text(encoding="utf-8")

    h_ws = ds.prepare_deepswe_arm_env("hermes", "working_set", tmp_path / "h_ws", proxy_port=19402)
    assert h_ws["ws_on"] is True
    assert h_ws["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET"] == "true"
    assert h_ws["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC"] == "false"
    h_ws_toml = Path(h_ws["toolrecall_config"]).read_text(encoding="utf-8")
    assert "working_set = true" in h_ws_toml
    assert "working_set_anthropic = false" in h_ws_toml
    assert not Path(h_ws["ws_cfg_path"]).exists()

    c_base = ds.prepare_deepswe_arm_env("claude", "baseline", tmp_path / "c_base")
    assert c_base["ws_on"] is False
    assert "ANTHROPIC_BASE_URL" not in c_base["env"]

    c_ws = ds.prepare_deepswe_arm_env("claude", "working_set", tmp_path / "c_ws", proxy_port=19403)
    assert c_ws["ws_on"] is True
    assert c_ws["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:19403"
    assert c_ws["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET"] == "true"
    assert c_ws["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC"] == "true"
    c_ws_toml = Path(c_ws["toolrecall_config"]).read_text(encoding="utf-8")
    assert "working_set = true" in c_ws_toml
    assert "working_set_anthropic = true" in c_ws_toml
    assert not Path(c_ws["ws_cfg_path"]).exists()


def test_dry_run_and_confirm_spend_gate(tmp_path: Path):
    ds_dir, _, _ = _make_mock_deepswe_repo(tmp_path)
    out = tmp_path / "out"
    rc = ds.main(
        [
            "--agents",
            "hermes,claude",
            "--tasks",
            "mock-python-task",
            "--deepswe-dir",
            str(ds_dir),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--out-dir",
            str(out),
            "--dry-run",
        ]
    )
    assert rc == 0
    assert (out / "results.jsonl").is_file()
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "DRY RUN" in summary
    assert "mock-python-task" in summary
    # Negative delta = cheaper / fewer tokens than baseline
    assert "|-22.0%" in summary.replace(" ", "") or "-22.0%" in summary
    # Synthetic claude working_set: cost $0.92 vs $0.98 (-6.1%), tokens 3.2M vs 4.1M (-22.0%)
    assert "-6.1%" in summary

    costlier = ds._render_summary(
        [
            {
                "agent": "claude",
                "arm": "baseline",
                "cost_usd": 1.0,
                "prompt_tokens": 1000,
                "passed_tasks": 1,
                "total_tasks": 1,
                "per_task": [],
            },
            {
                "agent": "claude",
                "arm": "working_set",
                "cost_usd": 1.1,
                "prompt_tokens": 800,
                "passed_tasks": 1,
                "total_tasks": 1,
                "per_task": [],
            },
        ],
        "LIVE",
    )
    assert "+10.0%" in costlier
    assert "-20.0%" in costlier

    # --live without --confirm-spend must refuse
    rc_live = ds.main(
        [
            "--agents",
            "hermes",
            "--tasks",
            "mock-python-task",
            "--deepswe-dir",
            str(ds_dir),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--out-dir",
            str(tmp_path / "out_live"),
            "--live",
        ]
    )
    assert rc_live == 2


def test_claude_dual_api_est():
    assert ds._claude_dual_api_est([{"raw_api_est_usd": 1.0, "cache_write_tokens": 100_000}]) == (
        1.0,
        1.225,
    )


def test_leak_hardening_and_contamination_audit(tmp_path: Path):
    ds_dir, upstream, _ = _make_mock_deepswe_repo(tmp_path)
    task = ds.load_deepswe_task(ds_dir, "mock-python-task")

    prompt = ds._task_prompt(task, tmp_path / "repo_1", tmp_path / "ov_1", 0, 4)
    assert "DeepSWE" not in prompt
    assert task.task_id not in prompt
    assert "Do NOT search the web" in prompt

    h_arm = ds.prepare_deepswe_arm_env("hermes", "working_set", tmp_path / "h_ws", proxy_port=19404)
    cfg_txt = Path(h_arm["hermes_config"]).read_text(encoding="utf-8")
    assert "hermes-cli" not in cfg_txt
    for req_ts in ("terminal", "file", "todo"):
        assert f"- {req_ts}" in cfg_txt
    assert "disabled_toolsets:" in cfg_txt
    assert "- web" in cfg_txt
    assert "- browser" in cfg_txt

    ov_dir = tmp_path / "overlay"
    ds._install_network_guards(ov_dir)
    for cmd_name in ("curl", "wget"):
        shim = ov_dir / "bin" / cmd_name
        assert shim.is_file()
        proc = subprocess.run([str(shim), "https://example.com"], capture_output=True, text=True)
        assert proc.returncode == 1
        assert "Network access is disabled" in proc.stderr

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "issue_0_mock.stdout.txt").write_text(
        "curl https://raw.githubusercontent.com/datacurve-ai/deep-swe/main/tasks/x/solution.patch\n",
        encoding="utf-8",
    )
    audit = ds._audit_ws_artifacts(h_arm, logs_dir)
    assert audit["leak_mentions"] == 2
