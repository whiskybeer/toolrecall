"""CLI — reporting commands. All read-only except ``invalidate`` and
``reset-stats`` (which banks counters rather than deleting them).

Commands defined here:

- ``toolrecall status`` — show cache status via daemon or directly (always
  includes recent activity table)
- ``toolrecall stats`` — detailed statistics as JSON
- ``toolrecall agent`` — list known agents and show per-agent cache stats
- ``toolrecall trend`` — daily hit-rate trend + worst miss classes (self-serve
  verification)
- ``toolrecall invalidate`` — clear the cache — whole cache, one MCP server, or
  one site
- ``toolrecall reset-stats`` — reset the statistics window, moving counters and
  the trend window into lifetime totals
- ``toolrecall tool-usage`` — which agent-facing ToolRecall tools are actually
  called, and how often
- ``toolrecall dedup-stats`` — which tools' outputs the request dedup actually
  stubbed, and how much
- ``toolrecall context`` — Context Tracker inspection (``status``, ``stale``)
- ``toolrecall failures`` — inspect and resolve normalized recurring failure
  signatures

Flags and output: ``docs/CLI.md``.
"""

import logging
import os
import sys

logger = logging.getLogger("toolrecall.cli")


def cmd_status():
    """Show cache status via daemon or directly (always includes recent activity table)."""
    from toolrecall.cache import get_stats

    stats = get_stats()
    print("=" * 50)
    print("  ToolRecall Cache Status")
    print("=" * 50)
    for k, v in stats.items():
        if k == "recent":
            continue
        if k == "access_log" and isinstance(v, dict):
            # Window coverage, not a cache category: a reader must be able to see
            # when per-day numbers stop being measurable (a pruned window turns
            # into "unmeasurable", never a false 0).
            from datetime import datetime, timezone

            def _fmt(ts):
                return (
                    datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                    if ts
                    else "-"
                )

            print(
                f"  access_log window: {v.get('rows', 0):,} rows"
                f" ({_fmt(v.get('window_start_ts'))} → {_fmt(v.get('window_end_ts'))} UTC,"
                f" keep {v.get('keep', 0):,})"
            )
            print(
                f"    money tier: {v.get('money_rows', 0):,} rows from"
                f" {_fmt(v.get('money_window_start_ts'))} UTC"
                f" (keep {v.get('money_keep_days', 0):g}d),"
                f" banked days: {v.get('banked_days', 0)}"
            )
            continue
        if isinstance(v, dict) and "hits" in v:
            saved = v.get("tokens_served_from_cache", v.get("tokens_not_read_from_disk", 0))
            adjusted = v.get(
                "tokens_served_from_cache_adjusted",
                v.get("tokens_not_read_from_disk_adjusted", 0),
            )
            read = v.get("tokens_served_from_disk", v.get("tokens_read_from_disk", 0))
            context = v.get("tokens_not_sent_to_llm", v.get("tokens_saved_to_llm", 0))
            content_tokens = v.get("cached_content_tokens", 0)
            saved_str = f", tokens_served_from_cache={saved:,}" if saved else ""
            adjusted_str = f", adjusted={adjusted:,}" if adjusted and adjusted != saved else ""
            read_str = f", tokens_served_from_disk={read:,}" if read else ""
            # 2026-09-19 rename: this column is the CONTEXT-tier ESTIMATE
            # (per-HIT counter); the MEASURED not-sent tier lives in
            # tokens_not_sent_measured (mcp_dedup). The old human label
            # ("tokens_not_sent_to_llm=") collided with the measured tier's
            # name and read as billed-truth.
            context_str = f", context_estimate={context:,}" if context else ""
            content_str = f", cached_content_tokens={content_tokens:,}" if content_tokens else ""
            # A banked total means the GC reset this row at some point; without
            # showing the lifetime sum, housekeeping would look like "nothing
            # ever happened here" (which is exactly how a 2.02 B io total
            # disappeared unnoticed).
            banked = v.get("banked_io_tokens_saved") or 0
            lifetime_str = (
                f", lifetime_io_saved={v.get('lifetime_io_tokens_saved', 0):,}"
                f" (+{banked:,} banked, {v.get('bank_count', 0)}x)"
                if banked
                else ""
            )
            print(
                f"  {k}: {v['hits']} hits, {v['misses']} misses, "
                f"hit_rate={v['hit_rate']}{read_str}{saved_str}{adjusted_str}"
                f"{context_str}{content_str}{lifetime_str}"
            )
        else:
            print(f"  {k}: {v}")

    # ─── Per-Agent Summary ──────────────────
    try:
        from toolrecall.cache import get_agent_stats

        agent_rows = get_agent_stats()
        if agent_rows:
            print()
            print("  ── Active Agents ──")
            agents = sorted(set(r["agent_id"] for r in agent_rows))
            for aid in agents:
                rows = [r for r in agent_rows if r["agent_id"] == aid]
                a_hits = sum(r["hits"] for r in rows)
                a_misses = sum(r["misses"] for r in rows)
                a_saved = sum(r["tokens_saved"] for r in rows)
                total_a = a_hits + a_misses
                rate_str = f"{a_hits / total_a * 100:.0f}%" if total_a > 0 else "0%"
                saved_str = f", tokens_saved={a_saved:,}" if a_saved else ""
                print(
                    f"  agent {aid}: {a_hits} hits, {a_misses} misses ({rate_str} hit rate){saved_str}"
                )
    except Exception:
        pass

    # ─── Anthropic lane (live proxy accounting) ──────────────
    try:
        from toolrecall.telemetry.usage_lane import anthropic_lane

        lane = anthropic_lane(1.0)
        print()
        if int(lane["requests"]) or int(lane["waves"]):
            lane_agents = (
                ", ".join(f"{a}={n}" for a, n in sorted(lane["agents"].items())[:3]) or "-"
            )
            lane_models = (
                ", ".join(f"{m}={n}" for m, n in sorted(lane["models"].items())[:3]) or "-"
            )
            print("  ── Anthropic lane (24h) ──")
            print(
                f"  sent={int(lane['sent']):,} tok"
                f" (cache_read={int(lane['cache_read']):,}, cache_write={int(lane['cache_write']):,},"
                f" completion={int(lane['completion']):,})"
            )
            _lp = lane.get("list_price_saved_usd")
            _lp_s = f"${float(_lp):.2f} (not billed)" if _lp is not None else "n/a"
            print(
                f"  kept_off_wire={int(lane['evicted']):,} tok measured"
                f" (est {int(lane.get('evicted_estimated', 0)):,}"
                f" ×{float(lane.get('calibration', 1.0)):.2f})"
                f", headroom={float(lane.get('headroom_pct', 0.0)):.1f}%"
                f" (peak {int(lane.get('peak_prompt', 0)):,} vs counterfactual"
                f" {int(lane.get('counterfactual_peak', 0)):,})"
                f", list-price value={_lp_s}"
                f", requests={int(lane['requests'])}, waves={int(lane['waves'])}"
                f" ({int(lane.get('waves_measured', 0))} measured),"
                f" sessions={int(lane['sessions'])}, unattributed_rows={int(lane['unattributed'])}"
                f", replays={int(lane.get('replays', 0))}"
                f" ({int(lane.get('replay_tokens', 0)):,} tok never reached the provider)"
            )
            print(f"  agents: {lane_agents} | models: {lane_models}")
            try:
                from toolrecall.telemetry.lane_savings import lane_savings

                paid = lane_savings(1.0, include_claude=False).get("hermes") or {}
            except Exception:
                paid = {}
            if paid.get("requests") and paid.get("avoided_usd") is not None:
                print("  ── Paid lane (24h) ──")
                print(
                    f"  avoided=${float(paid['avoided_usd']):.4f}"
                    f" ({float(paid.get('share_pct') or 0.0):.1f}% of its bill),"
                    f" eq-work={int(paid.get('equal') or 0):,} tok,"
                    f" rate={paid.get('rate_source')},"
                    f" requests={int(paid['requests'])}, sent={int(paid.get('sent') or 0):,} tok"
                    + (f", over_window={int(paid['capacity'])}" if paid.get("capacity") else "")
                )
        else:
            print("  ── Anthropic lane (24h): no traffic through the proxy ──")
    except Exception:
        pass

    # Recent activity
    recent = stats.get("recent", [])
    if recent:
        print()
        print("  ── Last 20 accesses ──")
        print(f"  {'ago':>8} {'type':<12} {'tokens':>8} {'cached_at':<26} {'path'}")
        print(f"  {'─' * 8} {'─' * 12} {'─' * 8} {'─' * 26} {'─' * 40}")
        for r in recent:
            icon = "✅" if r["hit"] else "⬇️"
            p = r.get("path", r["category"])
            if len(p) > 40:
                p = "..." + p[-37:]
            tokens_str = f"{r['tokens']:,}" if r.get("tokens", 0) else "-"
            ca = r.get("cached_at", "")[11:19]  # HH:MM:SS from ISO
            print(f"  {r['since_status']:>8} {icon} {tokens_str:>8} {ca:<26} {p}")

    # ─── Terminal cache info ─────────────────
    print()
    print("  Terminal cache (read-only commands):")
    print("    System: hostname(3600s), whoami(3600s), pwd(3600s), uptime(300s), uname(3600s)")
    print("    Files:  ls(60s), cat(30s), head(30s), tail(30s), wc(30s)")
    print("    Search: grep(60s), rg(60s), find(60s), fd(60s)")
    print("    Git:    status(30s), diff(30s), log(30s), branch(300s), stash(300s)")
    print("    Env:    which(3600s), python3 --version(3600s), pip list(600s)")
    print()
    print("  ⚠️  Only read-only commands are cached. Dangerous")
    print("     commands (rm, sudo, git push, kill) are NEVER cached.")
    print()


