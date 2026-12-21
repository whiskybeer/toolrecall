"""CLI — ``toolrecall fit``: would ToolRecall pay off on THIS traffic?

The savings are not a property of the tool, they are a property of the
workload: they scale with (a) how often the same file content is re-sent,
(b) how large those files are, (c) how much the provider already discounts
repeats through prefix caching, and (d) how often the stub rail converts.

This command measures those four things on a copy of real traffic and prints
a verdict with an explicit band, so a prospective user can decide from their
own numbers instead of from ours. It reads only:

- ``proxy_usage.csv`` — one row per billed request (billed truth, columns
  ``timestamp``, ``prompt_tokens``, ``cache_read_tokens``, ``completion_tokens``,
  ``cost_usd``, ``cache_status``)
- ``cache.db`` — the access ledger (``access_log``: category, path, tokens,
  cached_at, client)

Nothing here is re-priced: dollars come from the provider's ``cost_usd``.

Honesty rules baked in:
- "headroom" is an UPPER BOUND on what full conversion of today's repeats
  could be worth. It is reported as a token count plus a dollar band, never as
  a single promised saving.
- a repeat is a read of the same path within ``--window-seconds`` (default
  300), the same definition the stub rail uses.
- ``first_send`` declines are NOT a loss: they are the first read of a file,
  which must be sent in full. They are reported separately so nobody reads
  them as missed savings.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
import time
from typing import Any

from toolrecall import provenance

_DEFAULT_PROXY = "~/.toolrecall/proxy_usage.csv"
_DEFAULT_DB = "~/.toolrecall/cache.db"

# Token accounting: completion is ~2.68x the input price on the models this was
# built for, so it is expressed in input-token units.
_COMPLETION_WEIGHT = 2.68

# Providers bill a cached input token at roughly 1/10 of fresh price (the range
# is 0.05-0.10). The rate is solved from the bill itself instead of assumed
# per-model, so the audit stays correct across providers.
_CACHE_PRICE_RATIO = 0.10

# Fit bands. Chosen so that the "high" band is where a deployment can plausibly
# move a double-digit share of the bill, which is what the read-heavy days in
# our own traffic showed.
_BANDS = ((0.35, 4000, "HIGH"), (0.15, 1500, "MEDIUM"), (0.0, 0, "LOW"))


def _pct(part: int, whole: int) -> str:
    return f"{100.0 * part / whole:.1f}%" if whole else "n/a"


def _load_traffic(path: str, since: float) -> dict:
    """Billed traffic from the proxy CSV, minus replay hits."""
    rows = []
    with open(os.path.expanduser(path), newline="") as fh:
        for r in csv.DictReader(fh):
            try:
                ts = float(r.get("timestamp") or 0)
            except (TypeError, ValueError):
                continue
            if ts < since:
                continue
            if (r.get("cache_status") or "").upper() == "HIT":
                continue
            rows.append(
                {
                    "ts": ts,
                    "prompt": int(float(r.get("prompt_tokens") or 0)),
                    "cache_read": int(float(r.get("cache_read_tokens") or 0)),
                    "completion": int(float(r.get("completion_tokens") or 0)),
                    "cost": float(r.get("cost_usd") or 0.0),
                }
            )
    prompt = sum(r["prompt"] for r in rows)
    cache_read = sum(r["cache_read"] for r in rows)
    completion = sum(r["completion"] for r in rows)
    paid_rows = [r for r in rows if r["cost"] > 0]
    return {
        "reqs": len(rows),
        "prompt": prompt,
        "cache_read": cache_read,
        "completion": completion,
        "billed": sum(r["cost"] for r in rows),
        "paid_prompt": sum(r["prompt"] for r in paid_rows),
        "paid_cache_read": sum(r["cache_read"] for r in paid_rows),
        "paid_completion": sum(r["completion"] for r in paid_rows),
        "paid_billed": sum(r["cost"] for r in paid_rows),
        "first_ts": min((r["ts"] for r in rows), default=0.0),
        "last_ts": max((r["ts"] for r in rows), default=0.0),
    }


def _load_ledger(path: str, since: float, window_s: int) -> dict:
    """Reads, repeats and the stub funnel from the access ledger."""
    out: dict[str, Any] = {
        "reads": 0,
        "paths": 0,
        "repeats": 0,
        "repeat_tokens": 0,
        "stub_rows": 0,
        "stub_tokens": 0,
        "declines": {},
        "ok": False,
    }
    p = os.path.expanduser(path)
    if not os.path.exists(p):
        return out
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(access_log)")}
            src_filter = " AND (source IS NULL OR source != 'shim')" if "source" in cols else ""
            raw_rows = con.execute(
                f"""SELECT path, tokens, cached_at FROM access_log
                    WHERE category='file_cache' AND cached_at >= ?{src_filter}
                    ORDER BY path, cached_at""",
                (since,),
            ).fetchall()
            rows = [r for r in raw_rows if provenance.classify(r[0] or "") == provenance.CONTEXT]
            out["reads"] = len(rows)
            out["paths"] = len({r[0] for r in rows})
            for prev, cur in zip(rows, rows[1:]):
                if prev[0] == cur[0] and 0 < cur[2] - prev[2] <= window_s:
                    out["repeats"] += 1
                    out["repeat_tokens"] += int(cur[1] or 0)
            stub_rows = con.execute(
                f"""SELECT path, tokens FROM access_log
                    WHERE category='mcp_dedup' AND cached_at >= ?{src_filter}""",
                (since,),
            ).fetchall()
            agent_stubs = [
                int(tok or 0)
                for spath, tok in stub_rows
                if provenance.classify(spath or "") == provenance.CONTEXT
            ]
            out["stub_rows"] = len(agent_stubs)
            out["stub_tokens"] = sum(agent_stubs)
            for client, n in con.execute(
                """SELECT client, COUNT(*) FROM access_log
                   WHERE category='stub_declined' AND cached_at >= ?
                   GROUP BY client ORDER BY 2 DESC""",
                (since,),
            ):
                out["declines"][(client or "").replace("decline:", "")] = n
            out["ok"] = True
        finally:
            con.close()
    except sqlite3.Error:
        out["ok"] = False
    return out


def _money_verdict(ceiling_usd: float, billed: float) -> tuple[str, float]:
    """How much of today's bill full conversion could touch, at the realistic end.

    Uses the LIST-PRICE potential, the same basis the benchmark arms use, so a
    fit verdict and a benchmark number are comparable. The provider's prefix
    cache is a property of the deployment, not of the workload: it is printed
    as an overlay line and never decides whether the traffic is a fit.
    """
    if not billed:
        return "LOW", 0.0
    share = min(1.0, ceiling_usd / billed)
    if share >= 0.10:
        return "HIGH", share
    if share >= 0.03:
        return "MEDIUM", share
    return "LOW", share


def _verdict(density: float, avg_repeat_tokens: int) -> str:
    for min_density, min_avg, label in _BANDS:
        if density >= min_density and avg_repeat_tokens >= min_avg:
            return label
    return "LOW"


def _rates(traffic: dict) -> tuple[float, float]:
    """Solve fresh and cache-read $/token from the bill itself.

    billed = fresh_rate * (fresh + ratio * cached + weight * completion)

    A blended rate would smear the two regimes together: the same token pool is
    worth ~10x more where the provider caches nothing, and that difference is
    exactly the gap between a local fit and a benchmark result.
    """
    prompt = traffic.get("paid_prompt", traffic["prompt"])
    cache_read = traffic.get("paid_cache_read", traffic["cache_read"])
    completion = traffic.get("paid_completion", traffic["completion"])
    billed = traffic.get("paid_billed", traffic["billed"])
    fresh = prompt - cache_read
    denom = fresh + _CACHE_PRICE_RATIO * cache_read + _COMPLETION_WEIGHT * completion
    if not denom or billed <= 0:
        return 0.0, 0.0
    fresh_rate = billed / denom
    return fresh_rate, fresh_rate * _CACHE_PRICE_RATIO


def _band(headroom_tokens: int, fresh_rate: float, cache_rate: float) -> tuple[float, float]:
    """[value with caching, value without it] — never a single promised number."""
    return headroom_tokens * cache_rate, headroom_tokens * fresh_rate


def cmd_fit(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="toolrecall fit",
        description="Would ToolRecall pay off on this traffic? (workload fit audit)",
    )
    ap.add_argument(
        "--proxy-log", default=_DEFAULT_PROXY, help="proxy_usage.csv from the API proxy"
    )
    ap.add_argument("--cache-db", default=_DEFAULT_DB, help="access ledger (cache.db)")
    ap.add_argument("--days", type=float, default=7.0, help="window in days (default 7)")
    ap.add_argument("--window-seconds", type=int, default=300, help="repeat window (default 300)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    # argparse defaults to sys.argv[1:], which still carries the subcommand name
    # ("fit"); the dispatch hands over the tail only.
    tail = list(sys.argv[2:]) if argv is None else list(argv)
    if tail and tail[0] == "fit":
        tail = tail[1:]
    args = ap.parse_args(tail)

    since = time.time() - args.days * 86400
    traffic = _load_traffic(args.proxy_log, since)
    ledger = _load_ledger(args.cache_db, since, args.window_seconds)

    if not traffic["reqs"]:
        print(f"no billed requests in {args.proxy_log} for the last {args.days:g} day(s)")
        return 2

    fresh_rate, cache_rate = _rates(traffic)
    cache_share = traffic["cache_read"] / traffic["prompt"] if traffic["prompt"] else 0.0

    density = (ledger["repeats"] / ledger["reads"]) if ledger["reads"] else 0.0
    avg_repeat = (ledger["repeat_tokens"] // ledger["repeats"]) if ledger["repeats"] else 0
    conversion = (ledger["stub_rows"] / ledger["repeats"]) if ledger["repeats"] else 0.0

    # Headroom: the repeat pool is what could stop being re-sent. Stub already
    # served rows are subtracted once, at their own size.
    headroom_tokens = max(0, ledger["repeat_tokens"] - ledger["stub_tokens"])
    low, high = _band(headroom_tokens, fresh_rate, cache_rate)
    realized_list = ledger["stub_tokens"] * fresh_rate
    realized_cached = ledger["stub_tokens"] * cache_rate
    potential_list = headroom_tokens * fresh_rate
    potential_cached = headroom_tokens * cache_rate
    structure = _verdict(density, avg_repeat)
    # Denominator for the money verdict is what this traffic WOULD cost at list
    # price, not the (cache-discounted) bill: comparing a list-price saving with
    # a cached bill makes the share exceed 100% and reads as nonsense. This is
    # also the basis the benchmark arms use, so the two are comparable.
    list_cost = (traffic["prompt"] + _COMPLETION_WEIGHT * traffic["completion"]) * fresh_rate
    money_verdict, money_share = _money_verdict(potential_list, list_cost)

    facts = {
        "window_days": args.days,
        "from": traffic["first_ts"],
        "to": traffic["last_ts"],
        "requests": traffic["reqs"],
        "prompt_tokens": traffic["prompt"],
        "cache_read_tokens": traffic["cache_read"],
        "cache_share": round(cache_share, 4),
        "billed_usd": round(traffic["billed"], 4),
        "list_cost_usd": round(list_cost, 4),
        "fresh_rate_usd_per_mtok": round(fresh_rate * 1e6, 4),
        "cache_rate_usd_per_mtok": round(cache_rate * 1e6, 4),
        "file_reads": ledger["reads"],
        "distinct_paths": ledger["paths"],
        "repeat_reads": ledger["repeats"],
        "repeat_density": round(density, 4),
        "avg_repeat_tokens": avg_repeat,
        "repeat_pool_tokens": ledger["repeat_tokens"],
        "stub_rows": ledger["stub_rows"],
        "stub_tokens": ledger["stub_tokens"],
        "conversion": round(conversion, 4),
        "declines": ledger["declines"],
        "headroom_tokens": headroom_tokens,
        "savings_realized_usd": round(realized_list, 4),
        "savings_potential_usd": round(potential_list, 4),
        "savings_realized_usd_cached": round(realized_cached, 4),
        "savings_potential_usd_cached": round(potential_cached, 4),
        "structure": structure,
        "money_ceiling": money_verdict,
        "money_share": round(money_share, 4),
        "ledger_ok": ledger["ok"],
    }

    if args.json:
        print(json.dumps(facts, indent=2))
        return 0

    span = ""
    if traffic["first_ts"]:
        span = (
            f" ({time.strftime('%Y-%m-%d', time.gmtime(traffic['first_ts']))} → "
            f"{time.strftime('%Y-%m-%d', time.gmtime(traffic['last_ts']))})"
        )
    declines = (
        ", ".join(f"{n} {rail}" for rail, n in list(ledger["declines"].items())[:4]) or "none"
    )
    print(f"ToolRecall fit audit · last {args.days:g} day(s){span}")
    print(
        f"traffic      {traffic['reqs']:,} billed requests · "
        f"{traffic['prompt'] / 1e6:.1f}M prompt tokens · ${traffic['billed']:.4f} billed · "
        f"list price ${fresh_rate * 1e6:.4f}/M input"
    )
    print(
        f"tokens       {ledger['repeat_tokens'] / 1e6:.1f}M in repeat reads · "
        f"{ledger['stub_tokens'] / 1e6:.1f}M already kept off the wire · "
        f"{headroom_tokens / 1e6:.1f}M unconverted repeats "
        f"({ledger['reads']:,} reads, {ledger['repeats']:,} repeats, "
        f"{density * 100:.1f}% density, avg {avg_repeat:,} tok)"
    )
    print(
        f"savings      realized ${realized_list:.2f} ({conversion * 100:.1f}% of repeats converted) · "
        f"potential ${potential_list:.2f} if every repeat converted — both at list price"
    )
    print(f"rails        declines: {declines} (first_send = first read of a file, never a loss)")
    print(
        f"overlay      your provider caches {cache_share * 100:.0f}% of input, so the potential is worth "
        f"~${potential_cached:.2f} and the realized ~${realized_cached:.2f} — deployment property, not workload"
    )
    print(f"structure    {structure} — how much of this traffic is repeat reads of big files")
    print(
        f"money        {money_verdict} — potential is {money_share * 100:.1f}% of what this traffic "
        f"costs at list price (${list_cost:.2f}; you were billed ${traffic['billed']:.2f} thanks to caching)"
    )
    if not ledger["ok"]:
        print("note         ledger unreadable — read/repeat numbers are zero, not measured")
    return 0
