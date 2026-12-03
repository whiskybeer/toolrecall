"""Read-only accounting over the forward proxy's usage logs.

The proxy appends one row per request to ``~/.toolrecall/proxy_usage.csv``
(``toolrecall.proxy.usage``) and one JSON line per Working Set decision to
``working_set_decisions.jsonl`` (``toolrecall.proxy.working_set_policy``).
This module only *reads* them, so dashboards and CLI reports (``toolrecall
top``, ``toolrecall status``) can use the same numbers without importing the
proxy package — importing ``toolrecall.proxy.usage`` creates the CSV as a side
effect, and ``extras/`` must not depend on ``toolrecall.proxy`` at all
(``tests/test_architecture_boundaries.py``).

Stdlib only. Never touches the network. Every reader returns empty results,
never an exception, when a log is missing or malformed.
"""

from __future__ import annotations

import bisect
import json
import os
import sqlite3
import time
from pathlib import Path

from toolrecall import provenance
from toolrecall.telemetry.pricing import rates_for

#: CSV schema of ``proxy_usage.csv``. ``toolrecall.proxy.usage`` writes this
#: header; rows written before a column existed read back as ``None``.
USAGE_LOG_HEADER = (
    "timestamp,cache_status,target_host,target_path,request_hash,"
    "prompt_tokens,completion_tokens,cache_read_tokens,cache_write_tokens,cost_usd,"
    "dedup_tokens,cache_discount_usd,prefix_hash,cache_bust_tokens,"
    "agent_id,model,session,"
    "duration_ms,upstream_ms,ttft_ms,overhead_ms,status_code,retries\n"
)
USAGE_LOG_COLUMNS = USAGE_LOG_HEADER.rstrip("\n").split(",")


def default_usage_csv() -> str:
    """Path the proxy writes its usage CSV to (``~/.toolrecall/proxy_usage.csv``)."""
    return os.path.expanduser("~/.toolrecall/proxy_usage.csv")


def default_cache_db() -> str:
    """Path to the SQLite access ledger (env override or ``~/.toolrecall/cache.db``)."""
    return os.path.expanduser(os.environ.get("TOOLRECALL_CACHE_DB") or "~/.toolrecall/cache.db")


def default_decisions_path() -> Path:
    """Working Set decision log: ``TOOLRECALL_WORKING_SET_DECISIONS`` >
    ``$TOOLRECALL_DATA_DIR/working_set_decisions.jsonl`` > ``~/.toolrecall/``."""
    explicit = os.environ.get("TOOLRECALL_WORKING_SET_DECISIONS")
    if explicit:
        return Path(os.path.expanduser(explicit))
    data_dir = os.environ.get("TOOLRECALL_DATA_DIR")
    if data_dir:
        return Path(os.path.expanduser(data_dir)) / "working_set_decisions.jsonl"
    return Path(os.path.expanduser("~/.toolrecall/working_set_decisions.jsonl"))


ANTHROPIC_HOSTS = ("api.anthropic.com",)

# Provider tag used in working_set_decisions.jsonl, by upstream host. OpenRouter
# speaks the OpenAI wire format, so its waves are tagged ``openai``.
PROVIDER_OF_HOST = {
    "api.anthropic.com": "anthropic",
    "openrouter.ai": "openai",
    "api.openai.com": "openai",
    "generativelanguage.googleapis.com": "gemini",
}
UNATTRIBUTED = "unattributed"


def agent_key(raw: str | None) -> str:
    """Stable per-product agent name from a raw ``agent_id``.

    ``antigravity:swarm_worker`` -> ``antigravity`` (sub-roles of one product),
    ``hermes-agent`` -> ``hermes`` (same product, MCP client id), empty/``-`` ->
    ``unattributed``.
    """
    a = (raw or "").strip()
    if a in ("", "-", "(none)"):
        return UNATTRIBUTED
    a = a.split(":", 1)[0]
    if a.endswith("-agent") and len(a) > 6:
        a = a[:-6]
    return a


