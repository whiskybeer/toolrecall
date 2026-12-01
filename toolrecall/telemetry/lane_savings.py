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

  eq_work  = Σ over requests of (dedup tokens + carried stub tokens)
  avoided  = eq_work × rate        (rate fitted on rows the provider billed)
  share    = avoided / (billed + avoided)

Carried stub tokens are the tokens a stub claims the agent already holds: they
would be re-billed on every later request until a >900 s gap ends the session, so
the mass is ``tokens × turns-in-context``. Stubs come from the daemon's
``access_log`` and are attributed only to non-Claude lanes — a shim stub can
never have been in a Claude prompt.
"""

from __future__ import annotations

import os
import sqlite3
import time

from toolrecall.telemetry import usage_lane

#: Reads that cannot have been model context — never priced (matching by location,
#: not by file type, and erring toward understating money claims).
INFRA_STUB_MARKERS = (
    "/.hermes/",
    "/.toolrecall/",
    "/plugin.yaml",
    "/site-packages/",
    "/dist-packages/",
    "/node_modules/",
    "/.venv/",
    "/venv/",
    "/virtualenvs/",
    "/__pycache__/",
    "/.local/bin/",
    "/.gemini/",
    "/tr-arms/",
    "/etc/",
)

LANE_OF_HOST = {
    "api.anthropic.com": "claude",
    "openrouter.ai": "hermes",
    "api.openai.com": "hermes",
}
STUB_LANE = "hermes"
GAP_S = 900.0
WALL_TOKENS = 1_000_000


def _lane_of(host: str) -> str:
    return LANE_OF_HOST.get((host or "").lower(), "other")


def _provenance(path: str) -> str:
    return "infra" if any(m in (path or "") for m in INFRA_STUB_MARKERS) else "agent"


def _default_db() -> str:
    return os.path.expanduser("~/.toolrecall/cache.db")


def agent_stub_events(db_path: str | None = None) -> list[tuple[float, int]]:
    """(ts, tokens) for stub events that could have been model context."""
    out: list[tuple[float, int]] = []
    try:
        con = sqlite3.connect(f"file:{db_path or _default_db()}?mode=ro", uri=True)
        try:
            for ts, tok, path in con.execute(
                "SELECT cached_at, tokens, path FROM access_log"
                " WHERE category='mcp_dedup' AND tokens > 0"
            ):
                if _provenance(path or "") == "agent":
                    out.append((float(ts), int(tok or 0)))
        finally:
            con.close()
    except sqlite3.Error:
        return []
    out.sort()
    return out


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
    days: float = 1.0, usage_csv: str | None = None, include_claude: bool = True
) -> dict:
    """Per-lane totals for the window, with dollars only where they exist."""
    cut = time.time() - days * 86400
    rows: list[dict] = []
    for r in usage_lane.iter_usage_rows_tail(usage_csv or usage_lane.default_usage_csv(), days):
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

        rows.append(
            {
                "ts": ts,
                "lane": _lane_of(r.get("target_host") or ""),
                "p": _i("prompt_tokens"),
                "cr": _i("cache_read_tokens"),
                "cp": _i("completion_tokens"),
                "d": _i("dedup_tokens"),
                "cost": _f("cost_usd"),
                "hit": (r.get("cache_status") or "").upper() == "HIT",
            }
        )
    rows.sort(key=lambda x: x["ts"])

    out: dict[str, dict] = {}
    stubs = agent_stub_events()
    for lane in {r["lane"] for r in rows}:
        lane_rows = [r for r in rows if r["lane"] == lane and not r["hit"]]
        lane_ts = [r["ts"] for r in lane_rows]
        carried = 0
        equal = 0
        capacity = 0
        since = 0
        attach = []
        if lane == STUB_LANE and lane_ts:
            import bisect

            for ts, tok in stubs:
                i = bisect.bisect_right(lane_ts, ts)
                if i < len(lane_ts) and 0 <= lane_ts[i] - ts < GAP_S:
                    attach.append((lane_ts[i], tok))
            attach.sort()
        for r in lane_rows:
            if since and r["ts"] - since > GAP_S:
                carried = 0
            while attach and attach[0][0] <= r["ts"]:
                carried += attach.pop(0)[1]
            since = r["ts"]
            naive = r["p"] + r["d"] + carried
            if naive > WALL_TOKENS:
                capacity += 1
                continue
            equal += max(0, naive - r["p"])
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
        billed = sum(r["cost"] for r in lane_rows)
        share = (
            100.0 * avoided / (billed + avoided)
            if avoided is not None and (billed + avoided) > 0
            else None
        )
        out[lane] = {
            "lane": lane,
            "requests": len(lane_rows),
            "sent": sum(r["p"] for r in lane_rows),
            "dedup": sum(r["d"] for r in lane_rows),
            "equal": equal,
            "billed": billed,
            "avoided_usd": avoided,
            "share_pct": share,
            "rate_source": source,
            "capacity": capacity,
        }
    if include_claude and "claude" in out:
        out["claude"].update(usage_lane.anthropic_lane(days))
        out["claude"]["avoided_usd"] = None  # subscription: quota, never dollars
        out["claude"]["rate_source"] = "quota"
        out["claude"]["share_pct"] = None
    return out
