# How ToolRecall Works

One daemon. Four cache layers. One context tracker.

ToolRecall doesn't re-execute tool calls on repeat reads — it serves cached results from a shared daemon. The daemon intercepts file reads, terminal commands, MCP tool responses, and API proxy requests. Each layer has its own cacheability rules and invalidation strategy.

## The Four Cache Layers

| Layer | What it caches | Cache key | Invalidation | What a hit saves |
|-------|---------------|-----------|-------------|---------------------|
| **File cache** | File reads (open/read/close) | Path (mtime and size stored and checked) | mtime or size changes → evict + fresh read | Disk read; ~0.6 ms per hit via the daemon |
| **Terminal cache** | Output of allowlisted shell commands | Command string + cwd | TTL-based (configurable, sec–hr) | The subprocess: 5.33 ms → 0.014 ms for `git rev-parse HEAD` (`bench/run_3_local_tests.py`) |
| **MCP cache** | MCP tool results (search, fetch, docs) | Tool name + RFC 8785 (JCS) canonical arguments | TTL per tool config | The MCP server call; depends on tool latency |
| **Forward proxy** | HTTP API responses (provider requests) | SHA-256 of method + host + path + body; the body is canonicalized first when a canonicalization profile is active ([Canonicalization](CANONICALIZATION.md)) | Key-based — a different request is a different key | The whole provider call: a hit is never sent, so it bills 0 tokens |

Smaller special-purpose stores sit alongside these: the browser-check cache
(`caching/browser.py`), the work ledger for memoized evaluation results
(`caching/work_ledger.py`, used by the OpenEvolve adapter), the opt-in
[Recall Tier](RECALL_TIER.md) and [spilled tool output](SPILL_OUTPUT.md).

All four layers share one daemon process (~25 MB RSS) with a single LRU + SQLite backing store.

### File Cache

Every `cached_read()` goes through the daemon:
- **Hit:** LRU lookup (~0.001ms) → return. If evicted from LRU: SQLite lookup (~7ms) → re-prime LRU → return.
- **Miss:** Execute real read → store in LRU + SQLite → return.
- **mtime check:** On every lookup, a lightweight `stat()` (~0.01ms) compares the file's current mtime with the cached mtime. If they differ, the entry is evicted and a fresh read occurs.

Result: **99.3% hit rate** across 239 benchmark turns (3 seeds).

### Terminal Cache

Not every command that hits the terminal should be cached. The cache is gated by a configurable allowlist (`[cache] terminal_ttls` in config.toml). Commands outside the allowlist execute fresh every time.

The gate is `DEFAULT_CACHEABLE` in `toolrecall/caching/terminal.py` (8 built-in patterns), merged
with your `[cache] terminal_ttls` overrides — a command must appear in the
merged map to be cached at all; everything else executes fresh and records
no cache stats.

Built-in defaults:
- `hostname`, `whoami`, `pwd`, `uname -a` → cached 1h (very static)
- `uptime`, `free -h`, `df -h /`, `crontab -l` → cached 5 min (moderate)

Anything not in the map — `ls`, `git status`, `pip list` — is never cached
unless you add it to `[cache] terminal_ttls` (daemon restart required).

### MCP Cache

The daemon includes an MCP multiplexer that lazy-loads MCP server processes. Tool results from those servers (search results, fetch responses, DB lookups) are cached per tool name + argument hash. Idle servers auto-shutdown after 15 min.

### Forward Proxy

Point any OpenAI-compatible SDK at `http://localhost:8569/v1` (Anthropic-compatible: `http://localhost:8569`). The proxy:
1. Computes the request key (method + host + path + body, the body canonicalized first if a profile is active)
2. Checks the cache
3. On hit: returns the cached response — the provider is never contacted, so no tokens are billed
4. On miss: forwards to the provider and caches the response

Hits come almost entirely from repeat runs of the same task on unchanged code (CI, evals). Interactive turns rarely repeat byte-for-byte. A cache hit and provider prefix caching are separate: prefix caching discounts requests that *do* reach the provider, while a proxy hit never reaches it. The proxy also hosts Working Set eviction and input dedup, which shrink requests that are forwarded ([Forward Proxy](FORWARD_PROXY.md)).

## Context Tracker (Overlay)

The Context Tracker is not a cache layer — it's an overlay that tells the agent *what to drop from context*.

It tracks which files are **clean** (read-only) vs **dirty** (written by the agent) since the last checkpoint. The agent can drop clean files from its conversation history after every turn, keeping only dirty files + its own reasoning.