def iter_usage_rows_tail(
    usage_csv: str, days: float, chunk: int = 1 << 20, max_bytes: int = 16 << 20
) -> list[dict]:
    """Parse only the tail of the usage CSV needed for ``days``.

    The file is append-only history (tens of thousands of rows); a dashboard that
    re-parses all of it every 2 s gets slower every month. Read backwards in
    ``chunk`` blocks until the oldest parsed row predates the cutoff (cap
    ``max_bytes``, 16 MiB by default; week/month/total views raise it) and drop the partial first line.

    The column names are supplied explicitly: a tail read has no header line, and
    ``csv.DictReader`` would otherwise treat the first *data* row as the header
    and return rows keyed by numbers — i.e. an empty window (found live on a
    7.4 MB log, 2026-11-30).
    """
    import csv as _csv

    cut = time.time() - days * 86400
    try:
        size = os.path.getsize(usage_csv)
    except OSError:
        return []
    want = min(size, chunk)
    while True:
        try:
            with open(usage_csv, "rb") as f:
                f.seek(size - want)
                blob = f.read()
        except OSError:
            return []
        text = blob.decode("utf-8", "replace")
        if want < size:
            text = text.split("\n", 1)[-1]  # drop the partial leading line
        # csv.reader + zip: ~2x faster than DictReader on a 60k-row log, and the
        # consumers only use ``.get`` (a short row simply lacks the trailing keys).
        cols = USAGE_LOG_COLUMNS
        rows = [
            dict(zip(cols, rec))
            for rec in _csv.reader(text.splitlines())
            if rec and rec[0].strip() not in ("", "timestamp")
        ]
        try:
            oldest = min(float(r["timestamp"]) for r in rows) if rows else cut
        except (TypeError, ValueError):
            oldest = cut
        if oldest <= cut or want >= size:
            return rows
        if want >= min(size, max_bytes):
            return rows  # window bigger than the cap: accept what we have
        # Jump straight to the size the row density predicts instead of doubling
        # (each doubling re-parsed everything: ~2x the work for a long window).
        # Older rows may be sparser, so the loop still repeats if it falls short.
        span = max(1.0, time.time() - oldest)
        need = (time.time() - cut) / span
        want = min(size, max_bytes, max(want * 2, int(want * need * 1.15)))


def _list_price_savings(
    meta: list[dict],
    waves: list[dict],
    calib: float,
    billed_rates: dict[str, dict[str, float]] | None = None,
) -> tuple[float | None, int]:
    """Dollar value of the waves, from measured tokens.

    For a model in the list-price table this is a *counterfactual* price for a
    flat-fee lane: what the same traffic would have cost on an API key. The bill
    never charges it, so callers must label it "at list prices".

    ``billed_rates`` (per model: ``{"read": cached $/M, "write_1h": fresh $/M}``,
    fitted on the lane's own provider-billed rows of that model) prices models the
    table does not know -
    a pay-per-token lane such as OpenRouter. There a turn that missed the cache
    would have paid the fresh rate for the evicted tokens, a cached turn the
    cached rate, and the rebuild after a wave costs ``tail x (fresh - cached)``:
    the same formula, with the provider's real rates instead of a table.
    """
    total = 0.0
    priced = 0
    for w in waves:
        if not w["window"]:
            continue  # no request rows in the window to price against
        evicted = w["measured"] or int(w.get("saved", 0) * calib)
        if not evicted:
            continue
        # A wave only shrinks the prompts of ITS OWN session. Crediting it to every
        # later request in the window (any session) inflates the value roughly by
        # the number of sessions. A wave with no session id cannot be attributed,
        # so it is not priced: live, 8 such OpenRouter waves across 7 interleaved
        # sessions were credited 1,157 times for 267 requests ($0.42 "saved" on a
        # $0.31 bill). Its tokens still count in ``evicted``; only the money waits
        # for an attributable wave.
        sess = w.get("session") or ""
        if not sess:
            continue
        turns = [
            m for m in meta if m["ts"] > w["ts"] and m["p"] >= 10_000 and m.get("session") == sess
        ]
        for m in turns:
            rates = rates_for(m["model"]) or (billed_rates or {}).get(m["model"])
            if rates is None:
                continue
            per_tok = rates["write_1h"] if m["cr"] == 0 else rates["read"]
            total += evicted * per_tok / 1e6
            priced += 1
        tail = int(w.get("tail") or 0) or int(w.get("saved_tail", 0) * calib)
        if tail:
            model = next((m["model"] for m in turns if m["cr"] == 0), w.get("model", ""))
            rates = rates_for(model) or (billed_rates or {}).get(model)
            if rates is not None:
                total -= tail * (rates["write_1h"] - rates["read"]) / 1e6
    return (total if priced else None), priced


