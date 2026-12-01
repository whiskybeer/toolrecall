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

SHIM_LABEL = "file-read shim (serves every agent)"


def human_tokens(n: float) -> str:
    """1234 -> '1.2K', 5_600_000 -> '5.6M'."""
    n = float(n or 0)
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return "%.1f%s" % (n / div, unit)
    return "%d" % n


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
    bits = ["%s requests" % f"{int(p['requests']):,}"]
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
            if usd >= 0.005:
                text = "$%.2f — the removed tokens at API list prices" % usd
            elif usd > -0.005:
                text = "about $0 so far — the saving and the cache rebuild cost cancel out"
            else:
                # Measured net: rebuilding the prompt cache after a clean-up can
                # cost more than the removed tokens saved — so far.
                text = (
                    "-$%.2f net so far — rebuilding the prompt cache after a"
                    " clean-up cost more than it saved" % abs(usd)
                )
            out.append(_row("Value at API prices", text))
    elif p["provider"] in ("anthropic", "openai"):
        out.append(_row("Removed from prompts", "none measured in this window"))
    else:
        out.append(_row("Removed from prompts", "not measurable for this provider"))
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
        out.append(_row("Tool reads", text + "  [since stats reset]"))
    return out


def summary_lines(
    stats: dict | None,
    agents: list[dict] | None,
    daemon_live: bool,
) -> list[str]:
    """The 24h summary as printable lines (no trailing blank line).

    ``agents`` is :func:`toolrecall.telemetry.agent_activity.collect` output;
    ``stats`` is the cache stats dict (``file_cache`` hits/misses).
    """
    out: list[str] = []
    if daemon_live:
        out.append("ToolRecall  ● running")
    else:
        out.append(
            "ToolRecall  ○ daemon not running — figures read from disk.  Start: toolrecall daemon"
        )
    out.append("")
    out.append("WHAT TOOLRECALL DID FOR YOU (last 24h)")
    if agents:
        for entry in agents:
            out.append("")
            out.extend(_agent_lines(entry))
    else:
        out.append("")
        out.append("  No agent activity recorded yet. Point an agent at ToolRecall to start.")

    fc = (stats or {}).get("file_cache")
    if isinstance(fc, dict):
        text = _reads_text(int(fc.get("hits") or 0), int(fc.get("misses") or 0))
        if text:
            out.append("")
            out.append("  All agents, file reads (since stats reset): " + text)

    out.append("")
    out.append("  Savings grow with long sessions; short one-off runs can cost slightly more.")
    return out
