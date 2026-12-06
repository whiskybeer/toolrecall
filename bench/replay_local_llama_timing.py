#!/usr/bin/env python3
"""Zero-variance Layer-1 wall-clock timing replay against a local llama.cpp server.

Replays the exact recorded turn sequence from a Hermes ``state.db`` directly against
a local OpenAI-compatible ``llama-server`` (e.g. ``http://127.0.0.1:8080/v1``) with
``temperature=0`` and fixed ``max_tokens`` (default ``128``), comparing:

  1. ``baseline``    — Hermes-style native compaction at ``--compaction-ceiling``
  2. ``working_set`` — ToolRecall Working Set eviction (``--ws-trigger/target/min-batch``)
                       plus fallback compaction at ``--compaction-ceiling``

Captures ``llama-server``'s native ``timings`` payload (``cache_n``, ``prompt_n``,
``prompt_ms``, ``predicted_n``, ``predicted_ms``, ``predicted_per_second``) on every
turn so you can directly measure **wave re-prefill cost vs. avoided compaction cost
and decode speed (tok/s)** with zero trajectory randomness.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench import replay_working_set_db as rdb  # noqa: E402
from toolrecall import working_set as ws  # noqa: E402


def _post_chat_completion(
    url: str,
    payload: Mapping[str, Any],
    *,
    api_key: str = "sk-local",
    timeout_s: float = 600.0,
) -> tuple[dict[str, Any], float]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read()
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    return json.loads(raw.decode("utf-8")), elapsed_ms


def _clean_messages_for_openai(msgs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Strip internal/non-standard keys so llama-server accepts every message cleanly."""
    cleaned: list[dict[str, Any]] = []
    for m in msgs:
        role = str(m.get("role") or "user")
        content = m.get("content")
        if content is None:
            content = ""
        elif not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        item: dict[str, Any] = {"role": role, "content": content}
        if role == "tool" and m.get("tool_call_id"):
            item["tool_call_id"] = str(m["tool_call_id"])
        if role == "assistant" and m.get("tool_calls"):
            item["tool_calls"] = m["tool_calls"]
        cleaned.append(item)
    return cleaned