def read_decisions(path: str | os.PathLike | None = None) -> list[dict]:
    """Parse ``working_set_decisions.jsonl`` once (bad lines skipped, ``[]`` if unreadable).

    A summary over many agents calls :func:`anthropic_lane` once per agent and
    provider; they all share this list instead of each re-parsing the file.
    """
    out: list[dict] = []
    try:
        with open(path or default_decisions_path(), encoding="utf-8") as f:
            for line in f:
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(o, dict):
                    out.append(o)
    except OSError:
        pass
    return out


def anthropic_lane(
    days: float = 1.0,
    *,
    usage_csv: str | None = None,
    decisions_path: str | os.PathLike | None = None,
    measured_only: bool = False,
    agent: str | None = None,
    hosts: tuple[str, ...] = ANTHROPIC_HOSTS,
    provider: str = "anthropic",
    rows: list[dict] | None = None,
    decisions: list[dict] | None = None,
) -> dict:
    """Tokens actually sent to Anthropic vs tokens ToolRecall kept off the wire.

    Live accounting for the Claude Code / ``/v1/messages`` lane: ``sent`` is the
    provider-billed prompt size of rows whose ``target_host`` is
    ``api.anthropic.com``; ``evicted`` is the sum of ``saved_tokens`` over allowed
    working-set waves tagged ``provider=anthropic``; ``share_pct`` is
    ``evicted / (sent + evicted)`` — the share of would-be context that never
    reached the provider. Reads the two log files only, never the network, and
    returns zeros when the lane is empty. Attribution is best-effort: agent comes
    from the header/env, model from the request body, session from the run id or
    ``metadata.user_id`` (empty on clients that declare none).

    ``peak_prompt``/``headroom_pct`` answer the subscription question — "how much
    more context does the same session get?" — as ``evicted / (peak + evicted)``:
    the deepest prompt actually seen versus the depth it would have reached with
    those tokens still resident.

    ``evicted`` and ``headroom_tokens`` are **measured**: for every wave inside the
    window the provider's own ``prompt_tokens`` either side of it give the real
    drop. The decision log's ``saved_tokens`` is chars/4 (~1.8x low on code), so it
    is kept separately as ``evicted_estimated`` and only used, scaled by the
    measured ``calibration`` ratio, for waves whose neighbours have aged out.

    ``measured_only=True`` drops that fallback: a wave the provider never measured
    counts as 0 in ``evicted``, ``headroom_*``, ``counterfactual_peak`` and
    ``list_price_saved_usd``. User-facing summaries (``status``, ``top``) use it so
    no chars/4 figure reaches a headline; ``evicted_estimated``/``calibration``
    are still reported for diagnostics.

    ``agent`` (an :func:`agent_key` name), ``hosts`` and ``provider`` narrow the
    same accounting to one agent on one provider — the defaults keep the original
    all-agents Anthropic lane. ``provider`` is the tag the wave decisions carry
    (see ``PROVIDER_OF_HOST``). ``rows`` lets a caller that already parsed the
    usage log (one pass for many agents) skip re-reading it; ``decisions`` does the
    same for the working-set decision log (see :func:`read_decisions`).
    """
    explicit_usage_csv = usage_csv is not None
    usage_csv = usage_csv or default_usage_csv()
    if decisions_path is not None:
        resolved_decisions: str | os.PathLike | None = decisions_path
    elif explicit_usage_csv:
        resolved_decisions = Path(usage_csv).parent / "working_set_decisions.jsonl"
    else:
        resolved_decisions = default_decisions_path()
    cut = time.time() - days * 86400
    out: dict = {
        "requests": 0,
        "sent": 0,
        "completion": 0,
        "cache_read": 0,
        "cache_write": 0,
        "cost_usd": 0.0,
        "dedup": 0,
        "evicted": 0,
        "waves": 0,
        "share_pct": 0.0,
        "agents": {},
        "models": {},
        "sessions": set(),
        "unattributed": 0,
        "replays": 0,
        "replay_tokens": 0,
        "peak_prompt": 0,
        "headroom_pct": 0.0,
        "headroom_tokens": 0,
        "evicted_estimated": 0,
        "calibration": 1.0,
        "waves_measured": 0,
        "counterfactual_peak": 0,
        "list_price_saved_usd": None,
        "priced_turns": 0,
    }
    pts_by_sess: dict[str, list[tuple[float, int, int]]] = {}
    pts_all: list[tuple[float, int, int]] = []
    meta: list[dict] = []
    try:
        for r in rows if rows is not None else iter_usage_rows_tail(usage_csv, days):
            try:
                if float(r.get("timestamp") or 0) < cut:
                    continue
            except (TypeError, ValueError):
                continue
            if (r.get("target_host") or "") not in hosts:
                continue
            if agent is not None and agent_key(r.get("agent_id")) != agent:
                continue
            out["requests"] = int(out["requests"]) + 1
            row_agent = (r.get("agent_id") or "").strip() or "(none)"
            model = (r.get("model") or "").strip() or "(unknown)"
            out["agents"][row_agent] = out["agents"].get(row_agent, 0) + 1
            out["models"][model] = out["models"].get(model, 0) + 1
            sess = (r.get("session") or "").strip()
            if sess:
                out["sessions"].add(sess)
            else:
                out["unattributed"] = int(out["unattributed"]) + 1
            # A HIT never reaches the provider: its prompt was replayed from the
            # api_cache. Do not count its tokens, dedup, or cached cost as live spend.
            _hit = (r.get("cache_status") or "").upper() == "HIT"
            if _hit:
                out["replays"] = int(out["replays"]) + 1
                try:
                    out["replay_tokens"] = int(out["replay_tokens"]) + int(
                        float(r.get("prompt_tokens") or 0)
                    )
                except (TypeError, ValueError):
                    pass
                continue
            for col, key in (
                ("prompt_tokens", "sent"),
                ("completion_tokens", "completion"),
                ("cache_read_tokens", "cache_read"),
                ("cache_write_tokens", "cache_write"),
                ("dedup_tokens", "dedup"),
            ):
                try:
                    out[key] = int(out[key]) + int(float(r.get(col) or 0))
                except (TypeError, ValueError):
                    pass
            try:
                out["cost_usd"] = float(out["cost_usd"]) + float(r.get("cost_usd") or 0)
            except (TypeError, ValueError):
                pass
            try:
                _p = int(float(r.get("prompt_tokens") or 0))
            except (TypeError, ValueError):
                _p = 0
            if _p > out["peak_prompt"]:
                out["peak_prompt"] = _p
            if _p:
                _t = float(r.get("timestamp") or 0)
                _cw = int(float(r.get("cache_write_tokens") or 0) or 0)
                pts_by_sess.setdefault(sess, []).append((_t, _p, _cw))
                pts_all.append((_t, _p, _cw))
                meta.append(
                    {
                        "ts": _t,
                        "p": _p,
                        "model": (r.get("model") or ""),
                        "cr": int(float(r.get("cache_read_tokens") or 0) or 0),
                        "cw": _cw,
                        "cp": int(float(r.get("completion_tokens") or 0) or 0),
                        "cost": float(r.get("cost_usd") or 0) or 0.0,
                        "session": sess,
                    }
                )
    except OSError:
        pass
    wave_recs: list[dict] = []
    meas: list[dict] = []
    dec_items = decisions if decisions is not None else read_decisions(resolved_decisions)
    for o in dec_items:
        if o.get("type") == "wave_measured":
            meas.append(o)
            continue
        if not o.get("allowed"):
            continue
        if (o.get("provider") or "") != provider:
            continue
        if agent is not None and agent_key(o.get("agent")) != agent:
            continue
        saved = int(o.get("saved_tokens") or 0)
        ts = float(o.get("ts") or 0)
        in_window = ts >= cut
        # Headroom is per SESSION, not per window: an early wave keeps the
        # later prompt small even after the wave itself ages out of the
        # 24h window, so count every wave belonging to a session still
        # active in this window. Without this the headline shrinks as the
        # window rolls, which is a measurement artifact, not physics.
        if in_window or (o.get("session") or "") in out["sessions"]:
            wave_recs.append(
                {
                    "ts": ts,
                    "saved": saved,
                    "window": in_window,
                    "measured": 0,
                    "session": (o.get("session") or ""),
                    "saved_tail": int(o.get("tail_tokens") or 0),
                    "tail": 0,
                    "model": (o.get("model") or ""),
                }
            )

    # ── measured drops ────────────────────────────────────────────────────
    # The decision log's saved_tokens is chars/4 (working_set.estimate_tokens),
    # which undercounts provider tokens by ~1.8x on code-heavy content. The
    # provider's own prompt_tokens either side of a wave give the real drop, so
    # measure it where both neighbours exist and use the measured ratio to correct
    # waves whose neighbours have aged out of the tail read. Estimates stay in
    # ``evicted_estimated``; ``evicted``/``headroom_tokens`` are the measured form.
    for sess_rows in pts_by_sess.values():
        sess_rows.sort(key=lambda item: item[0])
    pts_all.sort(key=lambda item: item[0])
    pts_all_ts = [item[0] for item in pts_all]
    pts_ts_by_sess = {
        sess: [item[0] for item in sess_rows] for sess, sess_rows in pts_by_sess.items()
    }
    used_meas: set[int] = set()
    measured = est_measured = 0
    for w in wave_recs:
        # 1) the proxy's own follow-up record (nearest unconsumed match <= 300s).
        best_idx = None
        best_dt = float("inf")
        for idx, m in enumerate(meas):
            if idx in used_meas:
                continue
            if (m.get("session") or "") != w["session"]:
                continue
            if int(m.get("measured_drop") or 0) <= 0:
                continue
            dt = abs(float(m.get("ts") or 0) - w["ts"])
            if dt <= 300 and dt < best_dt:
                best_dt = dt
                best_idx = idx
        if best_idx is not None:
            used_meas.add(best_idx)
            hit = meas[best_idx]
            w["measured"] = int(hit["measured_drop"])
            w["tail"] = int(hit.get("measured_tail") or 0)
            measured += w["measured"]
            est_measured += w["saved"]
            continue
        if not w["window"]:
            continue  # no request rows that old in the tail read
        if w["session"]:
            sess_pts = pts_by_sess.get(w["session"]) or []
            sess_ts = pts_ts_by_sess.get(w["session"]) or []
        elif len(pts_by_sess) <= 1:
            sess_pts = pts_all
            sess_ts = pts_all_ts
        else:
            sess_pts = pts_by_sess.get("") or []
            sess_ts = pts_ts_by_sess.get("") or []
        i = bisect.bisect_right(sess_ts, w["ts"])
        if not (0 < i < len(sess_pts)):
            continue
        before, after = sess_pts[i - 1], sess_pts[i]
        if after[0] - w["ts"] > 600 or w["ts"] - before[0] > 3600:
            continue
        drop = before[1] - after[1]
        if drop <= 0:
            continue
        w["measured"] = drop
        w["tail"] = after[2]
        measured += drop
        est_measured += w["saved"]
    calibration = (measured / est_measured) if est_measured > 0 else 1.0
    out["calibration"] = round(calibration, 2)
    # Scale applied to an unmeasured wave's chars/4 estimate (0 = ignore it).
    fill = 0.0 if measured_only else calibration
    out["waves"] = sum(1 for w in wave_recs if w["window"])
    out["waves_measured"] = sum(1 for w in wave_recs if w["measured"] and w["window"])
    out["evicted_estimated"] = sum(w["saved"] for w in wave_recs if w["window"])
    out["evicted"] = int(sum(w["measured"] or w["saved"] * fill for w in wave_recs if w["window"]))
    out["headroom_tokens"] = int(sum(w["measured"] or w["saved"] * fill for w in wave_recs))
    denom = int(out["sent"]) + int(out["evicted"])
    out["share_pct"] = round(100.0 * int(out["evicted"]) / denom, 1) if denom else 0.0
    # Per-session time-aware counterfactual peak, resetting carried evictions on
    # harness compaction drops so independent sessions never stack on each other.
    peak = int(out["peak_prompt"])
    cf_peak = peak
    if pts_by_sess:
        single_sess = next(iter(pts_by_sess)) if len(pts_by_sess) == 1 else None
        all_sessions = set(pts_by_sess) | {w["session"] for w in wave_recs}
        for sess in all_sessions:
            sess_reqs = pts_by_sess.get(sess) or []
            sess_waves = sorted(
                (
                    w
                    for w in wave_recs
                    if w["session"] == sess or (sess == single_sess and w["session"] == "")
                ),
                key=lambda item: item["ts"],
            )
            cum = 0.0
            wi = 0
            prev_p = 0
            for ts_row, prompt, _cw in sess_reqs:
                step_evicted = 0.0
                while wi < len(sess_waves) and sess_waves[wi]["ts"] <= ts_row:
                    val = float(sess_waves[wi]["measured"] or sess_waves[wi]["saved"] * fill)
                    cum += val
                    step_evicted += val
                    wi += 1
                if (
                    step_evicted == 0.0
                    and prev_p > 0
                    and prompt > 0
                    and (prev_p - prompt) >= 4_000
                    and prompt <= prev_p * 0.65
                ):
                    cum = 0.0
                cf_peak = max(cf_peak, prompt + int(cum))
                if prompt > 0:
                    prev_p = prompt
    out["counterfactual_peak"] = int(cf_peak)
    out["headroom_pct"] = round(100.0 * (1.0 - peak / cf_peak), 1) if cf_peak > peak else 0.0
    billed_rates: dict[str, dict[str, float]] = {}
    out["price_basis"] = "list"
    if provider != "anthropic":
        # Pay-per-token lane: price from the rates the provider actually billed,
        # never from a table (the table only lists Anthropic models). Fitted per
        # model: one lane can mix models with different cache discounts, and a
        # single fit across them is refused (it cannot match either price list).
        from toolrecall.telemetry.lane_savings import fit_rates

        by_model: dict[str, list[tuple[int, int, int, float]]] = {}
        for m in meta:
            if m.get("cost", 0.0) > 0:
                by_model.setdefault(m["model"], []).append(
                    (m["p"], m["cr"], m.get("cp", 0), m["cost"])
                )
        for model_name, reqs in by_model.items():
            fit = fit_rates(reqs)
            if fit is not None:
                billed_rates[model_name] = {"write_1h": fit[0] * 1e6, "read": fit[1] * 1e6}
        if billed_rates:
            out["price_basis"] = "billed"
    usd, priced_turns = _list_price_savings(meta, wave_recs, fill, billed_rates)
    out["list_price_saved_usd"] = round(usd, 2) if usd is not None else None
    out["priced_turns"] = priced_turns
    out["sessions"] = len(out["sessions"])
    return out


