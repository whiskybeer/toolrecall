## "Without and Any Model" — Model-Agnostic Savings

This is the critical point. ToolRecall's cost savings do **not** depend on which model or provider you use:

| Provider | Does prefix caching? | TR benefit |
|----------|-------------------|------------|
| DeepSeek | ✅ Yes (automatic) | Sends fewer total tokens → less input billed, even with a lower cache hit rate |
| OpenAI | ✅ Yes (automatic) | Same logic — volume beats rate |
| Anthropic | ✅ Yes (automatic) | Same logic |
| Gemini | ✅ Yes (implicit caching on current models; explicit context caching) | Same logic — fewer tokens sent |
| OpenRouter | ✅ Yes (for supported models) | Same logic as upstream provider |

The context tracker works at the **token-count layer** (how many tokens does the agent send per turn?), not the **billing-rate layer** (how much does each token cost after discount?). Directionally, sending fewer tokens saves money on **any** provider — **however, magnitude depends strongly on how aggressively the provider discounts cached input and on your workload**:

- **Hot provider cache (`97.6 %` `cache_read` on live mixed traffic):** On this box's live Hermes + Claude Code traffic (`OpenRouter/DeepSeek`), 7-day avoided spend was **1.2–1.6 %** of the bill ([Claims](claims.md)). Most repeats were already absorbed by the provider's prompt cache.
- **Uncached:cached ratio governs Working Set ROI:** Rebuilding a prefix cache after eviction costs `uncached - cached`. In Google ADK DeepSWE Batch 2, the exact same tokens saved **−18.7 %** at a `3.6:1` uncached:cached ratio (Nov 30 OpenRouter rates) but compressed to **−6.4 %** (`−12.2 %` input-only) at `20:1` (Dec 1 OpenRouter / Gemini 4 Hydrogen rates).
- **Cheaper tokens ≠ faster turns (time corollary does not hold):** Input prefill is parallel and heavily cached, whereas wall time is dominated by serial output token generation and tool execution (`pytest`, `git`). In ADK Batch 2, per-call LLM wait stayed flat (`8.44 → 7.88 s/call`); the real time value of Working Set is **structural context headroom** (preventing stalls and native compaction), not per-turn speed.

## Which number applies to you (and why we do not quote one)

Four factors decide the bill delta, in this order:

1. **Repeat density** — how often the same file content is re-sent within one session.
2. **Size of those reads** — a 200-line file and a 6,000-token skill file are not the same opportunity; below the byte floor a stub costs more than it saves.
3. **Provider prefix caching** — whether a repeated prefix is already billed at a cache rate. This is the single largest multiplier: the same removed token is worth roughly an order of magnitude less where the prefix is cached.
4. **Conversion** — how often the stub rail actually fires. `toolrecall audit`-style ledgers that split declines by rail (`first_send`, `floor`, `stale:ttl`, `armor`) show where a repeat was served in full and why.

Consequences for reading any number on this page:

- The figures in [BENCHMARK.md](BENCHMARK.md) are measured against a **naive, uncached baseline** (arms: `naive`, `prefix`, `toolrecall`). Read them as *what ToolRecall removes from the token stream under that baseline*, not as a percentage any deployment will see.
- A deployment with heavy prefix caching can sit in the single digits of its bill while the mechanism works exactly as designed — the removed tokens were simply cheap.
- A deployment without prefix caching sees the same token removal at full price.
- `first_send` declines are **not** a loss: that is the first read of a file, which must be sent in full.

**Rule:** never quote a savings percentage without naming its baseline and its regime. For a specific deployment, run `toolrecall fit`: it excludes `source="shim"` rows and harness metadata paths (`/.claude/`, `/.codex/`, `/.cursor/`, `/.gemini/`, `/tr-arms/`), excludes zero-cost quota rows when fitting effective per-token rates, reports *realized* and *potential* savings at **list price** (the benchmark basis), and prints the provider's prefix-cache share as an overlay line. That overlay explains a low realized figure — it does not change what the workload is worth.

## Honest Caveats

- **Context Tracker is for stateless agents; proxy Working Set splits by provider economics.** The MCP Context Tracker (`clean`/`dirty` hints) requires the agent to own its message loop (Hermes, ADK, LangChain/LangGraph, custom loops), whereas agents with append-only loops (Claude Code, Cursor) ignore context-drop hints. By contrast, forward-proxy **Working Set Eviction** operates on the outbound API wire payload: it is **default ON for OpenAI/OpenRouter** (`60k/20k/25k`, `1.0×` cache write → ~1-turn payback, **−44.5%** billed cost on 4-task DeepSWE, n=1, baseline had 3 timeouts; **−23.1%** pooled across 3 paired 20-issue sprints; **−16.3% to −26.5%** repriced on ADK 6v6), and **default OFF (opt-in via `working_set_anthropic = true`) for Anthropic/Claude** (`30k/10k/15k` `5m` at `1.25×` write, **`60k/20k/25k` `ttl: "1h"`** at `2.0×` API / `40:1` CLI write — useful for `−16.4%` to `−30.1%` reversible peak headroom when explicitly enabled, while cost is neutral to higher on `1h`-TTL runs: `−0.5%` to `+26.3%` CLI across the `n=3` 3-tier Sonnet matrix, `+4.5%` CLI over 40 issues n=1, `+13.0%` CLI over 4 DeepSWE tasks n=1).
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
| `mcp_dedup` / `mcp_delta` / `incremental_reads` / `spill` | ❌ No (`measured_tier`) | Wire-verified tokens avoided via stubs, unified diffs, append-only tail suppression, or output spills (`measured_tier`, excluded from headline `hit_rate`; `spill` counts events in `misses` without affecting cache `hits` or `io_tokens_saved`) |
| `post_compaction` / `egress_guard` | ❌ No | Compaction-window re-warm counters and outbound credential guard events |

