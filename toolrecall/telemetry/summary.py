"""The plain-language 24h summary that ``toolrecall status`` and ``toolrecall top`` share.

One function builds the lines, so the two commands can never show different
numbers for the same question. Rules:

* **Per agent, any provider.** One block per agent (Claude Code, Hermes,
  Antigravity, Codex, …) with the provider it talked to. Nothing is hard-wired to
  one vendor's name or plan.
* **Measured numbers only.** Every token figure comes from the provider's own
  counts (``prompt_tokens`` either side of an eviction, billed cost, request
  counts) or from plain counters (cache hits). Nothing derived from the chars/4
  estimator appears here — those stay in ``toolrecall stats`` (JSON).
* **Say what is not known.** A provider that reports no cost shows "no cost
  reported", not "free"; an agent with no proxy traffic says so.
* **Plain words.** No internal names (waves, lanes, calibration, eq-work).

Input is the list from :func:`toolrecall.telemetry.agent_activity.collect`; this
module reads nothing itself.
"""

from __future__ import annotations

import time

from toolrecall.telemetry.periods import PERIODS

SHIM_LABEL = "file-read shim (serves every agent)"


def human_tokens(n: float) -> str:
    """1234 -> '1.2K', 5_600_000 -> '5.6M'."""
    n = float(n or 0)
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return "%.1f%s" % (n / div, unit)
    return "%d" % n


def _fmt_ms(ms: float) -> str:
    """Format milliseconds compactly: <10ms -> 1 decimal, <1s -> int ms, >=1s -> seconds."""
    ms = float(ms or 0.0)
    if ms < 10.0:
        return f"{ms:.1f}ms"
    if ms < 1000.0:
        return f"{ms:.0f}ms"
    return f"{ms / 1000.0:.1f}s"


def _row(label: str, text: str) -> str:
    return "      %-22s %s" % (label, text)


def _reads_text(hits: int, misses: int) -> str | None:
    total = hits + misses
    if not total:
        return None
    return "%s of %s answered from cache (%d%%)" % (
        f"{hits:,}",
        f"{total:,}",
        round(100.0 * hits / total),
    )


def _traffic_text(p: dict) -> str:
    n = int(p["requests"])
    bits = ["%s request%s" % (f"{n:,}", "" if n == 1 else "s")]
    sessions = int(p.get("sessions") or 0)
    if sessions:
        bits[0] += " in %d session%s" % (sessions, "" if sessions == 1 else "s")
    billed = float(p.get("billed") or 0.0)
    bits.append("$%.2f billed by the provider" % billed if billed > 0 else "no cost reported")
    replayed = int(p.get("replayed") or 0)
    if replayed:
        bits.append("%s answered from cache without calling it" % f"{replayed:,}")
    return " · ".join(bits)


def _provider_lines(p: dict) -> list[str]:
    out = ["    %s — %s" % (p["label"], _traffic_text(p))]
    removed = int(p.get("removed") or 0)
    if removed:
        n = int(p.get("waves_measured") or 0)
        out.append(
            _row(
                "Removed from prompts",
                "%s tokens, measured by the provider (%d clean-up%s)"
                % (human_tokens(removed), n, "" if n == 1 else "s"),
            )
        )
        peak = int(p.get("peak_prompt") or 0)
        cf = int(p.get("counterfactual_peak") or 0)
        if cf > peak > 0:
            out.append(
                _row(
                    "Deepest prompt",
                    "%s — would have been %s without ToolRecall (%.0f%% smaller)"
                    % (human_tokens(peak), human_tokens(cf), 100.0 * (1 - peak / cf)),
                )
            )
        usd = p.get("list_price_saved_usd")
        if usd is not None:
            usd = float(usd)
            billed = p.get("price_basis") == "billed"
            if usd >= 0.005:
                text = "$%.2f — the removed tokens at %s" % (
                    usd,
                    "the rates the provider billed" if billed else "API list prices",
                )
            elif usd > -0.005:
                text = "about $0 so far — the saving and the cache rebuild cost cancel out"
            else:
                # Measured net: rebuilding the prompt cache after a clean-up can
                # cost more than the removed tokens saved — so far.
                text = (
                    "-$%.2f net so far — rebuilding the prompt cache after a"
                    " clean-up cost more than it saved" % abs(usd)
                )
            out.append(_row("Saved, net" if billed else "Value at API prices", text))
    elif p["provider"] in ("anthropic", "openai"):
        out.append(_row("Removed from prompts", "none measured in this window"))
    else:
        out.append(_row("Removed from prompts", "not measurable for this provider"))
    dedup_tok = int(p.get("dedup") or 0)
    if dedup_tok > 0:
        out.append(
            _row(
                "Repeated blocks skipped", "%s LLM tokens (inline dedup)" % human_tokens(dedup_tok)
            )
        )

    p50 = float(p.get("latency_p50_ms") or 0)
    if p50 > 0:
        p95_raw = p.get("latency_p95_ms")
        p95 = float(p95_raw) if p95_raw is not None and float(p95_raw) > 0 else p50
        parts = [f"median {_fmt_ms(p50)} · p95 {_fmt_ms(p95)}"]
        ttft = float(p.get("ttft_p50_ms") or 0)
        if ttft > 0:
            parts.append(f"first token {_fmt_ms(ttft)}")
        ovh = float(p.get("overhead_p50_ms") or 0)
        if ovh > 0:
            parts.append(f"proxy overhead {_fmt_ms(ovh)}")
        hit_p50 = float(p.get("hit_p50_ms") or 0)
        if hit_p50 > 0:
            parts.append(f"cache replay {_fmt_ms(hit_p50)}")
        out.append(_row("Response time", " · ".join(parts)))

    errs = int(p.get("upstream_errors") or 0)
    retries = int(p.get("upstream_retries") or 0)
    if errs > 0 or retries > 0:
        by_status = p.get("upstream_errors_by_status") or {}
        codes = ", ".join(
            f"{int(cnt)}× {code}"
            for code, cnt in sorted(by_status.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))[:3]
            if int(cnt) > 0
        )
        err_bits = []
        if errs > 0:
            err_bits.append(f"{errs:,} ({codes})" if codes else f"{errs:,}")
        if retries > 0:
            if errs == 0:
                err_bits.append(f"{retries:,} retried")
            else:
                err_bits.append(f"{retries:,} retr{'y' if retries == 1 else 'ies'}")
        out.append(_row("Upstream errors", " · ".join(err_bits)))

    return out