def read_access_log_stubs(
    db_path: str | os.PathLike | None,
    *,
    since: float | None = None,
    categories: tuple[str, ...] = ("mcp_dedup", "mcp_delta", "incremental_reads"),
) -> list[tuple[float, int, str, str]]:
    """Return filtered ``(ts, tokens, category, path)`` stub rows from SQLite.

    Excludes ``source='shim'`` (when the column is present) and filters every
    path through ``provenance.classify(path) == CONTEXT``.
    """
    if not db_path:
        return []
    db_str = os.path.expanduser(str(db_path))
    if not os.path.isfile(db_str):
        return []
    cats = tuple(str(c) for c in categories if c)
    if not cats:
        return []
    placeholders = ",".join("?" for _ in cats)
    out: list[tuple[float, int, str, str]] = []
    try:
        con = sqlite3.connect(f"file:{db_str}?mode=ro", uri=True)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(access_log)")}
            clauses = [f"category IN ({placeholders})", "tokens > 0"]
            params: list = list(cats)
            if since is not None:
                clauses.append("cached_at >= ?")
                params.append(float(since))
            if "source" in cols:
                clauses.append("(source IS NULL OR source != 'shim')")
            sql = "SELECT cached_at, tokens, category, path FROM access_log WHERE " + " AND ".join(
                clauses
            )
            for ts, tok, cat, path in con.execute(sql, params):
                if provenance.classify(path or "") == provenance.CONTEXT:
                    out.append((float(ts or 0), int(tok or 0), str(cat or ""), str(path or "")))
        finally:
            con.close()
    except sqlite3.Error:
        return []
    out.sort(key=lambda item: item[0])
    return out