def run_arm_timing_replay(
    turns: Sequence[Mapping[str, Any]],
    *,
    arm: str,
    base_url: str,
    model: str,
    max_tokens: int,
    compaction_ceiling: int,
    ws_trigger: int,
    ws_target: int,
    ws_min_batch: int,
    api_key: str = "sk-local",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Replay ``turns`` against ``base_url`` under ``arm`` ('baseline' or 'working_set')."""
    endpoint = base_url.rstrip("/") + "/chat/completions"
    curr_msgs: list[dict[str, Any]] = []
    clean_paths: set[str] = set()
    dirty_paths: set[str] = set()
    call_index: dict[str, tuple[str, dict[str, Any]]] = {}

    use_ws = arm == "working_set"
    ws_waves = 0
    ws_evicted_msgs = 0
    native_compactions = 0

    tot_wall_ms = 0.0
    tot_prompt_ms = 0.0
    tot_pred_ms = 0.0
    tot_cache_n = 0
    tot_prompt_n = 0
    tot_pred_n = 0
    wave_prefill_ms: list[float] = []
    comp_prefill_ms: list[float] = []
    decode_tps_samples: list[tuple[int, float]] = []
    peak_est_tokens = 0
    per_turn: list[dict[str, Any]] = []

    for idx, turn in enumerate(turns, 1):
        for m in turn["new_messages"]:
            m_copy = dict(m)
            curr_msgs.append(m_copy)
            if m_copy.get("role") in ("tool", "function"):
                tname = str(m_copy.get("tool_name") or "")
                cid = m_copy.get("tool_call_id")
                path = rdb._extract_path_from_tool_calls(cid, call_index)
                if not tname and cid and cid in call_index:
                    tname = call_index[cid][0]
                if path:
                    if tname in rdb.WRITE_TOOLS:
                        dirty_paths.add(path)
                        clean_paths.discard(path)
                    elif tname in rdb.READ_TOOLS and path not in dirty_paths:
                        clean_paths.add(path)

        fired_wave = False
        if use_ws and curr_msgs:
            plan = ws.plan_eviction(
                curr_msgs,
                target_tokens=ws_target,
                trigger_tokens=ws_trigger,
                clean_paths=clean_paths,
                cache_ratio=0.10,
                min_batch_tokens=ws_min_batch,
                protect_last=6,
                expected_turns=20,
                evict_ephemeral=True,
                min_ephemeral_chars=384,
                evict_superseded_files=True,
            )
            if plan.allowed:
                curr_msgs, estats = ws.apply_eviction(curr_msgs, plan)
                ws_waves += 1
                ws_evicted_msgs += int(estats["evicted_messages"])
                fired_wave = True

        fired_comp = False
        est_tok = sum(rdb._msg_tokens(m) for m in curr_msgs)
        if compaction_ceiling > 0 and est_tok >= compaction_ceiling:
            native_compactions += 1
            tail_keep = curr_msgs[-6:] if len(curr_msgs) > 6 else curr_msgs[-2:]
            summary_msg = {
                "role": "user",
                "content": f"<CONTEXT_SUMMARY>Compacted history #{native_compactions}: "
                + ("summary " * 750)
                + "</CONTEXT_SUMMARY>",
            }
            curr_msgs = [summary_msg, *tail_keep]
            est_tok = sum(rdb._msg_tokens(m) for m in curr_msgs)
            fired_comp = True

        peak_est_tokens = max(peak_est_tokens, est_tok)

        if dry_run:
            cache_n = 0 if (idx == 1 or fired_wave or fired_comp) else max(0, est_tok - 400)
            prompt_n = max(1, est_tok - cache_n)
            prompt_ms = prompt_n / 0.45  # ~450 tok/s synthetic
            pred_n = max_tokens
            pred_ms = pred_n / 0.025  # ~25 tok/s synthetic
            wall_ms = prompt_ms + pred_ms
            tps = 25.0
        else:
            payload = {
                "model": model,
                "messages": _clean_messages_for_openai(curr_msgs),
                "max_tokens": max_tokens,
                "temperature": 0.0,
                "cache_prompt": True,
                "stream": False,
            }
            resp, wall_ms = _post_chat_completion(endpoint, payload, api_key=api_key)
            timings = resp.get("timings") or {}
            usage = resp.get("usage") or {}
            cache_n = int(timings.get("cache_n") or 0)
            prompt_n = int(timings.get("prompt_n") or usage.get("prompt_tokens") or 0)
            prompt_ms = float(timings.get("prompt_ms") or 0.0)
            pred_n = int(timings.get("predicted_n") or usage.get("completion_tokens") or 0)
            pred_ms = float(timings.get("predicted_ms") or 0.0)
            tps = float(
                timings.get("predicted_per_second")
                or ((pred_n / (pred_ms / 1000.0)) if pred_ms > 0 else 0.0)
            )

        tot_wall_ms += wall_ms
        tot_prompt_ms += prompt_ms
        tot_pred_ms += pred_ms
        tot_cache_n += cache_n
        tot_prompt_n += prompt_n
        tot_pred_n += pred_n
        if fired_wave:
            wave_prefill_ms.append(prompt_ms)
        if fired_comp:
            comp_prefill_ms.append(prompt_ms)
        if tps > 0:
            decode_tps_samples.append((est_tok, tps))

        per_turn.append(
            {
                "turn": idx,
                "est_tokens": est_tok,
                "fired_wave": fired_wave,
                "fired_compaction": fired_comp,
                "cache_n": cache_n,
                "prompt_n": prompt_n,
                "prompt_ms": round(prompt_ms, 1),
                "pred_n": pred_n,
                "pred_ms": round(pred_ms, 1),
                "decode_tps": round(tps, 2),
                "wall_ms": round(wall_ms, 1),
            }
        )

        # Advance conversation with the recorded assistant turn (keeps both arms identical).
        asst = dict(turn["assistant_msg"])
        for tc in asst.get("tool_calls") or ():
            if not isinstance(tc, dict):
                continue
            cid = str(tc.get("id") or tc.get("call_id") or "")
            fn = tc.get("function") or {}
            tname = str(fn.get("name") or "") if isinstance(fn, dict) else ""
            raw_args = fn.get("arguments") if isinstance(fn, dict) else None
            args: dict[str, Any] = {}
            if isinstance(raw_args, dict):
                args = raw_args
            elif isinstance(raw_args, str) and raw_args.strip().startswith("{"):
                try:
                    obj = json.loads(raw_args)
                    if isinstance(obj, dict):
                        args = obj
                except ValueError:
                    pass
            if cid:
                call_index[cid] = (tname, args)
        curr_msgs.append(asst)

    avg_tps = (tot_pred_n / (tot_pred_ms / 1000.0)) if tot_pred_ms > 0 else 0.0
    return {
        "arm": arm,
        "turns": len(turns),
        "peak_est_tokens": peak_est_tokens,
        "ws_waves": ws_waves,
        "ws_evicted_msgs": ws_evicted_msgs,
        "native_compactions": native_compactions,
        "total_cache_n": tot_cache_n,
        "total_prompt_n": tot_prompt_n,
        "total_pred_n": tot_pred_n,
        "total_wall_s": round(tot_wall_ms / 1000.0, 2),
        "total_prefill_s": round(tot_prompt_ms / 1000.0, 2),
        "total_decode_s": round(tot_pred_ms / 1000.0, 2),
        "avg_decode_tps": round(avg_tps, 2),
        "avg_wave_prefill_s": round(
            (sum(wave_prefill_ms) / len(wave_prefill_ms) / 1000.0) if wave_prefill_ms else 0.0, 2
        ),
        "avg_comp_prefill_s": round(
            (sum(comp_prefill_ms) / len(comp_prefill_ms) / 1000.0) if comp_prefill_ms else 0.0, 2
        ),
        "per_turn": per_turn,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Zero-variance Layer-1 timing replay against local llama-server."
    )
    parser.add_argument("state_db", help="Path to recorded Hermes state.db")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080/v1")
    parser.add_argument("--model", default="local")
    parser.add_argument("--api-key", default="sk-local")
    parser.add_argument("--max-tokens", type=int, default=128)
    parser.add_argument("--start-turn", type=int, default=1)
    parser.add_argument("--max-turns", type=int, default=60)
    parser.add_argument("--compaction-ceiling", type=int, default=97_000)
    parser.add_argument("--ws-trigger", type=int, default=25_000)
    parser.add_argument("--ws-target", type=int, default=8_000)
    parser.add_argument("--ws-min-batch", type=int, default=12_000)
    parser.add_argument("--out-json", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    all_turns = rdb.load_state_db_turns(Path(args.state_db))
    start = max(0, int(args.start_turn) - 1)
    turns = all_turns[start : start + int(args.max_turns)]
    if not turns:
        print("ERROR: no turns loaded from state.db", file=sys.stderr)
        return 2

    results = []
    for arm in ("baseline", "working_set"):
        res = run_arm_timing_replay(
            turns,
            arm=arm,
            base_url=args.base_url,
            model=args.model,
            max_tokens=args.max_tokens,
            compaction_ceiling=args.compaction_ceiling,
            ws_trigger=args.ws_trigger,
            ws_target=args.ws_target,
            ws_min_batch=args.ws_min_batch,
            api_key=args.api_key,
            dry_run=args.dry_run,
        )
        results.append(res)

    tag = " (DRY RUN)" if args.dry_run else ""
    print(f"# Local llama.cpp Layer-1 Timing Replay{tag}\n")
    print(
        f"- **Turns replayed:** `{len(turns)}` (`{args.start_turn}..{args.start_turn + len(turns) - 1}`) · "
        f"**max_tokens:** `{args.max_tokens}` · **Compaction ceiling:** `{args.compaction_ceiling:,}` · "
        f"**WS:** `{args.ws_trigger:,}/{args.ws_target:,}/{args.ws_min_batch:,}`\n"
    )
    print(
        "| Arm | Wall (s) | Prefill (s) | Decode (s) | Avg Decode (t/s) | Cache Tok | Fresh Prefill Tok | Native Comp (avg s) | WS Waves (avg s) | Peak Est Tok |"
    )
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in results:
        print(
            f"| `{r['arm']}` | {r['total_wall_s']:.2f} | {r['total_prefill_s']:.2f} | "
            f"{r['total_decode_s']:.2f} | {r['avg_decode_tps']:.2f} | {r['total_cache_n']:,} | "
            f"{r['total_prompt_n']:,} | {r['native_compactions']} ({r['avg_comp_prefill_s']:.1f}s) | "
            f"{r['ws_waves']} ({r['avg_wave_prefill_s']:.1f}s) | {r['peak_est_tokens']:,} |"
        )

    if args.out_json:
        Path(args.out_json).write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        print(f"\nWrote {args.out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
