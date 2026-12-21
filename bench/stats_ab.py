#!/usr/bin/env python3
"""Pure-stdlib paired statistical analyzer for ToolRecall A/B benchmark bundles."""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
from pathlib import Path
from typing import Any, Mapping, Sequence


def quantile(sorted_vals: Sequence[float], q: float) -> float:
    """Linear-interpolated quantile on pre-sorted values."""
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo]) * (1.0 - frac) + float(sorted_vals[hi]) * frac


def _average_ranks(values: Sequence[float]) -> tuple[list[float], list[int]]:
    """Assign 1-based average ranks for ties; return (ranks, tie_counts)."""
    indexed = sorted(enumerate(values), key=lambda x: x[1])
    ranks = [0.0] * len(values)
    tie_counts: list[int] = []
    i = 0
    while i < len(indexed):
        j = i + 1
        while j < len(indexed) and indexed[j][1] == indexed[i][1]:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)
        for k in range(i, j):
            ranks[indexed[k][0]] = avg_rank
        tie_counts.append(j - i)
        i = j
    return ranks, tie_counts


def wilcoxon_signed_rank_p(diffs: Sequence[float]) -> float:
    """Two-sided Wilcoxon signed-rank p-value (exact for m<=20, normal+tie-corr for m>20)."""
    nz = [d for d in diffs if abs(d) > 1e-12]
    m = len(nz)
    if m == 0:
        return 1.0
    abs_vals = [abs(d) for d in nz]
    ranks, tie_counts = _average_ranks(abs_vals)
    w_plus = sum(r for d, r in zip(nz, ranks) if d > 0)
    w_minus = sum(r for d, r in zip(nz, ranks) if d < 0)
    w_obs = min(w_plus, w_minus)

    if m <= 20:
        # Exact enumeration over 2^m sign assignments using DP over doubled ranks
        # to support half-integer average ranks cleanly.
        doubled = [int(round(2 * r)) for r in ranks]
        total_2 = sum(doubled)
        counts: dict[int, int] = {0: 1}
        for dr in doubled:
            nxt: dict[int, int] = {}
            for s, cnt in counts.items():
                nxt[s] = nxt.get(s, 0) + cnt
                nxt[s + dr] = nxt.get(s + dr, 0) + cnt
            counts = nxt
        obs_2 = int(round(2 * w_obs))
        tail = sum(cnt for s, cnt in counts.items() if min(s, total_2 - s) <= obs_2)
        return min(1.0, tail / float(1 << m))

    mean_w = m * (m + 1) / 4.0
    tie_corr = sum(t * t * t - t for t in tie_counts) / 48.0
    var_w = (m * (m + 1) * (2 * m + 1)) / 24.0 - tie_corr
    if var_w <= 0:
        return 1.0
    sd_w = math.sqrt(var_w)
    # Continuity correction
    z = (abs(w_obs - mean_w) - 0.5) / sd_w
    z = max(0.0, z)
    return min(1.0, math.erfc(z / math.sqrt(2.0)))