def summarize_mechanisms(
    days: float = 1.0,
    *,
    usage_csv: str | os.PathLike | None = None,
    decisions_path: str | os.PathLike | None = None,
    db_path: str | os.PathLike | None = None,
    rows: list[dict] | None = None,
    decisions: list[dict] | None = None,
    measured_only: bool = True,
) -> dict:
    """Shared per-mechanism summary across Working-Set, proxy dedup, agent stubs, and replays."""
    explicit_csv = usage_csv is not None
    csv_str = str(usage_csv) if usage_csv is not None else default_usage_csv()
    if decisions is not None:
        dec_items = decisions
    elif decisions_path is not None:
        dec_items = read_decisions(decisions_path)
    elif explicit_csv:
        dec_items = read_decisions(Path(csv_str).parent / "working_set_decisions.jsonl")
    else:
        dec_items = read_decisions(default_decisions_path())

    if db_path is not None:
        resolved_db: str | None = str(db_path)
    elif explicit_csv:
        cand = Path(csv_str).parent / "cache.db"
        resolved_db = str(cand) if cand.is_file() else None
    else:
        resolved_db = default_cache_db()

    cut = time.time() - days * 86400
    all_rows = rows if rows is not None else iter_usage_rows_tail(csv_str, days)
    in_win: list[dict] = []
    requests = 0
    sent_tokens = 0
    billed_usd = 0.0
    proxy_dedup_tokens = 0
    replay_hits = 0
    replay_tokens = 0
    for r in all_rows:
        try:
            ts = float(r.get("timestamp") or 0)
        except (TypeError, ValueError):
            continue
        if ts < cut:
            continue
        in_win.append(r)
        is_hit = (r.get("cache_status") or "").strip().upper() == "HIT"
        if is_hit:
            replay_hits += 1
            try:
                replay_tokens += int(float(r.get("prompt_tokens") or 0))
            except (TypeError, ValueError):
                pass
            continue
        requests += 1
        try:
            sent_tokens += int(float(r.get("prompt_tokens") or 0))
        except (TypeError, ValueError):
            pass
        try:
            proxy_dedup_tokens += int(float(r.get("dedup_tokens") or 0))
        except (TypeError, ValueError):
            pass
        try:
            billed_usd += float(r.get("cost_usd") or 0.0)
        except (TypeError, ValueError):
            pass

    ws_evicted = 0
    ws_est = 0
    ws_waves = 0
    ws_waves_measured = 0
    ws_usd_total = 0.0
    has_ws_usd = False
    hosts_by_prov: dict[str, list[str]] = {}
    for host, prov in PROVIDER_OF_HOST.items():
        hosts_by_prov.setdefault(prov, []).append(host)
    for prov, hosts in hosts_by_prov.items():
        lane = anthropic_lane(
            days,
            usage_csv=csv_str,
            decisions_path=decisions_path,
            measured_only=measured_only,
            hosts=tuple(hosts),
            provider=prov,
            rows=in_win,
            decisions=dec_items,
        )
        ws_evicted += int(lane.get("evicted") or 0)
        ws_est += int(lane.get("evicted_estimated") or 0)
        ws_waves += int(lane.get("waves") or 0)
        ws_waves_measured += int(lane.get("waves_measured") or 0)
        if lane.get("list_price_saved_usd") is not None:
            ws_usd_total += float(lane["list_price_saved_usd"])
            has_ws_usd = True

    stub_rows = read_access_log_stubs(resolved_db, since=cut)
    stub_total = sum(tok for _ts, tok, _cat, _p in stub_rows)
    mcp_dedup_tokens = sum(tok for _ts, tok, cat, _p in stub_rows if cat == "mcp_dedup")
    delta_inc_tokens = sum(
        tok for _ts, tok, cat, _p in stub_rows if cat in ("mcp_delta", "incremental_reads")
    )

    return {
        "window_days": days,
        "requests": requests,
        "sent_tokens": sent_tokens,
        "billed_usd": round(billed_usd, 6),
        "working_set": {
            "tokens": ws_evicted,
            "estimated_tokens": ws_est,
            "waves": ws_waves,
            "waves_measured": ws_waves_measured,
            "saved_usd": round(ws_usd_total, 2) if has_ws_usd else None,
        },
        "proxy_dedup": {
            "tokens": proxy_dedup_tokens,
        },
        "agent_stubs": {
            "tokens": stub_total,
            "events": len(stub_rows),
            "mcp_dedup_tokens": mcp_dedup_tokens,
            "delta_incremental_tokens": delta_inc_tokens,
        },
        "api_replay": {
            "hits": replay_hits,
            "tokens": replay_tokens,
        },
    }
