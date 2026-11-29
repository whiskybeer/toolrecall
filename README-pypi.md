# ToolRecall — Deterministic Execution Layer for Agent Tools

**🌐 [toolrecall.dev](https://toolrecall.dev) — documentation, benchmarks, downloads**

You run stateless or Python agents (`Hermes`, `Google ADK`, `LangChain / LangGraph`, `Aider`, custom loops). Every turn re-sends full file reads and tool outputs, every session spawns its own MCP servers, every test run hits live APIs, and your agent can read `~/.ssh` if it feels like it.

ToolRecall is one local daemon built for stateless agent loops — stubbing unchanged file re-reads, pruning clean context, deduplicating prompt blocks, pooling MCP servers, replaying CI runs, and enforcing filesystem/terminal policy.

**562 KB wheel (1.8 MB on disk).** Python 3.11+ stdlib only.

**Flat context across 100+ turns — median −34% billed, up to −89% on replay-heavy loops.**

**Measured, not estimated — and scoped to where each number holds:**

- **Cross-domain, live billed (public trajectories + endurance suites):** the delta + eviction stack cuts billed cost **−89.2%** on a 20-task Playwright/ERP endurance run (prompt tokens −92.5%), **−69.9%** and **−61.2%** on enterprise ERP GUI trajectories, **−40.4%** on web-GUI/CMS, **−28.1%** on web research, **−19.2%** on dbt SQL analytics, **−18.4%** on deep research, and **−9.9%** on SRE incident triage — and **~0%** on short chat loops and one-off shell turns. Django 5.1.4 endurance: **−12.0% to −41.3%** on realistic `offset`/`limit` reads, **−76.6% to −78.3%** on heavy-context reads; 60-bug neutral repo **−51.6% billed / −59.0% prompt tokens**. The Django numbers ship with their run data ([Hermes Django summary](https://github.com/whiskybeer/toolrecall/blob/main/bench/results/HERMES_DJANGO_SUMMARY.md)); the public-trajectory suite is published on [the benchmark page](https://toolrecall.dev/benchmark.html) without raw run data in this repo.

- **Stateless & Python agents (Hermes, Google ADK, LangChain / LangGraph, Aider, custom loops):** Context Tracker + unchanged-file stubs cut billed cost **−31%** (\$6.30 → \$4.36, input + output tokens; **−46% prompt tokens**) on a scripted 450-turn bugfix workload driven through Hermes (DeepSeek V4 Flash, separate billed keys). Across 240 real Hermes sessions, clean file content the tracker can drop is **~11% of per-turn input** (2,134 stubs across 251 stubbed production sessions). Additive to provider prefix caching.
- **Stateful coding CLIs & IDEs (Claude Code, OpenCode, Google Antigravity, Cursor, Codex CLI, Cline) — interactive:** **~0% token saving on short sessions** (`< 30k` tokens 5m / `< 60k` `ttl: "1h"`). Value in short sessions is **MCP process pooling**, **`PreToolUse` WAF hooks / auditors** (`Antigravity`, `Claude Code`), and the security gate (file caching through MCP **increases** Claude Code cost 2.4×). On **long interactive or continuous Claude Code sessions** routed through the forward proxy, **Working Set eviction is opt-in (default OFF for Anthropic/Claude)**, and what it buys is **context headroom, not a lower bill**: on one 40-issue Sonnet session (n=1 per arm, `30k` trigger) it cut peak context **−30.1%** (`131.4k` vs `188.0k`) and prompt tokens **−21.3%** (`15.31M` vs `19.45M`) at `36/40` vs `35/40` pass. Cost was roughly neutral to worse: **−7.6%** (5m) / **−4.1%** (1h) at API list rates but **+4.5%** in Claude CLI `cost_usd` (`+16` turns); at the shipped `60k` `ttl: "1h"` default (4 DeepSWE tasks, n=1) it cost **+8% to +13%** more on every pricing basis despite **−21.4%** prompt tokens, because `1h` cache writes cost `20:1` vs reads at API rates (`~40:1` in Claude CLI accounting). Opt in only for marathon sessions where a smaller prompt matters more than cost.
- **Headless repeat runs (CI, evals — Claude Code, OpenCode):** the forward proxy replays an identical rerun on unchanged code — every call replayed, **$0** for the rerun, **−45% / −72% cumulative** after 2 and 4 runs (Claude Code `claude -p`, 5 SWE-bench Lite tasks, Sonnet), and **−45.5%** over 3 runs on OpenCode (`opencode run`). The first run saves nothing (+0.7%, within noise). Any commit breaks replay in the default `claude-code` profile (git status and recent SHAs land in Claude Code's first prompt); `claude-code-nogit` replays commits that leave the files the run reads untouched. Replays repeat failures.

Not sure which applies to you? `toolrecall doctor claude`. Details: [Agent Compatibility](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_COMPATIBILITY.md).

```bash
pipx install toolrecall && toolrecall setup   # One-shot: install + config -> systemd -> daemon start
```

> **Zero config mode:** Commands that need the daemon (`status`, `stats`, `mcp`, `serve`, `index*`, `context`, `invalidate`, `restart`, …) start it if it isn't running. `daemon`, `healthcheck`, `shim`, `update`, `hook` and `replay` don't.

---

## Why ToolRecall — stop paying for tokens you already saw

Four core capabilities are the reason to run it. They target the same waste: agents re-carrying or re-running content that has already been read, completed, or generated on your machine.

| Capability | What it does | Measured |
|-----------|--------------|----------|
| **Working Set Eviction** *(proxy: default ON for OpenAI/OpenRouter; opt-in for Anthropic/Claude)* | Automatically trims old completed tool outputs and superseded file reads once a long session crosses its provider/TTL threshold (`60k` OpenAI/OpenRouter default ON; `30k` Anthropic `5m` / `60k` Anthropic `ttl: "1h"` opt-in via `working_set_anthropic = true`) — while keeping recent turns and prompt-cache prefixes intact and auto-pruning archived blobs (`7d` / `50 MB`). | **Hermes/OpenRouter:** **−44.5%** billed cost, **−50.4%** prompt tokens on 4 DeepSWE tasks (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts); **−42.6%** per-turn cost after cleanup with **1-turn** payback on 8 SWE-bench issues. **Claude Code (opt-in, headroom):** **−30.1%** peak context / **−21.3%** prompt tokens on one 40-issue Sonnet session (n=1 per arm); cost roughly neutral to worse (**−4% to −8%** at API list rates but **+4.5%** in Claude CLI `cost_usd` at the `30k` trigger; **+8% to +13%** on every pricing basis at the shipped `60k` `ttl: "1h"` default, 4 DeepSWE tasks, n=1) — [Working Set Eviction](#working-set-eviction-forward-proxy) |
| **Context Tracker** | Tells the agent which files it only *read* (vs edited) are safe to drop from its context window, so a long session stops growing larger every turn. Works only for stateless agents that own their message loop (Hermes, Google ADK, LangChain / LangGraph, custom Python loops) — not Claude Code, OpenCode, or Cursor. | **−31% billed** (\$6.30 → \$4.36, input + output tokens; **−46% prompt tokens**) on a scripted 450-turn bugfix workload (Hermes harness). Clean files are **~11% of per-turn input** across 240 real sessions; up to 9.5× fewer tokens in a read-only best case — [Context Tracker](#context-tracker) |
| **Input Dedup Hook** | Agents re-paste the same file contents into the message over and over. The hook spots a repeat and sends a short "same content as before" placeholder instead of the full copy again — you pay for each block once, and the model still sees it. Built into the forward proxy (`[forward_proxy] dedup`) or runnable as a LiteLLM gateway hook. | **−32.3% input tokens / −30% billed cost** on an 8-turn SWE-bench Lite script (chat-completions agents, 80 requests per arm, billing-verified). **No effect on Claude Code** (nothing to remove) — [Dedup Hook](#input-dedup-hook) |
| **Multi-Agent Shared Cache & Attribution** | One shared daemon pools the cache across all your local agents (Hermes, Claude Code, Antigravity, Cursor, CI). Agent A warms the cache; later agents read the same files and command outputs from it instead of disk or a subprocess. The content still goes to each agent's model, so token cost is unchanged unless the API request itself replays. Per-agent telemetry (`toolrecall agent ls`) shows hits per agent identity. | Shared file/command hits for later agents (no disk or subprocess cost) — [Agent Tracking](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_TRACKING.md) |

---

## Quickstart — Forward Proxy (10 seconds, any agent)

Set one environment variable and all your agent's API calls route through the proxy. A cache hit (byte-identical request) = zero tokens billed.

```bash
export OPENAI_BASE_URL=http://localhost:8569/v1
# or for Anthropic-compatible agents:
export ANTHROPIC_BASE_URL=http://localhost:8569
```

That's it. Every identical API call across sessions costs $0. Works with any OpenAI/Anthropic-compatible agent — no per-agent config.

**When requests are identical.** Interactive turns almost never repeat byte-for-byte, so expect hits from **repeat runs of the same task on unchanged code** (CI, evals): Claude Code identical reruns replay at $0, −45% / −72% cumulative after 2 and 4 runs (5 SWE-bench Lite tasks, Sonnet; first run no saving). Interactive Claude Code: ~0%. Check your setup with `toolrecall doctor claude`; full numbers in [Agent Compatibility](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_COMPATIBILITY.md).

See [Forward Proxy](https://github.com/whiskybeer/toolrecall/blob/main/docs/FORWARD_PROXY.md) for configuration and provider routing.

---

### Option B — MCP Bridge (for agents that support MCP)

If your agent uses MCP, register one server:

```json
{
  "mcpServers": {
    "toolrecall": {
      "command": "toolrecall",
      "args": ["mcp"]
    }
  }
}
```

```toml
# ~/.config/toolrecall/toolrecall.toml
[mcp_multiplex]
servers = ["time", "sequential-thinking", "cache-fs"]
```

Now every MCP-capable agent shares one warm pool of servers. No more N×M cold Node processes.

Features: lazy loading, idle timeout, failure isolation, auto-resolution. Since 0.8.21, every MCP bridge response carries a deterministic RFC 8785 (JCS) request key, so identical MCP calls are cache-identical across sessions — key ordering, whitespace, and numeric spelling drift cannot split the cache. See [MCP Multiplexer](https://github.com/whiskybeer/toolrecall/blob/main/docs/MCP_MULTIPLEXER.md).

---

### Option C — Multi-Agent Workspaces (Share Cache Across Agents)

Running multiple coding agents simultaneously on the same project (e.g. Hermes in the terminal, Claude Code for edits, Antigravity in the IDE)? Set their identity before launch:

```bash
export TOOLRECALL_AGENT_ID=hermes        # in your Hermes terminal
export TOOLRECALL_AGENT_ID=claude-code   # in your Claude Code session
export TOOLRECALL_AGENT_ID=antigravity   # in your Antigravity IDE
```

All agents share one deterministic cache on your machine. When Agent A reads a file or runs a command, later agents get it from the cache instead of disk or a subprocess. The content is still sent to each agent's model, so this saves I/O and latency, not tokens.

View your cross-agent breakdown:
```bash
toolrecall agent ls
```
```text
Known Agents
========================================
  antigravity           hits=2  misses=0  tokens_saved=4,369  tokens_read=0
  claude-code           hits=2  misses=0  tokens_saved=4,369  tokens_read=0
  hermes                hits=1  misses=1  tokens_saved=2,608  tokens_read=1,761
```
*Agent Hermes warmed the cache; Claude Code and Antigravity got cache hits. `tokens_saved` counts the size of content served from cache, not billed tokens avoided.*

Inspect detailed per-category stats or export JSON for monitoring:
```bash
toolrecall agent show claude-code --json
toolrecall status
```
See [Agent Tracking](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_TRACKING.md) for full telemetry, schema, and Turso cloud aggregation.

---

## What ToolRecall Does

| Feature | What it solves |
|---------|---------------|
| **Multi-Agent Shared Cache & Attribution** | Shared local cache across multiple agents (Hermes, Claude Code, Antigravity, Cursor, CI). Agent A warms the cache; Agent B reads files and command outputs from it (saves I/O, not model tokens). Per-agent telemetry (`toolrecall agent ls`) shows hits per agent identity. |
| **Forward API Proxy** | Cache API responses by body hash — hit = zero tokens billed. Pays off on repeat runs of the same task: identical reruns replay at **$0** (Claude Code, 5 SWE-bench Lite tasks; −72% cumulative after 4 runs); ~0% interactive. |
| **Working Set Eviction** *(proxy: OpenAI/OpenRouter default ON; Anthropic opt-in)* | Automatically trims old tool outputs and superseded file reads once a long session crosses its provider/TTL threshold (`60k` OpenAI/OpenRouter default ON; `30k` Anthropic `5m` / `60k` Anthropic `ttl: "1h"` opt-in via `working_set_anthropic = true`). **Hermes/OpenRouter:** **−44.5%** billed cost, **−50.4%** prompt tokens on 4 DeepSWE tasks (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts); **−42.6%** per-turn cost after cleanup, 1-turn payback. **Claude Code (opt-in, headroom):** **−30.1%** peak context / **−21.3%** prompt tokens on one 40-issue Sonnet session (n=1 per arm); cost roughly neutral to worse (**−4% to −8%** at API list rates but **+4.5%** in Claude CLI `cost_usd` at the `30k` trigger; **+8% to +13%** on every pricing basis at the shipped `60k` `ttl: "1h"` default, 4 DeepSWE tasks, n=1). |
| **Context Tracker** | Track dirty/clean files, auto-hint agents what to drop from context. Stateless agents only. **−31% billed (\$6.30 → \$4.36, −46% prompt tokens) on a scripted 450-turn bugfix workload (Hermes harness)**; ~11% of per-turn input droppable in real sessions (9.5× in a read-only best case). |
| **Input Dedup Hook** | Removes repeated file content before billing — **−32.3% prompt tokens / −30% cost on an 8-turn SWE-bench Lite script (billing-verified); no effect on Claude Code.** Built into the forward proxy (`[forward_proxy] dedup = true`) or available as a LiteLLM gateway hook. |
| **Replay Mode** | Record agent sessions, replay deterministically in CI — 0.8.21 adds a fork tree (`replay tree` / `fork` / `at`): concurrent branches replay the shared tool-call prefix and re-execute only divergent calls, the substrate for the GEPA adapter |
| **Security Gate** | Path allowlist, terminal policy, sensitive-file blocklist — any agent |
| **MCP Multiplexer** | One shared pool of MCP servers instead of N processes per agent session — pays off with multiple agent sessions or agents without native MCP config; [when to skip](https://github.com/whiskybeer/toolrecall/blob/main/docs/MCP_MULTIPLEXER.md#when-the-multiplexer-is-and-isnt-worth-enabling) |
| **File / Terminal Cache** | Reduce redundant reads within a turn; bounded context growth for stateless agents without built-in context management |
| **Framework Adapters** | Drop-in wrappers for ADK, LangChain, LangGraph, herdr, Odysseus, LiteLLM, GEPA, Warp |

Full detail in [Architecture](https://github.com/whiskybeer/toolrecall/blob/main/docs/ARCHITECTURE.md).

---

## Live Measurement of Core Primitives

ToolRecall's performance gains rest on three foundational primitives. You can run the hermetic benchmark suite locally without external APIs or live network connections:

```bash
python3 bench/run_3_local_tests.py
```

| # | Primitive & Metric | Baseline (Uncached / Live) | With ToolRecall | Measured Impact |
|:--|:---|:---|:---|:---|
| **1** | **Subprocess & Tool Latency**<br>*(30 iterations `git rev-parse HEAD`)* | **5.33 ms** / call<br>*(Live OS fork/exec)* | **0.014 ms** / call<br>*(Local SQLite cache hit)* | **~380× faster**<br>Spawning overhead eliminated |
| **2** | **Prompt Input Deduplication**<br>*(Synthetic multi-turn re-read scenario)* | **1,829 tokens**<br>*(7,318 chars uncompressed)* | **749 tokens**<br>*(2,996 chars after hook)* | **−59.1% input tokens**<br>Stripped pre-billing |
| **3** | **Deterministic Replay & Fork-Tree**<br>*(20 trunk calls branched across 5 forks)* | *N/A (Non-deterministic subprocesses)* | **3,200+ calls/sec**<br>*(100 calls in ~31 ms)* | **100% byte-exact**<br>Zero drift across parallel forks |

### Why these three matter:
1. **Tool Latency:** Eliminates the heavy cold-start cost of spawning repeated CLI tools and subprocesses across agent loops.
2. **Context Window Savings:** Protects against context snowballing by deduplicating recurring tool and file outputs before provider billing.
3. **Branching & CI Replay:** Enables concurrent agent hypothesis testing (fork-tree) and CI reproduction with guaranteed byte-identical observations.

---

## Verifying Your Hit Rate — `toolrecall trend`

> **TL;DR:** Lifetime hit rate is one number; your workload is a curve. `toolrecall trend` shows the daily hit rate and — crucially — *which path classes* are missing, so you can tell "cache is broken" from "this directory is never cacheable" and fix either honestly.

`toolrecall stats` shows cumulative counters since install. They average over every regime your workload has been through, so a 62% day and an 82% day become an invisible 71%. The trend view answers the question that actually matters: **how good is ToolRecall for my use case, right now, and where is it losing reads?**

```console
$ toolrecall trend
  ToolRecall Hit-Rate Trend (daily, from access_log)
  =====================================================
  coverage: 2026-09-07 05:32 → 2026-09-08 12:36 (50000/50000 window entries)

  date        reads   hits  misses  hit%
  ------------------------------------------
  2026-09-07   30399   18744   11655   61.7
  2026-09-08   19599   14143    5456   72.2

  Worst hit-rate classes (min 100 reads in window):
  path_class                                             reads    share   hit%
  ------------------------------------------------------------------------
  /home/u/.hermes/webui                              14315   28.6%   27.9
  /home/u/.hermes/cron                                9163   18.3%   34.9
  /home/u/docs                                        2211    4.4%   91.7
```

### Reading the output

- **Daily table** — hit% per day. A falling or flat-lined rate is a signal; a rising one after a config change confirms the change worked.
- **Worst classes** — path classes (directory level) with the lowest hit rates, ≥100 reads each. The two numbers to weigh together:
  - **share%** — how much of your traffic this class is. A 5% class missing 90% of its reads costs little; a 28% class missing 72% caps your whole rate.
  - **hit%** — persistently low usually means the class is *rewritten on every access* (session transcripts, logs, generated files). Those reads can never hit by construction.

### Acting on it

If a high-share class is rewritten every access, pin it to never-cache so it exits the miss accounting instead of polluting it:

```toml
# ~/.config/toolrecall/toolrecall.toml
[cache]
file_ttls = { "~/.hermes/webui/sessions/*" = 0 }
```

`ttl = 0` = serve-through: every read is honest (fresh from disk), and the class stops counting as misses — your headline hit rate reflects only what the cache *can* do. If instead the class has stable files and still misses (low hit% on low-churn content), that is a real cache bug — please [open an issue](https://github.com/whiskybeer/toolrecall/issues).

### Notes

- **Data source / retention:** computed at query time from the `access_log` rolling window (`access_log_keep`, default 50k rows) plus `access_log_banked`, the per-day/per-path rollup that dropped rows are moved into rather than deleted. Nothing scheduled, no extra state. Days older than the live window are still counted from the rollup; only days older than that are out of reach — and the `coverage` block says so.
- **Read-only, daemon-free:** the CLI opens the cache DB read-only (WAL-safe); it neither needs nor touches the running daemon.
- **`--json`** for scripting/observers: `{"trend": [...], "miss_classes": [...], "coverage": {...}}`.
- **`--days N`** limits the daily table to the most recent N days (default 7).

---

## Context Tracker

> **TL;DR:** ToolRecall caches file reads so re-reading is instant (~0.1ms). The Context Tracker adds **dirty-file awareness**: the agent drops old file content from its context window and re-reads on demand from cache — keeping context bounded and breaking the O(n²) attention-cost snowball.

Every turn, an agent appends all prior tool output to its history, and the LLM computes attention over the whole sequence — **O(n²) in tokens**. ToolRecall caches the *I/O* but not the *context window*; without help, file content the agent read ten turns ago still sits in context as redundant overhead.

The Context Tracker records which files were **written** (made *dirty*) since a user-defined checkpoint. Clean files (read but not modified) are safe to drop: a cache hit returns the same content in ~0.1ms, so dropping costs nothing.

| Category | Meaning | Agent action |
|----------|---------|--------------|
| **Dirty** | Modified by the agent since checkpoint | **Keep** — uncommitted work |
| **Clean** | Read but not modified | **Drop from context**, re-read from cache if needed |
| **Untracked** | Never read | Not in context — no action |

**Available in the MCP Bridge as five tools** — `context_set_checkpoint`, `context_get_dirty`, `context_get_stats`, `context_reset`, `context_get_hint`. The bridge **auto-appends a drop hint to tool responses after the agent's first `context_set_checkpoint` call** (checkpoint opt-in), telling it which clean files to drop — agents that never checkpoint (e.g. Claude Code) see no hint text. No agent-side config is required beyond the pattern.

**Measured, not modeled.** On real runs (Hermes agent, DeepSeek V4 Flash — a model with prefix caching already on), the tracker sent **9.5× fewer request tokens per turn** (8,077 vs 76,430 at turn 10) and the session ran **7.4× longer** (140 vs 19 turns) before hitting the context wall. Because it shrinks the context window itself — not just what the provider caches — the benefit holds for **prefix and non-prefix models alike**.

**What that means in ordinary sessions.** The 9.5×/7.4× above is the **read-only best case** — 4 files re-read in a loop, no writes, no harness-side compaction. Across **240 real mixed sessions (48,125 turns)**, unchanged clean file content is **~11 % of the per-turn input** (median; 11.7 % by bytes), and the share **shrinks as sessions get longer** (<50 turns ≈ 22 %, ≥400 turns ≈ 9 %). So in real usage the tracker is a **~10–15 % per-turn context reduction that delays compaction**, not a 7× endurance multiplier.

How far it goes depends on the workload: an agent that rewrites whole files every turn saves less than one that re-reads the same files. The table below is the **modeled ceiling** — it assumes an idealized re-read-heavy agent that drops every clean file each turn (~7 files/turn):

| Agents × Turns | Baseline (attention pairs) | With Tracker (every-turn drops) | Reduction |
|:---:|:---:|:---:|:---:|
| 1 × 30 | 1.27T | 127B | **90%** |
| 5 × 30 | 6.35T | 635B | **90%** |
| 10 × 30 | 12.7T | 1.27T | **90%** |
| 20 × 30 | 25.4T | 2.54T | **90%** |
| 10 × 100 | 171T | 4.23T | **97.5%** |

**Read this number carefully:** the ~90% (up to 97.5%) is a **modeled upper bound** for an idealized re-read-heavy session — **not** a measured benchmark. The measured headline is the **9.5× fewer tokens / 7.4× longer endurance** above. Two caveats hold either way: the daemon can't *force* the agent to drop — it provides the data, the agent must act on it — and append-only harnesses (Claude Code, Cursor) can't use the tracker at all. See [Agent Compatibility](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_COMPATIBILITY.md).

Full detail: [Context Tracker](https://github.com/whiskybeer/toolrecall/blob/main/docs/CONTEXT_TRACKER.md) · [Agent integration](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENTS.md) · [Stale-file detection](https://github.com/whiskybeer/toolrecall/blob/main/docs/CONTEXT_STALE.md)

---

## Recall Tier *(opt-in, experimental)*

> **TL;DR:** Keep only a pointer to output you probably won't need; restore it on the rare turn you're wrong.

Most blocks an agent sees are reproducible — a file at a path, a command, an API call keyed by request hash. Re-reading is byte-identical, so dropping the content is free. **Non-reproducible** content — a one-shot API response, a live web snapshot, ephemeral tool output that would never come back identical — can't be re-fetched, so it has historically been forced to sit in the context window at full token cost, every turn, just in case it's needed again.

The Recall Tier lets an agent do something else entirely: **evict it by default, restore on demand.** It works like a scratchpad that's always there but only billed when opened:

1. **`recall_store`** persists the raw content out-of-band and returns a tiny deterministic **`node_id`** pointer.
2. The agent keeps **only** the pointer in context.
3. **`recall_get(node_id)`** restores the raw bytes **on demand** — the exact lossless-recoverable eviction contract the Context Tracker already gives reproducible files, extended to the non-reproducible tail.

**How this is different from a cache hit.** A cache hit *avoids* an LLM round-trip; a `recall_get` *is* one, because it re-inserts the bytes. The win is never in the turn you call `get` — it's in all the turns you don't have to. A 10k-token block stored on turn 5 and never re-read costs 0 for the remaining 195 turns of a 200-turn task instead of 1.95M token-turns of sitting in context.

### When to use it (and when not to)

| Use it when… | Don't bother when… |
|---|---|
| The block is a non-reproducible one-shot (web/API response, ephemeral output) | Content that is reproducible — the normal cache already handles it, losslessly |
| You need to bound context size but can't depend on a re-fetch | You'll definitely need the block again soon (eviction is only worth it if eviction usually stands) |
| The pointer is meaningfully smaller than the content | The content is tiny to begin with |

The feature is off by default and adds **zero runtime dependencies**. Enable with `[recall].enabled = true` (or `TOOLRECALL_RECALL_ENABLED=true`). The default TTL is **0 = never expire** — set `[recall].ttl` (or `TOOLRECALL_RECALL_TTL`) in seconds to bound how long entries live. Expired entries are treated as cache misses, purged lazily on read, and swept from disk by the regular GC cycle; they are never returned and never count as cached.

> **Status: experimental.** The tier works and is tested (roundtrip, dedup, TTL expiry, lazy purge, GC sweep), but it is not yet driven by any first-party shim or adapter — no agent calls `recall_store` automatically today. You opt into it explicitly (via CLI or MCP) or not at all. See [docs/RECALL_TIER.md](https://github.com/whiskybeer/toolrecall/blob/main/docs/RECALL_TIER.md) for the contract.

### Accounting and honesty

Every `recall_get` hit records the entry's token count in a dedicated `recall` sink in `cache_status`, tracked separately from file-cache hits. **This is a "bytes served" counter, not a savings claim.** It means "this much content was restored via the recall tier" — useful for understanding what the pool is doing, not a number that belongs in a cost-savings banner. Real savings from eviction-only use (never restoring) are invisible to accounting by definition: the win is that the context window stayed small, and there's nothing to count.

Full detail: [Recall Tier](https://github.com/whiskybeer/toolrecall/blob/main/docs/RECALL_TIER.md)

---

## Input Dedup Hook

> **TL;DR:** AI agents re-read the same files over and over, and every read pastes that file into the message they send to the model. This hook removes the repeated copies before they're billed — cutting input tokens with cost measured, not estimated.

**Why this matters, in plain English.** When an agent works on a task it re-reads the same files many times, and each read sends that file's contents to the model again. On a long session the same file can be sent five, ten, twenty times — and normal billing charges you for *every* copy. The hook keeps the **first** copy (so the model still has the information, and the provider's own caching stays intact) and turns every later repeat into a short note like *"same content as before — see message 4."* You pay for each block once, not once per read. How much you save depends on your agent: one that re-reads the same files a lot saves the most.

| Metric (80 req/arm, SWE-bench Lite × 8 turns) | WITH dedup | WITHOUT dedup | Saved |
|---|---|---|---|
| **Total prompt tokens** | 282,688 | 417,256 | **134,568 (−32.3%)** |
| **Billed cost (OpenRouter)** | $0.0134 | $0.0191 | **$0.0057 (−30.0%)** |

**Prefix caching preserved.** Effective per-token rate is near-identical between arms (Δ $0.0015/M) — the keep-first design stubs only *later* duplicates, so each block's first occurrence is byte-identical to the non-dedup arm. The honest shape of the method: it saves on *re-reads* (savings appear from turn 4, growing to **−49.9%** by turn 8), not first reads.

**Honesty (stated explicitly):** token savings are **billing-verified**; **task-quality is not**. A SWE-bench pass@1 A/B was attempted but inconclusive (the baseline model scored 0 on the chosen tasks even in isolation), so the defensible claim is: *"the hook removes wasted input tokens; its effect on task success is unverified."* Savings are also workload-dependent — an agent that rewrites whole files each turn saves less.

**Scope — what this hook is not.** Savings here exist only on content the agent *re-sends*. This hook is not the delta/eviction layer that produces the endurance numbers above: a harness that keeps state internally and never re-sends tool output has nothing to stub, and should expect **0%** — the same reason it does nothing on Claude Code. Measure your own duplicate ratio before assuming a saving.

**Zero-trust customer triage:** `bench/litellm_dedup/measure_duplicates.py` measures *your own* duplicate ratio from a JSONL export of your request bodies, entirely inside your perimeter, no network, no API key — so you know what you'd save before any pilot. It reports volume stubbable, deliberately *not* billed-$, because real savings depend on prefix-cache economics.

**Two ways to run it** — same algorithm (`toolrecall.dedup`), same knobs (`TOOLRECALL_DEDUP_MIN_CHARS`/`_PROTECT_LAST`/`_MEDIA`), same `X-ToolRecall-No-Dedup` opt-out semantics:

| | Built-in proxy dedup | LiteLLM gateway hook |
|---|---|---|
| Where | ToolRecall's own forward proxy (`:8569`) — the one your `base_url` already points at | A separate [LiteLLM Proxy](https://docs.litellm.ai/docs/proxy/quick_start) in front of the provider |
| Enable | `[forward_proxy] dedup = true` (or env `TOOLRECALL_FORWARD_DEDUP=1`), restart daemon | `litellm_settings: callbacks: toolrecall.adapters.litellm.handler` in LiteLLM's `proxy_config.yaml` |
| Streaming requests | ✅ rewritten before the stream relay | ⚠️ LiteLLM bypasses `async_pre_call_hook` on some paths (see adapter docstring) |
| Extra process | none | LiteLLM Proxy |
| Attribution stats | `toolrecall dedup-stats` | — |

The built-in path was verified end-to-end against live OpenRouter billing through `:8569`: a two-turn conversation re-pasting a ~1,141-token tool result billed 1,245 prompt tokens on turn 2 with dedup vs 2,217+ without — turn 2's *billed cost* stayed ≈ turn 1's because the keep-first prefix remains byte-identical to provider prompt caching.

Full benchmark & methodology: [LiteLLM Dedup Benchmark](https://github.com/whiskybeer/toolrecall/blob/main/bench/litellm_dedup/README.md)

---

## Working Set Eviction (Forward Proxy)

> **TL;DR:** Once a long coding session grows past its threshold, ToolRecall swaps out old finished tool outputs and superseded file reads for compact pointers while keeping recent turns, active paths, and prompt caching intact. **Default ON for OpenAI/OpenRouter (Hermes, etc.); default OFF (opt-in) for Anthropic/Claude.** *(Sign convention across all ToolRecall docs & benchmarks: negative `%` = cheaper / fewer tokens; positive `%` = costlier / more tokens.)*

**In plain English:**
- **Short & medium chats stay untouched:** Working Set stays completely inactive below the provider/TTL trigger (`60k` on OpenAI/OpenRouter and Anthropic `ttl: "1h"`, `30k` on Anthropic `5m` TTL).
- **Hermes / OpenRouter (default ON, `60k/20k/25k`):** Because prefix rewrites cost `1.0×` (no cache-write premium), eviction pays back in **~1 turn**. Across 4 continuous DeepSWE tasks (`deepseek-v4.1-flash-1017`), default-ON Working Set cut billed cost **−44.5%** (`\$0.3858` vs `\$0.6946`), prompt tokens **−50.4%** (`28.25M` vs `56.93M`), peak context **−50.8%** (`210.9k` vs `428.8k`), and wall time **−30.8%** (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts); on an 8-issue SWE-bench verification, active prompt size dropped `82.8k → 42.7k` (**−42.6%** per-turn cost on the next turn). Past `assistant` `tool_calls` inputs stay resident by default (`evict_tool_inputs = false` opt-in) so models do not imitate evicted stubs into new tool calls.
- **Claude Code / Anthropic (default OFF — opt-in via `working_set_anthropic = true`):** Uses `30k/10k/15k` for `5m` TTL and **`60k/20k/25k` for `ttl: "1h"`** with 4-slot pinned breakpoints while preserving `thinking` blocks. Why opt-in instead of default ON? Anthropic `1h` cache writes cost `20:1` vs cached reads at API list rates (`~40:1` under Claude CLI quota accounting), so billed cost breaks even or increases unless sessions run very long. Measured: **−30.1%** peak context / **−21.3%** prompt tokens on one 40-issue Sonnet session (n=1 per arm); cost roughly neutral to worse (**−4% to −8%** at API list rates but **+4.5%** in Claude CLI `cost_usd` at the `30k` trigger; **+8% to +13%** on every pricing basis at the shipped `60k` `ttl: "1h"` default, 4 DeepSWE tasks, n=1). Enable it explicitly when a smaller, reversible prompt matters more than cost. Whether this postpones Claude Code's own auto-compaction has not been measured; the benchmarks record peak prompt size, not compaction count.
- **Automatic disk pruning:** Archived blobs in `~/.toolrecall/ws_evicted/` refresh on re-hit and prune past `7` days, `50 MB`, or `2,000` files (decision logs rotate at `2 MB`).
- **Related approaches:** See [Related approaches](https://github.com/whiskybeer/toolrecall/blob/main/docs/FORWARD_PROXY.md#related-approaches) for how this differs from Anthropic's server-side context editing and Headroom.

Active automatically for OpenAI/OpenRouter whenever traffic uses `:8569` (`OPENAI_BASE_URL=http://localhost:8569/v1`). To opt **in** for Anthropic/Claude or opt **out** globally:

```toml
# ~/.config/toolrecall/toolrecall.toml
[forward_proxy]
working_set = true              # default ON for OpenAI/OpenRouter (set false or X-ToolRecall-No-Working-Set: 1 to disable)
working_set_anthropic = true    # default OFF; set true (or TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC=1) to enable for Claude/Anthropic
```

Full mechanism & telemetry details: [Forward Proxy — Working Set Eviction](https://github.com/whiskybeer/toolrecall/blob/main/docs/FORWARD_PROXY.md#working-set-eviction) · [SWE-bench Sprint & DeepSWE Benchmarks](https://github.com/whiskybeer/toolrecall/blob/main/docs/BENCHMARK_SWEBENCH_SPRINT.md)

---

## How It Works

```mermaid
flowchart LR
    subgraph Agents
        A1["Claude Code"]
        A2["Cursor"]
        A3["Aider"]
        A4["Hermes"]
    end
    subgraph Daemon["ToolRecall Daemon"]
        MP["MCP Multiplexer"]
        CA["Cache (LRU + SQLite)"]
        SG["Security Gate"]
        FP["Forward Proxy"]
    end
    subgraph OS["OS Layer"]
        FS["Filesystem / Network"]
    end

    A1 --> MP
    A2 --> MP
    A3 --> MP
    A4 --> MP
    MP --> CA
    MP --> SG
    MP <--> FS
    A1 --> FP
    FP --> CA
    FP <--> FS
```

One daemon, five access paths: Python client, MCP bridge, HTTP bridge, forward proxy, OS-level shim. All share one cache, one security gate, one multiplexer. See [Architecture](https://github.com/whiskybeer/toolrecall/blob/main/docs/ARCHITECTURE.md).

---

## When To Use It

| You want this... | Use this... | Works for |
|-----------------|-------------|-----------|
| $0 dev loops — repeated API calls cost nothing | Forward Proxy | Any agent |
| More context headroom & lower cost on long OpenAI/OpenRouter sessions (`60k+`); opt-in headroom for marathon Claude sessions | Working Set Eviction (default ON OpenAI/OpenRouter; opt-in Anthropic) | Hermes/OpenRouter (`OPENAI_BASE_URL`, **−44.5%** cost on 4 DeepSWE tasks, n=1); opt-in Claude Code for headroom only, cost roughly neutral to worse (`ANTHROPIC_BASE_URL` + `working_set_anthropic = true`) |
| Lower per-turn cost on long agent sessions | Context Tracker | Stateless agents (Hermes, Google ADK, LangChain / LangGraph, custom loops) |
| Cached file reads, lower context bloat | File / Terminal Cache | Stateless agents — bounded context growth. **Not** for agents with built-in context management (Claude Code, Cursor, Codex CLI) |
| Deterministic CI tests for agent behavior | Replay Mode | Any agent |
| Guardrails between agents and your machine | Security Gate | Any agent |
| Warm MCP servers across sessions | MCP Multiplexer | Multi-session hosts; agents without native MCP config |
| One warm cache for a whole team | Network Daemon (A6) | Any agent over TCP+TLS |
| All of the above | `toolrecall setup` then add the MCP bridge | See per-agent notes |

---

## Installation

### One-time setup

```bash
pipx install toolrecall && toolrecall setup   # or: uv tool install toolrecall && toolrecall setup
```

> **PATH check:** After installation, make sure `toolrecall` is on your `$PATH`.  
> `pipx` puts binaries in `~/.local/bin/`, `uv tool install` in `~/.local/share/uv/tools/`.  
> If `toolrecall` isn't found, add the right directory to your PATH or reinstall inside the venv your agent uses.

> **Shim in the right venv:** `toolrecall shim --install` installs the `.pth` shim into the
> **current Python environment**. If you installed via `pipx` or `uv tool install`, the
> shim goes into that isolated environment — not your agent's venv. The agent won't see it.
> `toolrecall setup` auto-detects common agent venvs and installs the shim there too.
> For declared runtimes (the update-hook-safe path), list them in
> `[shim].required_venvs` and run `toolrecall shim --reconcile --yes`.
>
> ⚠️ **`shim --install --all` is machine-wide and mutating.** It installs the
> `toolrecall` package into every discovered venv and writes
> `site-packages/tr_shim.pth`, which patches `open()` for every future process in
> those environments. Benchmark/measurement venvs reachable this way become
> cache-contaminated (their "naive" arm starts hitting the cache). It refuses to
> run non-interactively without `--yes`. Prefer `--venv <path>` or `--reconcile`;
> undo with `shim --uninstall --venv <path>`.
> If you need to target a specific venv manually:
> ```bash
> toolrecall shim --install --venv ~/.hermes/hermes-agent/venv
> toolrecall shim --install --venv ~/.local/share/uv/tools/hermes-agent
> ```
> The `toolrecall` package must also be installed in that venv (`import toolrecall` must work).

**Agent type → mechanism:** pick based on what your agent is:

| Agent type | Mechanism | Needs `toolrecall` in the venv? | Setup action |
|---|---|---|---|
| Python agent, own venv (Hermes, Google ADK, LangChain, Aider, custom loops) | `.pth` shim in the agent venv (transparent `open()` cache) | yes | `toolrecall shim --install --venv <path>` (opt-in) |
| Non-Python agent (Claude Code, OpenCode, Cursor, Cline, Codex CLI, Windsurf) | MCP bridge (`toolrecall mcp`) | n/a | register an MCP server |
| System python / global interpreter | shim in user site-packages | yes | `toolrecall shim --install` |

> The `.pth` shim is **opt-in, default off** — `toolrecall shim --install` or
> `--venv`/`--all` prompts before enabling. Use `--yes` to skip the prompt.
> Verify with `toolrecall shim --status [--all]` — it prints `probe: pass` only
> when the shim actually imports in that venv from a neutral cwd, and flags
> `DRIFT` when the venv's shim modules differ in content from this install (a
> stale copy that still imports cleanly is exactly what `probe` cannot see).

`toolrecall setup` creates `~/.config/toolrecall/toolrecall.toml` with default-deny security, generates a systemd user unit, and starts the daemon. After this, every `toolrecall` command "just works".

Daemon auto-start fallback: systemd -> os.fork() -> DETACHED_PROCESS (Linux -> Docker/macOS -> Windows).

### Per-agent integration

| Method | How | When to use |
|--------|-----|-------------|
| **MCP Bridge** | `toolrecall mcp` in agent's MCP config | Any MCP-capable agent (recommended) |
| **Go Client (tr)** | `tr read file.py`, `tr term "hostname"` | Shell scripts, CI, any language |
| **Python Shim** | `toolrecall shim --install` | Every Python process auto-caches `open()` |
| **Python Client** | `from toolrecall.client import cached_read` | Direct embedding in Python code |
| **HTTP Bridge** | `toolrecall debug` on :8570 (`/read?path=` `/term?cmd=` `/stats` `/health`) | Minimal demo/testing endpoint; for production use the MCP bridge or `tr` |
| **Forward Proxy** | Set `OPENAI_BASE_URL=http://localhost:8569/v1` | Cache API responses, zero tokens on hit |

### Extra storage backends

```bash
pip install toolrecall[libsql]       # libSQL local backend
pip install toolrecall[libsql-sync]  # libSQL + Turso Cloud sync
```

---

## CLI Quick Reference

```
toolrecall setup          One-shot: config + systemd + daemon start  [required once]
toolrecall daemon         Start daemon: cache + MCP bridge + forward proxy :8569
toolrecall status         Cache status and stats                     [auto-starts]
toolrecall stats          Detailed cache statistics (JSON)           [auto-starts]
toolrecall trend          Daily hit-rate trend + worst miss classes  [no daemon]
toolrecall trend --json   Machine-readable trend (observer/CI)       [no daemon]
toolrecall top            Interactive TUI dashboard: stats, access log, trend, tracker
toolrecall invalidate     Clear agent caches (api_cache: scope=api)  [auto-starts]
toolrecall reset-stats    Reset the stats window (counters are banked, not deleted)
toolrecall mcp            Start MCP Bridge                           [auto-starts]
toolrecall serve          Forward proxy — daemon already owns :8569; standalone on another port:
toolrecall serve --port 9090   Standalone forward proxy on :9090 (daemon must be stopped)
toolrecall replay         Record/replay agent sessions; tree|fork|at for fork-tree branches
toolrecall shim --install [--venv <path>|--all]  Install OS-level cache shim (.pth) — opt-in
toolrecall shim --reconcile [--yes]             Install into [shim].required_venvs only
toolrecall shim --status [--venv <path>|--all]   Check shim presence + import probe
toolrecall shim --uninstall [--venv <path>|--all] Remove .pth shim
toolrecall turso          Turso Cloud sync: init, enable, disable, status
toolrecall init           Create default config.toml and .env
toolrecall config-set     Set a config value
toolrecall context        Inspect Context Tracker / Recall Tier        [auto-starts]
toolrecall index          Index knowledge DB (FTS5 search)  [not file cache pre-warm]
toolrecall index-memory   Index agent memory stores
toolrecall index-dir      Index a directory for FTS5 search [not file cache pre-warm]
toolrecall index-compact  Rebuild FTS index + VACUUM (reclaim knowledge-DB bloat)
toolrecall proxy          Attach/detach Hermes' LLM traffic to the forward proxy (billed-savings path)
toolrecall healthcheck    Daemon/cache healthcheck — 0 running, 1 down, 2 error; --clean-stale clears dead state
toolrecall logs [--tail N] [--level X]   Inspect the rotating log rail
toolrecall update         Self-update from a pinned package index ([update].index_url)
toolrecall nginx          Generate nginx reverse-proxy config (~/.toolrecall/nginx-toolrecall.conf)
toolrecall debug          Minimal HTTP demo server on :8570 (/read /term /stats /health)
toolrecall restart        Health-checked systemd restart (config check → restart → verify)
toolrecall stop           Stop the daemon and revert agent proxy base-URL wiring
```

> **Knowledge indexing ≠ cache warming:** `toolrecall index*` commands build an FTS5 search index for knowledge retrieval (`docs_search()`). They do NOT pre-warm the file/terminal/API response cache. The daemon's file cache warms naturally as the agent reads files — no separate command needed.

Full reference: [CLI.md](https://github.com/whiskybeer/toolrecall/blob/main/docs/CLI.md)

---

## Configuration

```toml
# ~/.config/toolrecall/toolrecall.toml
[mcp]
allowed_paths = ["~/projects"]  # Default-deny: [] reads nothing. `toolrecall init` writes ["/tmp", "~/.toolrecall"]; with no config at all the packaged base allows "~" (see SECURITY.md §1.B)
allow_terminal = false

[cache]
terminal_default_ttl = 300

[mcp_multiplex]
enabled = true
servers = ["time", "sequential-thinking", "cache-fs"]

[recall]
enabled = false   # opt-in Recall Tier (lossless-recoverable eviction)

[tracker]
# 0.8.21: checkpoint/dirty/clean state survives daemon restarts (default 6h, 0 = off)
persist_ttl = 21600
# ignore_read_prefixes = []   # paths never counted as agent context reads

[security]
# F1: strict realpath-only containment by default; lexical symlink rescue
# is opt-in (Windows junction attacks against Layer B are easiest)
allow_symlink_escapes = false

[update]
# F2: self-update pinned to ONE index (default official PyPI) — pip can't discover extras
enabled = true
check_interval_hours = 24
# Announce-only default: a newer release is printed at CLI entry and surfaced
# to your agent via tool-output hints — never installed silently. Install with
# `toolrecall update`, or set auto_apply = true to restore install-on-detect.
auto_apply = false
# index_url = ""   # e.g. an internal mirror; > TOOLRECALL_UPDATE_INDEX_URL > PyPI

[network]
# A6: shared team daemon — OFF by default. Daemon host:
enabled = false          # true starts a TCP listener alongside UDS
bind = "127.0.0.1"       # non-loopback ONLY behind VPN + tls=true
port = 8570
# token: TOOLRECALL_NETWORK_TOKEN env preferred (never commit it)
# openssl rand -hex 32   # generate with this
# tls = true             # REQUIRED outside loopback/VPN (HMAC ≠ encryption)
# tls_cert = "/etc/toolrecall/cert.pem"
# tls_key = "/etc/toolrecall/key.pem"    # chmod 600

# Team members connect with:
#   TOOLRECALL_TRANSPORT=tcp://daemon-host:8570
#   TOOLRECALL_NETWORK_TOKEN=<same token>
#   TOOLRECALL_NETWORK_TLS=true
#   TOOLRECALL_NETWORK_TLS_CA=/path/to/daemon-cert.pem   # pin + verify
#
# Remote callers are default-deny: scope each token-id, or they get
# nothing (see SECURITY.md §9):
# [network.clients.network-client]
# allowed_paths = ["/srv/projects"]
# allow_terminal = false

[forward_proxy]
# Starts on :8569 automatically with the daemon
# working_set = true              # Default ON for OpenAI/OpenRouter (60k trigger; evict_tool_inputs opt-in)
# working_set_anthropic = false   # Default OFF; set true (or TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC=1) for Claude/Anthropic
# dedup = false                   # Opt-in: strip duplicate file-content blocks pre-billing (−32.3% on SWE-bench Lite)
```

`TOOLRECALL_*` env vars override TOML. Full reference: [Configuration Reference](https://github.com/whiskybeer/toolrecall/blob/main/docs/CONFIG_REFERENCE.md)

---

## Platform Support

| Platform | Transport | Status |
|----------|-----------|--------|
| **Linux** | Unix Domain Sockets | Tested in CI |
| **macOS** | Unix Domain Sockets | Should work (POSIX) |
| **Windows** | TCP localhost:8568 | Experimental |

---

## Documentation

- **[toolrecall.dev](https://toolrecall.dev)** — documentation portal, benchmarks, downloads
- [Architecture](https://github.com/whiskybeer/toolrecall/blob/main/docs/ARCHITECTURE.md) — system design, components, data flow, token costs
- [MCP Multiplexer](https://github.com/whiskybeer/toolrecall/blob/main/docs/MCP_MULTIPLEXER.md) — daemon-managed MCP server pool
- [Forward Proxy](https://github.com/whiskybeer/toolrecall/blob/main/docs/FORWARD_PROXY.md) — API response caching, Working Set eviction, provider list, auth routing
- [Replay Mode](https://github.com/whiskybeer/toolrecall/blob/main/docs/REPLAY_MODE.md) — record/replay tool calls for deterministic CI
- [Security Architecture](https://github.com/whiskybeer/toolrecall/blob/main/SECURITY.md) — policy gate, trust boundary
- [Agent Compatibility](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_COMPATIBILITY.md) — per-agent value, config, caveats
- [Agent Tracking](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_TRACKING.md) — per-agent cache stats, multi-agent attribution
- [Benchmark](https://github.com/whiskybeer/toolrecall/blob/main/docs/BENCHMARK.md) — three-arm controlled measurement (naive vs prefix vs toolrecall), context efficiency, billed cost
- [SWE-bench Sprint & DeepSWE Benchmarks](https://github.com/whiskybeer/toolrecall/blob/main/docs/BENCHMARK_SWEBENCH_SPRINT.md) — continuous-session Hermes & Claude Code Working Set benchmarks (`40`-issue Sonnet, `8`-issue Flash, `4`-task DeepSWE)
- [LiteLLM Dedup Benchmark](https://github.com/whiskybeer/toolrecall/blob/main/bench/litellm_dedup/README.md) — gateway dedup hook: −32.3% prompt tokens / −30% cost, billing-verified
- [LiteLLM Adapter](https://github.com/whiskybeer/toolrecall/blob/main/toolrecall/adapters/README.md) — `litellm_settings.callbacks` hook wiring and sample proxy config
- [Go Dedup Reference](https://github.com/whiskybeer/toolrecall/blob/main/go/dedup/README.md) — pure-Go request-level `dedup_messages` reference implementation
- [Bench Infrastructure](https://github.com/whiskybeer/toolrecall/blob/main/bench/README.md) — reproduce the three-arm benchmark
- [Test Suite](https://github.com/whiskybeer/toolrecall/blob/main/tests/README.md) — test runner documentation
- [CLI Reference](https://github.com/whiskybeer/toolrecall/blob/main/docs/CLI.md) — all subcommands
- [Configuration Reference](https://github.com/whiskybeer/toolrecall/blob/main/docs/CONFIG_REFERENCE.md) — config.toml, env vars
- [Context Stale](https://github.com/whiskybeer/toolrecall/blob/main/docs/CONTEXT_STALE.md) — provably stale files in agent conversations
- [Context Tracker](https://github.com/whiskybeer/toolrecall/blob/main/docs/CONTEXT_TRACKER.md) — checkpoint-based dirty-file tracking
- [AGENTS.md](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENTS.md) — agent instructions for MCP context tracker integration
- [Recall Tier](https://github.com/whiskybeer/toolrecall/blob/main/docs/RECALL_TIER.md) — opt-in lossless-recoverable eviction for non-reproducible content
- [Testing Guide](https://github.com/whiskybeer/toolrecall/blob/main/docs/TESTING.md) — test philosophy, per-file coverage
- [How It Works](https://github.com/whiskybeer/toolrecall/blob/main/docs/HOW_IT_WORKS.md) — quick technical overview
- [libSQL Backend](https://github.com/whiskybeer/toolrecall/blob/main/docs/LIBSQL_COMPARISON.md) — multi-writer, vector search, cloud sync
- [Docker Deployment](https://github.com/whiskybeer/toolrecall/blob/main/docs/DOCKER.md) — containerized stack
- [Troubleshooting](https://github.com/whiskybeer/toolrecall/blob/main/docs/TROUBLESHOOTING.md) — common fixes
- [Changelog](https://github.com/whiskybeer/toolrecall/blob/main/CHANGELOG.md) — version history
- [Cost Savings](https://github.com/whiskybeer/toolrecall/blob/main/docs/COST_SAVINGS.md) — why savings are model/provider-agnostic
- [Resilience](https://github.com/whiskybeer/toolrecall/blob/main/docs/RESILIENCE.md) — coalescing, retry, circuit breaker (`toolrecall/resilience.py`)
- [Tree Search](https://github.com/whiskybeer/toolrecall/blob/main/docs/TREE_SEARCH.md) — tree search over agent executions: cost model, phased contract, GEPA integration
- [Go Client](https://github.com/whiskybeer/toolrecall/blob/main/go-client/README.md) — standalone `tr` binary for any language/shell
- [Agent Configs](https://github.com/whiskybeer/toolrecall/blob/main/configs/README.md) — ready-to-use MCP configs for popular agents
- **Framework Adapters:**
  - [Google ADK](https://github.com/whiskybeer/toolrecall/blob/main/docs/google-adk.md) — `@cached_tool` decorator + forward proxy
  - [LangChain / LangGraph](https://github.com/whiskybeer/toolrecall/blob/main/docs/langchain.md) — `ToolRecallCache` BaseCache + `cached_tool` tool wrapper
  - [LangGraph Checkpointing](https://github.com/whiskybeer/toolrecall/blob/main/docs/langgraph-adapter.md) — `BaseCheckpointSaver` + `@cached_tool` for nodes; fork/resume for tree-search agents
  - [herdr](https://github.com/whiskybeer/toolrecall/blob/main/docs/herdr.md) — `tr` binary + MCP bridge for any pane
  - [Odysseus](https://github.com/whiskybeer/toolrecall/blob/main/docs/odysseus.md) — `cached_tool` decorator + MCP server caching
  - [LiteLLM Dedup Hook](https://github.com/whiskybeer/toolrecall/blob/main/bench/litellm_dedup/README.md) — gateway dedup callback (see benchmark entry above)
  - [GEPA](https://github.com/whiskybeer/toolrecall/blob/main/toolrecall/adapters/README.md#gepa--evaluate-adapter-over-the-replay-fork-tree) — prompt-optimizer `evaluate` adapter over the replay fork tree (design: [Tree Search](https://github.com/whiskybeer/toolrecall/blob/main/docs/TREE_SEARCH.md)); billed: real GEPA loop `bench/results/GEPA_REAL_RESULTS.md` (equal-work replay: agent LLM cost −45…−78% on deepseek, −21…−72% on mistral; no score loss), synthetic fork A/B `bench/results/GEPA_FORK_AB_RESULTS.md` (79–83%, 25/25 byte-exact HIT replays)
  - Warp (`toolrecall.adapters.warp`) — routes Warp's custom inference endpoint through the forward proxy; canonicalization contract in [Canonicalization](https://github.com/whiskybeer/toolrecall/blob/main/docs/CANONICALIZATION.md)
- [Hermes Transparent Cache](https://github.com/whiskybeer/toolrecall/blob/main/docs/HERMES_TRANSPARENT_CACHE.md) — auto-patching for Hermes
- [Normalizer](https://github.com/whiskybeer/toolrecall/blob/main/docs/NORMALIZER.md) — cache key normalization, deterministic JSON
- [Canonicalization](https://github.com/whiskybeer/toolrecall/blob/main/docs/CANONICALIZATION.md) — request-body canonicalization (warp profile): volatile-field stripping for cross-session replay, experiment status + known risks
- [Knowledge DB](https://github.com/whiskybeer/toolrecall/blob/main/docs/KNOWLEDGE_DB.md) — FTS5 indexing guide
- [Real-Agent Benchmark](https://github.com/whiskybeer/toolrecall/blob/main/docs/REAL_AGENT_BENCHMARK.md) — edit-heavy session results
- [Appendix](https://github.com/whiskybeer/toolrecall/blob/main/docs/APPENDIX.md) — comparison tables, OSI model, ROI, audit

---

## Contributing

```bash
git clone https://github.com/whiskybeer/toolrecall.git
cd toolrecall
make setup    # one-time dev deps
make test     # run tests
make check    # lint + format
```

See [Testing Guide](https://github.com/whiskybeer/toolrecall/blob/main/docs/TESTING.md) and [Makefile](https://github.com/whiskybeer/toolrecall/blob/main/Makefile).

## Uninstall

```bash
systemctl --user stop toolrecall-daemon
systemctl --user disable toolrecall-daemon
pipx uninstall toolrecall
rm -rf ~/.toolrecall ~/.config/toolrecall
```