def paired_delta_stats(
    a_vals: Sequence[float],
    b_vals: Sequence[float],
    *,
    seed: int = 42,
    n_boot: int = 10_000,
) -> dict[str, float]:
    """Compute paired (B - A) absolute & relative median, IQR, 95% bootstrap CI, and Wilcoxon p."""
    if len(a_vals) != len(b_vals):
        raise ValueError(f"Mismatched paired lengths: {len(a_vals)} vs {len(b_vals)}")
    n = len(a_vals)
    if n == 0:
        return {
            "n": 0,
            "abs_median": 0.0,
            "abs_q25": 0.0,
            "abs_q75": 0.0,
            "abs_ci_low": 0.0,
            "abs_ci_high": 0.0,
            "rel_median": 0.0,
            "rel_q25": 0.0,
            "rel_q75": 0.0,
            "rel_ci_low": 0.0,
            "rel_ci_high": 0.0,
            "wilcoxon_p": 1.0,
        }

    abs_diffs = [float(b) - float(a) for a, b in zip(a_vals, b_vals)]
    rel_diffs = [
        ((float(b) - float(a)) / float(a)) if abs(float(a)) > 1e-12 else 0.0
        for a, b in zip(a_vals, b_vals)
    ]

    s_abs = sorted(abs_diffs)
    s_rel = sorted(rel_diffs)
    rng = random.Random(seed)
    boot_abs: list[float] = []
    boot_rel: list[float] = []
    for _ in range(n_boot):
        idxs = [rng.randrange(n) for _ in range(n)]
        sample_abs = sorted(abs_diffs[i] for i in idxs)
        sample_rel = sorted(rel_diffs[i] for i in idxs)
        boot_abs.append(quantile(sample_abs, 0.5))
        boot_rel.append(quantile(sample_rel, 0.5))
    boot_abs.sort()
    boot_rel.sort()

    return {
        "n": float(n),
        "abs_median": quantile(s_abs, 0.5),
        "abs_q25": quantile(s_abs, 0.25),
        "abs_q75": quantile(s_abs, 0.75),
        "abs_ci_low": quantile(boot_abs, 0.025),
        "abs_ci_high": quantile(boot_abs, 0.975),
        "rel_median": quantile(s_rel, 0.5),
        "rel_q25": quantile(s_rel, 0.25),
        "rel_q75": quantile(s_rel, 0.75),
        "rel_ci_low": quantile(boot_rel, 0.025),
        "rel_ci_high": quantile(boot_rel, 0.975),
        "wilcoxon_p": wilcoxon_signed_rank_p(abs_diffs),
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            rows.append(json.loads(s))
    return rows


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open("r", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _num(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    return float(val)


def compute_bundle_summary(
    bundle_dir: Path, *, seed: int = 42, n_boot: int = 10_000
) -> dict[str, Any]:
    """Compute full paired A/B summary directly from raw CSV/JSONL files."""
    raw = bundle_dir / "raw"
    outcomes = _read_jsonl(raw / "task_outcomes.jsonl")
    usage_rows = _read_csv(raw / "proxy_usage.csv")
    decisions = _read_jsonl(raw / "working_set_decisions.jsonl")

    # Aggregate usage per (task_id, arm)
    by_task_arm: dict[tuple[str, str], dict[str, float]] = {}
    for row in usage_rows:
        key = (str(row.get("task_id", "")), str(row.get("arm", "")))
        agg = by_task_arm.setdefault(
            key,
            {
                "prompt_tokens": 0.0,
                "fresh": 0.0,
                "cache_read": 0.0,
                "cache_write": 0.0,
                "completion": 0.0,
                "peak_prompt": 0.0,
                "cost_usd": 0.0,
                "api_calls": 0.0,
            },
        )
        pt = _num(row.get("prompt_tokens"))
        agg["prompt_tokens"] += pt
        agg["fresh"] += _num(row.get("fresh_tokens"))
        agg["cache_read"] += _num(row.get("cache_read_tokens"))
        agg["cache_write"] += _num(row.get("cache_write_tokens"))
        agg["completion"] += _num(row.get("completion_tokens"))
        agg["peak_prompt"] = max(agg["peak_prompt"], pt)
        agg["cost_usd"] += _num(row.get("cost_usd"))
        agg["api_calls"] += 1.0

    # Aggregate cache_bust_tokens per (task_id, arm)
    bust_by_task_arm: dict[tuple[str, str], float] = {}
    for d in decisions:
        key = (str(d.get("task_id", "")), str(d.get("arm", "")))
        bust_by_task_arm[key] = bust_by_task_arm.get(key, 0.0) + _num(d.get("cache_bust_tokens"))

    outcome_map: dict[tuple[str, str], dict[str, Any]] = {}
    task_ids_ordered: list[str] = []
    seen_tids: set[str] = set()
    for o in outcomes:
        tid = str(o.get("task_id", ""))
        arm = str(o.get("arm", ""))
        if o.get("pre_trigger_solved"):
            continue
        outcome_map[(tid, arm)] = o
        if tid and tid not in seen_tids:
            seen_tids.add(tid)
            task_ids_ordered.append(tid)

    paired_tids = [
        tid
        for tid in task_ids_ordered
        if (tid, "armA") in outcome_map and (tid, "armB") in outcome_map
    ]
    mutually_solved_tids = [
        tid
        for tid in paired_tids
        if bool(outcome_map[(tid, "armA")].get("solved"))
        and bool(outcome_map[(tid, "armB")].get("solved"))
    ]

    solved_a = sum(1 for tid in paired_tids if bool(outcome_map[(tid, "armA")].get("solved")))
    solved_b = sum(1 for tid in paired_tids if bool(outcome_map[(tid, "armB")].get("solved")))
    timeouts_a = sum(1 for tid in paired_tids if bool(outcome_map[(tid, "armA")].get("timeout")))
    timeouts_b = sum(1 for tid in paired_tids if bool(outcome_map[(tid, "armB")].get("timeout")))

    tot_cost_a = sum(by_task_arm.get((tid, "armA"), {}).get("cost_usd", 0.0) for tid in paired_tids)
    tot_cost_b = sum(by_task_arm.get((tid, "armB"), {}).get("cost_usd", 0.0) for tid in paired_tids)

    metrics_keys = (
        "cost_usd",
        "prompt_tokens",
        "fresh",
        "cache_read",
        "cache_write",
        "completion",
        "peak_prompt",
        "turns",
    )

    def _extract_series(tids: Sequence[str], metric: str) -> tuple[list[float], list[float]]:
        xs: list[float] = []
        ys: list[float] = []
        for tid in tids:
            if metric == "turns":
                xs.append(_num(outcome_map[(tid, "armA")].get("turns")))
                ys.append(_num(outcome_map[(tid, "armB")].get("turns")))
            else:
                xs.append(by_task_arm.get((tid, "armA"), {}).get(metric, 0.0))
                ys.append(by_task_arm.get((tid, "armB"), {}).get(metric, 0.0))
        return xs, ys

    all_paired_stats = {
        m: paired_delta_stats(*_extract_series(paired_tids, m), seed=seed, n_boot=n_boot)
        for m in metrics_keys
    }
    mutually_solved_stats = {
        m: paired_delta_stats(*_extract_series(mutually_solved_tids, m), seed=seed, n_boot=n_boot)
        for m in metrics_keys
    }

    reopened_b = sum(_num(outcome_map[(tid, "armB")].get("reopened")) for tid in paired_tids)
    evicted_b = sum(_num(outcome_map[(tid, "armB")].get("evicted_total")) for tid in paired_tids)
    stub_imitation_b = sum(
        int(outcome_map[(tid, "armB")].get("stub_imitation_count") or 0) for tid in paired_tids
    )
    bust_b = sum(bust_by_task_arm.get((tid, "armB"), 0.0) for tid in paired_tids)

    n_pairs = len(paired_tids)
    return {
        "n_tasks": n_pairs,
        "n_mutually_solved": len(mutually_solved_tids),
        "solve_rate_A": (solved_a / n_pairs) if n_pairs else 0.0,
        "solve_rate_B": (solved_b / n_pairs) if n_pairs else 0.0,
        "timeouts_A": timeouts_a,
        "timeouts_B": timeouts_b,
        "total_cost_A": tot_cost_a,
        "total_cost_B": tot_cost_b,
        "cost_per_solved_A": (tot_cost_a / solved_a) if solved_a else 0.0,
        "cost_per_solved_B": (tot_cost_b / solved_b) if solved_b else 0.0,
        "canaries": {
            "reopen_rate": (reopened_b / evicted_b) if evicted_b > 0 else 0.0,
            "reopened_total": reopened_b,
            "evicted_total": evicted_b,
            "stub_imitation_count": stub_imitation_b,
            "cache_bust_tokens": bust_b,
        },
        "paired_all": all_paired_stats,
        "paired_mutually_solved": mutually_solved_stats,
    }


def format_summary_markdown(summary: Mapping[str, Any]) -> str:
    """Render ``summary.json`` into ``SUMMARY.md``."""
    lines = [
        "# Paired A/B Benchmark Summary",
        "",
        f"- **Tasks (`n_tasks`):** {summary['n_tasks']} (mutually solved: {summary['n_mutually_solved']})",
        f"- **Solve rate:** Arm A `{summary['solve_rate_A'] * 100:.1f}%` (timeouts={summary['timeouts_A']}) vs Arm B `{summary['solve_rate_B'] * 100:.1f}%` (timeouts={summary['timeouts_B']})",
        f"- **Total spend:** Arm A `${summary['total_cost_A']:.4f}` vs Arm B `${summary['total_cost_B']:.4f}`",
        f"- **Cost per solved task:** Arm A `${summary['cost_per_solved_A']:.4f}` vs Arm B `${summary['cost_per_solved_B']:.4f}`",
        "",
        "## Behavioral Canaries (Arm B)",
        "",
        f"- `reopen_rate`: {summary['canaries']['reopen_rate'] * 100:.2f}% ({int(summary['canaries']['reopened_total'])}/{int(summary['canaries']['evicted_total'])})",
        f"- `stub_imitation_count`: {summary['canaries']['stub_imitation_count']}",
        f"- `cache_bust_tokens`: {summary['canaries']['cache_bust_tokens']:,.0f}",
        "",
        "## Paired Deltas (All Tasks, B - A)",
        "",
        "| Metric | Median Δ | IQR (Q25..Q75) | Rel Median | 95% Boot CI (Rel) | Wilcoxon p |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for metric, st in summary["paired_all"].items():
        lines.append(
            f"| `{metric}` | {st['abs_median']:+.4f} | "
            f"[{st['abs_q25']:+.4f}, {st['abs_q75']:+.4f}] | "
            f"{st['rel_median'] * 100:+.1f}% | "
            f"[{st['rel_ci_low'] * 100:+.1f}%, {st['rel_ci_high'] * 100:+.1f}%] | "
            f"{st['wilcoxon_p']:.4g} |"
        )
    lines.append("")
    return "\n".join(lines)


def generate_bundle_summary(
    bundle_dir: Path, *, seed: int = 42, n_boot: int = 10_000
) -> dict[str, Any]:
    """Compute and write ``summary.json`` and ``SUMMARY.md`` inside ``bundle_dir``."""
    summary = compute_bundle_summary(bundle_dir, seed=seed, n_boot=n_boot)
    (bundle_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (bundle_dir / "SUMMARY.md").write_text(format_summary_markdown(summary), encoding="utf-8")
    return summary


def _unpaired_metric_stats(
    vals_on: Sequence[float],
    vals_off: Sequence[float],
    *,
    seed: int = 42,
    n_boot: int = 10_000,
) -> dict[str, float]:
    """Compare unpaired switchback session distributions (ON vs OFF)."""
    if not vals_on or not vals_off:
        return {
            "median_on": 0.0,
            "median_off": 0.0,
            "abs_median": 0.0,
            "rel_median": 0.0,
            "rel_ci_low": 0.0,
            "rel_ci_high": 0.0,
        }
    med_on = quantile(sorted(vals_on), 0.5)
    med_off = quantile(sorted(vals_off), 0.5)
    abs_delta = med_on - med_off
    rel_delta = (abs_delta / med_off) if med_off else 0.0
    rng = random.Random(seed)
    n_on, n_off = len(vals_on), len(vals_off)
    boots: list[float] = []
    for _ in range(n_boot):
        s_on = sorted(vals_on[rng.randrange(n_on)] for _ in range(n_on))
        s_off = sorted(vals_off[rng.randrange(n_off)] for _ in range(n_off))
        m_on = quantile(s_on, 0.5)
        m_off = quantile(s_off, 0.5)
        boots.append(((m_on - m_off) / m_off) if m_off else 0.0)
    boots.sort()
    lo_idx = max(0, int(0.025 * len(boots)))
    hi_idx = min(len(boots) - 1, int(0.975 * len(boots)))
    return {
        "median_on": med_on,
        "median_off": med_off,
        "abs_median": abs_delta,
        "rel_median": rel_delta,
        "rel_ci_low": boots[lo_idx],
        "rel_ci_high": boots[hi_idx],
    }


def compute_switchback_summary(
    proxy_usage_csv: Path,
    decisions_jsonl: Path,
    *,
    seed: int = 42,
    n_boot: int = 10_000,
) -> dict[str, Any]:
    """Aggregate per-session ON/OFF switchback results from live proxy logs."""
    arms_by_session: dict[str, str] = {}
    eviction_waves_on = 0
    saved_tokens_on = 0
    with decisions_jsonl.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            sid = str(row.get("session") or row.get("run_id") or "").strip()
            arm = str(row.get("ws_switchback") or "").strip().lower()
            if sid and arm in ("on", "off"):
                arms_by_session[sid] = arm
                if arm == "on" and row.get("allowed") is True:
                    eviction_waves_on += 1
                    saved_tokens_on += int(row.get("saved_tokens") or 0)

    sessions: dict[str, dict[str, float]] = {}
    with proxy_usage_csv.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            sid = str(row.get("session") or row.get("run_id") or "").strip()
            if not sid or sid not in arms_by_session:
                continue
            acc = sessions.setdefault(
                sid,
                {
                    "prompt_tokens": 0.0,
                    "fresh_tokens": 0.0,
                    "cache_read_tokens": 0.0,
                    "cost_usd": 0.0,
                    "peak_prompt": 0.0,
                    "turns": 0.0,
                },
            )
            pt = float(row.get("prompt_tokens") or 0.0)
            acc["prompt_tokens"] += pt
            acc["fresh_tokens"] += float(row.get("fresh_tokens") or 0.0)
            acc["cache_read_tokens"] += float(row.get("cache_read_tokens") or 0.0)
            acc["cost_usd"] += float(row.get("cost_usd") or 0.0)
            if pt > acc["peak_prompt"]:
                acc["peak_prompt"] = pt
            acc["turns"] += 1.0

    on_sids = [s for s in sessions if arms_by_session[s] == "on"]
    off_sids = [s for s in sessions if arms_by_session[s] == "off"]
    metrics: dict[str, dict[str, float]] = {}
    for m in (
        "cost_usd",
        "prompt_tokens",
        "fresh_tokens",
        "cache_read_tokens",
        "peak_prompt",
        "turns",
    ):
        metrics[m] = _unpaired_metric_stats(
            [sessions[s][m] for s in on_sids],
            [sessions[s][m] for s in off_sids],
            seed=seed,
            n_boot=n_boot,
        )
    return {
        "n_on": len(on_sids),
        "n_off": len(off_sids),
        "eviction_waves_on": eviction_waves_on,
        "saved_tokens_on": saved_tokens_on,
        "metrics": metrics,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compute paired A/B or per-session switchback summaries from raw logs."
    )
    parser.add_argument(
        "bundle_dir", type=Path, nargs="?", help="Path to benchmark bundle directory"
    )
    parser.add_argument(
        "--switchback",
        action="store_true",
        help="Analyze live ON/OFF switchback sessions from --usage-csv and --decisions-jsonl",
    )
    parser.add_argument("--usage-csv", type=Path, help="Path to proxy_usage.csv")
    parser.add_argument("--decisions-jsonl", type=Path, help="Path to working_set_decisions.jsonl")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--n-boot", type=int, default=10_000)
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.switchback:
        if args.usage_csv is None or args.decisions_jsonl is None:
            parser.error("--switchback requires --usage-csv and --decisions-jsonl")
        summary = compute_switchback_summary(
            args.usage_csv, args.decisions_jsonl, seed=args.seed, n_boot=args.n_boot
        )
        print(json.dumps(summary, indent=2))
        return 0
    if args.bundle_dir is None:
        parser.error("bundle_dir is required unless --switchback is set")
    generate_bundle_summary(args.bundle_dir, seed=args.seed, n_boot=args.n_boot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