| Mechanism | Effect | Caveat |
|-----------|--------|--------|
| Clean files dropped | Context grows at ~910 tok/turn instead of ~8,000 | Estimations; real growth depends on workload mix |
| Dirty files kept | Agent never loses in-progress edits | Only tracks writes via `cached_write`/`cached_patch` — terminal `git add` bypasses |
| Re-read from cache | Dropped clean files can be re-read at ~0.6ms | Requires ToolRecall daemon running |

In the review benchmark (pure reads, 4 files per turn):
- **Without Context Tracker:** context exhausted at turn 19 (128K harness cap)
- **With Context Tracker:** 140 turns before exhaustion — **7.4× longer**

In the bugfix benchmark (mixed reads + writes, 3 seeds, gpt-4o-mini):
- **Without:** exhausted at turn 28
- **With:** alive at turn 200 — 86% fewer tokens at turn 30

See [CONTEXT_TRACKER.md](CONTEXT_TRACKER.md) for the full API and agent integration pattern.

## The Core Lookup Flow

```mermaid
flowchart TD
    Agent["Agent: read_file('main.py')"]
    CacheCheck{"In any cache layer?"}
    Execute["Execute real operation<br/>Store result in daemon<br/>Return fresh"]
    Return["Return cached result"]

    Agent --> CacheCheck
    CacheCheck -- "Hit (0.6–0.8ms)" --> Return
    CacheCheck -- "Miss" --> Execute
    Execute --> Return
```

Per-layer detail:
- **File:** cache check = LRU → SQLite → miss → real read. mtime validated on every hit.
- **Terminal:** cache check = command in allowlist + TTL valid. If yes: return cached. If no: execute.
- **MCP:** cache check = tool name + args hash in SQLite. If yes: return. If no: execute via MCP server.
- **Proxy:** cache check = request key (method + host + path + canonicalized body) in SQLite. If yes: return. If no: forward to provider.

## Deterministic Outputs

Every cache layer produces **byte-identical** results for identical inputs. This is not a mechanism — it's a *property* that emerges from the combination of:

1. Content-addressable cache keys, all derived in `toolrecall/keys.py` (SHA-256 request keys, JCS-canonical MCP arguments, path-keyed file entries validated by mtime)
2. No LLM in the caching loop (no AI makes cache-or-execute decisions)
3. Explicit invalidation rules: file entries are checked against mtime and size on every hit; terminal, MCP and API entries expire by configured TTL — no heuristic or model decides

This property matters because:
- Provider prefix caching (DeepSeek, Anthropic, OpenAI) requires byte-identical prefixes to apply discounts. Because ToolRecall strips clean file content deterministically, the remaining prefix (system prompt + instructions) stays stable across turns.
- Benchmark results are reproducible — same workload, same seeds, same token counts.
- No silent data corruption from an LLM guessing which content to cache.

## What ToolRecall Does Not Do

- **It does not replace provider prefix caching.** They're complementary. TR reduces what you send; provider caching discounts what you're billed.
- **It does not hallucinate or summarize.** There is no LLM in the caching path. `ttl=0` means never cache — binary, no AI middleman.
- **It does not guarantee work completion.** Longer sessions make more work possible, but successful issue resolution depends on the agent, model, and task complexity.
- **It does not enforce context dropping.** The Context Tracker gives the agent information. The agent must act on it.

## Benchmark Caveats

- Review workload (pure reads) is ToolRecall's best case. Real sessions with writes have higher per-turn growth (~910 vs ~580 tok/turn during read-only phases).
- Real-session share (240 sessions, 48,125 turns): clean file content is **~11 % of per-turn input** (median; 11.7 % by bytes) and **decreases with session length** (<50 turns ≈ 22 %, ≥400 ≈ 9 %). The 140-turn result is the read-only best case.
- The 140-turn exhaustion uses a 128K harness cap. DeepSeek V4 Flash supports 1.05M context — the harness, not the model, created the ceiling.
- ToolRecall's total cost is higher than naive prefix caching because it completes more work. **Per turn, it is 16% cheaper.** The value proposition is feasibility (longer sessions, less session-switching), not absolute cost reduction.
- Bugfix numbers confirmed across 3 seeds (42, 43, 44). Review numbers from seed=42.

## How to Use

```bash
pipx install toolrecall
toolrecall setup          # starts daemon, caches begin immediately
toolrecall status         # check hit rates, cache sizes

# Optional: OS-level shim for a Python agent — name the agent's venv
toolrecall shim --install --venv ~/path/to/agent/venv
```

The daemon starts automatically and survives terminal restarts. Connect any MCP-capable agent (Claude Code, Cursor, Cline, Hermes, OpenCode) via the MCP bridge. Full setup: [Installation](INSTALL.md).

For the Context Tracker, see [CONTEXT_TRACKER.md](CONTEXT_TRACKER.md) for the 5 MCP tools and agent integration pattern.