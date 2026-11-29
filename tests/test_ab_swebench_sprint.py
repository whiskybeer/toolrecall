"""Tests for bench/ab_swebench_sprint.py, file-backed spill mode, and Claude compact hook."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import ab_swebench_sprint as sprint  # noqa: E402
from toolrecall import _db, spill  # noqa: E402
from toolrecall.adapters import claude_code  # noqa: E402
from toolrecall.cache import _init as _init_cache_db  # noqa: E402


def _pin_test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_file = tmp_path / "cache.db"
    monkeypatch.setenv("TOOLRECALL_CACHE_DB", str(db_file))
    _db._conn = None
    _db._last_db_path = None
    _db._db_initialized = False
    _init_cache_db()
    return db_file


def test_spill_file_backed_compact_mode_avoids_mcp_and_saves_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _pin_test_db(tmp_path, monkeypatch)
    out_dir = tmp_path / "compact_out"
    raw = "\n".join(f"tests/test_x_{i:03d}.py::test_fn PASSED" for i in range(180))
    raw += "\nFAILED tests/test_core.py::test_tax - AssertionError: 1 != 2\n"

    res = spill.spill_payload(
        raw,
        tool_name="terminal",
        max_bytes=4096,
        compact_mode=True,
        command="pytest -v",
        file_dir=out_dir,
    )
    assert res["spilled"] is True
    assert "recall_get(" not in res["preview"]
    assert "read_file(" in res["preview"]
    saved = Path(res["file_path"])
    assert saved.is_file()
    assert saved.read_text(encoding="utf-8") == raw
    assert len(res["preview"].encode("utf-8")) <= 4096

    # Re-reading a file already inside file_dir must never re-spill
    re_read = spill.spill_payload(
        raw,
        tool_name="read_file",
        max_bytes=4096,
        compact_mode=True,
        file_path=str(saved),
        file_dir=out_dir,
    )
    assert re_read["spilled"] is False
    assert re_read["reason"] == "spill_file_read"


def test_claude_code_compact_hook_and_json_parser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hook_dir = tmp_path / "cc_state"
    monkeypatch.setenv("TOOLRECALL_CC_HOOK_DIR", str(hook_dir))
    monkeypatch.setenv("TOOLRECALL_CC_COMPACT", "1")
    monkeypatch.setenv("TOOLRECALL_CC_COMPACT_FILES", "1")
    monkeypatch.setenv("TOOLRECALL_CC_COMPACT_RUNNER", "/opt/fake/tr-cc-hook")

    # 1. Bash command rewritten to compact wrapper
    bash_out = claude_code.handle(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "session_id": "s-test",
            "tool_input": {"command": "pytest -v"},
            "cwd": str(tmp_path),
        }
    )
    assert bash_out is not None
    rewritten = bash_out["hookSpecificOutput"]["updatedInput"]["command"]
    assert "/opt/fake/tr-cc-hook compact --session s-test" in rewritten

    # 2. Large Python Read rewritten to AST outline file inside hook_dir
    big_py = tmp_path / "big_mod.py"
    big_py.write_text(
        "\n".join(f"def fn_{i:03d}(x: int) -> int:\n    return x + {i}\n" for i in range(250)),
        encoding="utf-8",
    )
    read_out = claude_code.handle(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "session_id": "s-test",
            "tool_input": {"file_path": str(big_py)},
            "cwd": str(tmp_path),
        }
    )
    assert read_out is not None
    outline_path = Path(read_out["hookSpecificOutput"]["updatedInput"]["file_path"])
    assert outline_path.is_file()
    assert hook_dir / "out" in outline_path.parents

    # 3. JSON output parser
    raw_cli = "preamble\n" + json.dumps(
        {
            "session_id": "cc-sess-1",
            "num_turns": 15,
            "total_cost_usd": 0.1234,
            "usage": {
                "input_tokens": 10_000,
                "cache_creation_input_tokens": 20_000,
                "cache_read_input_tokens": 200_000,
                "output_tokens": 3_000,
            },
        }
    )
    parsed = sprint.parse_claude_json_output(raw_cli)
    assert parsed["session_id"] == "cc-sess-1"
    assert parsed["fresh_input_tokens"] == 30_000
    assert parsed["prompt_tokens" if "prompt_tokens" in parsed else "input_tokens"] == 230_000
    assert parsed["cost_usd"] == 0.1234


def test_sprint_dry_run_all_3_agents_all_4_arms_and_live_gate(tmp_path: Path, capsys):
    swe_dir = tmp_path / "swe_dj"
    repo_dir = swe_dir / "django"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.invalid"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True)
    (repo_dir / "mod.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "mod.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    sha = subprocess.check_output(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
    ).strip()

    for iid in ("django__django-90001", "django__django-90002"):
        inst = swe_dir / "inst" / iid
        inst.mkdir(parents=True)
        (inst / "base_commit").write_text(sha + "\n", encoding="utf-8")
        (inst / "problem_statement").write_text(f"Fix {iid}", encoding="utf-8")
        (inst / "labels.json").write_text('{"f2p": ["t"], "p2p": []}', encoding="utf-8")
        (inst / "patch").write_text(
            "diff --git a/mod.py b/mod.py\n--- a/mod.py\n+++ b/mod.py\n@@ -1,2 +1,2 @@\n"
            " def a():\n-    return 1\n+    return 2\n",
            encoding="utf-8",
        )

    (swe_dir / "grade_dj.py").write_text(
        "import pathlib, sys\n"
        "ok = 'return 2' in (pathlib.Path(sys.argv[2]) / 'mod.py').read_text()\n"
        "print(f'f2p={0 if ok else 1} p2p=0')\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "sprint_dry"
    rc = sprint.main(
        [
            "--agents",
            "hermes,antigravity,claude",
            "--issues",
            "2",
            "--dry-run",
            "--swe-dir",
            str(swe_dir),
            "--out-dir",
            str(out_dir),
        ]
    )
    assert rc == 0

    records = [
        json.loads(ln)
        for ln in (out_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(records) == 12  # 3 agents * 4 arms
    assert all(r["passed_issues"] == 2 and r["total_issues"] == 2 for r in records)

    # Hermes continuous_compact must NOT carry mcp_servers bloat and must configure file_dir
    h_cfg = (
        out_dir / "runs" / "hermes" / "continuous_compact" / "hermes_home" / "config.yaml"
    ).read_text(encoding="utf-8")
    assert "mcp_servers:" not in h_cfg
    assert '"toolrecall-spill"' in h_cfg
    h_toml = (
        out_dir / "runs" / "hermes" / "continuous_compact" / "toolrecall_cfg" / "toolrecall.toml"
    ).read_text(encoding="utf-8")
    assert "compact = true" in h_toml
    assert "file_dir =" in h_toml
    assert (
        out_dir / "runs" / "hermes" / "continuous_isolation" / "hermes_home" / "SOUL.md"
    ).is_file()

    # Antigravity + Claude hooks staged cleanly
    agy_hooks_path = (
        out_dir / "runs" / "antigravity" / "continuous_compact" / "repos" / ".agents" / "hooks.json"
    )
    assert agy_hooks_path.is_file()
    agy_hooks = json.loads(agy_hooks_path.read_text(encoding="utf-8"))
    assert "toolrecall" in agy_hooks
    assert set(agy_hooks["toolrecall"].keys()) == {"PreToolUse", "PostToolUse", "PreInvocation"}
    assert "SessionStart" not in agy_hooks["toolrecall"]
    agy_ctx = sprint.prepare_sprint_arm_env(
        "antigravity",
        "continuous_compact",
        tmp_path / "agy_env_check",
        tmp_path / "agy_env_check" / "repos",
        [],
    )
    assert "PYTHONPATH=" in agy_ctx["env"]["TOOLRECALL_AGY_COMPACT_RUNNER"]

    cc_settings = json.loads(
        (out_dir / "runs" / "claude" / "continuous_compact" / "claude_settings.json").read_text(
            encoding="utf-8"
        )
    )
    assert "PreToolUse" in cc_settings["hooks"]

    md_text = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS" in md_text
    assert "separate_5_sessions" in md_text

    # --live without --confirm-spend refuses cleanly
    rc_live = sprint.main(["--live", "--out-dir", str(tmp_path / "refused")])
    assert rc_live != 0
    assert "confirm-spend" in capsys.readouterr().err

    # --max-spend-usd 0 is accepted (subscription mode); negative spend is rejected
    with pytest.raises(ValueError, match="outside"):
        sprint.run_sprint_benchmark(
            agents=["claude"],
            arms=["continuous_baseline"],
            issues=1,
            dry_run=False,
            confirm_spend=True,
            max_spend_usd=-1.0,
            swe_dir=swe_dir,
            out_dir=tmp_path / "neg_spend",
        )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sprint, "_find_claude_bin", lambda: "/bin/true")
        mp.setattr(
            sprint,
            "_run_claude_sprint_live",
            lambda arm_ctx, tasks, sprint_root, arm, **kw: {
                "bootstrap_s": 0.0,
                "per_issue_wall_s": [0.1],
                "solve_wall_s": 0.1,
                "total_wall_s": 0.1,
                "timeouts": 0,
                "cost_usd": 0.5,
                "prompt_tokens": 100,
                "cache_read_tokens": 50,
                "fresh_input_tokens": 50,
                "output_tokens": 10,
                "weighted_tokens": 95.0,
                "cache_read_ratio": 0.5,
                "turns": 1,
                "compactions": 0,
                "subagent_calls": 0,
                "compacted_count": 0,
                "per_issue_budget_seen": kw.get("per_issue_budget"),
            },
        )
        res_sub = sprint.run_sprint_benchmark(
            agents=["claude"],
            arms=["continuous_baseline"],
            issues=1,
            dry_run=False,
            confirm_spend=True,
            max_spend_usd=0.0,
            swe_dir=swe_dir,
            out_dir=tmp_path / "zero_spend",
        )
        assert res_sub["records"][0]["per_issue_budget_seen"] is None


def test_sanitize_hermes_env_and_claude_resumed_cost_dedup(tmp_path: Path):
    base_env = {
        "PATH": "/usr/bin:/bin",
        "TELEGRAM_BOT_TOKEN": "secret-tg",
        "DISCORD_BOT_TOKEN": "secret-dc",
        "HERMES_PROFILE": "default",
        "TOOLRECALL_UDS_PATH": "/tmp/prod.sock",
        "CLAUDECODE": "1",
    }
    arm_env = {
        "HERMES_HOME": str(tmp_path / "hermes_home"),
        "TOOLRECALL_TRANSPORT": str(tmp_path / "tr.sock"),
    }
    sanitized = sprint._sanitize_hermes_env(base_env, arm_env, "or-key-123")
    assert sanitized["PATH"] == "/usr/bin:/bin"
    assert sanitized["HERMES_HOME"] == str(tmp_path / "hermes_home")
    assert sanitized["OPENROUTER_API_KEY"] == "or-key-123"
    assert "TELEGRAM_BOT_TOKEN" not in sanitized
    assert "DISCORD_BOT_TOKEN" not in sanitized
    assert "HERMES_PROFILE" not in sanitized
    assert "TOOLRECALL_UDS_PATH" not in sanitized
    assert "CLAUDECODE" not in sanitized

    # Verify _run_claude_sprint_live deduplicates cumulative total_cost_usd per session_id
    arm_dir = tmp_path / "cc_arm"
    sprint_root = tmp_path / "repos"
    sprint_root.mkdir()
    ctx = sprint.prepare_sprint_arm_env("claude", "continuous_baseline", arm_dir, sprint_root, [])
    tasks = [
        sprint.base_ab.TaskSpec(task_id="django__1", workspace_dir=sprint_root, prompt="p1"),
        sprint.base_ab.TaskSpec(task_id="django__2", workspace_dir=sprint_root, prompt="p2"),
    ]
    resumed_payloads = [
        json.dumps(
            {
                "session_id": "sess-cont",
                "num_turns": 5,
                "total_cost_usd": 0.30,
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 100, "output_tokens": 20},
            }
        ),
        json.dumps(
            {
                "session_id": "sess-cont",
                "num_turns": 3,
                "total_cost_usd": 0.45,
                "usage": {"input_tokens": 5, "cache_read_input_tokens": 200, "output_tokens": 10},
            }
        ),
    ]
    calls = iter(resumed_payloads)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sprint, "_find_claude_bin", lambda: "/bin/true")
        mp.setattr(
            sprint,
            "_run_logged_subprocess",
            lambda *a, **kw: (next(calls), "", False),
        )
        res = sprint._run_claude_sprint_live(ctx, tasks, sprint_root, "continuous_baseline")
    assert res["cost_usd"] == 0.45
    assert res["prompt_tokens"] == 315


def test_build_hermes_issue_cmd_resume_policy_clean():
    c0 = sprint._build_hermes_issue_cmd(
        "hermes",
        "issue 0",
        resolved_model="deepseek/deepseek-v4.1-flash-1017",
        continuous=True,
        issue_idx=0,
    )
    assert "--yolo" in c0
    assert "--max-turns" in c0
    assert "-m" in c0
    assert "--resume" not in c0
    assert "--continue" not in c0

    c1 = sprint._build_hermes_issue_cmd(
        "hermes",
        "issue 1",
        resolved_model="deepseek/deepseek-v4.1-flash-1017",
        continuous=True,
        issue_idx=1,
    )
    assert c1[-2:] == ["--resume", "latest"]
    assert "--yolo" not in c1
    assert "--max-turns" not in c1
    assert "-m" not in c1

    sep1 = sprint._build_hermes_issue_cmd(
        "hermes",
        "issue 1",
        resolved_model="deepseek/deepseek-v4.1-flash-1017",
        continuous=False,
        issue_idx=1,
    )
    assert "--yolo" in sep1
    assert "--max-turns" in sep1
    assert "-m" in sep1
    assert "--resume" not in sep1


def test_cleanup_arm_repos_preserves_logs_and_removes_repos(tmp_path: Path):
    swe_dir = tmp_path / "swe_dj"
    repo_dir = swe_dir / "django"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.invalid"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True)
    (repo_dir / "m.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "m.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    sha = subprocess.check_output(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
    ).strip()
    inst = swe_dir / "inst" / "django__django-90003"
    inst.mkdir(parents=True)
    (inst / "base_commit").write_text(sha + "\n", encoding="utf-8")
    (inst / "problem_statement").write_text("Fix", encoding="utf-8")
    (inst / "labels.json").write_text('{"f2p": ["t"], "p2p": []}', encoding="utf-8")
    (swe_dir / "grade_dj.py").write_text("print('f2p=0 p2p=0')\n", encoding="utf-8")

    out_dir = tmp_path / "clean_out"
    rc = sprint.main(
        [
            "--agents",
            "claude",
            "--arms",
            "continuous_baseline",
            "--issues",
            "1",
            "--dry-run",
            "--cleanup-arm-repos",
            "--swe-dir",
            str(swe_dir),
            "--out-dir",
            str(out_dir),
        ]
    )
    assert rc == 0
    arm_dir = out_dir / "runs" / "claude" / "continuous_baseline"
    assert not (arm_dir / "repos").exists()
    assert (arm_dir / "claude_settings.json").is_file()
    assert (out_dir / "summary.md").is_file()


def test_hermes_dedup_threshold_and_crossover_svg_dry_run(tmp_path: Path):
    sprint_root = tmp_path / "repos"
    sprint_root.mkdir()
    h_base = sprint.prepare_sprint_arm_env(
        "hermes",
        "continuous_baseline",
        tmp_path / "hb",
        sprint_root,
        [],
        proxy_port=19201,
        hermes_spill_max_bytes=16384,
        hermes_dedup=True,
    )
    assert h_base["daemon_env"]["TOOLRECALL_FORWARD_DEDUP"] == "false"
    assert h_base["daemon_env"]["TOOLRECALL_STABILIZE_PREFIX"] == "false"

    h_tr = sprint.prepare_sprint_arm_env(
        "hermes",
        "continuous_compact",
        tmp_path / "ht",
        sprint_root,
        [],
        proxy_port=19202,
        hermes_spill_max_bytes=16384,
        hermes_dedup=True,
    )
    assert h_tr["env"]["TOOLRECALL_SPILL_MAX_BYTES"] == "16384"
    assert h_tr["env"]["TOOLRECALL_SPILL_MIN_BYTES"] == "16384"
    assert h_tr["daemon_env"]["TOOLRECALL_FORWARD_DEDUP"] == "true"
    assert h_tr["daemon_env"]["TOOLRECALL_DEDUP_PROTECT_LAST"] == "0"
    assert h_tr["daemon_env"]["TOOLRECALL_DEDUP_NORMALIZE"] == "1"
    assert h_tr["daemon_env"]["TOOLRECALL_CANONICALIZE_DEFAULT"] == "hermes"
    toml_txt = Path(h_tr["toolrecall_config"]).read_text(encoding="utf-8")
    assert "max_bytes = 16384" in toml_txt
    assert "dedup = true" in toml_txt

    swe_dir = tmp_path / "swe_dj"
    repo_dir = swe_dir / "django"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.invalid"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True)
    (repo_dir / "m.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "m.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    sha = subprocess.check_output(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
    ).strip()
    inst = swe_dir / "inst" / "django__django-90004"
    inst.mkdir(parents=True)
    (inst / "base_commit").write_text(sha + "\n", encoding="utf-8")
    (inst / "problem_statement").write_text("Fix", encoding="utf-8")
    (inst / "labels.json").write_text('{"f2p": ["t"], "p2p": []}', encoding="utf-8")
    (swe_dir / "grade_dj.py").write_text("print('f2p=0 p2p=0')\n", encoding="utf-8")

    out_dir = tmp_path / "xover_out"
    rc = sprint.main(
        [
            "--agents",
            "hermes,claude",
            "--arms",
            "continuous_baseline,continuous_compact",
            "--issues",
            "1",
            "--dry-run",
            "--hermes-spill-max-bytes",
            "16384",
            "--hermes-dedup",
            "--swe-dir",
            str(swe_dir),
            "--out-dir",
            str(out_dir),
        ]
    )
    assert rc == 0
    assert (out_dir / "turns_hermes_continuous_baseline.jsonl").is_file()
    assert (out_dir / "turns_hermes_continuous_compact.jsonl").is_file()
    assert (out_dir / "crossover_hermes.svg").is_file()
    assert (out_dir / "crossover_claude.svg").is_file()
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "Sustained cost crossover" in summary


def test_hermes_working_set_sprint_staging(tmp_path: Path):
    sprint_root = tmp_path / "repos"
    sprint_root.mkdir()

    base = sprint.prepare_sprint_arm_env(
        "hermes",
        "continuous_baseline",
        tmp_path / "base",
        sprint_root,
        [],
        proxy_port=19211,
        hermes_working_set=True,
    )
    assert base["ws_on"] is False
    assert "ws_plugin_staged" not in base
    base_cfg_txt = Path(base["hermes_config"]).read_text(encoding="utf-8")
    assert 'engine: "compressor"' in base_cfg_txt
    assert "enabled: []" in base_cfg_txt
    assert base["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET"] == "false"
    assert "working_set = false" in Path(base["toolrecall_config"]).read_text(encoding="utf-8")
    assert json.loads(Path(base["ws_cfg_path"]).read_text(encoding="utf-8")) == {"enabled": False}

    comp = sprint.prepare_sprint_arm_env(
        "hermes",
        "continuous_compact",
        tmp_path / "comp",
        sprint_root,
        [],
        proxy_port=19212,
        hermes_spill_max_bytes=16384,
        hermes_working_set=True,
    )
    assert comp["ws_on"] is True
    assert "ws_plugin_staged" not in comp
    assert not (comp["agent_home"] / "plugins" / "hermes-working-set").exists()
    comp_cfg_txt = Path(comp["hermes_config"]).read_text(encoding="utf-8")
    assert 'engine: "compressor"' in comp_cfg_txt
    assert '"toolrecall-spill"' in comp_cfg_txt
    assert comp["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET"] == "true"
    assert "working_set = true" in Path(comp["toolrecall_config"]).read_text(encoding="utf-8")
    ws_cfg = json.loads(Path(comp["ws_cfg_path"]).read_text(encoding="utf-8"))
    assert ws_cfg["enabled"] is True
    assert ws_cfg["trigger_tokens"] == 60_000
    assert ws_cfg["target_tokens"] == 20_000
    assert ws_cfg["min_batch_tokens"] == 25_000
    assert ws_cfg["evict_ephemeral"] is True
    assert ws_cfg["evict_superseded_files"] is True
    assert ws_cfg["evict_tool_inputs"] is False
    assert ws_cfg["min_ephemeral_chars"] == 384
    assert comp["env"]["TOOLRECALL_WORKING_SET_CONFIG"] == str(comp["ws_cfg_path"])
    assert comp["env"]["TOOLRECALL_WORKING_SET_DECISIONS"] == str(comp["ws_decisions_path"])
    assert comp["env"]["TOOLRECALL_WORKING_SET_STATE"] == str(comp["ws_state_path"])

    # Verify unified --working-set flag enables proxy WS for both Hermes and Claude
    swe_dir = tmp_path / "swe_unified"
    repo_dir = swe_dir / "django"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.invalid"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True)
    (repo_dir / "m.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "m.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    sha = subprocess.check_output(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
    ).strip()
    inst = swe_dir / "inst" / "django__django-90009"
    inst.mkdir(parents=True)
    (inst / "base_commit").write_text(sha + "\n", encoding="utf-8")
    (inst / "problem_statement").write_text("Fix", encoding="utf-8")
    (inst / "labels.json").write_text('{"f2p": ["t"], "p2p": []}', encoding="utf-8")
    (swe_dir / "grade_dj.py").write_text("print('f2p=0 p2p=0')\n", encoding="utf-8")

    rc = sprint.main(
        [
            "--agents",
            "hermes,claude",
            "--arms",
            "continuous_compact",
            "--issues",
            "1",
            "--dry-run",
            "--working-set",
            "--swe-dir",
            str(swe_dir),
            "--out-dir",
            str(tmp_path / "unified_out"),
        ]
    )
    assert rc == 0
    assert (
        tmp_path
        / "unified_out"
        / "runs"
        / "hermes"
        / "continuous_compact"
        / "tr_home"
        / ".toolrecall"
        / "working_set.json"
    ).is_file()
    assert (
        tmp_path
        / "unified_out"
        / "runs"
        / "claude"
        / "continuous_compact"
        / "tr_home"
        / ".toolrecall"
        / "working_set.json"
    ).is_file()


def test_sprint_issue_offset_shuffle_and_ba_arm_order(tmp_path: Path):
    swe_dir = tmp_path / "swe_dj"
    repo_dir = swe_dir / "django"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.invalid"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo_dir), check=True)
    (repo_dir / "m.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "m.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    sha = subprocess.check_output(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
    ).strip()

    for idx in range(1, 5):
        inst = swe_dir / "inst" / f"django__django-{10000 + idx}"
        inst.mkdir(parents=True)
        (inst / "base_commit").write_text(sha + "\n", encoding="utf-8")
        (inst / "problem_statement").write_text(f"Fix {idx}", encoding="utf-8")
        (inst / "labels.json").write_text('{"f2p": ["t"], "p2p": []}', encoding="utf-8")
    (swe_dir / "grade_dj.py").write_text("print('f2p=0 p2p=0')\n", encoding="utf-8")

    r1 = sprint.run_sprint_benchmark(
        agents=("hermes",),
        arms=("continuous_baseline", "continuous_compact"),
        issues=2,
        issue_offset=0,
        dry_run=True,
        swe_dir=swe_dir,
        out_dir=tmp_path / "o1",
    )
    r2 = sprint.run_sprint_benchmark(
        agents=("hermes",),
        arms=("continuous_compact", "continuous_baseline"),
        issues=2,
        issue_offset=2,
        dry_run=True,
        swe_dir=swe_dir,
        out_dir=tmp_path / "o2",
    )
    inst1 = r1["records"][0]["instances"]
    inst2 = r2["records"][0]["instances"]
    assert inst1 == ["django__django-10001", "django__django-10002"]
    assert inst2 == ["django__django-10003", "django__django-10004"]
    assert set(inst1).isdisjoint(inst2)

    # Verify BA arm order still annotates deltas relative to continuous_baseline
    by_arm = {rec["arm"]: rec for rec in r2["records"]}
    assert by_arm["continuous_compact"]["delta_vs_continuous_pct"] != 0.0
    assert by_arm["continuous_compact"]["tok_vs_continuous_pct"] != 0.0

    # Verify deterministic shuffle via CLI flags
    rc = sprint.main(
        [
            "--agents",
            "hermes",
            "--arms",
            "continuous_baseline",
            "--issues",
            "2",
            "--shuffle-seed",
            "42",
            "--dry-run",
            "--swe-dir",
            str(swe_dir),
            "--out-dir",
            str(tmp_path / "oshuf"),
        ]
    )
    assert rc == 0
    shuf_rows = [
        json.loads(ln)
        for ln in (tmp_path / "oshuf" / "results.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(shuf_rows[0]["instances"]) == 2
    assert shuf_rows[0]["instances"] != inst1


def test_claude_working_set_sprint_staging(tmp_path: Path):
    sprint_root = tmp_path / "repos"
    sprint_root.mkdir()

    base = sprint.prepare_sprint_arm_env(
        "claude",
        "continuous_baseline",
        tmp_path / "cbase",
        sprint_root,
        [],
        proxy_port=19221,
        claude_working_set=True,
    )
    assert base["ws_on"] is False
    assert "ANTHROPIC_BASE_URL" not in base["env"]
    assert "daemon_env" not in base

    comp = sprint.prepare_sprint_arm_env(
        "claude",
        "continuous_compact",
        tmp_path / "ccomp",
        sprint_root,
        [],
        proxy_port=19222,
        claude_working_set=True,
    )
    assert comp["ws_on"] is True
    assert comp["proxy_port"] == 19222
    assert comp["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:19222"
    assert comp["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET"] == "true"
    assert comp["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC"] == "true"
    assert comp["daemon_env"]["TOOLRECALL_FORWARD_DEDUP"] == "false"
    toml_txt = Path(comp["toolrecall_config"]).read_text(encoding="utf-8")
    assert "working_set = true" in toml_txt
    assert "working_set_anthropic = true" in toml_txt
    assert "dedup = false" in toml_txt
    ws_cfg = json.loads(Path(comp["ws_cfg_path"]).read_text(encoding="utf-8"))
    assert ws_cfg["enabled"] is True
    assert ws_cfg["anthropic_enabled"] is True
    assert ws_cfg["trigger_tokens"] == 30_000
    assert ws_cfg["target_tokens"] == 10_000
    assert ws_cfg["min_batch_tokens"] == 15_000
    assert ws_cfg["evict_ephemeral"] is True
    assert ws_cfg["evict_superseded_files"] is True
    assert ws_cfg["evict_tool_inputs"] is True
    assert ws_cfg["pin_anthropic_breakpoint"] is True
    assert ws_cfg["min_ephemeral_chars"] == 384
    assert comp["env"]["TOOLRECALL_WORKING_SET_CONFIG"] == str(comp["ws_cfg_path"])
    assert comp["env"]["TOOLRECALL_WORKING_SET_DECISIONS"] == str(comp["ws_decisions_path"])
    assert comp["env"]["TOOLRECALL_WORKING_SET_STATE"] == str(comp["ws_state_path"])

    # Verify explicit --ws-* overrides propagate for both Claude and Hermes
    c_ovr = sprint.prepare_sprint_arm_env(
        "claude",
        "continuous_compact",
        tmp_path / "covr",
        sprint_root,
        [],
        proxy_port=19223,
        claude_working_set=True,
        ws_trigger_tokens=12_000,
        ws_target_tokens=4_000,
        ws_min_batch_tokens=5_000,
    )
    c_ovr_cfg = json.loads(Path(c_ovr["ws_cfg_path"]).read_text(encoding="utf-8"))
    assert (
        c_ovr_cfg["trigger_tokens"],
        c_ovr_cfg["target_tokens"],
        c_ovr_cfg["min_batch_tokens"],
    ) == (12_000, 4_000, 5_000)

    h_ovr = sprint.prepare_sprint_arm_env(
        "hermes",
        "continuous_compact",
        tmp_path / "hovr",
        sprint_root,
        [],
        proxy_port=19224,
        hermes_working_set=True,
        ws_trigger_tokens=12_000,
        ws_target_tokens=4_000,
        ws_min_batch_tokens=5_000,
    )
    h_ovr_cfg = json.loads(Path(h_ovr["ws_cfg_path"]).read_text(encoding="utf-8"))
    assert (
        h_ovr_cfg["trigger_tokens"],
        h_ovr_cfg["target_tokens"],
        h_ovr_cfg["min_batch_tokens"],
    ) == (12_000, 4_000, 5_000)