def _context_flow_snapshot() -> dict:
    """Live context-tracker state for reporters (armed flag + banked ledger).

    Fetched from the daemon over IPC so every reporter (CLI JSON, cron
    script, dashboards) sees the same state the TUI shows, including the
    ``armed`` flag that the bare ``context_estimate`` counter cannot
    convey. Fail-soft: any error degrades to ``{"available": False,
    "reason": ...}`` — a reporter must print WHY state is missing instead
    of implying a dead flow (2026-09-15 cron misread: an armed flow with
    593k banked tokens was reported as inactive because the armed flag
    was invisible in the stats JSON).

    Two tiers, both correct, never merge:
      - cache tier (``context_estimate`` / stats key
        ``tokens_not_sent_to_llm``): per agent-tool HIT. ESTIMATE tier —
        the measured not-sent tier is ``tokens_not_sent_measured``.
      - tracker ledger (``banked_tokens``): per file, once per checkpoint
        epoch (banked-once). Smaller by design.
    """
    out: dict = {
        "available": False,
        "reason": "",
        "armed": False,
        "checkpoint": 0,
        "banked_tokens": 0,
        "read_paths": 0,
        "clean": 0,
        "dirty": 0,
    }
    try:
        from toolrecall.transport import DEFAULT_PATH, TransportClient

        resp = TransportClient(DEFAULT_PATH).send({"cmd": "context_get_stats"}, timeout=5.0)
        if isinstance(resp, dict) and "agent_armed" in resp:
            out.update(
                {
                    "available": True,
                    "armed": bool(resp.get("agent_armed")),
                    "checkpoint": int(resp.get("checkpoint", 0)),
                    "banked_tokens": int(resp.get("ctx_dropped_tokens_total", 0)),
                    "read_paths": int(resp.get("total_read", 0)),
                    "clean": int(resp.get("total_clean", 0)),
                    "dirty": int(resp.get("total_dirty", 0)),
                }
            )
            return out
        out["reason"] = f"unexpected response: {str(resp)[:120]}"
    except Exception as e:  # noqa: BLE001 — reporter state is best-effort
        out["reason"] = str(e)[:120]
    return out


