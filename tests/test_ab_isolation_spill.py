"""Tests for bench/ab_isolation_spill.py fixtures, blinded grading, dry-run, and spend guards."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import ab_isolation_spill as ab  # noqa: E402


def test_fixtures_fail_untouched_and_pass_when_solved(tmp_path: Path):
    for tid in ab.TASK_IDS:
        spec = ab.build_task_workspace(tid, tmp_path / "untouched")
        before = ab.grade_task(tid, spec.workspace_dir)
        assert before["passed"] is False, f"{tid} unexpectedly passed untouched: {before}"

        ab._apply_dry_run_solution(tid, spec.workspace_dir)
        after = ab.grade_task(tid, spec.workspace_dir)
        assert after["passed"] is True, f"{tid} failed after solution: {after}"


def test_dry_run_both_tracks_creates_artifacts_and_arm_configs(tmp_path: Path):
    out_dir = tmp_path / "ab_out"
    rc = ab.main(["--track", "both", "--runs", "2", "--dry-run", "--out-dir", str(out_dir)])
    assert rc == 0

    jsonl = out_dir / "results.jsonl"
    summary_md = out_dir / "summary.md"
    assert jsonl.exists()
    assert summary_md.exists()

    summary_text = summary_md.read_text(encoding="utf-8")
    assert "DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS" in summary_text

    records = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines() if line]
    assert len(records) == 8  # 2 tracks * 2 runs * 2 arms
    assert all(r["dry_run"] is True and r["rubric_passed"] is True for r in records)

    # Verify Track A Arm A vs Arm B AGENTS.md isolation
    arm_a_agents = (
        out_dir / "runs" / "isolation" / "run_00_arm_A" / "hermes_home" / "AGENTS.md"
    ).read_text(encoding="utf-8")
    arm_b_agents = (
        out_dir / "runs" / "isolation" / "run_00_arm_B" / "hermes_home" / "AGENTS.md"
    ).read_text(encoding="utf-8")
    assert "delegate_task" not in arm_a_agents
    assert "delegate_task" in arm_b_agents

    # Verify Track B Arm A vs Arm B [spill] toolrecall.toml
    arm_a_toml = (
        out_dir / "runs" / "spill" / "run_00_arm_A" / "toolrecall_cfg" / "toolrecall.toml"
    ).read_text(encoding="utf-8")
    arm_b_toml = (
        out_dir / "runs" / "spill" / "run_00_arm_B" / "toolrecall_cfg" / "toolrecall.toml"
    ).read_text(encoding="utf-8")
    assert "enabled = false" in arm_a_toml
    assert "enabled = true" in arm_b_toml

    iso_sum = ab.summarize_runs(records, "isolation")
    spill_sum = ab.summarize_runs(records, "spill")
    assert iso_sum["verdict"] == "PASS_HYPOTHESES"
    assert spill_sum["verdict"] == "PASS_HYPOTHESES"
    assert "iqr" in iso_sum["arms"]["A"]["cost_usd"]


def test_live_safety_gates_and_spend_cap(tmp_path: Path, capsys):
    # --live without --confirm-spend must refuse cleanly with non-zero exit
    rc = ab.main(["--live", "--out-dir", str(tmp_path / "refused")])
    assert rc != 0
    assert "confirm-spend" in capsys.readouterr().err

    # --live with --max-spend-usd > 5.0 must refuse cleanly
    rc2 = ab.main(
        ["--live", "--confirm-spend", "--max-spend-usd", "6.0", "--out-dir", str(tmp_path / "cap")]
    )
    assert rc2 != 0
    assert "max-spend-usd" in capsys.readouterr().err

    # Spend cap helper trips at >= max_spend_usd
    assert ab.should_halt_for_spend(4.99, 5.0) is False
    assert ab.should_halt_for_spend(5.00, 5.0) is True
    assert ab.should_halt_for_spend(5.25, 5.0) is True
