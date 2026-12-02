"""Per-agent 24h activity for ``toolrecall status`` / ``top``.

Agent- and provider-agnostic: rows are grouped by the agent that made the
request (``agent_id`` in the usage log) and the provider it went to, never by a
fixed "Claude" / "Hermes" lane. Each agent gets only what is *measured* for it:

* proxy traffic (requests, provider-reported cost, API-cache replays) — any host;
* removed-from-prompt tokens — wherever the provider reports prompt sizes either
  side of a working-set wave (Anthropic and OpenAI-format providers today);
* tool-read cache hits/misses — any agent that reads through ToolRecall's MCP
  bridge or shim, even when it has no proxy traffic at all.

Only **active** agents are listed: those with proxy requests in the window, or
tool reads whose counters changed in the window. Idle agents drop out by
themselves — nothing to configure, and they return as soon as they do work.

Nothing here uses the chars/4 estimator. Reads only the local log files and
``cache.db``; never the network.
"""

from __future__ import annotations

import os
import time
from collections import defaultdict

from toolrecall.telemetry import local_metrics, usage_lane

# Tool-read caches. ``llm_passthrough`` rows are proxied LLM calls (a miss by
# definition) and ``api_cache`` is LLM-response replay — counting either would
# drown every agent's real read hit rate.
READ_CATEGORIES = ("file_cache", "terminal_cache", "mcp_cache", "skill_cache")

# Internal callers that are not agents a person runs.
HIDDEN_AGENTS = {"toolrecall-probe"}
SHIM_AGENT = "stub"  # file-read shim hits are recorded under agent ``stub:shim``

PROVIDER_LABEL = {"anthropic": "Anthropic", "openai": "OpenAI-compatible"}


def _hosts_for(provider: str) -> tuple[str, ...]:
    return tuple(h for h, p in usage_lane.PROVIDER_OF_HOST.items() if p == provider)


def _cache_by_agent(agent_stats: list[dict], cut: float) -> dict[str, dict]:
    """agent -> tool-read hits/misses, only for agents whose read counters changed
    inside the window.

    The counters are cumulative since the last stats reset, so they are shown
    only when ``updated_at`` proves the agent read something recently; an agent
    whose last read was a month ago is not "active" and must not appear with
    month-old numbers under a "last 24h" heading.
    """
    out: dict[str, dict] = {}
    for r in agent_stats or []:
        if r.get("category") not in READ_CATEGORIES:
            continue
        try:
            recent = float(r.get("updated_at") or 0) >= cut
        except (TypeError, ValueError):
            recent = False
        key = usage_lane.agent_key(r.get("agent_id"))
        slot = out.setdefault(key, {"hits": 0, "misses": 0, "recent": False})
        slot["hits"] += int(r.get("hits") or 0)
        slot["misses"] += int(r.get("misses") or 0)
        slot["recent"] = slot["recent"] or recent
    return {k: {"hits": v["hits"], "misses": v["misses"]} for k, v in out.items() if v["recent"]}


def _traffic_by_agent(rows: list[dict], cut: float) -> dict[str, dict]:
    """agent -> host -> traffic, replay/dedup, latency lists, and upstream error/retry counts."""
    out: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in rows:
        try:
            if float(r.get("timestamp") or 0) < cut:
                continue
        except (TypeError, ValueError):
            continue
        host = (r.get("target_host") or "").lower()
        if not host:
            continue
        slot = out[usage_lane.agent_key(r.get("agent_id"))].setdefault(
            host,
            {
                "requests": 0,
                "replayed": 0,
                "replay_tokens": 0,
                "dedup": 0,
                "billed": 0.0,
                "sessions": set(),
                "miss_durations": [],
                "hit_durations": [],
                "ttft_values": [],
                "overhead_values": [],
                "upstream_errors": 0,
                "upstream_retries": 0,
                "upstream_errors_by_status": {},
            },
        )
        is_hit = (r.get("cache_status") or "").upper() == "HIT"
        dur = local_metrics._safe_float(r.get("duration_ms"))
        ovh = local_metrics._safe_float(r.get("overhead_ms"))
        if ovh > 0.0:
            slot["overhead_values"].append(ovh)
        if is_hit:
            slot["replayed"] += 1  # answered from api_cache: never reached the provider
            try:
                slot["replay_tokens"] += int(float(r.get("prompt_tokens") or 0))
            except (TypeError, ValueError):
                pass
            if dur > 0.0:
                slot["hit_durations"].append(dur)
            continue
        slot["requests"] += 1
        if dur > 0.0:
            slot["miss_durations"].append(dur)
        ttft = local_metrics._safe_float(r.get("ttft_ms"))
        if ttft > 0.0:
            slot["ttft_values"].append(ttft)
        sc = local_metrics._safe_int(r.get("status_code"))
        if sc >= 400:
            slot["upstream_errors"] += 1
            sc_key = str(sc)
            errs = slot["upstream_errors_by_status"]
            errs[sc_key] = errs.get(sc_key, 0) + 1
        ret = local_metrics._safe_int(r.get("retries"))
        if ret > 0:
            slot["upstream_retries"] += ret
        try:
            slot["dedup"] += int(float(r.get("dedup_tokens") or 0))
        except (TypeError, ValueError):
            pass
        try:
            slot["billed"] += float(r.get("cost_usd") or 0)
        except (TypeError, ValueError):
            pass
        sess = (r.get("session") or "").strip()
        if sess:
            slot["sessions"].add(sess)
    return out


