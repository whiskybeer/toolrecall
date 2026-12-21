"""Per-lane savings: what ToolRecall removed, and what each lane is worth.

Two lanes, two currencies:

* ``claude`` — Anthropic subscription. Dollars do not exist (the plan bills
  quota), so this lane reports measured tokens, headroom and a *list-price*
  counterfactual. Delegates to :mod:`toolrecall.telemetry.usage_lane`.
* ``hermes`` — OpenRouter/OpenAI pay-per-token lanes. Dollars are real, so the
  saving is priced from the lane's own billed rows, never from a rate table.

``lane_savings`` is the single implementation; the CLI (``top``/``status``) and
the daily summary render from it rather than re-deriving the arithmetic.

The model, stated plainly:

  eq_work  = Σ over requests of (dedup tokens + stub tokens attached to it)
  avoided  = eq_work × rate        (rate fitted on rows the provider billed)
  share    = avoided / (billed + avoided)

A stub is priced once, on the request that would have re-read the file. It is
NOT carried into the requests that follow: that counted one read N times for N
turns (on 2026-12-09, 196,848 real stub tokens became 8.8M "equal work" and
$0.0777 instead of $0.0017). The carried figure is still computed — bounded by
session, compaction drops in ``prompt_tokens``, and ``GAP_S`` — and exposed as
``equal_ceiling``/``avoided_usd_ceiling``/``carry_ratio`` so the counterfactual
stays visible without ever being priced. Stubs come from the daemon's
``access_log`` and are attributed only to non-Claude lanes — a shim stub can
never have been in a Claude prompt.
"""

from __future__ import annotations

import time
from pathlib import Path

from toolrecall import provenance
from toolrecall.telemetry import usage_lane

#: Reads that cannot have been model context — never priced (matching by location,
#: not by file type, and erring toward understating money claims).
INFRA_STUB_MARKERS = provenance.INFRA_STUB_MARKERS

LANE_OF_HOST = {
    "api.anthropic.com": "claude",
    "openrouter.ai": "hermes",
    "api.openai.com": "hermes",
}
STUB_LANE = "hermes"
GAP_S = 900.0
WALL_TOKENS = 1_000_000
#: Observable compaction heuristic for ``equal_ceiling``: a sharp drop in
#: ``prompt_tokens`` within the same session resets carried stub tokens.
COMPACTION_DROP_RATIO = 0.65
COMPACTION_DROP_MIN_TOKENS = 4_000


def _lane_of(host: str) -> str:
    return LANE_OF_HOST.get((host or "").lower(), "other")


def _provenance(path: str) -> str:
    return "agent" if provenance.classify(path) == provenance.CONTEXT else "infra"


def _default_db() -> str:
    return usage_lane.default_cache_db()


def agent_stub_events(
    db_path: str | None = None, *, since: float | None = None
) -> list[tuple[float, int]]:
    """(ts, tokens) for stub events that could have been model context."""
    rows = usage_lane.read_access_log_stubs(
        db_path or _default_db(), since=since, categories=("mcp_dedup",)
    )
    return [(ts, tok) for ts, tok, _cat, _path in rows]