def _agent_lines(entry: dict) -> list[str]:
    name = entry["agent"]
    out = ["  " + (SHIM_LABEL if name == "stub" else name)]
    provs = entry.get("providers") or []
    for p in provs:
        out.extend(_provider_lines(p))
    if not provs and name != "stub":
        out.append("    no model traffic through the ToolRecall proxy")
    reads = entry.get("reads")
    text = _reads_text(reads["hits"], reads["misses"]) if reads else None
    if text:
        out.append(_row("Tool reads (local I/O)", text + "  [since stats reset]"))
    return out


def heading(period: str = "day", since_ts: float | None = None) -> str:
    """ "WHAT TOOLRECALL DID FOR YOU (last 7 days)"; total adds the first record's date."""
    p = PERIODS.get(period, PERIODS["day"])
    label = p.label
    if p.key == "total" and since_ts:
        label += ", since " + time.strftime("%Y-%m-%d", time.localtime(since_ts))
    return "WHAT TOOLRECALL DID FOR YOU (%s)" % label


def summary_lines(
    stats: dict | None,
    agents: list[dict] | None,
    daemon_live: bool,
    period: str = "day",
    since_ts: float | None = None,
    loading: bool = False,
    health: dict | None = None,
) -> list[str]:
    """The summary for ``period`` (day/week/month/total) as printable lines.

    ``agents`` is :func:`toolrecall.telemetry.agent_activity.collect` output for
    that window; ``stats`` is the cache stats dict (``file_cache`` hits/misses);
    ``since_ts`` is the oldest request in the window (shown for "total"); ``loading``
    says a long window is still being computed (the dashboard does that in the
    background), so an empty list means "not yet", not "no activity".
    No trailing blank line.
    """
    out: list[str] = []
    if daemon_live:
        out.append("ToolRecall  ● running")
    else:
        out.append(
            "ToolRecall  ○ daemon not running — figures read from disk.  Start: toolrecall daemon"
        )
    out.append("")
    out.append(heading(period, since_ts))
    if agents:
        for entry in agents:
            out.append("")
            out.extend(_agent_lines(entry))
    elif loading:
        out.append("")
        out.append(
            "  Loading %s … the first load of a long window takes a few seconds."
            % PERIODS[period].label
        )
    else:
        out.append("")
        if period == "day":
            out.append("  No agent activity in the last 24h. Try: toolrecall status --week")
        else:
            out.append("  No agent activity recorded in this period.")

    fc = (stats or {}).get("file_cache")
    if isinstance(fc, dict):
        text = _reads_text(int(fc.get("hits") or 0), int(fc.get("misses") or 0))
        if text:
            out.append("")
            out.append("  All agents, file reads (local I/O, since stats reset): " + text)

    if isinstance(health, dict):
        sec = health.get("security") or {}
        sec_in_window = int(sec.get("in_window") or 0) if isinstance(sec, dict) else 0
        mcp = health.get("mcp") or {}
        # Narrow once, explicitly: the previous one-line ternary kept None in the
        # inferred type, which made every later mcp_totals.get() a mypy error.
        mcp_totals: dict = {}
        if isinstance(mcp, dict):
            candidate = mcp.get("totals")
            mcp_totals = candidate if isinstance(candidate, dict) else mcp
        mcp_calls = int(mcp_totals.get("calls") or 0)
        mcp_restarts = int(mcp_totals.get("restarts") or 0)
        mcp_errors = int(mcp_totals.get("errors") or 0)

        if sec_in_window > 0 or mcp_calls > 0 or mcp_restarts > 0 or mcp_errors > 0:
            out.append("")
            if sec_in_window > 0:
                by_rule = sec.get("by_rule") or {}
                rules = ", ".join(
                    f"{rule}: {int(cnt)}"
                    for rule, cnt in sorted(
                        by_rule.items(), key=lambda kv: (-int(kv[1]), str(kv[0]))
                    )[:3]
                    if int(cnt) > 0
                )
                if rules:
                    out.append(f"  Security gate: {sec_in_window} blocked in window ({rules})")
                else:
                    out.append(f"  Security gate: {sec_in_window} blocked in window")
            if mcp_calls > 0 or mcp_restarts > 0 or mcp_errors > 0:
                avg_ms = float(mcp_totals.get("avg_ms") or 0.0)
                warm = int(mcp_totals.get("warm_reuses") or 0)
                cold = int(mcp_totals.get("cold_starts") or 0)
                calls_part = (
                    f"{mcp_calls:,} calls (avg {_fmt_ms(avg_ms)})"
                    if avg_ms > 0
                    else f"{mcp_calls:,} calls"
                )
                out.append(
                    f"  MCP servers: {calls_part} · {warm:,} warm / {cold:,} cold"
                    f" · {mcp_restarts} restarts · {mcp_errors} errors"
                )

    out.append("")
    out.append("  Savings grow with long sessions; short one-off runs can cost slightly more.")
    return out