def cmd_stats():
    """Detailed statistics as JSON.

    Flags:
      --by-agent         Show per-agent breakdown from agent_cache_stats
      --agent-id <id>    Show stats for a specific agent only
    """
    if "--by-agent" in sys.argv or "--agent-id" in sys.argv:
        from toolrecall.cache import get_agent_stats

        agent_filter = None
        if "--agent-id" in sys.argv:
            idx = sys.argv.index("--agent-id")
            if idx + 1 < len(sys.argv):
                agent_filter = sys.argv[idx + 1]
        stats = get_agent_stats(agent_id=agent_filter)
        if not stats:
            print("No per-agent stats recorded. Set TOOLRECALL_AGENT_ID to enable tracking.")
            return
        print("Per-Agent Cache Stats")
        print("=" * 50)
        for row in stats:
            print(
                f"{row['agent_id']:<20} {row['category']:<20} "
                f"hits={row['hits']:<5} misses={row['misses']:<5} "
                f"tokens_saved={row['tokens_saved']}"
            )
        return

    from toolrecall.cache import get_stats
    import json as _json

    report = get_stats()
    # Context-flow verdict for reporters: armed/checkpoint/banked state
    # from the live tracker. Absent this, a bare 0-vs-nonzero counter has
    # been misread as "flow inactive" by downstream summarizers.
    report["context_flow"] = _context_flow_snapshot()
    # Read-path circuit-breaker cost: how often the shim paid its short socket
    # budget and served from disk instead. The daemon was the unresponsive
    # party, so this counter lives client-side (append log), not in the DB.
    from toolrecall.shim_timeouts import summary as _shim_timeouts_summary
    from toolrecall.trend import non_replayable_summary, summarize_prefix_busts

    report["shim_timeouts"] = _shim_timeouts_summary()
    report["prefix_busts"] = summarize_prefix_busts()
    report["non_replayable"] = non_replayable_summary()
    print(_json.dumps(report, indent=2, default=str))


_AGENT_COUNTERS = (
    "hits",
    "misses",
    "tokens_saved",
    "tokens_read_from_disk",
    "context_tokens_saved",
)


def _agent_totals(rows: list[dict]) -> dict:
    """Sum the per-category counters of agent_cache_stats rows."""
    return {k: sum(r.get(k) or 0 for r in rows) for k in _AGENT_COUNTERS}


