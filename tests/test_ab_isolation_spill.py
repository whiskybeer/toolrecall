"""Tests for bench/ab_isolation_spill.py fixtures, blinded grading, dry-run, and spend guards."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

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


def test_prepare_arm_env_enforces_hermetic_isolation_and_config_yaml(tmp_path: Path):
    run_dir = tmp_path / "run_iso_b"
    arm_ctx = ab.prepare_arm_env("isolation", "B", run_dir, model="openai/gpt-test")
    port = int(arm_ctx["proxy_port"])
    assert port > 0 and port != ab.PROD_FORWARD_PORT

    cfg_yaml = Path(arm_ctx["hermes_config"]).read_text(encoding="utf-8")
    expected_url = f"http://127.0.0.1:{port}/v1"
    assert expected_url in cfg_yaml
    assert ":8569" not in cfg_yaml
    assert "openai/gpt-test" in cfg_yaml

    env = arm_ctx["env"]
    assert env["HERMES_HOME"] == str(run_dir / "hermes_home")
    assert env["AGENT_HOME"] == str(run_dir / "hermes_home")
    assert env["OPENAI_BASE_URL"] == expected_url
    assert env["OPENROUTER_BASE_URL"] == expected_url
    assert env["TOOLRECALL_DATA_DIR"] == str(run_dir / "tr_home" / ".toolrecall")
    assert env["TOOLRECALL_CACHE_DB"] == str(run_dir / "tr_home" / ".toolrecall" / "cache.db")
    assert env["TOOLRECALL_KNOWLEDGE_DB"] == str(
        run_dir / "tr_home" / ".toolrecall" / "knowledge.db"
    )
    assert env["TOOLRECALL_FORWARD_PORT"] == str(port)
    assert env["TOOLRECALL_NO_AUTOSTART"] == "1"
    assert env["TOOLRECALL_SHIM_DISABLE"] == "1"
    assert arm_ctx["daemon_env"]["HOME"] == str(run_dir / "tr_home")

    # Guard must refuse production port :8569 and production state paths
    with pytest.raises(RuntimeError, match="8569"):
        ab.assert_hermetic_isolation({**env, "TOOLRECALL_FORWARD_PORT": "8569"}, 8569)

    for key, bad_val in (
        ("TOOLRECALL_DATA_DIR", str(Path.home() / ".toolrecall")),
        ("HERMES_HOME", str(Path.home() / ".hermes" / "nested")),
        ("TOOLRECALL_TRANSPORT", f"/run/user/{os.getuid()}/toolrecall.sock"),
    ):
        with pytest.raises(RuntimeError, match="non-hermetic"):
            ab.assert_hermetic_isolation({**env, key: bad_val}, port)


def test_hermetic_stack_starts_isolated_daemon_and_proxy_without_touching_prod(tmp_path: Path):
    port = ab.pick_free_port()
    run_dir = tmp_path / "run_00"
    with tempfile.TemporaryDirectory(prefix="tr_ab_test_") as sock_dir:
        sock = Path(sock_dir) / "tr.sock"
        arm_ctx = ab.prepare_arm_env("isolation", "A", run_dir, proxy_port=port, socket_path=sock)

        with ab.HermeticToolRecallStack(arm_ctx, startup_timeout=15.0) as stack:
            assert stack.process is not None
            assert stack.ping_info.get("pong") is True
            assert stack.ping_info.get("pid") == stack.process.pid

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
            try:
                conn.request(
                    "GET",
                    "/__tr_ab_probe__",
                    headers={"X-Target-Host": "tr-healthcheck.invalid"},
                )
                resp = conn.getresponse()
                body = resp.read()
            finally:
                conn.close()
            assert resp.status == 403
            assert b"non-allowlisted" in body

            usage_csv = Path(arm_ctx["proxy_usage_csv"])
            assert usage_csv.exists()
            assert usage_csv == run_dir / "tr_home" / ".toolrecall" / "proxy_usage.csv"
            # Probe must not log fake traffic rows into proxy_usage.csv
            rows = [ln for ln in usage_csv.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(rows) == 1  # header only

            assert Path(arm_ctx["cache_db"]).exists()

        assert stack.process is None
        assert not sock.exists()


def test_read_spill_db_metrics_and_find_hermes_bin(tmp_path: Path, monkeypatch):
    # Nonexistent DB and DB lacking cache_stats both safely return (0, 0)
    missing_db = tmp_path / "missing_cache.db"
    assert ab.read_spill_db_metrics(missing_db) == (0, 0)

    empty_db = tmp_path / "empty_cache.db"
    sqlite3.connect(str(empty_db)).close()
    assert ab.read_spill_db_metrics(empty_db) == (0, 0)

    pop_db = tmp_path / "populated_cache.db"
    con = sqlite3.connect(str(pop_db))
    try:
        con.execute(
            "CREATE TABLE cache_stats (category TEXT PRIMARY KEY, hits INTEGER, misses INTEGER)"
        )
        con.execute("INSERT INTO cache_stats (category, hits, misses) VALUES ('spill', 0, 7)")
        con.execute("INSERT INTO cache_stats (category, hits, misses) VALUES ('recall', 2, 1)")
        con.commit()
    finally:
        con.close()
    assert ab.read_spill_db_metrics(pop_db) == (7, 2)

    # _find_hermes_bin falls back to ~/.local/bin/hermes when executable and not on PATH
    fake_home = tmp_path / "fake_home"
    fallback_bin = fake_home / ".local" / "bin" / "hermes"
    fallback_bin.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    assert ab._find_hermes_bin() is None

    fallback_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fallback_bin.chmod(0o644)
    assert ab._find_hermes_bin() is None

    fallback_bin.chmod(0o755)
    assert ab._find_hermes_bin() == str(fallback_bin)
