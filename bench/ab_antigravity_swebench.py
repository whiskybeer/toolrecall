#!/usr/bin/env python3
"""Antigravity (`agy -p`) SWE-bench Lite A/B benchmark: baseline vs TOOLRECALL_AGY_COMPACT=1.

Compares unmodified Antigravity CLI against Antigravity with workspace `.agents/hooks.json`
running `toolrecall hook antigravity` (`PreToolUse` `run_command` compaction + `read_file`
AST/heading outlines, `PostToolUse` drift detection, zero MCP schema bloat) on real
`~/bench-data/swe-dj` Django SWE-bench Lite tasks graded by official hidden tests.

Modes:
  --dry-run (default): $0 LLM spend. Clones real SWE-bench checkout, stages real
      `.agents/hooks.json`, applies gold patch, grades via `grade_dj.py`, and writes
      synthetic telemetry clearly bannered as DRY RUN.
  --live: Requires explicit --confirm-spend and `agy` CLI.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench import ab_factorial_all as fac  # noqa: E402
from bench import ab_isolation_spill as base_ab  # noqa: E402
from toolrecall.adapters import antigravity_hooks  # noqa: E402

ARMS: tuple[str, str] = ("baseline", "agy_compact")
_CHILD_CONV_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-f-]{36})"')


def _find_agy_bin() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "agy"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def prepare_agy_arm_env(
    arm: str,
    run_dir: Path | str,
    workspace_dir: Path | str,
) -> dict[str, Any]:
    """Stage isolated hook state and `.agents/hooks.json` for ``baseline`` or ``agy_compact``."""
    if arm not in ARMS:
        raise ValueError(f"Unknown arm: {arm!r}")

    base = Path(run_dir)
    ws = Path(workspace_dir)
    agy_state = base / "agy_state"
    tr_data = base / "tr_data"
    agy_state.mkdir(parents=True, exist_ok=True)
    tr_data.mkdir(parents=True, exist_ok=True)

    sock_path = Path(tempfile.gettempdir()) / f"tr_agy_{os.getpid()}_{arm}.sock"
    compact_on = arm == "agy_compact"

    hook_cmd = (
        f"PYTHONPATH={shlex.quote(str(REPO_ROOT))} "
        f"{shlex.quote(sys.executable)} -m toolrecall hook antigravity"
    )
    hooks_file = ws / ".agents" / "hooks.json"
    if compact_on:
        hooks_file.parent.mkdir(parents=True, exist_ok=True)
        cfg = antigravity_hooks.hooks_config(command=hook_cmd)
        cfg.get("toolrecall", {}).pop("SessionStart", None)
        hooks_file.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    env = {
        "PYTHONPATH": str(REPO_ROOT),
        "TOOLRECALL_AGY_HOOK_DIR": str(agy_state),
        "TOOLRECALL_AGY_COMPACT_RUNNER": hook_cmd,
        "TOOLRECALL_DATA_DIR": str(tr_data),
        "TOOLRECALL_CACHE_DB": str(tr_data / "cache.db"),
        "TOOLRECALL_KNOWLEDGE_DB": str(tr_data / "knowledge.db"),
        "TOOLRECALL_TRANSPORT": str(sock_path),
        "TOOLRECALL_NO_AUTOSTART": "1",
        "TOOLRECALL_HERMETIC": "1",
        "TOOLRECALL_AGY_COMPACT": "1" if compact_on else "0",
        "TOOLRECALL_AGY_COMPACT_FILES": "1" if compact_on else "0",
        "TOOLRECALL_AGY_WAF": "1" if compact_on else "0",
    }
    return {
        "arm": arm,
        "agy_state": agy_state,
        "tr_data": tr_data,
        "hooks_file": hooks_file if compact_on else None,
        "env": env,
    }


def count_compacted_artifacts(agy_state_dir: Path) -> dict[str, int]:
    """Count compacted outputs/outlines saved under ``agy_state_dir/out``."""
    out_root = agy_state_dir / "out"
    if not out_root.is_dir():
        return {"compacted_artifacts": 0, "compacted_bytes": 0}
    count = 0
    total_bytes = 0
    for p in out_root.rglob("*"):
        if p.is_file():
            count += 1
            total_bytes += p.stat().st_size
    return {"compacted_artifacts": count, "compacted_bytes": total_bytes}


def analyse_agy_conversation_tree(
    conv_ids: Sequence[str], *, brain_dir: Path | None = None
) -> dict[str, Any]:
    """Sum disjoint fresh, cache-read, and output tokens across parent and child transcripts."""
    root = (
        Path(brain_dir)
        if brain_dir is not None
        else (Path.home() / ".gemini" / "antigravity-cli" / "brain")
    )
    queue: list[str] = list(dict.fromkeys(str(cid) for cid in conv_ids if cid))
    root_set = set(queue)
    visited: set[str] = set()
    fresh_inp = 0
    cache_read = 0
    out_tok = 0
    turns = 0
    subagent_calls = 0
    compactions = 0

    while queue:
        cid = queue.pop(0)
        if cid in visited:
            continue
        visited.add(cid)
        tpath = root / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if not tpath.is_file():
            continue
        with tpath.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue

                content_str = str(row.get("content") or "")
                if "<CONTEXT_SUMMARY>" in content_str:
                    compactions += 1
                for child_id in _CHILD_CONV_RE.findall(content_str):
                    if child_id not in visited and child_id not in queue:
                        queue.append(child_id)

                if row.get("type") == "PLANNER_RESPONSE":
                    turns += 1
                    fresh_inp += int(row.get("input_tokens") or 0)
                    cache_read += int(row.get("cache_read_tokens") or 0)
                    out_tok += int(row.get("output_tokens") or 0)
                    for tc in row.get("tool_calls") or []:
                        if isinstance(tc, dict) and tc.get("name") == "invoke_subagent":
                            subagent_calls += 1

    total_inp = fresh_inp + cache_read
    weighted = round(fresh_inp + 0.1 * cache_read + 4.0 * out_tok, 2)
    return {
        "conversation_ids": sorted(visited),
        "child_conversations": max(0, len(visited) - len(root_set)),
        "turns": turns,
        "input_tokens": total_inp,
        "fresh_input_tokens": fresh_inp,
        "cache_read_tokens": cache_read,
        "output_tokens": out_tok,
        "weighted_tokens": weighted,
        "subagent_calls": subagent_calls,
        "compactions": compactions,
    }


def parse_agy_json_output(stdout_text: str) -> dict[str, Any]:
    """Extract usage, cost, and conversation_id from `agy -p --output-format json` stdout."""
    parsed: dict[str, Any] = {}
    raw = (stdout_text or "").strip()
    if raw:
        for candidate in (raw, *reversed(raw.splitlines())):
            candidate = candidate.strip()
            if not candidate.startswith("{"):
                continue
            try:
                obj = json.loads(candidate)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except ValueError:
                continue

    raw_usage = parsed.get("usage")
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, dict) else parsed
    inp = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    cr = int(usage.get("cache_read_tokens") or usage.get("cached_tokens") or 0)
    out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    turns = int(parsed.get("num_turns") or parsed.get("turns") or 0)
    cost = float(parsed.get("total_cost_usd") or parsed.get("cost_usd") or 0.0)
    conv_id = str(
        parsed.get("conversation_id")
        or parsed.get("conversationId")
        or parsed.get("session_id")
        or parsed.get("sessionId")
        or ""
    )

    if inp == 0 and conv_id:
        tree = analyse_agy_conversation_tree([conv_id])
        inp = int(tree["input_tokens"])
        cr = int(tree["cache_read_tokens"])
        fresh_inp = int(tree["fresh_input_tokens"])
        out = int(tree["output_tokens"])
        turns = int(tree["turns"] or turns)
        weighted = float(tree["weighted_tokens"])
    else:
        if inp >= cr:
            fresh_inp = inp - cr
        else:
            fresh_inp = inp
            inp = fresh_inp + cr
        weighted = round(fresh_inp + 0.1 * cr + 4.0 * out, 2)
    return {
        "conversation_id": conv_id,
        "turns": turns,
        "input_tokens": inp,
        "cache_read_tokens": cr,
        "fresh_input_tokens": fresh_inp,
        "output_tokens": out,
        "weighted_tokens": weighted,
        "cost_usd": round(cost, 6),
    }


def _median_iqr(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {"median": 0.0, "iqr": 0.0}
    xs = sorted(float(v) for v in values)
    med = float(statistics.median(xs))
    iqr = (
        float(
            statistics.quantiles(xs, n=4, method="inclusive")[2]
            - statistics.quantiles(xs, n=4, method="inclusive")[0]
        )
        if len(xs) >= 4
        else float(xs[-1] - xs[0])
    )
    return {"median": round(med, 4), "iqr": round(iqr, 4)}


def summarize_agy_runs(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    by_arm: dict[str, list[Mapping[str, Any]]] = {a: [] for a in ARMS}
    for r in records:
        arm = str(r.get("arm") or "")
        if arm in by_arm:
            by_arm[arm].append(r)

    summary: dict[str, Any] = {}
    for arm in ARMS:
        items = by_arm[arm]
        summary[arm] = {
            "n": len(items),
            "weighted_tokens": _median_iqr([float(x["weighted_tokens"]) for x in items]),
            "fresh_input_tokens": _median_iqr([float(x["fresh_input_tokens"]) for x in items]),
            "input_tokens": _median_iqr([float(x["input_tokens"]) for x in items]),
            "output_tokens": _median_iqr([float(x["output_tokens"]) for x in items]),
            "compacted_artifacts": _median_iqr([float(x["compacted_artifacts"]) for x in items]),
            "wall_s": _median_iqr([float(x["wall_s"]) for x in items]),
            "pass_rate": round(
                (sum(1 for x in items if x["rubric_passed"]) / len(items)) if items else 0.0, 4
            ),
        }

    base_w = summary["baseline"]["weighted_tokens"]["median"]
    trt_w = summary["agy_compact"]["weighted_tokens"]["median"]
    delta_w = round(((base_w - trt_w) / base_w * 100.0) if base_w > 0 else 0.0, 2)
    base_f = summary["baseline"]["fresh_input_tokens"]["median"]
    trt_f = summary["agy_compact"]["fresh_input_tokens"]["median"]
    delta_f = round(((base_f - trt_f) / base_f * 100.0) if base_f > 0 else 0.0, 2)
    return {
        "arms": summary,
        "weighted_token_reduction_pct": delta_w,
        "fresh_input_reduction_pct": delta_f,
    }


def _run_live_agy(
    task: base_ab.TaskSpec,
    arm_ctx: Mapping[str, Any],
    *,
    model: str | None = None,
) -> dict[str, Any]:
    agy_bin = _find_agy_bin()
    if not agy_bin:
        raise RuntimeError("agy CLI not found on PATH or ~/.local/bin/agy for --live")

    cmd = [
        agy_bin,
        "-p",
        task.prompt,
        "--output-format",
        "json",
        "--dangerously-skip-permissions",
        "--mode",
        "accept-edits",
    ]
    if model:
        cmd.extend(["--model", model])

    env = dict(os.environ)
    env.update(arm_ctx["env"])
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(task.workspace_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        return parse_agy_json_output(proc.stdout)
    except subprocess.TimeoutExpired as exc:
        out_txt = (
            exc.stdout.decode("utf-8", "replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        return parse_agy_json_output(out_txt)


def run_agy_swebench(
    *,
    runs: int = 2,
    dry_run: bool = True,
    confirm_spend: bool = False,
    out_dir: Path | str = "/tmp/tr-agy-swebench",
    swe_dir: Path | str = fac.DEFAULT_SWEBENCH_DIR,
    model: str | None = None,
) -> dict[str, Any]:
    """Run interleaved SWE-bench Lite A/B benchmark for Antigravity CLI."""
    if not dry_run:
        if not confirm_spend:
            raise ValueError("Refusing --live run without explicit --confirm-spend flag")
        if not _find_agy_bin():
            raise RuntimeError("agy CLI not found on PATH or ~/.local/bin/agy for --live")

    instances = fac.list_swebench_instances(swe_dir)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    work_root = out_path / "runs"

    records: list[dict[str, Any]] = []
    for run_idx in range(runs):
        pair_order = ARMS if run_idx % 2 == 0 else (ARMS[1], ARMS[0])
        task_id = instances[run_idx % len(instances)]
        for arm in pair_order:
            run_dir = work_root / f"run_{run_idx:02d}_{arm}"
            if run_dir.exists():
                shutil.rmtree(run_dir)
            run_dir.mkdir(parents=True, exist_ok=True)

            t0 = time.monotonic()
            task = fac.build_swebench_workspace(task_id, run_dir / "workspace", swe_dir=swe_dir)
            arm_ctx = prepare_agy_arm_env(arm, run_dir, task.workspace_dir)

            if dry_run:
                fac.apply_swebench_gold_patch(task_id, task.workspace_dir, swe_dir=swe_dir)
                if arm == "agy_compact":
                    telemetry = {
                        "conversation_id": f"dry-{run_idx}",
                        "turns": 18,
                        "input_tokens": 180_000,
                        "cache_read_tokens": 148_000,
                        "fresh_input_tokens": 32_000,
                        "output_tokens": 4_200,
                        "weighted_tokens": 63_600.0,
                        "cost_usd": 0.0,
                    }
                    comp_art = {"compacted_artifacts": 5, "compacted_bytes": 42_000}
                else:
                    telemetry = {
                        "conversation_id": f"dry-{run_idx}",
                        "turns": 18,
                        "input_tokens": 240_000,
                        "cache_read_tokens": 186_000,
                        "fresh_input_tokens": 54_000,
                        "output_tokens": 4_400,
                        "weighted_tokens": 90_200.0,
                        "cost_usd": 0.0,
                    }
                    comp_art = {"compacted_artifacts": 0, "compacted_bytes": 0}
            else:
                telemetry = _run_live_agy(task, arm_ctx, model=model)
                comp_art = count_compacted_artifacts(Path(arm_ctx["agy_state"]))

            wall_s = round(time.monotonic() - t0, 4)
            grade = fac.grade_swebench_task(task_id, task.workspace_dir, swe_dir=swe_dir)
            records.append(
                {
                    "dry_run": dry_run,
                    "run_index": run_idx,
                    "arm": arm,
                    "task_id": task_id,
                    **telemetry,
                    **comp_art,
                    "wall_s": wall_s,
                    "rubric_passed": bool(grade["passed"]),
                    "rubric_score": float(grade["score"]),
                    "rubric_details": grade["details"],
                }
            )

    summary = summarize_agy_runs(records)
    jsonl_path = out_path / "results.jsonl"
    jsonl_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    md_lines: list[str] = []
    if dry_run:
        md_lines.extend(["> **DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS**", ""])
    md_lines.extend(
        [
            "# Antigravity SWE-bench Lite A/B Summary",
            "",
            f"- **Timestamp (UTC):** {dt.datetime.now(dt.timezone.utc).isoformat()}",
            f"- **Mode:** `{'dry-run' if dry_run else 'live'}`",
            f"- **Weighted token reduction:** `{summary['weighted_token_reduction_pct']:+.2f}%`",
            f"- **Fresh input reduction:** `{summary['fresh_input_reduction_pct']:+.2f}%`",
            "",
            "| Arm | n | Weighted Tok (med / IQR) | Fresh In (med) | Output (med) | Compacted Files | Pass |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for arm in ARMS:
        s = summary["arms"][arm]
        md_lines.append(
            f"| `{arm}` | {s['n']} | {s['weighted_tokens']['median']:,.0f} / {s['weighted_tokens']['iqr']:,.0f} | "
            f"{s['fresh_input_tokens']['median']:,.0f} | {s['output_tokens']['median']:,.0f} | "
            f"{s['compacted_artifacts']['median']:.1f} | {s['pass_rate']:.0%} |"
        )
    md_lines.append("")
    md_path = out_path / "summary.md"
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    return {
        "dry_run": dry_run,
        "records": records,
        "summary": summary,
        "jsonl_path": str(jsonl_path),
        "summary_path": str(md_path),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Antigravity SWE-bench Lite A/B benchmark (baseline vs TOOLRECALL_AGY_COMPACT=1)."
    )
    parser.add_argument("--runs", type=int, default=2)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--confirm-spend", action="store_true")
    parser.add_argument("--out-dir", default="/tmp/tr-agy-swebench")
    parser.add_argument("--swe-dir", default=str(fac.DEFAULT_SWEBENCH_DIR))
    parser.add_argument("--model", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        res = run_agy_swebench(
            runs=max(1, args.runs),
            dry_run=not args.live,
            confirm_spend=args.confirm_spend,
            out_dir=args.out_dir,
            swe_dir=args.swe_dir,
            model=args.model,
        )
    except (ValueError, RuntimeError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    if res["dry_run"]:
        print("DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS")
    s = res["summary"]
    print(
        f"[agy_compact vs baseline] weighted_delta={s['weighted_token_reduction_pct']:+.2f}% "
        f"fresh_input_delta={s['fresh_input_reduction_pct']:+.2f}%"
    )
    print(f"Wrote {res['jsonl_path']} and {res['summary_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