def cmd_agent():
    """List known agents and show per-agent cache stats.

    Subcommands:
      ls [--json]          List all agents with recorded stats
      show <id> [--json]   Show stats for a specific agent
      prune <id>           Delete stats for a specific agent

    Examples:
      toolrecall agent ls
      toolrecall agent ls --json
      toolrecall agent show hermes --json
      toolrecall agent prune obsolete-agent
    """
    import json as _json

    from toolrecall.cache import get_agent_stats

    raw = sys.argv[2:]
    as_json = "--json" in raw
    args = [a for a in raw if a != "--json"]
    if not args or args[0] in ("--help", "-h"):
        print("Usage: toolrecall agent <subcommand> [--json]")
        print()
        print("Subcommands:")
        print("  ls              List all agents with cache stats")
        print("  show <id>       Show detailed stats for one agent")
        print("  prune <id>      Delete an agent's stats rows")
        print()
        print("Options:")
        print("  --json          Machine-readable output (ls: array, show: object)")
        print()
        print("Examples:")
        print("  toolrecall agent ls")
        print("  toolrecall agent show hermes --json")
        return

    sub = args[0]

    if sub == "ls":
        stats = get_agent_stats()
        agents = sorted(set(r["agent_id"] for r in stats))
        if as_json:
            out = []
            for agent_id in agents:
                agent_rows = [r for r in stats if r["agent_id"] == agent_id]
                out.append(
                    {
                        "agent_id": agent_id,
                        **_agent_totals(agent_rows),
                        "categories": len(agent_rows),
                        "updated_at": max((r.get("updated_at") or 0) for r in agent_rows),
                    }
                )
            print(_json.dumps(out, indent=2))
            return
        if not stats:
            print("No per-agent stats recorded. Set TOOLRECALL_AGENT_ID to enable tracking.")
            return
        print("Known Agents")
        print("=" * 40)
        for agent_id in agents:
            t = _agent_totals([r for r in stats if r["agent_id"] == agent_id])
            print(
                f"  {agent_id:<20}  hits={t['hits']}  misses={t['misses']}  "
                f"tokens_saved={t['tokens_saved']}  tokens_read={t['tokens_read_from_disk']}"
            )

    elif sub == "show":
        if len(args) < 2:
            print("Usage: toolrecall agent show <agent-id> [--json]")
            return
        agent_id = args[1]
        stats = get_agent_stats(agent_id=agent_id)
        if as_json:
            # Unknown agent → empty categories + zero totals, so dashboards
            # always get the same object shape.
            payload = {
                "agent_id": agent_id,
                "categories": [
                    {
                        "category": r["category"],
                        **{k: r.get(k) or 0 for k in _AGENT_COUNTERS},
                        "updated_at": r.get("updated_at") or 0,
                    }
                    for r in stats
                ],
                "totals": _agent_totals(stats),
            }
            print(_json.dumps(payload, indent=2))
            return
        if not stats:
            print(f"No stats recorded for agent '{agent_id}'.")
            return
        print(f"Agent: {agent_id}")
        print("=" * 50)
        for row in stats:
            print(
                f"  {row['category']:<20}  hits={row['hits']:<5}  misses={row['misses']:<5}  "
                f"tokens_saved={row['tokens_saved']:<6}  tokens_read={row['tokens_read_from_disk']:<6}  "
                f"context_tokens_saved={row['context_tokens_saved']}"
            )
        t = _agent_totals(stats)
        print("=" * 50)
        print(
            f"  TOTAL{'':<16}  hits={t['hits']:<5}  misses={t['misses']:<5}  "
            f"tokens_saved={t['tokens_saved']:<6}  tokens_read={t['tokens_read_from_disk']:<6}  "
            f"context_tokens_saved={t['context_tokens_saved']}"
        )

    elif sub == "prune":
        if len(args) < 2:
            print("Usage: toolrecall agent prune <agent-id>")
            return
        agent_id = args[1]
        try:
            from toolrecall._db import _db

            with _db() as conn:
                conn.execute("DELETE FROM agent_cache_stats WHERE agent_id = ?", (agent_id,))
                conn.execute(
                    "UPDATE access_log SET agent_id = NULL WHERE agent_id = ?", (agent_id,)
                )
            print(f"Deleted stats for agent '{agent_id}'.")
        except Exception as e:
            print(f"Failed to prune stats: {e}")

    else:
        print(f"Unknown subcommand: {sub}")
        print("Available: ls, show, prune")


def cmd_trend():
    """Daily hit-rate trend + worst miss classes (self-serve verification)."""
    args_rest = sys.argv[2:]
    if "--help" in args_rest or "-h" in args_rest:
        print("Usage: toolrecall trend [--days N] [--json]")
        print()
        print("Daily hit-rate trend + worst miss-heavy path classes, computed")
        print("from the access_log rolling window. Self-serve verification of")
        print("how well the cache serves YOUR workload (see README §Verifying).")
        print()
        print("Options:")
        print("  --days N    Window in days (default 7)")
        print("  --json      Machine-readable: {trend, miss_classes, coverage}")
        print()
        print("Daemon-independent: opens the cache DB read-only (WAL-safe).")
        return
    days = 7
    as_json = False
    for arg in args_rest:
        if arg == "--json":
            as_json = True
        elif arg == "--days":
            continue
        elif arg.isdigit() and "--days" in sys.argv:
            days = int(arg)
        elif arg.startswith("--days="):
            raw = arg.split("=", 1)[1]
            if raw.isdigit():
                days = int(raw)
    from toolrecall.trend import trend_report

    try:
        print(trend_report(days=days, as_json=as_json))
    except BrokenPipeError:
        # Piped into a pager/editor that closed early (e.g. `| less`, `q`).
        # Python's shutdown flush would print a spurious traceback — exit
        # cleanly the way well-behaved CLI filters do.
        try:
            sys.stdout.close()
        except BrokenPipeError:
            pass
        os._exit(0)


