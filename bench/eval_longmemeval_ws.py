#!/usr/bin/env python3
"""LongMemEval Tool-Backed Coupled Benchmark for Working Set Eviction.

Two modes:
  1. ``--replay-only`` ($0 LLM spend — Layer 1 Exact Counterfactual Replay):
     Converts each LongMemEval question's historical sessions into OpenAI-format
     ``read_file`` tool trajectories and streams turns through ToolRecall's live
     ``working_set_policy._maybe_working_set_body`` (built-in 60k/20k/25k OpenAI
     defaults, sticky state, ``evict_tool_inputs=false``). Computes exact prefix-cache
     hits, waves fired, % of ground-truth ``answer_session_ids`` evicted before the
     final question turn, and exact theoretical input cost deltas across 7 pricing
     schedules (``1:1``, ``3.6:1``, ``5:1``, ``10:1``, ``12.5:1``, ``20:1``, ``40:1``).

  2. ``--live --confirm-spend`` (Layer 2 Coupled Per-Question Recall A/B):
     Runs paired ``baseline`` vs ``working_set`` on the final recall turn for each
     sampled question at ``temperature=0`` with a live ``read_file`` page-in loop
     (allowlisted strictly to that question's ``sessions/`` and ``ws_evicted/``),
     producing a paired McNemar table, ``page_in_rate``, ``input_only_usd``, and
     ``total_usd``.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import statistics
import sys
import urllib.error
import urllib.request
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from toolrecall import working_set as ws  # noqa: E402
from toolrecall.proxy import working_set_policy as ws_policy  # noqa: E402

QUESTION_TYPES: tuple[str, ...] = (
    "single-session-user",
    "single-session-assistant",
    "single-session-preference",
    "multi-session",
    "temporal-reasoning",
    "knowledge-update",
)

# 7 provider pricing schedules: (uncached_per_M, cache_read_per_M, cache_write_per_M, description)
PRICING_SCHEDULES: dict[str, tuple[float, float, float, str]] = {
    "1:1_vllm": (0.15, 0.15, 0.15, "Self-hosted / uncached (1.0x write, no prefix discount)"),
    "3.6:1_nov30_or": (0.036, 0.010, 0.036, "Nov 30 OpenRouter DeepSeek (3.6:1)"),
    "5:1_glm_flash": (0.15, 0.030, 0.15, "z-ai/glm-5.3-flash OpenRouter (5:1, 1.0x write)"),
    "10:1_gemini_flash": (0.30, 0.030, 0.30, "Gemini 2.5 Flash implicit cache (10:1, 1.0x write)"),
    "12.5:1_luna_haiku_5m": (0.10, 0.010, 0.125, "gpt-6-luna / Haiku 5m (10:1 read, 1.25x cw)"),
    "20:1_anthropic_1h_or": (3.00, 0.300, 6.00, "Sonnet 1h / Dec 1 OR 20:1 write:read"),
    "40:1_claude_cli_1h": (4.00, 0.100, 4.00, "Claude Code CLI 1h empirical (~40:1 cw:cr)"),
}


def stratified_sample(
    questions: Sequence[Mapping[str, Any]],
    limit: int,
    seed: int = 42,
) -> list[dict[str, Any]]:
    """Sample ``limit`` questions round-robin across LongMemEval ``question_type``s."""
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for q in questions:
        by_type[str(q.get("question_type") or "unknown")].append(dict(q))

    rng = random.Random(seed)
    ordered_types = [qt for qt in QUESTION_TYPES if qt in by_type]
    for qt in sorted(by_type):
        if qt not in ordered_types:
            ordered_types.append(qt)
    for qt in ordered_types:
        rng.shuffle(by_type[qt])

    sampled: list[dict[str, Any]] = []
    idx_by_type = {qt: 0 for qt in ordered_types}
    while len(sampled) < limit:
        added = False
        for qt in ordered_types:
            pos = idx_by_type[qt]
            bucket = by_type[qt]
            if pos < len(bucket):
                sampled.append(bucket[pos])
                idx_by_type[qt] = pos + 1
                added = True
                if len(sampled) >= limit:
                    break
        if not added:
            break
    return sampled


def _format_session_markdown(sid: str, date: str, turns: Sequence[Mapping[str, Any]]) -> str:
    lines = [f"# Session {sid} ({date})", ""]
    for t in turns:
        role = str(t.get("role") or "user").strip()
        content = str(t.get("content") or "").strip()
        lines.append(f"[{role}]: {content}")
    lines.append("")
    return "\n".join(lines)


def build_longmemeval_trajectory(
    q_item: Mapping[str, Any],
    q_dir: Path,
    *,
    model: str = "z-ai/glm-5.3-flash",
) -> tuple[list[list[dict[str, Any]]], list[dict[str, Any]], dict[str, Path]]:
    """Build turn-by-turn OpenAI request messages for one LongMemEval question.

    Returns ``(turn_histories, session_meta, path_by_sid)`` where:
      - ``turn_histories[0..-2]`` are ingestion turns (one ``read_file`` per session)
      - ``turn_histories[-1]`` is the final history including the user's recall question
      - ``session_meta`` tracks ``sid``, ``path``, ``is_answer``, ``tokens``
    """
    sess_dir = q_dir / "sessions"
    sess_dir.mkdir(parents=True, exist_ok=True)

    sids = list(q_item.get("haystack_session_ids") or [])
    dates = list(q_item.get("haystack_dates") or [])
    sessions = list(q_item.get("haystack_sessions") or [])
    answer_sids = {str(s) for s in (q_item.get("answer_session_ids") or [])}

    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are a precise assistant answering memory-recall questions over archived user "
                "conversation sessions. You already inspected session files via read_file. "
                "If a session body in history was evicted by ToolRecall Working Set and shows an "
                "archived pointer path, you may call read_file on either the original session path "
                "or the archived .txt path to inspect it again. Answer directly and concisely."
            ),
        },
        {
            "role": "user",
            "content": (
                "Review all archived user conversation logs in `sessions/` sequentially using read_file, "
                "then wait for my recall question."
            ),
        },
    ]

    turn_histories: list[list[dict[str, Any]]] = []
    session_meta: list[dict[str, Any]] = []
    path_by_sid: dict[str, Path] = {}

    for i, turns in enumerate(sessions):
        sid = str(sids[i] if i < len(sids) else f"sess_{i:03d}")
        date = str(dates[i] if i < len(dates) else "")
        safe_sid = re.sub(r"[^A-Za-z0-9._-]", "_", sid)
        sess_path = sess_dir / f"{i:03d}_{safe_sid}.md"
        sess_text = _format_session_markdown(sid, date, turns)
        sess_path.write_text(sess_text, encoding="utf-8")
        path_by_sid[sid] = sess_path

        call_id = f"call_lme_{i:03d}"
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": str(sess_path)}),
                        },
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "name": "read_file",
                "content": sess_text,
            }
        )
        turn_histories.append(copy.deepcopy(messages))
        session_meta.append(
            {
                "idx": i,
                "sid": sid,
                "path": str(sess_path),
                "norm_path": ws.normalize_path(str(sess_path)),
                "is_answer": sid in answer_sids,
                "tokens": ws.estimate_tokens(sess_text),
            }
        )

    q_date = str(q_item.get("question_date") or "").strip()
    question = str(q_item.get("question") or "").strip()
    messages.append(
        {
            "role": "user",
            "content": (
                f"Question date: {q_date}\n"
                f"Question: {question}\n\n"
                "Answer concisely and accurately based only on the conversation logs."
            ),
        }
    )
    turn_histories.append(copy.deepcopy(messages))
    return turn_histories, session_meta, path_by_sid


def _msg_sig(msg: Mapping[str, Any]) -> str:
    raw = json.dumps(msg, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _prefix_cached_tokens(
    prev_sigs: Sequence[str],
    prev_toks: Sequence[int],
    cur_sigs: Sequence[str],
) -> int:
    matched = 0
    for s_old, tok, s_new in zip(prev_sigs, prev_toks, cur_sigs):
        if s_old == s_new:
            matched += tok
        else:
            break
    return matched


def _compute_schedule_usd(
    uncached_nonwave: int,
    uncached_wave: int,
    cached: int,
    schedule: tuple[float, float, float, str],
) -> float:
    r_in, r_cr, r_cw, _ = schedule
    return (uncached_nonwave * r_in + uncached_wave * r_cw + cached * r_cr) / 1_000_000.0


def _isolated_ws_env(ws_root: Path, evict_dir: Path) -> dict[str, str]:
    shutil.rmtree(ws_root, ignore_errors=True)
    shutil.rmtree(evict_dir, ignore_errors=True)
    ws_root.mkdir(parents=True, exist_ok=True)
    evict_dir.mkdir(parents=True, exist_ok=True)
    toml_path = ws_root / "toolrecall.toml"
    toml_path.write_text(
        "\n".join(
            [
                "[paths]",
                f"data_dir = {json.dumps(str(ws_root))}",
                "",
                "[forward_proxy]",
                "working_set = true",
                "working_set_anthropic = false",
                "dedup = false",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return {
        "TOOLRECALL_CONFIG": str(toml_path),
        "TOOLRECALL_DATA_DIR": str(ws_root),
        "TOOLRECALL_WORKING_SET_CONFIG": str(ws_root / "absent_working_set.json"),
        "TOOLRECALL_WORKING_SET_STATE": str(ws_root / "working_set_state.json"),
        "TOOLRECALL_WORKING_SET_DECISIONS": str(ws_root / "working_set_decisions.jsonl"),
        "TOOLRECALL_FORWARD_WORKING_SET": "true",
        "TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC": "false",
        "TOOLRECALL_WS_EVICT_TOOL_INPUTS": "false",
        "TOOLRECALL_WS_EVICT_DIR": str(evict_dir),
    }


def _apply_ws_isolated(
    envelope: dict[str, Any],
    env_overrides: Mapping[str, str],
    *,
    reset_cache: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    saved = {k: os.environ.get(k) for k in env_overrides}
    os.environ.update(env_overrides)
    if reset_cache:
        ws_policy._STATE_CACHE.clear()
        ws_policy._LAST_REFUSAL.clear()
    try:
        # Ensure built-in OpenAI defaults (60k/20k/25k) write archived blobs to isolated evict_dir.
        cfg_file = Path(env_overrides["TOOLRECALL_WORKING_SET_CONFIG"])
        if not cfg_file.exists():
            cfg_file.write_text(
                json.dumps({"evict_dir": env_overrides["TOOLRECALL_WS_EVICT_DIR"]}),
                encoding="utf-8",
            )
        body_in = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
        body_out, stats = ws_policy._maybe_working_set_body(body_in, "/v1/chat/completions")
        out_env = json.loads(body_out.decode("utf-8"))
        return out_env, stats
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def replay_question(
    q_item: Mapping[str, Any],
    q_work_dir: Path,
    *,
    model: str = "z-ai/glm-5.3-flash",
) -> dict[str, Any]:
    """Run $0 Layer 1 counterfactual replay on one tool-backed LongMemEval question."""
    turn_histories, session_meta, _ = build_longmemeval_trajectory(
        q_item, q_work_dir, model=model
    )
    env_ov = _isolated_ws_env(q_work_dir / "tr_ws", q_work_dir / "ws_evicted")

    base_prev_sigs: list[str] = []
    base_prev_toks: list[int] = []
    ws_prev_sigs: list[str] = []
    ws_prev_toks: list[int] = []

    base_prompt_sum = base_cached_sum = base_fresh_sum = 0
    ws_prompt_sum = ws_cached_sum = ws_fresh_nonwave = ws_fresh_wave = 0
    base_peak = ws_peak = 0
    waves = 0
    bodies_evicted = 0
    first_wave_turn: int | None = None
    last_ws_messages: list[dict[str, Any]] = []

    for t_idx, hist in enumerate(turn_histories):
        # Baseline trajectory
        b_sigs = [_msg_sig(m) for m in hist]
        b_toks = [ws.estimate_tokens(ws._message_text(m)) + 4 for m in hist]
        b_tot = sum(b_toks)
        b_cached = _prefix_cached_tokens(base_prev_sigs, base_prev_toks, b_sigs)
        b_fresh = max(0, b_tot - b_cached)
        base_prompt_sum += b_tot
        base_cached_sum += b_cached
        base_fresh_sum += b_fresh
        base_peak = max(base_peak, b_tot)
        base_prev_sigs, base_prev_toks = b_sigs, b_toks

        # Working Set trajectory via production proxy policy
        ws_env_in = {"model": model, "messages": copy.deepcopy(hist)}
        out_env, stats = _apply_ws_isolated(ws_env_in, env_ov, reset_cache=(t_idx == 0))
        w_msgs = out_env["messages"]
        last_ws_messages = w_msgs
        is_wave = bool(stats and int(stats.get("evicted_messages") or 0) > 0)
        if is_wave:
            waves += 1
            bodies_evicted += int(stats.get("evicted_messages") or 0)
            if first_wave_turn is None:
                first_wave_turn = t_idx + 1

        w_sigs = [_msg_sig(m) for m in w_msgs]
        w_toks = [ws.estimate_tokens(ws._message_text(m)) + 4 for m in w_msgs]
        w_tot = sum(w_toks)
        w_cached = _prefix_cached_tokens(ws_prev_sigs, ws_prev_toks, w_sigs)
        w_fresh = max(0, w_tot - w_cached)
        ws_prompt_sum += w_tot
        ws_cached_sum += w_cached
        if is_wave:
            ws_fresh_wave += w_fresh
        else:
            ws_fresh_nonwave += w_fresh
        ws_peak = max(ws_peak, w_tot)
        ws_prev_sigs, ws_prev_toks = w_sigs, w_toks

    # Check how many ground-truth answer sessions were evicted at the final recall turn
    answer_meta = [m for m in session_meta if m["is_answer"]]
    evicted_by_call_id: dict[str, bool] = {}
    for m in last_ws_messages:
        if m.get("role") == "tool" and m.get("tool_call_id"):
            evicted_by_call_id[str(m["tool_call_id"])] = str(m.get("content") or "").startswith(
                ws.POINTER_MARKER
            )
    ans_evicted = sum(
        1 for am in answer_meta if evicted_by_call_id.get(f"call_lme_{am['idx']:03d}", False)
    )

    schedule_deltas: dict[str, dict[str, float]] = {}
    for sname, sched in PRICING_SCHEDULES.items():
        b_usd = _compute_schedule_usd(base_fresh_sum, 0, base_cached_sum, sched)
        w_usd = _compute_schedule_usd(ws_fresh_nonwave, ws_fresh_wave, ws_cached_sum, sched)
        delta_pct = round(((w_usd - b_usd) / b_usd) * 100.0, 2) if b_usd > 0 else 0.0
        schedule_deltas[sname] = {
            "baseline_usd": round(b_usd, 6),
            "ws_usd": round(w_usd, 6),
            "delta_pct": delta_pct,
        }

    return {
        "question_id": str(q_item["question_id"]),
        "question_type": str(q_item["question_type"]),
        "num_sessions": len(session_meta),
        "num_turns": len(turn_histories),
        "ws_waves": waves,
        "first_wave_turn": first_wave_turn,
        "bodies_evicted": bodies_evicted,
        "answer_sessions_total": len(answer_meta),
        "answer_sessions_evicted": ans_evicted,
        "baseline_prompt_sum": base_prompt_sum,
        "ws_prompt_sum": ws_prompt_sum,
        "prompt_delta_pct": round(((ws_prompt_sum - base_prompt_sum) / base_prompt_sum) * 100.0, 2),
        "baseline_peak": base_peak,
        "ws_peak": ws_peak,
        "peak_delta_pct": round(((ws_peak - base_peak) / base_peak) * 100.0, 2),
        "baseline_fresh_sum": base_fresh_sum,
        "ws_fresh_nonwave": ws_fresh_nonwave,
        "ws_fresh_wave": ws_fresh_wave,
        "ws_fresh_total": ws_fresh_nonwave + ws_fresh_wave,
        "baseline_cached_sum": base_cached_sum,
        "ws_cached_sum": ws_cached_sum,
        "schedule_deltas": schedule_deltas,
        "final_ws_messages": last_ws_messages,
        "final_base_messages": turn_histories[-1],
    }


def normalize_answer_text(txt: str) -> str:
    txt = str(txt).lower().strip()
    txt = re.sub(r"[^a-z0-9\s]", " ", txt)
    return " ".join(txt.split())


def score_answer(pred: str, gold: str) -> tuple[bool, float]:
    """Deterministic recall scorer: exact normalized inclusion or token F1 >= 0.65."""
    p_norm = normalize_answer_text(pred)
    g_norm = normalize_answer_text(gold)
    if not g_norm:
        return True, 1.0
    if g_norm in p_norm:
        return True, 1.0
    p_toks = p_norm.split()
    g_toks = g_norm.split()
    if not p_toks:
        return False, 0.0
    common = sum(min(p_toks.count(w), g_toks.count(w)) for w in set(g_toks))
    prec = common / len(p_toks)
    rec = common / len(g_toks)
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    return f1 >= 0.65, round(f1, 4)


def _openrouter_chat_completion(
    messages: Sequence[Mapping[str, Any]],
    *,
    model: str,
    api_key: str,
    tools: Sequence[Mapping[str, Any]] | None = None,
    temperature: float | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": list(messages),
    }
    if temperature is not None:
        payload["temperature"] = temperature
    if tools:
        payload["tools"] = list(tools)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://toolrecall.dev",
            "X-Title": "ToolRecall LongMemEval WS Eval",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _safe_read_allowed_file(path_str: str, allowed_roots: Sequence[Path]) -> str:
    try:
        target = Path(path_str).resolve()
    except OSError as exc:
        return f"ERROR: invalid path ({exc})"
    if not any(target.is_relative_to(r.resolve()) for r in allowed_roots):
        return "ERROR: path outside allowed question directory"
    if not target.is_file():
        return f"ERROR: file not found: {path_str}"
    return target.read_text(encoding="utf-8", errors="replace")


def _run_live_recall_arm(
    initial_messages: Sequence[Mapping[str, Any]],
    *,
    q_dir: Path,
    model: str,
    api_key: str,
    temperature: float | None = None,
    max_tool_calls: int = 6,
) -> dict[str, Any]:
    allowed_roots = [q_dir / "sessions", q_dir / "ws_evicted"]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a session log or archived Working Set file by absolute path.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            },
        }
    ]
    msgs = [dict(m) for m in initial_messages]
    pt_sum = out_sum = cr_sum = 0
    cost_sum = 0.0
    page_ins = 0
    turns = 0
    final_text = ""

    for _step in range(max_tool_calls + 1):
        turns += 1
        resp = _openrouter_chat_completion(
            msgs, model=model, api_key=api_key, tools=tools, temperature=temperature
        )
        usage = resp.get("usage") or {}
        pt_sum += int(usage.get("prompt_tokens") or 0)
        out_sum += int(usage.get("completion_tokens") or 0)
        cd = usage.get("prompt_tokens_details") or {}
        cr_sum += int(usage.get("cache_read_input_tokens") or cd.get("cached_tokens") or 0)
        cost_sum += float(usage.get("cost") or 0.0)

        choice = (resp.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tcalls = msg.get("tool_calls") or []
        final_text = str(msg.get("content") or "")
        if not tcalls:
            break
        msgs.append(msg)
        for tc in tcalls:
            page_ins += 1
            fn = tc.get("function") or {}
            args_raw = fn.get("arguments") or "{}"
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) else dict(args_raw)
            except ValueError:
                args = {}
            content = _safe_read_allowed_file(str(args.get("path") or ""), allowed_roots)
            msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": str(tc.get("id") or "call_pagein"),
                    "name": "read_file",
                    "content": content,
                }
            )

    return {
        "answer": final_text,
        "turns": turns,
        "page_ins": page_ins,
        "prompt_tokens": pt_sum,
        "cache_read_tokens": cr_sum,
        "output_tokens": out_sum,
        "cost_usd": round(cost_sum, 6),
    }


def mcnemar_exact_p(b_only: int, ws_only: int) -> float:
    """Two-sided exact binomial McNemar p-value over discordant pairs."""
    n = b_only + ws_only
    if n == 0:
        return 1.0
    k = min(b_only, ws_only)
    prob = sum(math.comb(n, i) for i in range(k + 1)) * (0.5 ** n)
    return min(1.0, round(2.0 * prob, 6))


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="LongMemEval Tool-Backed Counterfactual & Coupled Recall Evaluation"
    )
    ap.add_argument(
        "--data",
        default="/home/hermes/bench-data/longmemeval/longmemeval_s_cleaned.json",
    )
    ap.add_argument("--out-dir", default="/tmp/tr-longmemeval-replay")
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--model", default="z-ai/glm-5.3-flash")
    ap.add_argument("--temperature", type=float, default=None)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--replay-only", action="store_true", default=True)
    mode.add_argument("--live", action="store_true")
    ap.add_argument("--confirm-spend", action="store_true")
    ap.add_argument("--max-spend-usd", type=float, default=3.0)
    args = ap.parse_args(list(argv) if argv is not None else None)

    is_live = bool(args.live)
    if is_live and not args.confirm_spend:
        print("Refusing --live without --confirm-spend", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    sampled = stratified_sample(data, limit=args.limit, seed=args.seed)

    rows: list[dict[str, Any]] = []
    api_key = ""
    if is_live:
        api_key = os.environ.get("OPENROUTER_API_KEY") or ""
        if not api_key:
            print("Missing OPENROUTER_API_KEY", file=sys.stderr)
            return 2

    cum_live_usd = 0.0
    both_pass = base_only = ws_only = both_fail = 0

    for idx, q_item in enumerate(sampled):
        qid = str(q_item["question_id"])
        q_work = out_dir / "questions" / f"{idx:03d}_{qid}"
        rep = replay_question(q_item, q_work, model=args.model)
        ws_msgs = rep.pop("final_ws_messages")
        base_msgs = rep.pop("final_base_messages")

        if is_live:
            if args.max_spend_usd > 0 and cum_live_usd >= args.max_spend_usd:
                break
            b_live = _run_live_recall_arm(
                base_msgs,
                q_dir=q_work,
                model=args.model,
                api_key=api_key,
                temperature=args.temperature,
            )
            w_live = _run_live_recall_arm(
                ws_msgs,
                q_dir=q_work,
                model=args.model,
                api_key=api_key,
                temperature=args.temperature,
            )
            cum_live_usd += float(b_live["cost_usd"]) + float(w_live["cost_usd"])
            gold = str(q_item.get("answer") or "")
            b_ok, b_f1 = score_answer(b_live["answer"], gold)
            w_ok, w_f1 = score_answer(w_live["answer"], gold)
            if b_ok and w_ok:
                both_pass += 1
            elif b_ok and not w_ok:
                base_only += 1
            elif (not b_ok) and w_ok:
                ws_only += 1
            else:
                both_fail += 1
            rep["live"] = {
                "gold": gold,
                "baseline": {**b_live, "correct": b_ok, "f1": b_f1},
                "working_set": {**w_live, "correct": w_ok, "f1": w_f1},
            }
        rows.append(rep)

    # Aggregate Layer 1 counterfactual replay metrics
    tot_b_pt = sum(r["baseline_prompt_sum"] for r in rows)
    tot_w_pt = sum(r["ws_prompt_sum"] for r in rows)
    tot_ans = sum(r["answer_sessions_total"] for r in rows)
    tot_ans_ev = sum(r["answer_sessions_evicted"] for r in rows)
    n_with_waves = sum(1 for r in rows if r["ws_waves"] > 0)

    agg_schedules: dict[str, dict[str, Any]] = {}
    for sname, sched in PRICING_SCHEDULES.items():
        b_usd = sum(r["schedule_deltas"][sname]["baseline_usd"] for r in rows)
        w_usd = sum(r["schedule_deltas"][sname]["ws_usd"] for r in rows)
        agg_schedules[sname] = {
            "description": sched[3],
            "baseline_usd": round(b_usd, 6),
            "ws_usd": round(w_usd, 6),
            "delta_pct": round(((w_usd - b_usd) / b_usd) * 100.0, 2) if b_usd > 0 else 0.0,
        }

    summary: dict[str, Any] = {
        "mode": "live_coupled" if is_live else "replay_only_counterfactual",
        "model": args.model,
        "seed": args.seed,
        "questions_evaluated": len(rows),
        "questions_with_waves": n_with_waves,
        "waves_total": sum(r["ws_waves"] for r in rows),
        "bodies_evicted_total": sum(r["bodies_evicted"] for r in rows),
        "answer_sessions_total": tot_ans,
        "answer_sessions_evicted": tot_ans_ev,
        "answer_sessions_evicted_pct": round((tot_ans_ev / tot_ans) * 100.0, 2) if tot_ans else 0.0,
        "baseline_prompt_sum": tot_b_pt,
        "ws_prompt_sum": tot_w_pt,
        "prompt_delta_pct": round(((tot_w_pt - tot_b_pt) / tot_b_pt) * 100.0, 2) if tot_b_pt else 0.0,
        "baseline_peak_mean": round(statistics.mean(r["baseline_peak"] for r in rows), 1),
        "ws_peak_mean": round(statistics.mean(r["ws_peak"] for r in rows), 1),
        "peak_delta_pct": round(statistics.mean(r["peak_delta_pct"] for r in rows), 2),
        "pricing_schedules": agg_schedules,
    }
    if is_live and rows:
        b_live_tot = sum(r["live"]["baseline"]["cost_usd"] for r in rows)
        w_live_tot = sum(r["live"]["working_set"]["cost_usd"] for r in rows)
        summary["live_coupled"] = {
            "total_billed_usd": round(cum_live_usd, 6),
            "baseline_billed_usd": round(b_live_tot, 6),
            "ws_billed_usd": round(w_live_tot, 6),
            "mcnemar": {
                "both_pass": both_pass,
                "base_only": base_only,
                "ws_only": ws_only,
                "both_fail": both_fail,
                "exact_p": mcnemar_exact_p(base_only, ws_only),
            },
            "page_in_rate_pct": round(
                (sum(1 for r in rows if r["live"]["working_set"]["page_ins"] > 0) / len(rows)) * 100.0,
                2,
            ),
            "ws_page_ins_total": sum(r["live"]["working_set"]["page_ins"] for r in rows),
        }

    (out_dir / "summary.json").write_text(
        json.dumps({"summary": summary, "questions": rows}, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
