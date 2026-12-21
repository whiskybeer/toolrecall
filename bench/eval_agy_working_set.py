#!/usr/bin/env python3
"""Offline Working Set replay & post-run evaluator for Antigravity / Gemini benchmarks.

Two $0-spend modes:
  1. Replay / Smoke (``--synthetic-smoke`` or ``--replay <transcript.jsonl>``):
     Streams multi-turn native Gemini ``contents`` requests through ToolRecall's
     live ``working_set_policy._maybe_working_set_body`` using an isolated temp
     state directory, verifying Struct preservation on ``functionResponse.response``,
     ``thought`` / ``thoughtSignature`` immutability, sticky replay determinism,
     waves fired, refusal reasons, and peak resident token reduction.
  2. Post-Run Benchmark Evaluation (``--arm <label>=<dir> ...`` or ``--dir <root>``):
     Reads ``proxy_usage.csv``, ``working_set_decisions.jsonl``, optional
     ``results.jsonl``, and Antigravity ``transcript.jsonl`` logs across paired
     benchmark arms and emits a claims-compliant Markdown + optional JSON report
     separating input-only vs output/thinking tokens and pricing sensitivities.
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import os
import re
import statistics
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from toolrecall import working_set as ws  # noqa: E402
from toolrecall.proxy import working_set_policy as ws_policy  # noqa: E402

_CTX_SUMMARY_RE = re.compile(r"<CONTEXT_SUMMARY>|CONTEXT_SUMMARY", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Replay / Synthetic Smoke Mode ($0)
# ---------------------------------------------------------------------------


def build_synthetic_gemini_trajectory(num_reads: int = 8) -> list[dict[str, Any]]:
    """Build a realistic multi-turn Gemini ``contents`` trajectory for Antigravity."""
    turns: list[dict[str, Any]] = []
    system_inst = {"parts": [{"text": "You are Antigravity coding agent."}]}
    gen_cfg = {"thinkingConfig": {"thinkingBudget": 2048}}
    tools = [{"functionDeclarations": [{"name": "read_file"}, {"name": "run_command"}]}]

    contents: list[dict[str, Any]] = [
        {"role": "user", "parts": [{"text": "Fix failing queryset test in Django."}]},
    ]
    for i in range(num_reads):
        fpath = f"/repo/django/db/models/mod_{i:02d}.py"
        file_body = f"# Module {i}\n" + (f"def fn_{i}(x):\n    return x + {i}\n" * 600)
        cmd_out = f"test_{i} ... FAILED\n" * 250
        contents.append(
            {
                "role": "model",
                "parts": [
                    {"thought": True, "text": f"Inspecting module {i}."},
                    {
                        "functionCall": {"name": "read_file", "args": {"Path": fpath}},
                        "thoughtSignature": f"sig_read_{i}_opaque==",
                    },
                    {
                        "functionCall": {
                            "name": "run_command",
                            "args": {"CommandLine": f"pytest tests/test_{i}.py"},
                        },
                        "thoughtSignature": f"sig_cmd_{i}_opaque==",
                    },
                ],
            }
        )
        contents.append(
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": "read_file",
                            "response": {"content": file_body, "total_lines": 601},
                        }
                    },
                    {
                        "functionResponse": {
                            "name": "run_command",
                            "response": {"stdout": cmd_out, "exit_code": 1},
                        }
                    },
                ],
            }
        )
        if i == num_reads - 2:
            # Edit one file cleanly so dirty-write protection is exercised
            contents.append(
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "name": "replace_file_content",
                                "args": {
                                    "TargetFile": "/repo/django/db/models/mod_00.py",
                                    "TargetContent": "return x + 0",
                                    "ReplacementContent": "return x + 1",
                                },
                            },
                            "thoughtSignature": "sig_edit_0==",
                        }
                    ],
                }
            )
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "name": "replace_file_content",
                                "response": {
                                    "output": "Updated mod_00.py cleanly.\n",
                                    "success": True,
                                },
                            }
                        }
                    ],
                }
            )
        turns.append(
            {
                "systemInstruction": system_inst,
                "generationConfig": gen_cfg,
                "tools": tools,
                "contents": copy.deepcopy(contents),
            }
        )
    return turns


def load_gemini_turns_from_transcript(path: Path) -> list[dict[str, Any]]:
    """Load Gemini ``contents`` envelopes from a JSONL transcript or Antigravity log.

    When given ``transcript.jsonl`` and a sibling ``transcript_full.jsonl`` exists,
    prefers the untruncated ``transcript_full.jsonl`` and pairs each ``PLANNER_RESPONSE``
    tool-call batch 1:1 with the immediately following ``GENERIC`` tool-output steps.
    """
    src_path = path
    if path.name == "transcript.jsonl":
        full_sibling = path.with_name("transcript_full.jsonl")
        if full_sibling.is_file():
            src_path = full_sibling

    lines = [
        ln.strip()
        for ln in src_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    parsed = []
    for ln in lines:
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                parsed.append(obj)
        except ValueError:
            continue
    if parsed and all(isinstance(o.get("contents"), list) for o in parsed):
        return parsed

    contents: list[dict[str, Any]] = []
    turns: list[dict[str, Any]] = []
    i = 0
    while i < len(parsed):
        step = parsed[i]
        stype = step.get("type")
        if stype == "USER_INPUT":
            contents.append({"role": "user", "parts": [{"text": str(step.get("content") or "")}]})
            i += 1
            continue
        if stype == "PLANNER_RESPONSE":
            m_parts: list[dict[str, Any]] = []
            if step.get("thinking"):
                m_parts.append({"thought": True, "text": str(step["thinking"])})
            calls = step.get("tool_calls") or []
            if isinstance(calls, list) and calls:
                gen_steps: list[dict[str, Any]] = []
                j = i + 1
                while (
                    j < len(parsed)
                    and parsed[j].get("type") == "GENERIC"
                    and len(gen_steps) < len(calls)
                ):
                    gen_steps.append(parsed[j])
                    j += 1

                u_parts: list[dict[str, Any]] = []
                for idx_c, c in enumerate(calls):
                    if not isinstance(c, dict):
                        continue
                    tname = str(c.get("name") or "")
                    args = c.get("args") if isinstance(c.get("args"), dict) else {}
                    cid = str(c.get("id") or "")
                    fc: dict[str, Any] = {"name": tname, "args": args}
                    if cid:
                        fc["id"] = cid
                    m_parts.append({"functionCall": fc})
                    if idx_c < len(gen_steps):
                        real_body = str(gen_steps[idx_c].get("content") or "")
                    else:
                        real_body = str(
                            c.get("result") or c.get("response") or c.get("output") or ""
                        )
                    resp_key = (
                        "output"
                        if tname
                        in (
                            "run_command",
                            "terminal",
                            "execute_code",
                            "replace_file_content",
                            "multi_replace_file_content",
                        )
                        else "content"
                    )
                    fr: dict[str, Any] = {
                        "name": tname,
                        "response": {resp_key: real_body},
                    }
                    if cid:
                        fr["id"] = cid
                    u_parts.append({"functionResponse": fr})
                if m_parts:
                    contents.append({"role": "model", "parts": m_parts})
                if u_parts:
                    contents.append({"role": "user", "parts": u_parts})
                turns.append({"contents": copy.deepcopy(contents)})
                i = j
                continue
            if step.get("content"):
                m_parts.append({"text": str(step["content"])})
                contents.append({"role": "model", "parts": m_parts})
                turns.append({"contents": copy.deepcopy(contents)})
        i += 1
    return turns


def _check_gemini_invariants(orig: Mapping[str, Any], out: Mapping[str, Any]) -> list[str]:
    """Verify protobuf Struct and thought/thoughtSignature invariants on a rewritten payload."""
    errors: list[str] = []
    in_c = orig.get("contents") or []
    out_c = out.get("contents") or []
    if len(in_c) != len(out_c):
        return [f"contents length changed: {len(in_c)} -> {len(out_c)}"]
    for i, (m_in, m_out) in enumerate(zip(in_c, out_c)):
        p_in = m_in.get("parts") or []
        p_out = m_out.get("parts") or []
        if len(p_in) != len(p_out):
            errors.append(f"turn {i}: parts length changed")
            continue
        for j, (pi, po) in enumerate(zip(p_in, p_out)):
            if isinstance(pi, dict) and (pi.get("thought") or "thoughtSignature" in pi):
                if pi != po:
                    errors.append(f"msg {i} part {j}: thought/thoughtSignature mutated")
            if isinstance(pi, dict) and isinstance(pi.get("functionResponse"), dict):
                fr_out = po.get("functionResponse") if isinstance(po, dict) else None
                if not isinstance(fr_out, dict) or not isinstance(fr_out.get("response"), dict):
                    errors.append(f"msg {i} part {j}: functionResponse.response is not a dict")
    return errors


def run_replay_eval(
    turns: Sequence[Mapping[str, Any]],
    *,
    model: str = "gemini-2.5-pro",
    trigger_tokens: int | None = None,
    target_tokens: int | None = None,
    min_batch_tokens: int | None = None,
    cache_ratio: float | None = None,
) -> dict[str, Any]:
    """Run ``turns`` through ``_maybe_working_set_body`` in an isolated temp dir."""
    env_keys = (
        "TOOLRECALL_WORKING_SET_CONFIG",
        "TOOLRECALL_WORKING_SET_DECISIONS",
        "TOOLRECALL_WORKING_SET_STATE",
        "TOOLRECALL_DATA_DIR",
        "TOOLRECALL_FORWARD_WORKING_SET",
        "TOOLRECALL_FORWARD_WORKING_SET_GEMINI",
    )
    saved_env = {k: os.environ.get(k) for k in env_keys}
    with tempfile.TemporaryDirectory(prefix="tr_agy_replay_eval_") as tmpdir:
        tmp = Path(tmpdir)
        cfg: dict[str, Any] = {"enabled": True, "min_wave_gap_messages": 0}
        if trigger_tokens is not None:
            cfg["trigger_tokens"] = trigger_tokens
        if target_tokens is not None:
            cfg["target_tokens"] = target_tokens
        if min_batch_tokens is not None:
            cfg["min_batch_tokens"] = min_batch_tokens
        if cache_ratio is not None:
            cfg["cache_ratio"] = cache_ratio
        cfg_path = tmp / "working_set.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        dec_path = tmp / "working_set_decisions.jsonl"
        state_path = tmp / "working_set_state.json"

        ws_policy._STATE_CACHE.clear()
        ws_policy._LAST_REFUSAL.clear()
        os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "true"
        os.environ["TOOLRECALL_DATA_DIR"] = str(tmp / "data")
        os.environ["TOOLRECALL_WORKING_SET_CONFIG"] = str(cfg_path)
        os.environ["TOOLRECALL_WORKING_SET_DECISIONS"] = str(dec_path)
        os.environ["TOOLRECALL_WORKING_SET_STATE"] = str(state_path)
        try:
            endpoint = f"/v1beta/models/{model}:streamGenerateContent?alt=sse"
            res_before: list[int] = []
            res_after: list[int] = []
            raw_turns: list[tuple[bytes, bytes]] = []
            invariant_errors: list[str] = []
            total_replayed = 0
            wave_rebuild_tok = 0

            os.environ["TOOLRECALL_FORWARD_WORKING_SET_GEMINI"] = "1"
            for turn_idx, env in enumerate(turns):
                raw = json.dumps(env, ensure_ascii=False).encode("utf-8")
                res_b = ws.resident_tokens(env["contents"])
                out_bytes, st = ws_policy._maybe_working_set_body(
                    raw, path=endpoint, agent_id="antigravity", run_id="replay-smoke"
                )
                out_env = json.loads(out_bytes.decode("utf-8"))
                res_a = ws.resident_tokens(out_env["contents"])
                res_before.append(res_b)
                res_after.append(res_a)
                raw_turns.append((raw, out_bytes))
                invariant_errors.extend(_check_gemini_invariants(env, out_env))
                if st and st.get("replayed"):
                    total_replayed += int(st["replayed"])
                if st and int(st.get("saved_tokens") or 0) > 0:
                    wave_rebuild_tok += int(st.get("tail_tokens") or 0)

            decs = (
                [
                    json.loads(ln)
                    for ln in dec_path.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
                if dec_path.exists()
                else []
            )
            waves = [d for d in decs if d.get("allowed") is True]
            refusals = Counter(
                str(d.get("reason") or "") for d in decs if d.get("allowed") is False
            )

            # Rerun determinism check: re-sending exact Turn i bytes produces identical bytes
            determinism_ok = True
            for raw_in, expected_out in raw_turns:
                rerun_out, _ = ws_policy._maybe_working_set_body(
                    raw_in, path=endpoint, agent_id="antigravity", run_id="replay-smoke"
                )
                if rerun_out != expected_out:
                    determinism_ok = False
                    break
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    peak_before = max(res_before, default=0)
    peak_after = max(res_after, default=0)
    peak_reduction_pct = (
        round((peak_after - peak_before) / peak_before * 100.0, 2) if peak_before else 0.0
    )
    sum_before = sum(res_before)
    sum_after = sum(res_after)
    resident_reduction_pct = (
        round((sum_after - sum_before) / sum_before * 100.0, 2) if sum_before else 0.0
    )
    eff_ratio = float(cache_ratio) if cache_ratio is not None else 0.05
    gross_saved_res = max(0, sum_before - sum_after)
    modeled_gross = round(gross_saved_res * eff_ratio)
    modeled_rebuild = round(wave_rebuild_tok * max(0.0, 1.0 - eff_ratio))
    return {
        "mode": "replay",
        "model": model,
        "turns": len(turns),
        "resident_sum_before": sum_before,
        "resident_sum_after": sum_after,
        "resident_delta_pct": resident_reduction_pct,
        "peak_before": peak_before,
        "peak_after": peak_after,
        "peak_delta_pct": peak_reduction_pct,
        "waves_fired": len(waves),
        "evicted_messages": sum(int(w.get("evicted_messages") or 0) for w in waves),
        "saved_tokens_est": sum(int(w.get("saved_tokens") or 0) for w in waves),
        "wave_tail_tokens_est": wave_rebuild_tok,
        "modeled_cache_ratio": eff_ratio,
        "modeled_gross_input_savings_tok_equiv": modeled_gross,
        "modeled_rebuild_premium_tok_equiv": modeled_rebuild,
        "modeled_net_input_tok_equiv": modeled_gross - modeled_rebuild,
        "sticky_replayed": total_replayed,
        "refusal_reasons": dict(refusals),
        "invariant_errors": invariant_errors,
        "sticky_determinism_ok": determinism_ok,
    }


# ---------------------------------------------------------------------------
# Post-Run A/B Benchmark Evaluator
# ---------------------------------------------------------------------------


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def _scan_transcript_files(root: Path) -> list[Path]:
    out: list[Path] = []
    for p in root.rglob("transcript.jsonl"):
        if p.is_file():
            out.append(p)
    return sorted(out)


def _count_page_ins_and_compactions(
    transcripts: Sequence[Path], decisions: Sequence[dict[str, Any]]
) -> tuple[int, int, int]:
    """Count native ``<CONTEXT_SUMMARY>`` compactions and slice-aware repeat file reads."""
    del decisions  # symmetric across baseline and working_set
    compactions = 0
    repeat_reads = 0
    total_reads = 0
    seen_spans: dict[str, list[tuple[int, int]]] = {}

    for tp in transcripts:
        for step in _read_jsonl(tp):
            content = str(step.get("content") or "")
            if _CTX_SUMMARY_RE.search(content):
                compactions += 1
            if step.get("type") == "PLANNER_RESPONSE":
                for tc in step.get("tool_calls") or ():
                    if not isinstance(tc, dict):
                        continue
                    if tc.get("name") in ("read_file", "view_file"):
                        args = tc.get("args") or {}
                        p = (
                            args.get("Path")
                            or args.get("path")
                            or args.get("AbsolutePath")
                            or args.get("file_path")
                            or ""
                        )
                        if isinstance(p, str) and p.strip():
                            norm = ws.normalize_path(p)
                            span = ws._read_line_span(args if isinstance(args, Mapping) else {})
                            s1, e1 = span
                            len1 = max(1, e1 - s1 + 1)
                            prev_list = seen_spans.setdefault(norm, [])
                            is_repeat = any(
                                (s0 <= s1 and e0 >= e1)
                                or (min(e1, e0) - max(s1, s0) + 1) * 2 >= len1
                                for s0, e0 in prev_list
                            )
                            if is_repeat:
                                repeat_reads += 1
                            prev_list.append(span)
                            total_reads += 1
    return compactions, repeat_reads, total_reads


def evaluate_arm(
    label: str,
    arm_dir: Path,
    *,
    input_rate_per_m: float | None = None,
    cached_rate_per_m: float | None = None,
    output_rate_per_m: float | None = None,
) -> dict[str, Any]:
    """Collect verified proxy CSV, decision log, task results, and transcript stats for one arm."""
    csv_files = sorted(arm_dir.rglob("proxy_usage.csv"))
    dec_files = sorted(arm_dir.rglob("working_set_decisions.jsonl"))
    res_files = sorted(arm_dir.rglob("results.jsonl"))
    transcripts = _scan_transcript_files(arm_dir)

    rows: list[dict[str, str]] = []
    for cf in csv_files:
        with cf.open(newline="", encoding="utf-8", errors="replace") as f:
            rows.extend(csv.DictReader(f))

    decisions: list[dict[str, Any]] = []
    for df in dec_files:
        decisions.extend(_read_jsonl(df))

    results: list[dict[str, Any]] = []
    for rf in res_files:
        results.extend(_read_jsonl(rf))

    req_by_status = Counter((r.get("cache_status") or "").upper() for r in rows)
    billed_rows = [r for r in rows if (r.get("cache_status") or "").upper() != "HIT"]

    prompt_tok = sum(int(r.get("prompt_tokens") or 0) for r in billed_rows)
    cache_read_tok = sum(int(r.get("cache_read_tokens") or 0) for r in billed_rows)
    cache_write_tok = sum(int(r.get("cache_write_tokens") or 0) for r in billed_rows)
    uncached_in_tok = max(0, prompt_tok - cache_read_tok - cache_write_tok)
    completion_tok = sum(int(r.get("completion_tokens") or 0) for r in billed_rows)
    provider_cost_usd = sum(float(r.get("cost_usd") or 0.0) for r in billed_rows)
    prompts_seq = [
        int(r.get("prompt_tokens") or 0)
        for r in billed_rows
        if int(r.get("prompt_tokens") or 0) > 0
    ]
    peak_prompt = max(prompts_seq, default=0)

    waves = [d for d in decisions if d.get("allowed") is True]
    measured = [d for d in decisions if d.get("type") == "wave_measured"]
    refusals = Counter(str(d.get("reason") or "") for d in decisions if d.get("allowed") is False)
    evicted_est = sum(int(w.get("saved_tokens") or 0) for w in waves)
    evicted_meas = sum(int(m.get("measured_drop") or 0) for m in measured)
    wave_tail_est = sum(int(w.get("tail_tokens") or 0) for w in waves)

    # Match each allowed wave to the next billed request (within 120s) to measure
    # the uncached-input spike (rebuild_premium) caused by prefix invalidation.
    matched_wave_indices: set[int] = set()
    row_uncached: list[int] = [
        max(
            0,
            int(r.get("prompt_tokens") or 0)
            - int(r.get("cache_read_tokens") or 0)
            - int(r.get("cache_write_tokens") or 0),
        )
        for r in billed_rows
    ]
    for w in waves:
        wts = float(w.get("ts") or 0.0)
        if not wts:
            continue
        for idx, r in enumerate(billed_rows):
            if idx in matched_wave_indices:
                continue
            try:
                rts = float(r.get("timestamp") or 0.0)
            except (TypeError, ValueError):
                continue
            if wts - 0.5 <= rts <= wts + 120.0:
                matched_wave_indices.add(idx)
                break
    non_wave_uncached = [
        row_uncached[idx] for idx in range(len(billed_rows)) if idx not in matched_wave_indices
    ]
    base_uncached_med = statistics.median(non_wave_uncached) if non_wave_uncached else 0.0
    wave_uncached_spike = int(
        sum(max(0.0, row_uncached[idx] - base_uncached_med) for idx in matched_wave_indices)
    )

    passed = sum(1 for r in results if r.get("passed") is True)
    total_tasks = len(results)
    walls = [float(r["wall_s"]) for r in results if isinstance(r.get("wall_s"), (int, float))]

    compactions, repeat_reads, total_reads = _count_page_ins_and_compactions(transcripts, decisions)

    cache_hit_pct = round(cache_read_tok / prompt_tok * 100.0, 1) if prompt_tok else 0.0
    calibration = round(evicted_meas / evicted_est, 2) if evicted_est and evicted_meas else None

    pricing: dict[str, float | None] = {
        "input_only_usd": None,
        "output_thinking_usd": None,
        "total_repriced_usd": None,
        "rebuild_premium_est_usd": None,
        "rebuild_premium_measured_usd": None,
        "provider_cost_usd": round(provider_cost_usd, 6) if provider_cost_usd else 0.0,
    }
    if input_rate_per_m is not None and cached_rate_per_m is not None:
        in_cost = (uncached_in_tok * input_rate_per_m + cache_read_tok * cached_rate_per_m) / 1e6
        pricing["input_only_usd"] = round(in_cost, 6)
        premium_rate = max(0.0, input_rate_per_m - cached_rate_per_m)
        pricing["rebuild_premium_est_usd"] = round(wave_tail_est * premium_rate / 1e6, 6)
        pricing["rebuild_premium_measured_usd"] = round(wave_uncached_spike * premium_rate / 1e6, 6)
        if output_rate_per_m is not None:
            out_cost = completion_tok * output_rate_per_m / 1e6
            pricing["output_thinking_usd"] = round(out_cost, 6)
            pricing["total_repriced_usd"] = round(in_cost + out_cost, 6)

    return {
        "label": label,
        "dir": str(arm_dir),
        "requests": len(rows),
        "billed_requests": len(billed_rows),
        "cache_hits": req_by_status.get("HIT", 0),
        "prompt_tokens": prompt_tok,
        "cache_read_tokens": cache_read_tok,
        "uncached_input_tokens": uncached_in_tok,
        "cache_hit_pct": cache_hit_pct,
        "completion_tokens": completion_tok,
        "peak_prompt": peak_prompt,
        "waves_allowed": len(waves),
        "waves_measured": len(measured),
        "evicted_estimated": evicted_est,
        "evicted_measured": evicted_meas,
        "wave_tail_tokens_est": wave_tail_est,
        "wave_uncached_spike_tokens": wave_uncached_spike,
        "calibration": calibration,
        "refusal_reasons": dict(refusals),
        "tasks_total": total_tasks,
        "tasks_passed": passed,
        "wall_total_s": round(sum(walls), 2) if walls else None,
        "wall_median_s": round(statistics.median(walls), 2) if walls else None,
        "native_compactions": compactions,
        "repeat_file_reads": repeat_reads,
        "total_file_reads": total_reads,
        "pricing": pricing,
    }


def _pct_delta(val: float, base: float) -> str:
    if not base:
        return "n/a"
    pct = (val - base) / base * 100.0
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.1f}%"


def format_replay_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        f"## Antigravity / Gemini Working Set Offline Replay (`{report['model']}`)",
        "",
        f"- **Turns:** {report['turns']}",
        f"- **Waves fired:** {report['waves_fired']} (`{report['evicted_messages']}` bodies evicted, `~{report['saved_tokens_est']:,}` tok est saved, `~{report['wave_tail_tokens_est']:,}` tail tok busted, `{report['sticky_replayed']}` sticky replays)",
        f"- **Modeled net input (`r={report['modeled_cache_ratio']}`):** gross `+{report['modeled_gross_input_savings_tok_equiv']:,}` - rebuild `-{report['modeled_rebuild_premium_tok_equiv']:,}` = `{report['modeled_net_input_tok_equiv']:+,}` tok-equiv",
        f"- **Resident tokens (sum):** `{report['resident_sum_before']:,}` -> `{report['resident_sum_after']:,}` (`{report['resident_delta_pct']:+.1f}%`)",
        f"- **Peak turn tokens:** `{report['peak_before']:,}` -> `{report['peak_after']:,}` (`{report['peak_delta_pct']:+.1f}%`)",
        f"- **Struct & `thoughtSignature` invariants:** {'PASS' if not report['invariant_errors'] else 'FAIL: ' + str(report['invariant_errors'])}",
        f"- **Sticky rerun byte-determinism:** {'PASS' if report['sticky_determinism_ok'] else 'FAIL'}",
    ]
    if report["refusal_reasons"]:
        lines.append(f"- **Refusals before trigger:** {dict(report['refusal_reasons'])}")
    return "\n".join(lines)


def format_arms_markdown(arms: Sequence[Mapping[str, Any]]) -> str:
    if not arms:
        return "No arms evaluated."
    base = arms[0]
    lines = [
        "## Antigravity / Gemini Working Set Benchmark Evaluation",
        "",
        "| Metric | " + " | ".join(a["label"] for a in arms) + " |",
        "|---|" + "|".join("---:" for _ in arms) + "|",
    ]

    def _row(name: str, vals: Sequence[str]) -> None:
        lines.append(f"| {name} | " + " | ".join(vals) + " |")

    _row("Billed LLM requests", [f"{a['billed_requests']} (HIT={a['cache_hits']})" for a in arms])
    _row(
        "Prompt tokens (all)",
        [
            f"{a['prompt_tokens']:,}"
            + ("" if i == 0 else f" ({_pct_delta(a['prompt_tokens'], base['prompt_tokens'])})")
            for i, a in enumerate(arms)
        ],
    )
    _row(
        "Cache read tokens (hit %)",
        [f"{a['cache_read_tokens']:,} ({a['cache_hit_pct']}%)" for a in arms],
    )
    _row("Uncached input tokens", [f"{a['uncached_input_tokens']:,}" for a in arms])
    _row(
        "Completion + thinking tokens",
        [
            f"{a['completion_tokens']:,}"
            + (
                ""
                if i == 0
                else f" ({_pct_delta(a['completion_tokens'], base['completion_tokens'])})"
            )
            for i, a in enumerate(arms)
        ],
    )
    _row(
        "Peak single-turn prompt",
        [
            f"{a['peak_prompt']:,}"
            + ("" if i == 0 else f" ({_pct_delta(a['peak_prompt'], base['peak_prompt'])})")
            for i, a in enumerate(arms)
        ],
    )
    _row(
        "Waves (measured / est)",
        [
            f"{a['waves_allowed']} (meas={a['evicted_measured']:,} / est={a['evicted_estimated']:,})"
            for a in arms
        ],
    )
    _row("Native `<CONTEXT_SUMMARY>` compactions", [str(a["native_compactions"]) for a in arms])
    _row(
        "Repeat file reads (total reads)",
        [f"{a['repeat_file_reads']} ({a['total_file_reads']})" for a in arms],
    )
    if any(a["tasks_total"] > 0 for a in arms):
        _row("Tasks passed", [f"{a['tasks_passed']}/{a['tasks_total']}" for a in arms])
    if any(a["wall_total_s"] is not None for a in arms):
        _row(
            "Wall time total (median)",
            [
                f"{a['wall_total_s']}s (med={a['wall_median_s']}s)"
                if a["wall_total_s"] is not None
                else "n/a"
                for a in arms
            ],
        )
    if any(a["pricing"]["input_only_usd"] is not None for a in arms):
        b_in = base["pricing"]["input_only_usd"] or 0.0
        _row(
            "Input-only repriced USD",
            [
                f"${a['pricing']['input_only_usd']:.4f}"
                + (
                    ""
                    if i == 0 or not b_in
                    else f" ({_pct_delta(a['pricing']['input_only_usd'], b_in)})"
                )
                for i, a in enumerate(arms)
            ],
        )
    if any(a["pricing"].get("rebuild_premium_measured_usd") is not None for a in arms):
        _row(
            "Rebuild premium USD (meas / est)",
            [
                (
                    f"${a['pricing']['rebuild_premium_measured_usd']:.4f} / "
                    f"${a['pricing']['rebuild_premium_est_usd']:.4f}"
                )
                if a["pricing"].get("rebuild_premium_measured_usd") is not None
                else "n/a"
                for a in arms
            ],
        )
    if any(a["pricing"]["total_repriced_usd"] is not None for a in arms):
        b_tot = base["pricing"]["total_repriced_usd"] or 0.0
        _row(
            "Total repriced USD (in + out/thinking)",
            [
                f"${a['pricing']['total_repriced_usd']:.4f}"
                + (
                    ""
                    if i == 0 or not b_tot
                    else f" ({_pct_delta(a['pricing']['total_repriced_usd'], b_tot)})"
                )
                for i, a in enumerate(arms)
            ],
        )
    if any((a["pricing"]["provider_cost_usd"] or 0.0) > 0 for a in arms):
        b_prov = base["pricing"]["provider_cost_usd"] or 0.0
        _row(
            "Provider-reported cost_usd",
            [
                f"${a['pricing']['provider_cost_usd']:.4f}"
                + (
                    ""
                    if i == 0 or not b_prov
                    else f" ({_pct_delta(a['pricing']['provider_cost_usd'], b_prov)})"
                )
                for i, a in enumerate(arms)
            ],
        )

    low_n = [a for a in arms if 0 < a["tasks_total"] < 5]
    if low_n:
        lines.extend(
            [
                "",
                "> [!WARNING]",
                "> Sample size is below `n=5` tasks in at least one arm; output token and pass-rate deltas may reflect run-to-run model variance rather than Working Set causality. Always inspect input-only savings separately from output/thinking noise.",
            ]
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--synthetic-smoke", action="store_true", help="Run built-in $0 Gemini replay smoke eval"
    )
    parser.add_argument(
        "--replay", type=Path, help="Replay JSONL transcript through Working Set offline ($0)"
    )
    parser.add_argument(
        "--model",
        default="gemini-2.5-pro",
        help="Model name for replay path (default: gemini-2.5-pro)",
    )
    parser.add_argument("--trigger-tokens", type=int, default=None)
    parser.add_argument("--target-tokens", type=int, default=None)
    parser.add_argument("--min-batch-tokens", type=int, default=None)
    parser.add_argument("--cache-ratio", type=float, default=None)
    parser.add_argument(
        "--arm", action="append", default=[], help="Evaluated arm as label=dir (repeatable)"
    )
    parser.add_argument("--dir", type=Path, help="Auto-discover immediate subdirectories as arms")
    parser.add_argument("--input-rate", type=float, default=None, help="Uncached $/1M input tokens")
    parser.add_argument("--cached-rate", type=float, default=None, help="Cached $/1M input tokens")
    parser.add_argument(
        "--output-rate", type=float, default=None, help="Output+thinking $/1M tokens"
    )
    parser.add_argument(
        "--json-out", type=Path, default=None, help="Write machine-readable JSON report"
    )
    args = parser.parse_args(argv)

    if args.synthetic_smoke or args.replay:
        if args.synthetic_smoke:
            turns = build_synthetic_gemini_trajectory()
            report = run_replay_eval(
                turns,
                model=args.model,
                trigger_tokens=15_000 if args.trigger_tokens is None else args.trigger_tokens,
                target_tokens=5_000 if args.target_tokens is None else args.target_tokens,
                min_batch_tokens=4_000 if args.min_batch_tokens is None else args.min_batch_tokens,
                cache_ratio=args.cache_ratio,
            )
        else:
            turns = load_gemini_turns_from_transcript(args.replay)
            report = run_replay_eval(
                turns,
                model=args.model,
                trigger_tokens=args.trigger_tokens,
                target_tokens=args.target_tokens,
                min_batch_tokens=args.min_batch_tokens,
                cache_ratio=args.cache_ratio,
            )
        if args.json_out:
            args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(format_replay_markdown(report))
        if report["invariant_errors"] or not report["sticky_determinism_ok"]:
            return 1
        if args.synthetic_smoke and report["waves_fired"] < 1:
            return 1
        return 0

    arm_specs: list[tuple[str, Path]] = []
    for raw_arm in args.arm:
        if "=" not in raw_arm:
            parser.error(f"--arm expects label=dir, got {raw_arm!r}")
        lbl, d = raw_arm.split("=", 1)
        arm_specs.append((lbl.strip(), Path(d).expanduser()))
    if args.dir:
        for child in sorted(args.dir.iterdir()):
            if child.is_dir():
                arm_specs.append((child.name, child))
    if not arm_specs:
        parser.print_help()
        return 2

    evaluated = [
        evaluate_arm(
            lbl,
            d,
            input_rate_per_m=args.input_rate,
            cached_rate_per_m=args.cached_rate,
            output_rate_per_m=args.output_rate,
        )
        for lbl, d in arm_specs
    ]
    payload = {"mode": "arms", "arms": evaluated}
    if args.json_out:
        args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(format_arms_markdown(evaluated))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