def _cli_arg_value(flag: str) -> str | None:
    """Value of ``--flag value`` from sys.argv (None when absent or bare)."""
    argv = sys.argv
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None


def cmd_invalidate():
    """Clear cache — whole cache, one MCP server, or one site.

    toolrecall invalidate                  # agent caches (api_cache untouched)
    toolrecall invalidate --server fetch   # one MCP server's cached responses
    toolrecall invalidate --url example.com --server fetch
                                           # rows whose arguments contain the substring
    toolrecall invalidate --scope api      # explicit opt-in: ALSO wipe api_cache
    """
    server_flag = _cli_arg_value("--server")
    url_flag = _cli_arg_value("--url")
    scope_flag = _cli_arg_value("--scope")

    if url_flag:
        from toolrecall.cache import invalidate_mcp_url

        server = server_flag or "fetch"
        tool = "fetch_url" if server == "fetch" else "fetch"
        n = invalidate_mcp_url(server, tool, url_flag)
        print(f"Invalidated {n} cached response(s) for '{url_flag}' ({server}).")
        return

    if server_flag:
        from toolrecall.cache import invalidate_mcp_server

        invalidate_mcp_server(server_flag)
        print(f"Invalidated all cached responses for MCP server '{server_flag}'.")
        return

    try:
        from toolrecall.client import cache_invalidate

        print(cache_invalidate(scope=scope_flag or "agent"))
    except Exception:
        from toolrecall.cache import invalidate_all

        invalidate_all()
        print("ToolRecall cache cleared (direct).")


def cmd_reset_stats():
    """Reset the statistics window, moving counters and the trend window into lifetime totals."""
    if "--help" in sys.argv or "-h" in sys.argv:
        print("Usage: toolrecall reset-stats [--yes]")
        print()
        print("Reset the statistics window. Counters and the access_log window are")
        print("moved into banked lifetime totals — nothing is deleted.")
        print("Cache entries are preserved (use `toolrecall invalidate` to clear those).")
        print("Useful before benchmark runs so numbers reflect only that run.")
        print()
        print("Options:")
        print("  --yes     Skip the confirmation prompt (also: TOOLRECALL_NONINTERACTIVE)")
        return
    from toolrecall.cache import reset_stats

    # Changes every reported number, so confirm interactively. Not destructive
    # any more (the stats are banked, not wiped), but an unexplained sudden
    # zero in a benchmark reading is still worth a yes.
    # --yes / TOOLRECALL_NONINTERACTIVE bypass for scripts.
    if "--yes" not in sys.argv and "TOOLRECALL_NONINTERACTIVE" not in os.environ:
        try:
            resp = input(
                "Reset the stats window (counters move to banked lifetime totals,"
                " trend window is compacted)? [y/N] "
            )
        except (EOFError, OSError, KeyboardInterrupt):
            # OSError = non-tty stdin (captured/closed); treat as "no answer"
            # and keep the counters rather than crashing the command.
            print("\naborted")
            return
        if resp.strip().lower() not in ("y", "yes"):
            print("aborted — counters untouched")
            return
    reset_stats()
    print(
        "Statistics window reset. Totals kept as banked lifetime values"
        " (`toolrecall stats` lifetime_*), trend history preserved. Cache entries untouched."
    )


def cmd_tool_usage():
    """Which agent-facing ToolRecall tools are actually called, and how often.

    Exists because ToolRecall could not previously answer that about itself:
    `docs_search` and `docs_get_page` had been advertised for months and had
    never been called once (measured 2026-09-30 via the Hermes agent log and the
    session transcripts) while nothing in the product showed it.
    """
    import time as _time

    from toolrecall.cache import TOOL_USAGE_TRACKED, tool_usage_counts

    rows = tool_usage_counts()
    if not rows:
        print("No agent-facing tool calls recorded yet.")
        print()
        print("  counted:     " + ", ".join(sorted(TOOL_USAGE_TRACKED)))
        print("  not counted: file/shim commands (different question, far higher volume)")
        print()
        print("  An empty table means none of the counted tools ran since the counter")
        print("  exists — it is NOT proof that agents do not use ToolRecall.")
        return
    print(f"{'tool':22} {'calls':>8} {'errors':>7}  last call")
    for row in rows:
        last = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(row["last_at"] or 0))
        print(f"{row['tool']:22} {row['calls']:>8} {row['errors']:>7}  {last}")
    print()
    print("  Counted tools only: knowledge base, MCP surface, cache_status.")


