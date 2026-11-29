#!/usr/bin/env python3
"""Offline counterfactual replay of working-set eviction, chunk dedup, and 16 KB spill on Hermes state.db.

Reconstructs every turn's prompt history from a recorded ``state.db`` and measures:
  - Total prompt tokens sent
  - Peak resident tokens (max prompt tokens in one turn)
  - Exact prefix-cache hit tokens vs fresh/busted tokens on every turn
  - Net effective weighted tokens (``fresh + r * cached``) at both ``r=0.10`` and ``r=0.36``

All numbers are clearly flagged as **OFFLINE COUNTERFACTUAL REPLAY (NOT LIVE BILLED)**.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from toolrecall import dedup, working_set as ws  # noqa: E402

READ_TOOLS = frozenset({"read_file", "Read", "cached_read", "read", "view_file"})
WRITE_TOOLS = frozenset({"write_file", "patch", "edit_file", "Write", "Edit", "MultiEdit"})
STRATEGIES = (
    "baseline",
    "working_set_files_only",
    "working_set_extended",
    "chunk_dedup_only",
    "combined",
)


def _msg_sig(msg: Mapping[str, Any]) -> str:
    content = msg.get("content")
    c_str = (
        content
        if isinstance(content, str)
        else json.dumps(content, sort_keys=True, ensure_ascii=False)
    )
    tcalls = msg.get("tool_calls")
    tc_str = (
        tcalls
        if isinstance(tcalls, str)
        else json.dumps(tcalls or "", sort_keys=True, ensure_ascii=False)
    )
    raw = f"{msg.get('role')}|{msg.get('tool_call_id')}|{c_str}|{tc_str}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _msg_tokens(msg: Mapping[str, Any]) -> int:
    return ws.estimate_tokens(ws._message_text(msg)) + 4


def _spill_16kb_msg(msg: dict[str, Any], *, max_bytes: int = 16384) -> tuple[dict[str, Any], bool]:
    if msg.get("role") not in ("tool", "function"):
        return msg, False
    content = msg.get("content")
    if not isinstance(content, str) or len(content.encode("utf-8", errors="replace")) <= max_bytes:
        return msg, False
    tname = str(msg.get("tool_name") or msg.get("name") or "")
    if tname in ("write_file", "patch", "edit_file"):
        return msg, False
    digest = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:12]
    head = content[:1600]
    tail = content[-1200:]
    out = dict(msg)
    out["content"] = (
        f"[toolrecall spill] Output ({len(content):,} chars, sha256:{digest}) "
        f"saved to disk.\n--- HEAD ---\n{head}\n--- TAIL ---\n{tail}"
    )
    return out, True


def _extract_path_from_tool_calls(
    call_id: str | None,
    call_index: dict[str, tuple[str, dict[str, Any]]],
) -> str:
    if not call_id or call_id not in call_index:
        return ""
    _, args = call_index[call_id]
    for key in ("path", "file_path", "filename"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return ws.normalize_path(val)
    return ""


def load_state_db_turns(db_path: Path) -> list[dict[str, Any]]:
    """Load chronological messages from ``state.db`` grouped into per-turn request boundaries."""
    if not db_path.is_file():
        raise FileNotFoundError(f"state.db not found: {db_path}")
    con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT id, role, content, tool_call_id, tool_calls, tool_name "
            "FROM messages ORDER BY id"
        ).fetchall()
    finally:
        con.close()

    call_index: dict[str, tuple[str, dict[str, Any]]] = {}
    turns: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []

    for _, role, content, tool_call_id, tool_calls_raw, tool_name in rows:
        parsed_tcalls: Any = None
        if isinstance(tool_calls_raw, str) and tool_calls_raw.strip():
            try:
                parsed_tcalls = json.loads(tool_calls_raw)
            except ValueError:
                parsed_tcalls = None
        if isinstance(parsed_tcalls, list):
            for tc in parsed_tcalls:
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

        msg: dict[str, Any] = {
            "role": role or "user",
            "content": content or "",
        }
        if tool_call_id:
            msg["tool_call_id"] = str(tool_call_id)
        if parsed_tcalls is not None:
            msg["tool_calls"] = parsed_tcalls
        if tool_name:
            msg["tool_name"] = str(tool_name)

        if msg["role"] == "assistant" and pending:
            turns.append({"new_messages": pending, "assistant_msg": msg})
            pending = []
        else:
            pending.append(msg)

    return turns


def simulate_strategy(
    db_path: Path,
    strategy: str,
    *,
    turns_data: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Replay turns under ``strategy`` with exact per-turn prefix-cache invalidation accounting."""
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown strategy: {strategy!r}")
    turns = list(turns_data) if turns_data is not None else load_state_db_turns(db_path)

    curr_msgs: list[dict[str, Any]] = []
    prev_sigs: list[str] = []
    clean_paths: set[str] = set()
    dirty_paths: set[str] = set()
    call_index: dict[str, tuple[str, dict[str, Any]]] = {}

    tot_prompt_tok = 0
    tot_cached_tok = 0
    tot_fresh_tok = 0
    peak_resident = 0
    eviction_events = 0
    evicted_msgs = 0
    dedup_blocks = 0
    dedup_chars_saved = 0
    spilled_count = 0

    use_ws = strategy in ("working_set_files_only", "working_set_extended", "combined")
    evict_eph = strategy in ("working_set_extended", "combined")
    use_chunk_dedup = strategy in ("chunk_dedup_only", "combined")
    use_spill = strategy == "combined"

    for turn in turns:
        for m in turn["new_messages"]:
            m_copy = dict(m)
            if use_spill:
                m_copy, did_spill = _spill_16kb_msg(m_copy, max_bytes=16384)
                if did_spill:
                    spilled_count += 1
            curr_msgs.append(m_copy)

            if m_copy.get("role") in ("tool", "function"):
                tname = str(m_copy.get("tool_name") or "")
                cid = m_copy.get("tool_call_id")
                path = _extract_path_from_tool_calls(cid, call_index)
                if not tname and cid and cid in call_index:
                    tname = call_index[cid][0]
                if path:
                    if tname in WRITE_TOOLS:
                        dirty_paths.add(path)
                        clean_paths.discard(path)
                    elif tname in READ_TOOLS and path not in dirty_paths:
                        clean_paths.add(path)

        if use_chunk_dedup and len(curr_msgs) >= 2:
            # Incremental keep-first dedup: protect_last=0 preserves earlier prefix byte-exact.
            deduped, dstats = dedup.dedup_messages(
                curr_msgs,
                min_chars=800,
                protect_last=0,
                normalizer=dedup.normalize_output,
                chunk_dedup=True,
                chunk_min_chars=400,
                chunk_lines=25,
            )
            if dstats["blocks"] > 0:
                dedup_blocks += int(dstats["blocks"])
                dedup_chars_saved += int(dstats["chars_saved"])
                curr_msgs = deduped

        if use_ws and curr_msgs:
            is_ext = strategy != "working_set_files_only"
            plan = ws.plan_eviction(
                curr_msgs,
                target_tokens=20_000 if is_ext else 40_000,
                trigger_tokens=60_000 if is_ext else 100_000,
                clean_paths=clean_paths,
                cache_ratio=0.10,
                min_batch_tokens=25_000 if is_ext else 20_000,
                protect_last=6,
                expected_turns=20,
                evict_ephemeral=evict_eph,
                min_ephemeral_chars=384 if is_ext else 1024,
                evict_superseded_files=evict_eph,
            )
            if plan.allowed:
                curr_msgs, estats = ws.apply_eviction(curr_msgs, plan)
                eviction_events += 1
                evicted_msgs += int(estats["evicted_messages"])

        toks = [_msg_tokens(m) for m in curr_msgs]
        sigs = [_msg_sig(m) for m in curr_msgs]
        resident = sum(toks)
        shared = 0
        for j in range(min(len(prev_sigs), len(sigs))):
            if prev_sigs[j] == sigs[j]:
                shared += toks[j]
            else:
                break
        fresh = max(0, resident - shared)

        tot_prompt_tok += resident
        tot_cached_tok += shared
        tot_fresh_tok += fresh
        peak_resident = max(peak_resident, resident)
        prev_sigs = sigs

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
        prev_sigs.append(_msg_sig(asst))

    eff_r10 = round(tot_fresh_tok + 0.10 * tot_cached_tok, 1)
    eff_r36 = round(tot_fresh_tok + 0.36 * tot_cached_tok, 1)
    return {
        "strategy": strategy,
        "turns": len(turns),
        "prompt_tokens": tot_prompt_tok,
        "peak_prompt_tokens": peak_resident,
        "cached_tokens": tot_cached_tok,
        "fresh_tokens": tot_fresh_tok,
        "eff_tokens_r10": eff_r10,
        "eff_tokens_r36": eff_r36,
        "eviction_events": eviction_events,
        "evicted_msgs": evicted_msgs,
        "dedup_blocks": dedup_blocks,
        "dedup_chars_saved": dedup_chars_saved,
        "spilled_count": spilled_count,
    }


