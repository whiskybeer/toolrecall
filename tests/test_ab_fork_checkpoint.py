"""Tests for bench/ab_fork_checkpoint.py (Layer 2 Fork-from-Checkpoint A/B harness)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bench"))

import ab_fork_checkpoint as afc  # noqa: E402
import verify_benchmark_bundle as vbb  # noqa: E402


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=repo_dir, check=True, capture_output=True
    )
    (repo_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()
    return sha


def test_checkpoint_save_restore_byte_identical(tmp_path: Path) -> None:
    trunk_repo = tmp_path / "trunk"
    base_sha = _init_git_repo(trunk_repo)
    # Simulate trunk edits: modify tracked file + add untracked file
    (trunk_repo / "a.py").write_text("x = 42\n", encoding="utf-8")
    (trunk_repo / "new_helper.py").write_text("def helper(): return 7\n", encoding="utf-8")

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "fix bug"},
        {"role": "assistant", "content": "ok"},
    ]
    ckpt_dir = tmp_path / "ckpt"
    afc.save_checkpoint(
        ckpt_dir,
        repo_dir=trunk_repo,
        base_sha=base_sha,
        messages=messages,
        model=afc.DEFAULT_MODEL,
        resident_tokens=45123,
        turn_index=8,
    )

    arm_a_repo = tmp_path / "armA_repo"
    arm_b_repo = tmp_path / "armB_repo"
    msgs_a = afc.restore_checkpoint(ckpt_dir, source_repo=trunk_repo, dest_repo=arm_a_repo)
    msgs_b = afc.restore_checkpoint(ckpt_dir, source_repo=trunk_repo, dest_repo=arm_b_repo)

    assert json.dumps(msgs_a, sort_keys=True) == json.dumps(messages, sort_keys=True)
    assert json.dumps(msgs_b, sort_keys=True) == json.dumps(messages, sort_keys=True)
    assert (arm_a_repo / "a.py").read_text(encoding="utf-8") == "x = 42\n"
    assert (arm_b_repo / "a.py").read_text(encoding="utf-8") == "x = 42\n"
    assert (arm_a_repo / "new_helper.py").read_text(encoding="utf-8") == "def helper(): return 7\n"
    assert (arm_b_repo / "new_helper.py").read_text(encoding="utf-8") == "def helper(): return 7\n"


def test_alternating_ab_ba_order() -> None:
    assert afc.arm_order_for_index(0) == ("armA", "armB")
    assert afc.arm_order_for_index(1) == ("armB", "armA")
    assert afc.arm_order_for_index(2) == ("armA", "armB")
    assert afc.arm_order_for_index(3) == ("armB", "armA")


def test_dynamic_trigger_tokens_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_TRIGGER_TOKENS", "48000")
    assert (
        afc.resolve_dynamic_trigger_tokens(provider="openrouter", model=afc.DEFAULT_MODEL) == 48000
    )
    monkeypatch.delenv("TOOLRECALL_WORKING_SET_TRIGGER_TOKENS", raising=False)
    # Without override, reads from active policy dynamically (> 0)
    dyn = afc.resolve_dynamic_trigger_tokens(provider="openrouter", model=afc.DEFAULT_MODEL)
    assert dyn > 0


def test_canary_scanner_flags_stub_imitation_and_reopens(tmp_path: Path) -> None:
    evict_dir = tmp_path / "ws_evicted"
    evict_dir.mkdir(parents=True)
    (evict_dir / "deadbeef1234.txt").write_text("archived file", encoding="utf-8")
    decisions = [
        {"evicted_paths": ["/repo/foo.py"], "archive_hashes": ["deadbeef1234"]},
    ]
    messages = [
        {
            "role": "assistant",
            "content": "reading",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "/tmp/ws_evicted/deadbeef1234.txt"}),
                    },
                },
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps(
                            {"path": "/repo/out.txt", "content": "[toolrecall archived]"}
                        ),
                    },
                },
                {
                    "id": "c3",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps({"path": "/repo/foo.py"}),
                    },
                },
            ],
        }
    ]
    canaries = afc.scan_transcript_canaries(messages, decisions)
    assert canaries["stub_imitation_count"] == 2
    assert canaries["reopened"] >= 1
    assert canaries["evicted_total"] >= 1


def test_canary_scanner_counts_proxy_evicted_messages() -> None:
    decisions = [
        {"allowed": False, "reason": "below trigger_tokens"},
        {"allowed": True, "evicted_messages": 11, "saved_tokens": 41889},
        {"allowed": True, "evicted_messages": 7, "saved_tokens": 25628},
    ]
    canaries = afc.scan_transcript_canaries([], decisions)
    assert canaries["eviction_waves"] == 2
    assert canaries["evicted_messages"] == 18
    assert canaries["saved_tokens"] == 67517
    assert canaries["evicted_total"] == 18


def test_live_requires_confirm_spend_and_dry_run_passes_verifier(tmp_path: Path) -> None:
    out_live = tmp_path / "live_no_confirm"
    rc = afc.main(["--live", "--tasks", "2", "--out-dir", str(out_live)])
    assert rc != 0

    out_dry = tmp_path / "dry_bundle"
    rc_dry = afc.main(["--dry-run", "--tasks", "4", "--out-dir", str(out_dry)])
    assert rc_dry == 0
    assert vbb.verify_bundle(out_dry) == 0


def test_verifier_enforces_provider_pin(tmp_path: Path) -> None:
    out_dry = tmp_path / "pin_bundle"
    assert afc.main(["--dry-run", "--tasks", "2", "--out-dir", str(out_dry)]) == 0
    manifest_p = out_dry / "manifest.json"
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    manifest["provider_pin"] = "deepseek"
    manifest_p.write_text(json.dumps(manifest), encoding="utf-8")

    csv_p = out_dry / "raw" / "proxy_usage.csv"
    lines = csv_p.read_text(encoding="utf-8").splitlines()
    header = lines[0] + ",provider"
    bad_rows = [ln + ",together" for ln in lines[1:]]
    csv_p.write_text("\n".join([header, *bad_rows]) + "\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        vbb.verify_bundle(out_dry)

    good_rows = [ln + ",deepseek" for ln in lines[1:]]
    csv_p.write_text("\n".join([header, *good_rows]) + "\n", encoding="utf-8")
    assert vbb.verify_bundle(out_dry) == 0