def cmd_dedup_stats():
    """Which tools' outputs the request dedup actually stubbed, and how much.

    The usage CSV carries one dedup_tokens figure per request; this is the
    per-tool breakdown (same chars//4 estimator, so the sums reconcile).

    Flags:
      --by-agent         Split by calling agent (a shared daemon serves several)
      --agent-id <id>    Only this agent's stubs
    """
    import time as _time

    from toolrecall import dedup_stats

    agent_filter = _cli_arg_value("--agent-id")
    by_agent = "--by-agent" in sys.argv or agent_filter is not None

    if by_agent:
        _print_dedup_by_agent(_time, dedup_stats, agent_filter)
        return

    rows = dedup_stats.per_tool()
    if not rows:
        _print_no_dedup_yet()
        return
    total = sum(r["tokens_saved"] for r in rows) or 1
    print(f"{'tool':24} {'stubs':>7} {'tokens saved':>13} {'share':>7} {'requests':>9}  last")
    for r in rows:
        last = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(r["last_at"] or 0))
        print(
            f"{r['tool'][:24]:24} {r['blocks']:>7} {r['tokens_saved']:>13,} "
            f"{100 * r['tokens_saved'] / total:>6.1f}% {r['requests']:>9}  {last}"
        )
    print()
    # A merged row is only honest if the reader knows it is merged: on a shared
    # daemon two agents stubbing the same tool land in one line here. Point at
    # the attributable view instead of silently averaging them.
    contributors = [a for a in dedup_stats.agents() if a["tokens_saved"]]
    if len(contributors) > 1:
        parts = " · ".join(
            f"{a['agent_id'] or '(unknown)'} {a['tokens_saved']:,}" for a in contributors[:4]
        )
        print(f"  merged across {len(contributors)} agents: {parts}")
        print("  run `toolrecall dedup-stats --by-agent` to attribute it")
        print()
    print("  tokens = chars // 4, the same estimator as dedup_tokens in proxy_usage.csv")


def _print_no_dedup_yet() -> None:
    print("No request-dedup stubs recorded yet.")
    print()
    print("  Dedup only fires when a request contains the SAME large block twice")
    print("  (>= 800 chars, byte-identical). Measured 2026-10-01 over 385 sessions:")
    print("  that is rare — about 1 % of large tool outputs, 43 % for skills_list.")
    print("  An empty table is NOT proof that dedup is broken.")


def _print_dedup_by_agent(_time, dedup_stats, agent_filter):
    """Attributable view: per-agent totals, then that agent's tools beneath."""
    rows = dedup_stats.per_agent(agent_id=agent_filter)
    if not rows:
        if agent_filter:
            print(f"No request-dedup stubs recorded for agent {agent_filter!r}.")
        else:
            _print_no_dedup_yet()
        return

    by_agent: dict = {}
    for r in rows:
        by_agent.setdefault(r["agent_id"], []).append(r)
    total = sum(r["tokens_saved"] for r in rows) or 1

    label = " (filtered)" if agent_filter else ""
    print(f"Per-agent request-dedup stubs{label}")
    print(f"{'agent':30} {'stubs':>7} {'tokens saved':>13} {'share':>7}  last")
    for who, items in sorted(
        by_agent.items(), key=lambda kv: -sum(r["tokens_saved"] for r in kv[1])
    ):
        saved = sum(r["tokens_saved"] for r in items)
        blocks = sum(r["blocks"] for r in items)
        last = max((r["last_at"] or 0) for r in items)
        name = who or "(unattributed)"
        print(
            f"{name[:30]:30} {blocks:>7} {saved:>13,} "
            f"{100 * saved / total:>6.1f}%  {_time.strftime('%Y-%m-%d %H:%M', _time.localtime(last))}"
        )
        for r in items:
            print(f"    {r['tool'][:26]:26} {r['blocks']:>7} {r['tokens_saved']:>13,}")
    print()
    if any(not r["agent_id"] for r in rows):
        print("  (unattributed) = caller sent no X-ToolRecall-Agent header and no")
        print("  TOOLRECALL_AGENT_ID. Legacy rows are kept here rather than credited")
        print("  to whichever agent happened to be running at migration time.")
        print()
    print("  tokens = chars // 4, the same estimator as dedup_tokens in proxy_usage.csv")