def collect(
    days: float = 1.0,
    usage_csv: str | None = None,
    decisions_path: str | None = None,
    agent_stats: list[dict] | None = None,
    max_bytes: int = 16 << 20,
    info: dict | None = None,
) -> list[dict]:
    """One entry per agent active in the window (idle ones omitted), busiest first.

    ``agent_stats`` is :func:`toolrecall.telemetry.stats.get_agent_stats` output
    (injected so tests and the daemon-down path decide where it comes from).
    The usage log is parsed once and shared by every agent/provider. ``max_bytes``
    caps how much of its tail is parsed (wider windows raise it). If ``info`` is
    given it receives ``since``: the oldest request timestamp seen in the window
    (``None`` when there is none), which the "total" view prints.

    Entry shape::

        {"agent": "hermes",
         "providers": [{"provider": "openai", "label": "OpenAI-compatible",
                        "hosts": ["openrouter.ai"], "requests": 403, "replayed": 0,
                        "billed": 0.62, "sessions": 3,
                        "removed": 0, "waves_measured": 0, "peak_prompt": 0,
                        "counterfactual_peak": 0, "list_price_saved_usd": None}],
         "reads": {"hits": 2, "misses": 13}}
    """
    explicit_usage_csv = usage_csv is not None
    usage_csv = usage_csv or usage_lane.default_usage_csv()
    cut = time.time() - days * 86400
    try:
        rows = usage_lane.iter_usage_rows_tail(usage_csv, days, max_bytes=max_bytes)
    except OSError:
        rows = []
    # The tail read returns whole 1 MiB chunks, i.e. rows older than the window
    # too. Drop them once, here: every per-agent pass below (and each
    # ``anthropic_lane`` call) would otherwise re-parse and re-skip all of them.
    in_window = []
    for r in rows:
        try:
            if float(r.get("timestamp") or 0) >= cut:
                in_window.append(r)
        except (TypeError, ValueError):
            continue
    rows = in_window
    if info is not None:
        info["since"] = min(float(r["timestamp"]) for r in rows) if rows else None
    traffic = _traffic_by_agent(rows, cut)
    reads = _cache_by_agent(agent_stats or [], cut)
    # One pass groups the rows per (agent, provider) and one parse reads the
    # decision log, so each lane below touches only its own rows. Handing every
    # lane the whole log made the cost grow with agents x providers x rows
    # (total view: 5.4 s -> see tests/test_agent_activity.py for the contract).
    lane_rows: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        prov_of_row = usage_lane.PROVIDER_OF_HOST.get((r.get("target_host") or "").lower())
        if prov_of_row:
            lane_rows[(usage_lane.agent_key(r.get("agent_id")), prov_of_row)].append(r)
    if decisions_path is not None:
        dec_source: str | os.PathLike | None = decisions_path
    elif explicit_usage_csv:
        dec_source = os.path.join(os.path.dirname(usage_csv), "working_set_decisions.jsonl")
    else:
        dec_source = None
    decisions = usage_lane.read_decisions(dec_source)
    # Prompt removal exists only where an allowed clean-up was logged. A lane with
    # none (e.g. 60k "unattributed" rows) cannot have any, and nothing but removal
    # is read from the lane accounting, so skip its per-row pass entirely.
    lanes_with_waves = {
        (usage_lane.agent_key(o.get("agent")), o.get("provider") or "")
        for o in decisions
        if o.get("allowed") and o.get("type") != "wave_measured"
    }

    entries: list[dict] = []
    for agent in set(traffic) | set(reads):
        if agent in HIDDEN_AGENTS:
            continue
        provs: dict[str, dict] = {}
        for host, t in traffic.get(agent, {}).items():
            prov = usage_lane.PROVIDER_OF_HOST.get(host, host)
            p = provs.setdefault(
                prov,
                {
                    "provider": prov,
                    "label": PROVIDER_LABEL.get(prov, prov),
                    "hosts": [],
                    "requests": 0,
                    "replayed": 0,
                    "replay_tokens": 0,
                    "dedup": 0,
                    "billed": 0.0,
                    "sessions": set(),
                    "_miss_durations": [],
                    "_hit_durations": [],
                    "_ttft_values": [],
                    "_overhead_values": [],
                    "upstream_errors": 0,
                    "upstream_retries": 0,
                    "upstream_errors_by_status": {},
                },
            )
            p["hosts"].append(host)
            p["requests"] += t["requests"]
            p["replayed"] += t["replayed"]
            p["replay_tokens"] += t["replay_tokens"]
            p["dedup"] += t["dedup"]
            p["billed"] += t["billed"]
            p["sessions"] |= t["sessions"]
            p["_miss_durations"].extend(t["miss_durations"])
            p["_hit_durations"].extend(t["hit_durations"])
            p["_ttft_values"].extend(t["ttft_values"])
            p["_overhead_values"].extend(t["overhead_values"])
            p["upstream_errors"] += t["upstream_errors"]
            p["upstream_retries"] += t["upstream_retries"]
            for sc_key, cnt in t["upstream_errors_by_status"].items():
                p["upstream_errors_by_status"][sc_key] = (
                    p["upstream_errors_by_status"].get(sc_key, 0) + cnt
                )
        plist = []
        for prov, p in sorted(provs.items(), key=lambda kv: -kv[1]["requests"]):
            miss_durations = p.pop("_miss_durations")
            hit_durations = p.pop("_hit_durations")
            ttft_values = p.pop("_ttft_values")
            overhead_values = p.pop("_overhead_values")
            p["sessions"] = len(p["sessions"])
            p.update(
                removed=0,
                waves_measured=0,
                peak_prompt=0,
                counterfactual_peak=0,
                list_price_saved_usd=None,
                price_basis="list",
                latency_p50_ms=round(local_metrics.percentile(miss_durations, 50.0), 2),
                latency_p95_ms=round(local_metrics.percentile(miss_durations, 95.0), 2),
                hit_p50_ms=round(local_metrics.percentile(hit_durations, 50.0), 2),
                ttft_p50_ms=round(local_metrics.percentile(ttft_values, 50.0), 2),
                overhead_p50_ms=round(local_metrics.percentile(overhead_values, 50.0), 2),
            )
            if (agent, prov) in lanes_with_waves:
                try:
                    lane = usage_lane.anthropic_lane(
                        days,
                        usage_csv=usage_csv,
                        decisions_path=decisions_path,
                        measured_only=True,
                        agent=agent,
                        hosts=_hosts_for(prov),
                        provider=prov,
                        rows=lane_rows.get((agent, prov), []),
                        decisions=decisions,
                    )
                except Exception:  # noqa: BLE001 — a status line must not die on log data
                    lane = {}
                p.update(
                    removed=int(lane.get("evicted") or 0),
                    waves_measured=int(lane.get("waves_measured") or 0),
                    peak_prompt=int(lane.get("peak_prompt") or 0),
                    counterfactual_peak=int(lane.get("counterfactual_peak") or 0),
                    list_price_saved_usd=lane.get("list_price_saved_usd"),
                    price_basis=lane.get("price_basis") or "list",
                )
            p["mechanisms"] = {
                "working_set": {
                    "tokens": int(p["removed"]),
                    "waves_measured": int(p["waves_measured"]),
                    "saved_usd": p["list_price_saved_usd"],
                },
                "proxy_dedup": {"tokens": int(p["dedup"])},
                "api_replay": {"hits": int(p["replayed"]), "tokens": int(p["replay_tokens"])},
            }
            plist.append(p)
        entries.append({"agent": agent, "providers": plist, "reads": reads.get(agent)})

    def _weight(e: dict) -> tuple[int, int]:
        r = e["reads"] or {"hits": 0, "misses": 0}
        return (
            sum(p["requests"] for p in e["providers"]),
            r["hits"] + r["misses"],
        )

    entries.sort(key=_weight, reverse=True)
    return entries
