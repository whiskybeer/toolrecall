"""Tests for bench/ab_commit0_crossover.py (Commit0 crossover benchmark)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import ab_commit0_crossover as c0  # noqa: E402


def _has_commit0_repos() -> bool:
    return (c0.DEFAULT_COMMIT0_DIR / "tinydb").is_dir() and (
        c0.DEFAULT_COMMIT0_DIR / "simpy"
    ).is_dir()


@pytest.mark.skipif(not _has_commit0_repos(), reason="Commit0 repos not present locally")
def test_prepare_workspaces_strips_gold_history_and_grades_cleanly(tmp_path: Path):
    repos_root, ws_map = c0.prepare_commit0_workspaces(tmp_path / "arm", ("tinydb", "simpy"))
    assert repos_root == tmp_path / "arm" / "repos"

    # Anti-cheat: no origin/master branch or upstream remote in workspace .git
    for repo in ("tinydb", "simpy"):
        branches = subprocess.run(
            ["git", "-C", str(ws_map[repo]), "branch", "-a"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "origin/master" not in branches

    # Starter tinydb fails collection -> 0/200.
    g_tiny_starter = c0.grade_commit0_repo("tinydb", ws_map["tinydb"])
    assert g_tiny_starter["passed"] == 0
    assert g_tiny_starter["expected_total"] >= 200
    assert g_tiny_starter["collection_error"] is True

    # simpy is graded here without its wall-clock tests (tests/test_rt.py, 9
    # items): they assert real-time deadlines and fail on a loaded machine
    # ("Simulation too slow"), which made this test fail on load, not on code.
    # The benchmark itself still grades all 139 (it never passes ``ignore``).
    no_rt = ("tests/test_rt.py",)
    assert c0.REPO_EXPECTED_TESTS["simpy"] == 139  # benchmark definition unchanged

    # Starter simpy: 82/139 with the wall-clock tests, 81/130 without them.
    g_simpy_starter = c0.grade_commit0_repo("simpy", ws_map["simpy"], ignore=no_rt)
    assert g_simpy_starter["passed"] == 81
    assert g_simpy_starter["failed"] == 49

    # Tampering with agent workspace tests/ must not cheat official grader
    (ws_map["simpy"] / "tests" / "test_rt.py").write_text("def test_fake(): pass\n")
    g_simpy_tampered = c0.grade_commit0_repo("simpy", ws_map["simpy"], ignore=no_rt)
    assert g_simpy_tampered["passed"] == 81

    # Gold origin/master passes every collected test: 200/200 (tinydb) and
    # 130/130 (simpy without its 9 wall-clock tests).
    c0.apply_commit0_gold("tinydb", ws_map["tinydb"])
    c0.apply_commit0_gold("simpy", ws_map["simpy"])
    g = c0.grade_commit0_repo("tinydb", ws_map["tinydb"])
    assert g["passed"] >= 200
    assert g["passed"] == g["expected_total"] and g["failed"] == 0
    assert g["pass_pct"] == 100.0
    g = c0.grade_commit0_repo("simpy", ws_map["simpy"], ignore=no_rt)
    assert g["passed"] == 130 and g["failed"] == 0 and g["errors"] == 0


def test_prepare_commit0_arm_env_hermes_and_claude(tmp_path: Path):
    repos_root = tmp_path / "repos"
    repos_root.mkdir()

    h_base = c0.prepare_commit0_arm_env(
        "hermes", "baseline", tmp_path / "hb", repos_root, proxy_port=19101
    )
    assert h_base["daemon_env"]["TOOLRECALL_FORWARD_DEDUP"] == "false"
    assert h_base["daemon_env"]["TOOLRECALL_STABILIZE_PREFIX"] == "false"
    assert h_base["spill_plugin_staged"] is False

    h_tr = c0.prepare_commit0_arm_env(
        "hermes", "toolrecall", tmp_path / "ht", repos_root, proxy_port=19102
    )
    assert h_tr["daemon_env"]["TOOLRECALL_FORWARD_DEDUP"] == "true"
    assert h_tr["daemon_env"]["TOOLRECALL_DEDUP_PROTECT_LAST"] == "0"
    assert h_tr["daemon_env"]["TOOLRECALL_CANONICALIZE_DEFAULT"] == "hermes"
    assert h_tr["daemon_env"]["TOOLRECALL_USAGE_LOG"] == str(h_tr["proxy_usage_csv"])
    assert h_tr["env"]["TOOLRECALL_SPILL_MAX_BYTES"] == "32768"
    assert h_tr["spill_plugin_staged"] is True
    toml_txt = Path(h_tr["toolrecall_config"]).read_text(encoding="utf-8")
    assert "dedup = true" in toml_txt
    assert "max_bytes = 32768" in toml_txt

    c_base = c0.prepare_commit0_arm_env("claude", "baseline", tmp_path / "cb", repos_root)
    assert c_base["env"]["TOOLRECALL_CC_COMPACT"] == "0"
    assert json.loads(Path(c_base["claude_settings"]).read_text(encoding="utf-8")) == {"hooks": {}}

    c_tr = c0.prepare_commit0_arm_env("claude", "toolrecall", tmp_path / "ct", repos_root)
    assert c_tr["env"]["TOOLRECALL_CC_COMPACT"] == "1"
    assert c_tr["env"]["TOOLRECALL_CC_COMPACT_FILES"] == "0"
    assert c_tr["env"]["TOOLRECALL_CC_COMPACT_THRESHOLD"] == "8000"
    assert "hooks" in json.loads(Path(c_tr["claude_settings"]).read_text(encoding="utf-8"))


def test_turn_extractors_crossover_and_svg(tmp_path: Path):
    csv_path = tmp_path / "proxy_usage.csv"
    csv_path.write_text(
        "\n".join(
            [
                "timestamp,cache_status,target_host,target_path,request_hash,prompt_tokens,completion_tokens,cache_read_tokens,cache_write_tokens,cost_usd,dedup_tokens,cache_discount_usd,prefix_hash,cache_bust_tokens",
                "1.0,MISS,openrouter.ai,/api/v1/chat/completions,abcd,10000,200,0,0,0.002000,0,0.0,1111,0",
                "1.5,HIT,openrouter.ai,/api/v1/models,m111,0,0,0,0,0.000000,0,0.0,,0",
                "2.0,MISS,openrouter.ai,/api/v1/chat/completions,efgh,15000,300,12000,0,0.001500,900,0.001,2222,0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    h_turns = c0.extract_hermes_turn_series(csv_path)
    assert len(h_turns) == 2
    assert h_turns[1]["turn"] == 2
    assert h_turns[1]["cum_cost_usd"] == 0.0035
    assert h_turns[1]["dedup_tokens"] == 900

    # Claude JSONL extractor deduplicates streaming updates by requestId:message.id and tracks compact_boundary
    proj_root = tmp_path / "projects"
    sub = proj_root / "proj-a"
    sub.mkdir(parents=True)
    sid = "sess-123"
    rows = [
        {
            "type": "assistant",
            "requestId": "r1",
            "message": {
                "id": "m1",
                "usage": {
                    "input_tokens": 1000,
                    "cache_creation_input_tokens": 5000,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 10,
                },
            },
        },
        {
            "type": "assistant",
            "requestId": "r1",
            "message": {
                "id": "m1",
                "usage": {
                    "input_tokens": 1000,
                    "cache_creation_input_tokens": 5000,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 200,
                },
            },
        },
        {"type": "compact_boundary", "subtype": "compact_boundary"},
        {
            "type": "assistant",
            "requestId": "r2",
            "message": {
                "id": "m2",
                "usage": {
                    "input_tokens": 2000,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 20000,
                    "output_tokens": 300,
                },
            },
        },
    ]
    (sub / f"{sid}.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    c_turns, c_comp = c0.extract_claude_turn_series(
        tmp_path / "unused", [sid], total_cost_usd=0.25, projects_root=proj_root
    )
    assert len(c_turns) == 2
    assert c_comp == 1
    assert c_turns[1]["native_compaction"] is True
    assert c_turns[-1]["cum_cost_usd"] == pytest.approx(0.25, abs=1e-5)
    assert c_turns[0]["raw_api_est_usd"] > 0

    # Crossover summary + SVG
    b_syn = c0._synthetic_dry_run_turns("hermes", "baseline", 120)
    t_syn = c0._synthetic_dry_run_turns("hermes", "toolrecall", 120)
    xover = c0.compute_crossover_summary(b_syn, t_syn)
    assert xover["crossover_turn"] is not None
    assert len(xover["buckets"]) >= 3
    svg = c0.render_crossover_svg("hermes", b_syn, t_syn, xover, dry_run=True)
    assert svg.startswith("<svg") and "Crossover @ turn" in svg


@pytest.mark.skipif(not _has_commit0_repos(), reason="Commit0 repos not present locally")
def test_cli_dry_run_end_to_end(tmp_path: Path, monkeypatch):
    # Same wall-clock problem as above: the dry run grades gold workspaces with
    # the real grader, and simpy's tests/test_rt.py fails on a loaded machine.
    # Grade simpy without it here; the benchmark code path is unchanged.
    real_grade = c0.grade_commit0_repo

    def grade_without_wall_clock(repo, workspace_dir, **kw):
        if repo == "simpy":
            kw.setdefault("ignore", ("tests/test_rt.py",))
        return real_grade(repo, workspace_dir, **kw)

    monkeypatch.setattr(c0, "grade_commit0_repo", grade_without_wall_clock)
    out_dir = tmp_path / "dry-out"
    rc = c0.main(["--agents", "hermes,claude", "--dry-run", "--out-dir", str(out_dir)])
    assert rc == 0
    assert (out_dir / "results.jsonl").is_file()
    assert (out_dir / "summary.md").is_file()
    assert (out_dir / "crossover_hermes.svg").is_file()
    assert (out_dir / "crossover_claude.svg").is_file()
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "DRY RUN" in summary
    import re

    totals = [(int(a), int(b)) for a, b in re.findall(r"\b(\d{3})/(\d{3})\b", summary)]
    # tinydb 200+ and simpy 130 (139 minus the 9 wall-clock tests), all passing.
    assert any(a == b and a >= 330 for a, b in totals), summary[:400]


def test_extended_milestones_and_working_set_only_env(tmp_path: Path):
    repos_root = tmp_path / "repos"
    repos_root.mkdir()
    ms = c0.build_commit0_milestones(repos_root, ("tinydb", "simpy", "pyjwt", "marshmallow"))
    repos_seen = [m.repo for m in ms]
    assert repos_seen.count("tinydb") == 6
    assert repos_seen.count("simpy") == 6
    assert repos_seen.count("pyjwt") == 4
    assert repos_seen.count("marshmallow") == 6
    assert len(ms) == 22

    h_ws = c0.prepare_commit0_arm_env(
        "hermes",
        "toolrecall",
        tmp_path / "hws",
        repos_root,
        proxy_port=19105,
        working_set_only=True,
    )
    assert h_ws["working_set_only"] is True
    assert h_ws["spill_plugin_staged"] is False
    assert h_ws["daemon_env"]["TOOLRECALL_FORWARD_WORKING_SET"] == "true"
    assert h_ws["daemon_env"]["TOOLRECALL_FORWARD_DEDUP"] == "false"
    assert h_ws["daemon_env"]["TOOLRECALL_STABILIZE_PREFIX"] == "false"
    assert h_ws["daemon_env"]["TOOLRECALL_WS_EVICT_TOOL_INPUTS"] == "false"
    assert h_ws["env"]["TOOLRECALL_SPILL_ENABLED"] == "false"
    cfg_txt = Path(h_ws["hermes_config"]).read_text(encoding="utf-8")
    assert "enabled: []" in cfg_txt
    toml_txt = Path(h_ws["toolrecall_config"]).read_text(encoding="utf-8")
    assert "working_set = true" in toml_txt
    assert "dedup = false" in toml_txt


def test_commit0_checkpoint_save_and_restore(tmp_path: Path):
    src_repos = tmp_path / "src" / "repos"
    (src_repos / "tinydb").mkdir(parents=True)
    (src_repos / "tinydb" / "utils.py").write_text("VALUE = 42\n", encoding="utf-8")
    src_db = tmp_path / "src" / "state.db"
    src_db.write_bytes(b"SQLite-dummy-checkpoint")

    ckpt_dir = tmp_path / "ckpt"
    c0.save_commit0_checkpoint(
        ckpt_dir,
        repos_root=src_repos,
        arm_ctx={"agent": "hermes", "state_db": src_db},
        stop_after_milestone=4,
        repos=("tinydb",),
    )

    arm_dir = tmp_path / "resumed_arm"
    dest_db = arm_dir / "hermes_home" / "state.db"
    restored_root, ws_map, meta = c0.restore_commit0_checkpoint(
        ckpt_dir,
        arm_dir=arm_dir,
        selected_repos=("tinydb",),
        state_db_dest=dest_db,
    )
    assert meta["stop_after_milestone"] == 4
    assert (ws_map["tinydb"] / "utils.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    assert restored_root == arm_dir / "repos"
    assert dest_db.read_bytes() == b"SQLite-dummy-checkpoint"