def cmd_context():
    """Context tracker inspection: `toolrecall context <status|stale>`.

    Local-only: talks to the daemon over the UDS. No network, no deps.
    """
    import json as _json
    from toolrecall import client

    args = sys.argv[2:]
    sub = args[0] if args else ""

    if sub in ("", "--help", "-h", "help"):
        print("Usage: toolrecall context <command>")
        print("")
        print("Commands:")
        print("  status              Checkpoint, dirty/clean/stale counts")
        print("  stale               Files read then overwritten (stale in context)")
        print("  compacted           Report a harness transcript compaction (call from a hook)")
        print("  manifest            Show metadata manifest from last compaction")
        print("  cost                Show wire-verified context cost ranking")
        print("")
        print("Options for 'stale':")
        print("  --format json|table   Output format (default: table)")
        print("  --quiet, -q           Bare paths, one per line (pipeable)")
        print("")
        print("Exit codes: 0 = nothing stale, 1 = stale files found, 2 = daemon error")
        return

    def _call(fn):
        try:
            resp = fn()
        except Exception as e:
            print(f"  \u26a0\ufe0f  Could not reach daemon: {e}", file=sys.stderr)
            sys.exit(2)
        if isinstance(resp, dict) and resp.get("error"):
            print(f"  \u26a0\ufe0f  {resp['error']}", file=sys.stderr)
            sys.exit(2)
        return resp

    if sub == "compacted":
        resp = _call(client.context_compacted)
        print(
            f"  recorded transcript compaction (epoch {resp.get('compaction_epoch', '?')}); "
            "bridges re-send full content on their next read"
        )
        return

    if sub == "status":
        stats = _call(client.context_get_stats)
        stale = _call(client.context_get_stale)
        print("=" * 50)
        print("  Context Tracker")
        print("=" * 50)
        print(f"  checkpoint:          {stats.get('checkpoint', 0)}")
        print(f"  files read:          {stats.get('total_read', 0)}")
        print(f"  dirty (written):     {stats.get('total_dirty', 0)}")
        print(f"  clean (droppable):   {stats.get('total_clean', 0)}")
        print(f"  stale (WRONG):       {stale.get('total_stale', 0)}")
        print(f"  reclaimable:         {stale.get('est_reclaimable_tokens', 0):,} tokens")
        print(f"  dropped (cumulative):{stats.get('ctx_dropped_tokens_total', 0):,} tokens")
        return

    if sub == "stale":
        fmt = "table"
        if "--format" in args:
            i = args.index("--format")
            if i + 1 < len(args):
                fmt = args[i + 1]
        if "--quiet" in args or "-q" in args:
            fmt = "quiet"

        data = _call(client.context_get_stale)
        stale = data.get("stale", [])

        if fmt == "json":
            print(_json.dumps(data, indent=2))
        elif fmt == "quiet":
            for e in stale:
                print(e["path"])
        elif not stale:
            print("  \u2705 No stale files \u2014 every file you read is current on disk.")
        else:
            total = data.get("est_reclaimable_tokens", 0)
            print(f"  {len(stale)} stale file(s), ~{total:,} reclaimable tokens:")
            print("")
            for n, e in enumerate(stale, 1):
                print(f"  {n:>3}. {e['path']}")
                print(
                    f"       read at op {e['read_seq']}, overwritten at op "
                    f"{e['write_seq']} \u2014 ~{e['est_tokens']:,} tok"
                )
            print("")
            print("  These copies in your context are out of date. Evict or re-read.")

        sys.exit(1 if stale else 0)

    if sub == "recall":
        rsub = args[1] if len(args) > 1 else ""
        if rsub in ("", "--help", "-h", "help"):
            print("Usage: toolrecall context recall <command>")
            print("")
            print("Commands:")
            print("  store <fingerprint> [content_type]   Persist stdin content, print node_id")
            print("  get   <node_id>                      Restore a stored block")
            print(
                "  status                               Count + tokens in recall cache (if enabled)"
            )
            print("")
            print("Options for 'store':")
            print("  --reproducible    Mark block as deterministically re-fetchable")
            print('  --summary "..."    Optional short semantic pointer')
            print("Options for 'get':")
            print("  --json            Print the full entry as JSON")
            return

        if rsub == "store":
            if len(args) < 3:
                print(
                    "Usage: toolrecall context recall store <fingerprint> [content_type]",
                    file=sys.stderr,
                )
                sys.exit(2)
            fingerprint = args[2]
            content_type = args[3] if len(args) > 3 else "other"
            reproducible = "--reproducible" in args
            summary = ""
            if "--summary" in args:
                i = args.index("--summary")
                if i + 1 < len(args):
                    summary = args[i + 1]
            content = sys.stdin.read()
            if not content:
                print(
                    "  \u26a0\ufe0f  No input on stdin — pipe the content to persist.",
                    file=sys.stderr,
                )
                sys.exit(2)
            resp = _call(
                lambda: client.recall_store(
                    fingerprint=fingerprint,
                    content=content,
                    content_type=content_type,
                    reproducible=reproducible,
                    summary=summary,
                )
            )
            print(resp.get("node_id", ""))
            return

        if rsub == "get":
            if len(args) < 3:
                print("Usage: toolrecall context recall get <node_id>", file=sys.stderr)
                sys.exit(2)
            node_id_ = args[2]
            resp = _call(lambda: client.recall_get(node_id_))
            entry = resp.get("entry")
            if entry is None:
                print(f"  \u274c  No entry for node_id: {node_id_}", file=sys.stderr)
                sys.exit(1)
            if "--json" in args:
                print(_json.dumps(entry, indent=2))
                return
            if entry.get("summary"):
                print(f"# {entry['summary']}")
            print(entry.get("content", ""))
            return

        if rsub == "status":
            resp = _call(client.recall_stats)
            print(f"  recall entries:   {resp.get('total', 0)}")
            print(f"  persisted tokens: {resp.get('tokens', 0):,}")
            return

        print(f"Unknown recall command: {rsub}")
        print("Available: store, get, status")
        sys.exit(2)

    if sub == "manifest":
        data = _call(client.context_get_manifest)
        if "--json" in args:
            print(_json.dumps(data, indent=2))
            return
        print(
            f"Compactions: {data.get('compaction_count', 0)} | "
            f"Files: {data.get('total_files', 0)} | "
            f"Tokens: {data.get('total_tokens', 0):,}"
        )
        for entry in data.get("manifest", []):
            flags = ",".join(
                f
                for f in (
                    "dirty" if entry.get("dirty") else "",
                    "stale" if entry.get("stale") else "",
                )
                if f
            )
            tag = f" [{flags}]" if flags else ""
            print(f"  - {entry.get('path')} (~{entry.get('est_tokens', 0):,} tok){tag}")
        return

    if sub == "cost":
        stats = _call(client.context_get_stats)
        dirty_data = _call(client.context_get_dirty)
        ranking = dirty_data.get("cost_ranking", [])
        if "--json" in args:
            print(
                _json.dumps(
                    {
                        "attributed_billed_tokens": stats.get("attributed_billed_tokens", 0),
                        "attributed_cost_usd": stats.get("attributed_cost_usd", 0.0),
                        "cost_ranking": ranking,
                    },
                    indent=2,
                )
            )
            return
        print(
            f"Attributed: {stats.get('attributed_billed_tokens', 0):,} tok / "
            f"${float(stats.get('attributed_cost_usd', 0.0)):.4f}"
        )
        for e in ranking:
            print(
                f"  [{e.get('status', '?')}] {e.get('path')} — "
                f"${float(e.get('billed_cost_usd', 0.0)):.4f} "
                f"({e.get('billed_tokens', 0):,} tok, {e.get('turns_billed', 0)} turns)"
            )
        return

    print(f"Unknown context command: {sub}")
    print("Available: status, stale, compacted, manifest, cost, recall")
    sys.exit(2)


