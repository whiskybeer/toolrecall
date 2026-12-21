#!/usr/bin/env python3
"""Self-verifying benchmark bundle checker for LLM A/B and Local Execution bundles."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any, Sequence

BENCH_DIR = Path(__file__).resolve().parent
if str(BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(BENCH_DIR))

import stats_ab  # noqa: E402

SECRET_PATTERNS = (
    re.compile(r"\?key=[A-Za-z0-9_\-]{6,}"),
    re.compile(r"sk-or-v1-[A-Za-z0-9]{16,}"),
    re.compile(r"sk-ant-[A-Za-z0-9\-_]{16,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{20,}"),
)

FORBIDDEN_LLM_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cost_usd",
        "llm_tokens",
    }
)


def _fail(msg: str) -> None:
    print(f"BUNDLE VERIFICATION FAILED: {msg}", file=sys.stderr)
    raise SystemExit(1)


def _scan_secrets(bundle_dir: Path) -> None:
    for path in sorted(bundle_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() in {".png", ".jpg", ".sqlite", ".db", ".gz", ".zip"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            _fail(f"Cannot read {path}: {exc}")
        for pat in SECRET_PATTERNS:
            if pat.search(text):
                _fail(f"Potential unredacted secret matching {pat.pattern!r} in {path}")


def _assert_close(expected: Any, actual: Any, path: str = "root", tol: float = 1e-6) -> None:
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            _fail(f"Type mismatch at {path}: expected dict, got {type(actual).__name__}")
        for k, v in expected.items():
            if k not in actual:
                _fail(f"Missing key {path}.{k} in summary")
            _assert_close(v, actual[k], f"{path}.{k}", tol=tol)
        return
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        if not isinstance(actual, (int, float)) or isinstance(actual, bool):
            _fail(f"Type mismatch at {path}: expected number, got {type(actual).__name__}")
        if abs(float(expected) - float(actual)) > tol:
            _fail(f"Numeric drift at {path}: expected {expected}, got {actual} (diff > {tol})")
        return
    if expected != actual:
        _fail(f"Value mismatch at {path}: expected {expected!r}, got {actual!r}")


def _verify_llm_bundle(bundle_dir: Path) -> None:
    manifest_path = bundle_dir / "manifest.json"
    summary_path = bundle_dir / "summary.json"
    summary_md_path = bundle_dir / "SUMMARY.md"
    csv_path = bundle_dir / "raw" / "proxy_usage.csv"
    outcomes_path = bundle_dir / "raw" / "task_outcomes.jsonl"

    for req in (manifest_path, summary_path, summary_md_path, csv_path, outcomes_path):
        if not req.is_file():
            _fail(f"Missing required bundle file: {req}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    no_cache_expected = bool(manifest.get("no_cache_expected", True))
    expected_run_ids = set(manifest.get("expected_run_ids") or [])
    provider_pin = str(manifest.get("provider_pin") or "").strip()

    with csv_path.open("r", newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))

    seen_run_ids: set[str] = set()
    run_ids_by_task_arm: dict[tuple[str, str], set[str]] = {}
    for idx, row in enumerate(rows, start=1):
        rid = str(row.get("run_id") or "").strip()
        if not rid:
            _fail(f"Empty run_id at proxy_usage.csv row {idx}")
        seen_run_ids.add(rid)
        tid = str(row.get("task_id") or "").strip()
        arm = str(row.get("arm") or "").strip()
        if tid and arm:
            run_ids_by_task_arm.setdefault((tid, arm), set()).add(rid)
        status = str(row.get("cache_status") or "").strip().upper()
        cost = float(row.get("cost_usd") or 0.0)
        replayed = int(float(row.get("replayed") or 0))
        if status == "HIT" and cost > 1e-9:
            _fail(f"HIT row at proxy_usage.csv row {idx} has non-zero cost_usd={cost}")
        if no_cache_expected and (replayed > 0 or status == "HIT"):
            _fail(
                f"Unexpected cache replay/HIT at proxy_usage.csv row {idx} when no_cache_expected=True"
            )
        if provider_pin:
            row_provider = str(row.get("provider") or "").strip()
            if row_provider and row_provider.lower() != provider_pin.lower():
                _fail(
                    f"Provider pin mismatch at proxy_usage.csv row {idx}: "
                    f"expected {provider_pin!r}, got {row_provider!r}"
                )

    for (tid, arm), rids in run_ids_by_task_arm.items():
        if len(rids) > 1:
            _fail(f"Multiple run_ids {sorted(rids)} for ({tid}, {arm})")

    if expected_run_ids and not seen_run_ids.issubset(expected_run_ids):
        extra = sorted(seen_run_ids - expected_run_ids)
        _fail(f"Unexpected run_ids in proxy_usage.csv not in manifest: {extra}")

    recomputed = stats_ab.compute_bundle_summary(
        bundle_dir,
        seed=int(manifest.get("seed", 42)),
    )
    recorded = json.loads(summary_path.read_text(encoding="utf-8"))
    _assert_close(recomputed, recorded, path="summary")


def _check_no_llm_claims(obj: Any, path: str = "root") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in FORBIDDEN_LLM_KEYS:
                _fail(f"Local execution summary must not contain LLM metric key {path}.{k}")
            _check_no_llm_claims(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _check_no_llm_claims(item, f"{path}[{i}]")


def _verify_local_exec_bundle(bundle_dir: Path) -> None:
    summary_path = bundle_dir / "local_execution_summary.json"
    summary_md_path = bundle_dir / "LOCAL_EXECUTION_SUMMARY.md"
    trials_path = bundle_dir / "raw" / "local_exec_trials.jsonl"

    for req in (summary_path, summary_md_path, trials_path):
        if not req.is_file():
            _fail(f"Missing required local-exec bundle file: {req}")

    recorded = json.loads(summary_path.read_text(encoding="utf-8"))
    _check_no_llm_claims(recorded, path="local_execution_summary")

    md_text = summary_md_path.read_text(encoding="utf-8").lower()
    if (
        "llm token" in md_text
        and "zero llm" not in md_text
        and "not llm" not in md_text
        and "strictly separate" not in md_text
    ):
        _fail("LOCAL_EXECUTION_SUMMARY.md appears to make an LLM token claim")

    trials = [
        json.loads(line)
        for line in trials_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not trials:
        _fail("raw/local_exec_trials.jsonl is empty")

    # Verify trial count matches recorded total_trials
    if int(recorded.get("total_trials", -1)) != len(trials):
        _fail(
            f"total_trials mismatch: recorded={recorded.get('total_trials')}, actual={len(trials)}"
        )


def verify_bundle(bundle_dir: Path) -> int:
    """Verify a benchmark bundle directory; raise SystemExit(1) on any violation."""
    if not bundle_dir.is_dir():
        _fail(f"Bundle directory does not exist: {bundle_dir}")

    _scan_secrets(bundle_dir)

    has_llm = (bundle_dir / "summary.json").is_file()
    has_local = (bundle_dir / "local_execution_summary.json").is_file()
    if not has_llm and not has_local:
        _fail(f"No summary.json or local_execution_summary.json found in {bundle_dir}")

    if has_llm:
        _verify_llm_bundle(bundle_dir)
    if has_local:
        _verify_local_exec_bundle(bundle_dir)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify benchmark bundle integrity and raw-log consistency."
    )
    parser.add_argument("bundle_dir", type=Path, help="Path to benchmark bundle directory")
    args = parser.parse_args(list(argv) if argv is not None else None)
    verify_bundle(args.bundle_dir)
    print(f"VERIFIED OK: {args.bundle_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
