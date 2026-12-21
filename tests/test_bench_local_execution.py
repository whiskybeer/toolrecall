"""Tests for bench/bench_local_execution.py ($0 Local Execution Layer benchmarks)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bench"))

import bench_local_execution as ble  # noqa: E402
import verify_benchmark_bundle as vbb  # noqa: E402


def test_quick_local_execution_bundle_passes_verifier(tmp_path: Path) -> None:
    out_dir = tmp_path / "local_exec_quick"
    rc = ble.main(["--quick", "--out-dir", str(out_dir)])
    assert rc == 0

    summary = json.loads((out_dir / "local_execution_summary.json").read_text(encoding="utf-8"))
    # Benchmark A: slow-tool fan-out
    fanout = summary["fanout"]
    assert len(fanout) >= 1
    for row in fanout:
        assert row["live_calls_B"] > 0
        if row["workers"] > 1:
            assert row["live_calls_B"] < row["live_calls_A"]
            assert row["cache_hit_rate_B"] > 0.0
        assert "p50_ms_A" in row and "p95_ms_A" in row and "p99_ms_A" in row
        assert "p50_ms_B" in row and "p95_ms_B" in row and "p99_ms_B" in row

    # Benchmark B: MCP pooling
    pooling = summary["mcp_pooling"]
    assert len(pooling) >= 1
    for row in pooling:
        if row["sessions"] > 1:
            assert row["pooled_procs"] < row["unpooled_procs"]
        assert row["pooled_rss_mb"] >= 0.0
        assert row["unpooled_rss_mb"] > 0.0

    # Must pass bundle verifier (zero LLM token claims)
    assert vbb.verify_bundle(out_dir) == 0