def fit_rates(reqs: list[tuple[int, int, int, float]]) -> tuple[float, float] | None:
    """Least-squares (fresh, cache_read) $/token from rows the provider billed.

    ``cost = a*fresh + b*cached + c*completion``. Returns ``None`` when the rows
    cannot support a stable fit, so callers fall back to the blended rate and say
    so — an unpriced lane must never be priced by guesswork.
    """
    reqs = [r for r in reqs if r[0] > 0 or r[3] > 0]
    if len(reqs) < 8:
        return None
    if sum(1 for p, cr, _, _ in reqs if cr > 0) < 3:
        return None
    if sum(1 for p, cr, _, _ in reqs if p - cr > 0) < 3:
        return None
    A = [[p - cr, cr, cp] for p, cr, cp, _ in reqs]
    y = [c for _, _, _, c in reqs]
    n, m = 3, len(A)
    ata = [[sum(A[k][i] * A[k][j] for k in range(m)) for j in range(n)] for i in range(n)]
    aty = [sum(A[k][i] * y[k] for k in range(m)) for i in range(n)]
    M = [row[:] + [aty[i]] for i, row in enumerate(ata)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            return None
        M[col], M[piv] = M[piv], M[col]
        for r in range(n):
            if r == col:
                continue
            f = M[r][col] / M[col][col]
            for k in range(col, n + 1):
                M[r][k] -= f * M[col][k]
    a, b, c = (M[i][n] / M[i][i] for i in range(n))
    if not (b < a) or a <= 0 or b <= 0 or c <= 0:
        return None
    total = sum(y)
    resid = sum(abs(a * row[0] + b * row[1] + c * row[2] - cost) for row, cost in zip(A, y))
    if total > 0 and resid > 0.35 * total:
        return None
    return a, b


def lane_savings(
    days: float = 1.0,
    usage_csv: str | None = None,
    include_claude: bool = True,
    db_path: str | None = None,
) -> dict:
    """Per-lane totals for the window, with dollars only where they exist."""
    explicit_csv = usage_csv is not None
    csv_path = usage_csv or usage_lane.default_usage_csv()
    if db_path is not None:
        resolved_db = db_path
    elif explicit_csv:
        cand = Path(csv_path).parent / "cache.db"
        resolved_db = str(cand) if cand.is_file() else ""
    else:
        resolved_db = _default_db()
    cut = time.time() - days * 86400
    rows: list[dict] = []
    replay_by_lane: dict[str, tuple[int, int]] = {}
    for r in usage_lane.iter_usage_rows_tail(csv_path, days):
        try:
            ts = float(r.get("timestamp") or 0)
        except (TypeError, ValueError):
            continue
        if ts < cut:
            continue

        def _i(key: str) -> int:
            try:
                return int(float(r.get(key) or 0))
            except (TypeError, ValueError):
                return 0

        def _f(key: str) -> float:
            try:
                return float(r.get(key) or 0)
            except (TypeError, ValueError):
                return 0.0

        lane_name = _lane_of(r.get("target_host") or "")
        is_hit = (r.get("cache_status") or "").upper() == "HIT"
        if is_hit:
            prev_h, prev_t = replay_by_lane.get(lane_name, (0, 0))
            replay_by_lane[lane_name] = (prev_h + 1, prev_t + _i("prompt_tokens"))
        rows.append(
            {
                "ts": ts,
                "lane": lane_name,
                "p": _i("prompt_tokens"),
                "cr": _i("cache_read_tokens"),
                "cp": _i("completion_tokens"),
                "d": _i("dedup_tokens"),
                "cost": _f("cost_usd"),
                "hit": is_hit,
                "session": (r.get("session") or "").strip(),
            }
        )
    rows.sort(key=lambda x: x["ts"])

    out: dict[str, dict] = {}
    stubs = agent_stub_events(db_path=resolved_db, since=cut)
    for lane in {r["lane"] for r in rows}:
        lane_rows = [r for r in rows if r["lane"] == lane and not r["hit"]]
        lane_ts = [r["ts"] for r in lane_rows]
        equal = 0
        # Disclosure only: what "every following request in this session until
        # compaction or GAP_S would have re-sent it" would claim. Kept out of
        # the priced number — ``equal`` only counts ``pending`` once.
        ceiling = 0
        stubs_priced = 0
        capacity = 0
        # Per-session ceiling state: session_key -> (carried, last_ts, last_p)
        sessions: dict[str, tuple[int, float, int]] = {}
        attach = []
        if lane == STUB_LANE and lane_ts:
            import bisect

            for ts, tok in stubs:
                i = bisect.bisect_right(lane_ts, ts)
                if i < len(lane_ts) and 0 <= lane_ts[i] - ts < GAP_S:
                    attach.append((lane_ts[i], tok))
            attach.sort()
        for r in lane_rows:
            sess = r["session"]
            carried, since, prev_p = sessions.get(sess, (0, 0.0, 0))
            if since and r["ts"] - since > GAP_S:
                carried = 0
                prev_p = 0
            elif (
                prev_p > 0
                and r["p"] > 0
                and (prev_p - r["p"]) >= COMPACTION_DROP_MIN_TOKENS
                and r["p"] <= prev_p * COMPACTION_DROP_RATIO
            ):
                carried = 0
            pending = 0
            while attach and attach[0][0] <= r["ts"]:
                tok = attach.pop(0)[1]
                # Priced once, on the request that would have re-read the file.
                # The old model carried the same read into every request inside
                # the 900 s gap, which prices a stub N times for N turns: on
                # 2026-12-09 196,848 real stub tokens became 8.8M "equal work"
                # (44.7x) and $0.0777 instead of $0.0017.
                pending += tok
                carried += tok
            since = r["ts"]
            if r["p"] > 0:
                prev_p = r["p"]
            sessions[sess] = (carried, since, prev_p)

            # Floor (priced once) and ceiling (carried) are gated independently
            # against WALL_TOKENS so a large carried counterfactual cannot drop
            # real dedup or newly attached pending stubs from ``equal``.
            if r["p"] + r["d"] + pending <= WALL_TOKENS:
                equal += r["d"] + pending
                stubs_priced += pending

            naive_ceiling = r["p"] + r["d"] + carried
            if naive_ceiling > WALL_TOKENS:
                capacity += 1
            else:
                ceiling += max(0, naive_ceiling - r["p"])
        paid = [(r["p"], r["cr"], r["cp"], r["cost"]) for r in lane_rows if r["cost"] > 0]
        rate = None
        source = "quota"
        if paid:
            fit = fit_rates(paid)
            if fit:
                rate, source = fit[1], "fitted"
            else:
                mass = sum(p + 2.68 * cp for p, _cr, cp, _c in paid)
                cost = sum(c for *_x, c in paid)
                rate = (cost / mass) if mass else None
                source = "blended"
        avoided = (equal * rate) if rate else None
        avoided_ceiling = (ceiling * rate) if rate else None
        billed = sum(r["cost"] for r in lane_rows)
        share = (
            100.0 * avoided / (billed + avoided)
            if avoided is not None and (billed + avoided) > 0
            else None
        )
        rep_hits, rep_toks = replay_by_lane.get(lane, (0, 0))
        dedup_sum = sum(r["d"] for r in lane_rows)
        out[lane] = {
            "lane": lane,
            "requests": len(lane_rows),
            "sent": sum(r["p"] for r in lane_rows),
            "dedup": dedup_sum,
            "equal": equal,
            "equal_ceiling": ceiling,
            "stub_tokens": stubs_priced,
            "carry_ratio": (ceiling / equal) if equal else None,
            "billed": billed,
            "avoided_usd": avoided,
            "avoided_usd_ceiling": avoided_ceiling,
            "share_pct": share,
            "rate_source": source,
            "capacity": capacity,
            "mechanisms": {
                "working_set": {"tokens": 0, "waves": 0, "waves_measured": 0, "saved_usd": None},
                "proxy_dedup": {"tokens": dedup_sum},
                "agent_stubs": {"tokens": stubs_priced},
                "api_replay": {"hits": rep_hits, "tokens": rep_toks},
            },
        }
    if include_claude and "claude" in out:
        alane = usage_lane.anthropic_lane(days, usage_csv=usage_csv)
        out["claude"].update(alane)
        out["claude"]["avoided_usd"] = None  # subscription: quota, never dollars
        out["claude"]["rate_source"] = "quota"
        out["claude"]["share_pct"] = None
        out["claude"]["mechanisms"]["working_set"] = {
            "tokens": int(alane.get("evicted") or 0),
            "waves": int(alane.get("waves") or 0),
            "waves_measured": int(alane.get("waves_measured") or 0),
            "saved_usd": alane.get("list_price_saved_usd"),
        }
    return out
