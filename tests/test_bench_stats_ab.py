"""Tests for bench/stats_ab.py and bench/verify_benchmark_bundle.py."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bench"))

import stats_ab  # noqa: E402
import verify_benchmark_bundle as vbb  # noqa: E402


def _write_clean_bundle(bundle_dir: Path) -> None:
    raw = bundle_dir / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "preregistration.md").write_text("# Prereg\n", encoding="utf-8")
    (bundle_dir / "manifest.json").write_text(
        json.dumps(
            {
                "git_sha": "abc123",
                "dirty": False,
                "model": "deepseek/deepseek-v4.1-flash-1017",
                "seed": 42,
                "no_cache_expected": True,
                "expected_run_ids": [f"t{i}_armA" for i in range(6)]
                + [f"t{i}_armB" for i in range(6)],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    outcomes = []
    usage_rows = []
    decisions = []
    for i in range(6):
        # Arm A (control): higher cost/tokens
        cost_a = 0.20 + 0.01 * i
        cost_b = 0.14 + 0.01 * i
        pt_a = 80000 + 2000 * i
        pt_b = 52000 + 1500 * i
        outcomes.append(
            {
                "task_id": f"t{i}",
                "arm": "armA",
                "run_id": f"t{i}_armA",
                "solved": True,
                "timeout": False,
                "turns": 10,
                "reopened": 0,
                "evicted_total": 0,
                "stub_imitation_count": 0,
            }
        )
        outcomes.append(
            {
                "task_id": f"t{i}",
                "arm": "armB",
                "run_id": f"t{i}_armB",
                "solved": True,
                "timeout": False,
                "turns": 10,
                "reopened": 0,
                "evicted_total": 4,
                "stub_imitation_count": 0,
            }
        )
        usage_rows.append(
            {
                "run_id": f"t{i}_armA",
                "task_id": f"t{i}",
                "arm": "armA",
                "turn": 1,
                "prompt_tokens": pt_a,
                "fresh_tokens": 20000,
                "cache_read_tokens": pt_a - 20000,
                "cache_write_tokens": 20000,
                "completion_tokens": 1000,
                "cost_usd": cost_a,
                "cache_status": "MISS",
                "replayed": 0,
            }
        )
        usage_rows.append(
            {
                "run_id": f"t{i}_armB",
                "task_id": f"t{i}",
                "arm": "armB",
                "turn": 1,
                "prompt_tokens": pt_b,
                "fresh_tokens": 15000,
                "cache_read_tokens": pt_b - 15000,
                "cache_write_tokens": 15000,
                "completion_tokens": 1000,
                "cost_usd": cost_b,
                "cache_status": "MISS",
                "replayed": 0,
            }
        )
        decisions.append(
            {
                "run_id": f"t{i}_armB",
                "task_id": f"t{i}",
                "arm": "armB",
                "evicted_msgs": 4,
                "cache_bust_tokens": 500,
            }
        )

    (raw / "task_outcomes.jsonl").write_text(
        "\n".join(json.dumps(r) for r in outcomes) + "\n", encoding="utf-8"
    )
    (raw / "working_set_decisions.jsonl").write_text(
        "\n".join(json.dumps(r) for r in decisions) + "\n", encoding="utf-8"
    )
    with (raw / "proxy_usage.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(usage_rows[0].keys()))
        writer.writeheader()
        writer.writerows(usage_rows)


def test_paired_bootstrap_iqr_and_wilcoxon() -> None:
    a = [100.0, 110.0, 120.0, 130.0, 140.0, 150.0]
    b = [70.0, 80.0, 85.0, 95.0, 100.0, 110.0]
    s1 = stats_ab.paired_delta_stats(a, b, seed=42, n_boot=2000)
    s2 = stats_ab.paired_delta_stats(a, b, seed=42, n_boot=2000)
    assert s1 == s2  # deterministic seed=42
    assert s1["abs_median"] < 0
    assert s1["abs_ci_low"] <= s1["abs_median"] <= s1["abs_ci_high"]
    assert s1["abs_q25"] <= s1["abs_median"] <= s1["abs_q75"]
    assert s1["rel_median"] < 0
    # 6 strictly negative diffs -> exact two-sided Wilcoxon p = 2 * (1/64) = 0.03125
    assert abs(s1["wilcoxon_p"] - 0.03125) < 1e-6


def test_bundle_verifier_accepts_clean_and_rejects_violations(tmp_path: Path) -> None:
    bundle = tmp_path / "clean_bundle"
    _write_clean_bundle(bundle)
    stats_ab.generate_bundle_summary(bundle)
    assert vbb.verify_bundle(bundle) == 0

    # 1. Summary drift > 1e-6
    summary_path = bundle / "summary.json"
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    data["n_tasks"] = 999
    summary_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        vbb.verify_bundle(bundle)
    assert exc.value.code != 0

    # Restore clean summary
    stats_ab.generate_bundle_summary(bundle)

    # 2. HIT row with non-zero cost_usd
    csv_path = bundle / "raw" / "proxy_usage.csv"
    orig_csv = csv_path.read_text(encoding="utf-8")
    csv_path.write_text(orig_csv.replace(",MISS,0", ",HIT,0", 1), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        vbb.verify_bundle(bundle)
    assert exc.value.code != 0
    csv_path.write_text(orig_csv, encoding="utf-8")

    # 3. Unredacted secret / ?key= leak
    (bundle / "manifest.json").write_text(
        json.dumps({"url": "https://api.example.com?key=secret123"}), encoding="utf-8"
    )
    with pytest.raises(SystemExit) as exc:
        vbb.verify_bundle(bundle)
    assert exc.value.code != 0