def replay_db_all_strategies(db_path: Path) -> list[dict[str, Any]]:
    """Run all counterfactual strategies over ``db_path`` and annotate % vs baseline."""
    turns = load_state_db_turns(db_path)
    results = [simulate_strategy(db_path, st, turns_data=turns) for st in STRATEGIES]
    base = results[0]
    b_pt = max(1, int(base["prompt_tokens"]))
    b_r10 = max(1.0, float(base["eff_tokens_r10"]))
    b_r36 = max(1.0, float(base["eff_tokens_r36"]))
    for r in results:
        r["prompt_saved_pct"] = round(100.0 * (b_pt - r["prompt_tokens"]) / b_pt, 2)
        r["net_saved_r10_pct"] = round(100.0 * (b_r10 - r["eff_tokens_r10"]) / b_r10, 2)
        r["net_saved_r36_pct"] = round(100.0 * (b_r36 - r["eff_tokens_r36"]) / b_r36, 2)
    return results


def format_replay_markdown(db_results: Mapping[str, Sequence[Mapping[str, Any]]]) -> str:
    """Render offline counterfactual replay results as a concise Markdown report."""
    lines = [
        "# OFFLINE COUNTERFACTUAL REPLAY (NOT LIVE BILLED)",
        "",
        "> Replay over saved Hermes `state.db` transcripts measuring exact prefix-cache hits vs fresh/busted tokens.",
        "",
    ]
    for label, rows in db_results.items():
        lines.extend(
            [
                f"## {label}",
                "",
                "| Strategy | Turns | Prompt Tok | vs Base | Peak PT | Fresh Tok | Net @ r=0.10 | Net @ r=0.36 | Evictions (Msgs) | Chunk Dedup | Spills |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for r in rows:
            lines.append(
                f"| `{r['strategy']}` | {r['turns']} | {r['prompt_tokens']:,} | "
                f"{r['prompt_saved_pct']:+.1f}% | {r['peak_prompt_tokens']:,} | "
                f"{r['fresh_tokens']:,} | {r['net_saved_r10_pct']:+.1f}% | "
                f"{r['net_saved_r36_pct']:+.1f}% | {r['eviction_events']} ({r['evicted_msgs']}) | "
                f"{r['dedup_blocks']} | {r['spilled_count']} |"
            )
        lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline counterfactual replay of working-set + chunk-dedup + spill on Hermes state.db."
    )
    parser.add_argument("dbs", nargs="+", help="One or more Hermes state.db paths")
    args = parser.parse_args(list(argv) if argv is not None else None)

    out: dict[str, list[dict[str, Any]]] = {}
    for raw in args.dbs:
        p = Path(raw)
        out[str(p)] = replay_db_all_strategies(p)
    print(format_replay_markdown(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