def cmd_failures():
    """Inspect and resolve normalized recurring failure signatures."""
    import json as _json

    from toolrecall.failures import failure_stats, resolve_failure, search_failures

    args = sys.argv[2:]
    sub = args[0] if args else ""
    if sub in ("", "--help", "-h", "help"):
        print("Usage: toolrecall failures <search|stats|resolve> ...")
        print()
        print("Subcommands:")
        print("  search <query> [--tool X] [--limit N] [--json]")
        print("  stats [--json]")
        print("  resolve <signature_hash> --resolution <text>")
        return

    as_json = "--json" in args
    if sub == "stats":
        st = failure_stats()
        if as_json:
            print(_json.dumps(st, indent=2))
        else:
            print(
                f"Unique signatures: {st.get('unique_signatures', 0)} | "
                f"Total occurrences: {st.get('total_occurrences', 0)} | "
                f"Resolved: {st.get('resolved_count', 0)}"
            )
        return

    if sub == "search":
        query_parts = []
        tool_filter = ""
        limit = 10
        i = 1
        while i < len(args):
            a = args[i]
            if a == "--tool" and i + 1 < len(args):
                tool_filter = args[i + 1]
                i += 2
            elif a == "--limit" and i + 1 < len(args):
                if args[i + 1].isdigit():
                    limit = max(1, int(args[i + 1]))
                i += 2
            elif a == "--json":
                i += 1
            else:
                query_parts.append(a)
                i += 1
        rows = search_failures(" ".join(query_parts), tool=tool_filter, limit=limit)
        if as_json:
            print(_json.dumps(rows, indent=2))
        elif not rows:
            print("No matching failure signatures.")
        else:
            for r in rows:
                res_txt = f" | fix: {r['resolution']}" if r.get("resolution") else ""
                print(
                    f"[{r['signature_hash'][:12]}] ({r['tool']}, x{r['count']}) "
                    f"{r['normalized_error']}{res_txt}"
                )
        return

    if sub == "resolve":
        if len(args) < 2:
            print(
                "Usage: toolrecall failures resolve <signature_hash> --resolution <text>",
                file=sys.stderr,
            )
            sys.exit(2)
        sig = args[1]
        resolution = _cli_arg_value("--resolution") or ""
        if not resolution:
            print("Error: --resolution <text> is required.", file=sys.stderr)
            sys.exit(2)
        ok = resolve_failure(sig, resolution)
        if not ok:
            print(f"Signature not found: {sig}", file=sys.stderr)
            sys.exit(1)
        print(f"Resolved {sig}")
        return

    print(f"Unknown failures command: {sub}", file=sys.stderr)
    sys.exit(2)
