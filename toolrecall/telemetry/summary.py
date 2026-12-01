"""The plain-language 24h summary that ``toolrecall status`` and ``toolrecall top`` share.

One function builds the lines, so the two commands can never show different
numbers for the same question. Rules:

* **Measured numbers only.** Every token figure comes from the provider's own
  counts (``prompt_tokens`` either side of an eviction, billed cost, request
  counts) or from plain counters (cache hits). Nothing derived from the chars/4
  estimator appears here — those stay in ``toolrecall stats`` (JSON) for
  diagnostics.
* **One answer per question.** One "removed" figure, one "without ToolRecall"
  peak (the time-aware counterfactual), one money line that matches the plan.
* **Plain words.** No internal names (waves, lanes, calibration, eq-work).

Inputs are plain dicts so callers decide where the data comes from (daemon,
SQLite fallback, test fixtures); this module reads nothing itself.
"""

from __future__ import annotations


def human_tokens(n: float) -> str:
    """1234 -> '1.2K', 5_600_000 -> '5.6M'."""
    n = float(n or 0)
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return "%.1f%s" % (n / div, unit)
    return "%d" % n


def _row(label: str, text: str) -> str:
    return "    %-22s %s" % (label, text)


def _file_reads(stats: dict) -> str | None:
    c = (stats or {}).get("file_cache")
    if not isinstance(c, dict):
        return None
    hits, misses = int(c.get("hits") or 0), int(c.get("misses") or 0)
    total = hits + misses
    if not total:
        return None
    return "%s of %s answered from cache (%d%%)" % (
        f"{hits:,}",
        f"{total:,}",
        round(100.0 * hits / total),
    )


def summary_lines(
    stats: dict | None,
    claude: dict | None,
    paid: dict | None,
    daemon_live: bool,
) -> list[str]:
    """The 24h summary as printable lines (no trailing blank line).

    ``claude`` is :func:`toolrecall.telemetry.usage_lane.anthropic_lane` called
    with ``measured_only=True``; ``paid`` is the ``hermes`` entry of
    :func:`toolrecall.telemetry.lane_savings.lane_savings`; ``stats`` is the
    cache stats dict (``file_cache`` hits/misses).
    """
    claude = claude or {}
    paid = paid or {}
    out: list[str] = []

    if daemon_live:
        out.append("ToolRecall  ● running")
    else:
        out.append(
            "ToolRecall  ○ daemon not running — figures read from disk.  Start: toolrecall daemon"
        )
    out.append("")
    out.append("WHAT TOOLRECALL DID FOR YOU (last 24h)")

    # ── Claude Code (subscription) ─────────────────────────────────────────
    requests = int(claude.get("requests") or 0)
    if requests:
        out.append("  Claude Code — subscription, billed in quota, not dollars")
        removed = int(claude.get("evicted") or 0)
        measured = int(claude.get("waves_measured") or 0)
        if removed:
            out.append(
                _row(
                    "Removed from prompts",
                    "%s tokens, measured by Anthropic (%d clean-up%s)"
                    % (human_tokens(removed), measured, "" if measured == 1 else "s"),
                )
            )
            peak = int(claude.get("peak_prompt") or 0)
            cf = int(claude.get("counterfactual_peak") or 0)
            if cf > peak > 0:
                out.append(
                    _row(
                        "Deepest prompt",
                        "%s — would have been %s without ToolRecall (%.0f%% smaller)"
                        % (human_tokens(peak), human_tokens(cf), 100.0 * (1 - peak / cf)),
                    )
                )
            usd = claude.get("list_price_saved_usd")
            if usd is not None:
                usd = float(usd)
                if usd >= 0.005:
                    text = "$%.2f — what the removed tokens would cost on an API key" % usd
                elif usd > -0.005:
                    text = "about $0 so far — the saving and the cache rebuild cost cancel out"
                else:
                    # Measured net: rebuilding the prompt cache after a clean-up
                    # can cost more than the removed tokens saved — so far.
                    text = (
                        "-$%.2f net so far — rebuilding the prompt cache after a"
                        " clean-up cost more than it saved" % abs(usd)
                    )
                out.append(_row("Value at API prices", text))
        else:
            out.append(
                _row(
                    "Removed from prompts",
                    "nothing measured yet — sessions were short, or no clean-up was needed",
                )
            )
        sessions = int(claude.get("sessions") or 0)
        out.append(
            _row(
                "Traffic",
                "%s requests%s"
                % (f"{requests:,}", (" in %d sessions" % sessions) if sessions else ""),
            )
        )
    else:
        out.append("  Claude Code — no requests through the ToolRecall proxy")

    # ── Pay-per-token agents ───────────────────────────────────────────────
    if int(paid.get("requests") or 0):
        out.append("  Pay-per-token agents")
        out.append(
            _row(
                "Billed by provider",
                "$%.2f for %s requests — no measured saving to report"
                % (float(paid.get("billed") or 0.0), f"{int(paid['requests']):,}"),
            )
        )

    # ── Local cache ────────────────────────────────────────────────────────
    reads = _file_reads(stats or {})
    if reads:
        out.append("  Local cache")
        out.append(_row("File reads", reads))

    out.append("")
    out.append("  Savings grow with long sessions; short one-off runs can cost slightly more.")
    return out
