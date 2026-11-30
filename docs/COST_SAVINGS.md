## "Without and Any Model" — Model-Agnostic Savings

This is the critical point. ToolRecall's cost savings do **not** depend on which model or provider you use:

| Provider | Does prefix caching? | TR benefit |
|----------|-------------------|------------|
| DeepSeek | ✅ Yes (automatic) | Sends fewer total tokens → less input billed, even with a lower cache hit rate |
| OpenAI | ✅ Yes (automatic) | Same logic — volume beats rate |
| Anthropic | ✅ Yes (automatic) | Same logic |
| Gemini | ✅ Yes (implicit caching on current models; explicit context caching) | Same logic — fewer tokens sent |
| OpenRouter | ✅ Yes (for supported models) | Same logic as upstream provider |

The context tracker works at the **token-count layer** (how many tokens does the agent send per turn?), not the **billing-rate layer** (how much does each token cost after discount?). Since every provider charges by token volume, sending fewer tokens saves money on **any** provider.

## Honest Caveats

- **Context Tracker is for stateless agents; proxy Working Set splits by provider economics.** The MCP Context Tracker (`clean`/`dirty` hints) requires the agent to own its message loop (Hermes, ADK, LangChain/LangGraph, custom loops), whereas agents with append-only loops (Claude Code, Cursor) ignore context-drop hints. By contrast, forward-proxy **Working Set Eviction** operates on the outbound API wire payload: it is **default ON for OpenAI/OpenRouter** (`60k/20k/25k`, `1.0×` cache write → ~1-turn payback, **−44.5%** billed cost on 4-task DeepSWE, n=1, baseline had 3 timeouts), and **default OFF (opt-in via `working_set_anthropic = true`) for Anthropic/Claude** (`30k/10k/15k` `5m` at `1.25×` write, **`60k/20k/25k` `ttl: "1h"`** at `2.0×` API / `40:1` CLI write — useful for `−30.1%` reversible peak headroom when explicitly enabled, while cost is neutral to worse on `1h`-TTL runs: `−4.1%` API / `+4.5%` CLI over 40 issues, `+10.4%` API / `+13.0%` CLI over 4 DeepSWE tasks; one run per arm).
- **Workload-dependent.** Sessions that read the same files repeatedly save the most. A session reading 17 unique files once saves less. The numbers above are from controlled benchmarks on real file pools.
- **Completion tokens vary.** On some workloads TR produced +150% more completion tokens (the analysis workload). This could offset some savings and is under investigation.
- **Dollar amounts are from one billing period.** Prices change. The relationships (sending fewer tokens = paying less) are structural.
- **Shared network daemon (A6): not every cache category shares equally.** File-read entries are path-keyed — cross-machine hits are only *correct* on a shared filesystem or identical checkouts (details in ARCHITECTURE.md §3.3 Network Daemon). Terminal entries are cwd-scoped. API-proxy and MCP entries are hash-keyed and benefit fully. When deploying a team daemon, expect the shared hit rate to concentrate in API/MCP categories unless the team shares a filesystem — do not project single-machine file-cache hit rates onto the network deployment.

## Honest Metric Tiers & Non-Replayable Accounting

`toolrecall stats` separates cacheable replay tiers from non-replayable traffic so aggregate hit rates stay accurate:

| Tier / Category | Included in headline `hit_rate`? | Meaning |
|---|---|---|
| `api_cache` | ✅ Yes | Replayable HTTP GET/metadata endpoints (e.g. `/models`) |
| `llm_passthrough` | ❌ No (`non_replayable_by_design`) | Conversational `POST */chat/completions` and `*/messages` turns (unique history per turn; reported alongside `non_replayable` summary in `toolrecall stats`) |
| `file_cache` | ✅ Yes | File reads originating from `agent_tool` |
| `file_cache_internal` | ❌ No (`non_replayable_by_design`) | Internal / shim `ttl=0` serve-through reads (`source != "agent_tool"`) |
| `mcp_dedup` / `mcp_delta` / `incremental_reads` | ❌ No (`measured_tier`) | Wire-verified tokens avoided via stubs, unified diffs, or append-only tail suppression |
| `post_compaction` / `egress_guard` | ❌ No | Compaction-window re-warm counters and outbound credential guard events |

