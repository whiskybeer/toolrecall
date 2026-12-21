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
import tempfile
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


def select_top_sessions(
    db_path: Path,
    limit: int = 15,
    *,
    min_messages: int = 50,
    min_tool_calls: int = 20,
) -> list[dict[str, Any]]:
    """Select top multi-turn sessions from ``state.db`` read-only."""
    if not db_path.is_file():
        raise FileNotFoundError(f"state.db not found: {db_path}")
    con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT id, source, message_count, tool_call_count, COALESCE(title, '') "
            "FROM sessions "
            "WHERE message_count >= ? AND tool_call_count >= ? "
            "ORDER BY message_count DESC, tool_call_count DESC "
            "LIMIT ?",
            (int(min_messages), int(min_tool_calls), int(limit)),
        ).fetchall()
    finally:
        con.close()
    return [
        {
            "id": str(r[0]),
            "source": str(r[1] or ""),
            "message_count": int(r[2] or 0),
            "tool_call_count": int(r[3] or 0),
            "title": str(r[4] or ""),
        }
        for r in rows
    ]


def load_state_db_turns(
    db_path: Path,
    *,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Load chronological messages from ``state.db`` grouped into per-turn request boundaries."""
    if not db_path.is_file():
        raise FileNotFoundError(f"state.db not found: {db_path}")
    con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(messages)").fetchall()}
        active_filter = "active = 1" if "active" in cols else "1=1"
        if session_id is not None:
            rows = con.execute(
                f"SELECT id, role, content, tool_call_id, tool_calls, tool_name "
                f"FROM messages WHERE session_id = ? AND {active_filter} ORDER BY id",
                (session_id,),
            ).fetchall()
        else:
            rows = con.execute(
                f"SELECT id, role, content, tool_call_id, tool_calls, tool_name "
                f"FROM messages WHERE {active_filter} ORDER BY id"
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


def _verify_evicted_dir(evict_path: Path, expected_min_files: int) -> int:
    """Verify evicted blobs in ``evict_path`` exist and are non-empty; return failure count."""
    if expected_min_files <= 0:
        return 0
    if not evict_path.is_dir():
        return expected_min_files
    files = [p for p in evict_path.rglob("*") if p.is_file()]
    empty = sum(1 for p in files if p.stat().st_size == 0)
    if not files:
        return expected_min_files
    return empty


def simulate_strategy(
    db_path: Path,
    strategy: str,
    *,
    turns_data: Sequence[Mapping[str, Any]] | None = None,
    write_mult: float = 1.0,
    cache_ratio: float = 0.10,
    min_wave_gap_messages: int = 6,
    evict_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Replay turns under ``strategy`` with exact per-turn prefix-cache invalidation accounting."""
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown strategy: {strategy!r}")
    turns = list(turns_data) if turns_data is not None else load_state_db_turns(db_path)

    tmp_evict_ctx: tempfile.TemporaryDirectory[str] | None = None
    if evict_dir is None:
        tmp_evict_ctx = tempfile.TemporaryDirectory(prefix="tr_replay_ws_")
        active_evict_dir = Path(tmp_evict_ctx.name)
    else:
        active_evict_dir = Path(evict_dir)
        active_evict_dir.mkdir(parents=True, exist_ok=True)

    try:
        curr_msgs: list[dict[str, Any]] = []
        curr_toks: list[int] = []
        curr_sigs: list[str] = []
        prev_sigs: list[str] = []
        prefix_dirty = False
        latest_read: dict[str, int] = {}
        latest_write: dict[str, int] = {}
        call_index: dict[str, tuple[str, dict[str, Any]]] = {}

        tot_prompt_tok = 0
        tot_cached_tok = 0
        tot_fresh_tok = 0
        tot_cache_write_tok = 0
        peak_resident = 0
        eviction_events = 0
        evicted_msgs = 0
        dedup_blocks = 0
        dedup_chars_saved = 0
        spilled_count = 0
        msg_seq = 0
        last_wave_msg_seq: int | None = None
        wave_message_counts: list[int] = []

        use_ws = strategy in ("working_set_files_only", "working_set_extended", "combined")
        evict_eph = strategy in ("working_set_extended", "combined")
        use_chunk_dedup = strategy in ("chunk_dedup_only", "combined")
        use_spill = strategy == "combined"

        for turn in turns:
            prev_len = len(curr_msgs)
            prev_resident = sum(curr_toks)
            for m in turn["new_messages"]:
                m_copy = dict(m)
                if use_spill:
                    m_copy, did_spill = _spill_16kb_msg(m_copy, max_bytes=16384)
                    if did_spill:
                        spilled_count += 1
                curr_msgs.append(m_copy)
                curr_toks.append(_msg_tokens(m_copy))
                curr_sigs.append(_msg_sig(m_copy))
                msg_seq += 1

                if m_copy.get("role") in ("tool", "function"):
                    tname = str(m_copy.get("tool_name") or "")
                    cid = m_copy.get("tool_call_id")
                    path = _extract_path_from_tool_calls(cid, call_index)
                    if not tname and cid and cid in call_index:
                        tname = call_index[cid][0]
                    if path:
                        if tname in WRITE_TOOLS:
                            latest_write[path] = msg_seq
                        elif tname in READ_TOOLS:
                            latest_read[path] = msg_seq

            clean_paths = {p for p, r_idx in latest_read.items() if r_idx > latest_write.get(p, -1)}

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
                    curr_toks = [_msg_tokens(x) for x in curr_msgs]
                    curr_sigs = [_msg_sig(x) for x in curr_msgs]
                    prefix_dirty = True

            cooldown_ok = (
                last_wave_msg_seq is None or (msg_seq - last_wave_msg_seq) >= min_wave_gap_messages
            )
            is_ext = strategy != "working_set_files_only"
            trigger_tok = 60_000 if is_ext else 100_000
            if use_ws and curr_msgs and cooldown_ok and sum(curr_toks) >= trigger_tok:
                plan = ws.plan_eviction(
                    curr_msgs,
                    target_tokens=20_000 if is_ext else 40_000,
                    trigger_tokens=trigger_tok,
                    clean_paths=clean_paths,
                    cache_ratio=cache_ratio,
                    cache_write_ratio=write_mult,
                    min_batch_tokens=25_000 if is_ext else 20_000,
                    protect_last=6,
                    expected_turns=20,
                    evict_ephemeral=evict_eph,
                    min_ephemeral_chars=384 if is_ext else 1024,
                    evict_superseded_files=evict_eph,
                )
                if plan.allowed:
                    curr_msgs, estats = ws.apply_eviction(
                        curr_msgs,
                        plan,
                        evict_dir=active_evict_dir,
                    )
                    curr_toks = [_msg_tokens(x) for x in curr_msgs]
                    curr_sigs = [_msg_sig(x) for x in curr_msgs]
                    eviction_events += 1
                    evicted_msgs += int(estats["evicted_messages"])
                    last_wave_msg_seq = msg_seq
                    wave_message_counts.append(msg_seq)
                    prefix_dirty = True
                else:
                    last_wave_msg_seq = msg_seq

            resident = sum(curr_toks)
            if not prefix_dirty and len(curr_sigs) >= prev_len:
                shared = prev_resident
            else:
                shared = 0
                for j in range(min(len(prev_sigs), len(curr_sigs))):
                    if prev_sigs[j] == curr_sigs[j]:
                        shared += curr_toks[j]
                    else:
                        break
                prefix_dirty = False
            fresh = max(0, resident - shared)

            tot_prompt_tok += resident
            tot_cached_tok += shared
            tot_fresh_tok += fresh
            tot_cache_write_tok += fresh
            peak_resident = max(peak_resident, resident)
            prev_sigs = list(curr_sigs)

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
            curr_toks.append(_msg_tokens(asst))
            asst_sig = _msg_sig(asst)
            curr_sigs.append(asst_sig)
            msg_seq += 1
            prev_sigs.append(asst_sig)

        lossless_failures = _verify_evicted_dir(active_evict_dir, evicted_msgs if use_ws else 0)
    finally:
        if tmp_evict_ctx is not None:
            tmp_evict_ctx.cleanup()

    final_clean_paths = sorted(
        p for p, r_idx in latest_read.items() if r_idx > latest_write.get(p, -1)
    )
    eff_custom = round(write_mult * tot_cache_write_tok + cache_ratio * tot_cached_tok, 1)
    eff_r10_w100 = round(1.00 * tot_cache_write_tok + 0.10 * tot_cached_tok, 1)
    eff_r10_w125 = round(1.25 * tot_cache_write_tok + 0.10 * tot_cached_tok, 1)
    eff_r10_w200 = round(2.00 * tot_cache_write_tok + 0.10 * tot_cached_tok, 1)
    eff_r36 = round(1.00 * tot_fresh_tok + 0.36 * tot_cached_tok, 1)
    return {
        "strategy": strategy,
        "turns": len(turns),
        "prompt_tokens": tot_prompt_tok,
        "peak_prompt_tokens": peak_resident,
        "cached_tokens": tot_cached_tok,
        "fresh_tokens": tot_fresh_tok,
        "cache_write_tokens": tot_cache_write_tok,
        "eff_tokens": eff_custom,
        "eff_tokens_r10": eff_r10_w100,
        "eff_tokens_r10_w100": eff_r10_w100,
        "eff_tokens_r10_w125": eff_r10_w125,
        "eff_tokens_r10_w200": eff_r10_w200,
        "eff_tokens_r36": eff_r36,
        "eviction_events": eviction_events,
        "evicted_msgs": evicted_msgs,
        "wave_message_counts": wave_message_counts,
        "lossless_recovery_failures": lossless_failures,
        "final_clean_paths": final_clean_paths,
        "dedup_blocks": dedup_blocks,
        "dedup_chars_saved": dedup_chars_saved,
        "spilled_count": spilled_count,
    }


def replay_db_all_strategies(
    db_path: Path,
    *,
    session_id: str | None = None,
    min_wave_gap_messages: int = 6,
    strategies: Sequence[str] = STRATEGIES,
) -> list[dict[str, Any]]:
    """Run counterfactual strategies over ``db_path`` and annotate % vs baseline."""
    turns = load_state_db_turns(db_path, session_id=session_id)
    results = [
        simulate_strategy(
            db_path,
            st,
            turns_data=turns,
            min_wave_gap_messages=min_wave_gap_messages,
        )
        for st in strategies
    ]
    base = results[0]
    b_pt = max(1, int(base["prompt_tokens"]))
    b_w100 = max(1.0, float(base["eff_tokens_r10_w100"]))
    b_w125 = max(1.0, float(base["eff_tokens_r10_w125"]))
    b_w200 = max(1.0, float(base["eff_tokens_r10_w200"]))
    b_r36 = max(1.0, float(base["eff_tokens_r36"]))
    for r in results:
        r["prompt_saved_pct"] = round(100.0 * (b_pt - r["prompt_tokens"]) / b_pt, 2)
        r["net_saved_r10_pct"] = round(100.0 * (b_w100 - r["eff_tokens_r10_w100"]) / b_w100, 2)
        r["net_saved_r10_w125_pct"] = round(100.0 * (b_w125 - r["eff_tokens_r10_w125"]) / b_w125, 2)
        r["net_saved_r10_w200_pct"] = round(100.0 * (b_w200 - r["eff_tokens_r10_w200"]) / b_w200, 2)
        r["net_saved_r36_pct"] = round(100.0 * (b_r36 - r["eff_tokens_r36"]) / b_r36, 2)
    return results


def _median(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return float(s[mid])
    return 0.5 * (s[mid - 1] + s[mid])


def format_replay_markdown(db_results: Mapping[str, Sequence[Mapping[str, Any]]]) -> str:
    """Render offline counterfactual replay results as a concise Markdown report."""
    lines = [
        "# OFFLINE COUNTERFACTUAL REPLAY (NOT LIVE BILLED)",
        "",
        "> Replay over saved Hermes `state.db` transcripts measuring exact prefix-cache hits vs fresh/busted tokens across `(r, w)` cache-write regimes.",
        "",
    ]
    for label, rows in db_results.items():
        lines.extend(
            [
                f"## {label}",
                "",
                "| Strategy | Turns | Prompt Tok | vs Base | Peak PT | Fresh Tok | Net (r=0.1,w=1.0) | Net (r=0.1,w=1.25) | Net (r=0.1,w=2.0) | Evictions (Msgs) | Lossless Fail |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for r in rows:
            lines.append(
                f"| `{r['strategy']}` | {r['turns']} | {r['prompt_tokens']:,} | "
                f"{r['prompt_saved_pct']:+.1f}% | {r['peak_prompt_tokens']:,} | "
                f"{r['fresh_tokens']:,} | {r['net_saved_r10_pct']:+.1f}% | "
                f"{r.get('net_saved_r10_w125_pct', 0.0):+.1f}% | "
                f"{r.get('net_saved_r10_w200_pct', 0.0):+.1f}% | "
                f"{r['eviction_events']} ({r['evicted_msgs']}) | "
                f"{r.get('lossless_recovery_failures', 0)} |"
            )
        lines.append("")

    if len(db_results) > 1:
        lines.extend(["## Aggregate Layer 1 Gate Summary", ""])
        seen_strategies = [
            st
            for st in STRATEGIES[1:]
            if any(r["strategy"] == st for rows in db_results.values() for r in rows)
        ]
        for st in seen_strategies:
            w100 = [
                float(r["net_saved_r10_pct"])
                for rows in db_results.values()
                for r in rows
                if r["strategy"] == st
                and int(r.get("eviction_events", 0)) > 0
                or st == "chunk_dedup_only"
            ]
            w100_all = [
                float(r["net_saved_r10_pct"])
                for rows in db_results.values()
                for r in rows
                if r["strategy"] == st
            ]
            w125_all = [
                float(r.get("net_saved_r10_w125_pct", 0.0))
                for rows in db_results.values()
                for r in rows
                if r["strategy"] == st
            ]
            w200_all = [
                float(r.get("net_saved_r10_w200_pct", 0.0))
                for rows in db_results.values()
                for r in rows
                if r["strategy"] == st
            ]
            fails = sum(
                int(r.get("lossless_recovery_failures", 0))
                for rows in db_results.values()
                for r in rows
                if r["strategy"] == st
            )
            lines.append(
                f"- `{st}` (n={len(w100_all)}, triggered={len(w100)}): "
                f"median net w=1.00 `{_median(w100_all):+.1f}%` "
                f"(triggered `{_median(w100):+.1f}%`), "
                f"w=1.25 `{_median(w125_all):+.1f}%`, "
                f"w=2.00 `{_median(w200_all):+.1f}%`, "
                f"lossless_failures=`{fails}`"
            )
        lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline counterfactual replay of working-set + chunk-dedup + spill on Hermes state.db."
    )
    parser.add_argument("dbs", nargs="*", help="One or more Hermes state.db paths")
    parser.add_argument("--state-db", type=Path, help="Multi-session Hermes state.db path")
    parser.add_argument(
        "--top-sessions", type=int, default=0, help="Replay top N multi-turn sessions"
    )
    parser.add_argument(
        "--min-messages", type=int, default=50, help="Min messages filter for --top-sessions"
    )
    parser.add_argument(
        "--min-tool-calls", type=int, default=20, help="Min tool calls filter for --top-sessions"
    )
    parser.add_argument(
        "--min-gap", type=int, default=6, help="Minimum message gap between eviction waves"
    )
    parser.add_argument(
        "--strategies",
        default=",".join(STRATEGIES),
        help="Comma-separated strategies to run (baseline must be first)",
    )
    parser.add_argument("--json-out", type=Path, help="Optional JSON output path")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.dbs and not args.state_db:
        parser.error("Provide positional state.db path(s) or --state-db")

    strategies = tuple(s.strip() for s in args.strategies.split(",") if s.strip())
    out: dict[str, list[dict[str, Any]]] = {}
    if args.state_db:
        if args.top_sessions > 0:
            sessions = select_top_sessions(
                args.state_db,
                limit=args.top_sessions,
                min_messages=args.min_messages,
                min_tool_calls=args.min_tool_calls,
            )
            for s in sessions:
                label = f"{s['id']} (msgs={s['message_count']}, tools={s['tool_call_count']})"
                out[label] = replay_db_all_strategies(
                    args.state_db,
                    session_id=s["id"],
                    min_wave_gap_messages=args.min_gap,
                    strategies=strategies,
                )
        else:
            out[str(args.state_db)] = replay_db_all_strategies(
                args.state_db,
                min_wave_gap_messages=args.min_gap,
                strategies=strategies,
            )

    for raw in args.dbs:
        p = Path(raw)
        out[str(p)] = replay_db_all_strategies(
            p,
            min_wave_gap_messages=args.min_gap,
            strategies=strategies,
        )

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(out, indent=2), encoding="utf-8")

    print(format_replay_markdown(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
