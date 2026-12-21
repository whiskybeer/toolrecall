# Context Tracker — Break the O(n²) Context Snowball

> **TL;DR:** ToolRecall caches file reads so re-reading is instant (~0.1ms).  
> The Context Tracker adds **dirty-file awareness**: the agent can drop old file content from its context window and re-read on demand from cache — keeping context bounded and breaking O(n²) attention cost growth.

## Problem

Every turn, an agent appends all prior tool output to the conversation history. The LLM computes attention over the entire sequence — **O(n²) in tokens**. The more turns, the bigger the context, the slower and more expensive each subsequent turn becomes.

ToolRecall caches **OS-level I/O** (file reads, terminal commands), but it does **not** manage the agent's context window. Even when a repeat read hits cache in 0.1ms, the file content still enters the context window and contributes to the O(n²) growth.

A simple agent workflow demonstrates the problem:

```mermaid
flowchart LR
    T1["Turn 1: read_file(cache.py) → 12,466 tokens"]
    T2["Turn 2: read_file(daemon.py) → 11,528 tokens"]
    T3["Turn 3: read_file(cache.py) → 12,466 tokens AGAIN"]
    T4["Turn 4: read_file(config.py) → 4,301 tokens"]
    TN["Turn 20: context = ~200,000 tokens → O(n²) attention cost"]

    T1 --> T2 --> T3 --> T4 --> TN

```

The file content from turns 1-2 is still in context, even though the agent has long since finished working with it. The agent **already has the data it needs** in its reasoning output — the raw file content is redundant overhead.

## Solution: Checkpoint-Based Dirty Tracking

The Context Tracker is a lightweight module in the ToolRecall daemon that records which files have been **written** (made "dirty") since a user-defined checkpoint.

```mermaid
sequenceDiagram
    participant Agent as Agent
    participant Daemon as ToolRecall Daemon
    
    Agent->>Daemon: context_set_checkpoint("start")
    Daemon-->>Daemon: Stored: checkpoint 1
    
    Agent->>Daemon: read_file("cache.py")
    Agent->>Daemon: read_file("daemon.py")
    Note over Daemon: Not tracked (read-only)
    
    Agent->>Daemon: patch("cache.py", ...)
    Daemon-->>Daemon: Marked dirty: cache.py
    
    Agent->>Daemon: context_get_dirty()
    Daemon-->>Agent: {dirty: ["cache.py"], clean: ["daemon.py", ...], checkpoint: 1}
    
    Note over Agent: "daemon.py is clean → drop from context"
    Note over Agent: "cache.py is dirty → keep (my edits)"
    
    Note over Agent,Daemon: (If agent later needs daemon.py again)
    Agent->>Daemon: read_file("daemon.py") → CACHE HIT (0ms)
```

### Five MCP Tools + Auto-Hint (Available in the MCP Bridge)

| Tool | Purpose | Request | Response |
|------|---------|---------|----------|
| `context_set_checkpoint` | Mark the current file state as "clean" | `{name?: str}` | `{checkpoint: 2}` |
| `context_get_dirty` | List changed files since last checkpoint | `{checkpoint?: int}` | `{dirty: [...], clean: [...], checkpoint: N, _agent_hint: str}` |
| `context_get_stats` | Full status — current dirty list and checkpoint | `{}` | `{dirty: [...], clean: [...], checkpoint: N, total_files: N}` |
| `context_reset` | Clear all checkpoints and dirty state | `{}` | `{reset: true, checkpoint: 0}` |
| `context_compacted` | Tell ToolRecall the harness compacted its transcript (see below) | `{}` | `{compacted: true, compaction_epoch: N}` |
| `context_get_manifest` | Metadata-only manifest of files in context at the last compaction (no file content) | `{}` | `{compaction_count, total_files, total_tokens, manifest}` |

### Wire-Verified Context-Cost Attribution & Compaction Manifest

When `agent_tool` reads include file content, the tracker indexes a 64-character midpoint anchor for non-sensitive paths (`get_active_anchors()`). The forward proxy matches those anchors against outbound LLM request payloads (`context_get_anchors` → `context_attribute_turn`) so `context_get_dirty()` / `toolrecall context cost` can rank clean files by actual wire-verified billed cost rather than estimate heuristics alone. On `context_compacted`, `on_compacted()` saves a metadata-only handoff manifest (path, size, mtime, estimated tokens, dirty/stale flags — never file content) and opens a configurable `[tracker].post_compaction_window` (default `10`) to measure immediate re-read pressure under the `post_compaction` category.

### Compaction Signal — `context_compacted` (a harness-side call)

Compaction is the one context event only the harness knows about, so triggering
it is the **harness's** job — the core stays agnostic and exposes only the
contract:

| Who | What |
|-----|------|
| **Daemon** | Owns the contract: daemon cmd `context_compacted` (MCP tool `context_compacted`, CLI `toolrecall context compacted`). Bumps `compaction_epoch` and stamps it on every read/terminal response. |
| **MCP bridge** | Compares the stamped epoch with the one it last saw; on a change it drops its session-scoped file-stub state (`_sync_epoch` → `_stubs.reset_all()`), so the next read re-sends full content instead of a `"File unchanged; see earlier read"` stub. |
| **Harness** | **Must call `context_compacted` at its own transcript-compaction boundary.** Only the harness knows when it compacted. Without the call the epoch never changes and a post-compaction stub can point at content the summary dropped. Harnesses that never compact (or never re-read the same key) need no call. |

**Hermes** implements this in its compression boundary —
`agent/conversation_compression.py` `_reset_read_dedup_caches`, beside the resets
of its own read / skill_view / screenshot dedup generations (Hermes repo, not
this one). That call is the harness-specific side of the contract; the daemon
and bridge remain agent-agnostic.

### Auto-Hint: Context Guidance After Checkpoint Opt-In

The MCP bridge calls `context_get_hint` after every tool call (except context tools themselves) and appends the hint to the result — **but only after the client has called `context_set_checkpoint` at least once** (checkpoint opt-in, per-client policy since `c66b16c`). Agents that never call the context tools — e.g. Claude Code — get no hint text at all, so append-only harnesses pay zero hint overhead. Once an agent demonstrates the checkpoint pattern, every tool response tells it what to drop from context:

```
🧹 Drop these clean files from context (re-read from cache if needed):
  - /tmp/config.py
📝 Keep dirty files (you edited them):
  - /tmp/cache.py
```

The hint only appears when there's data to report — empty dirty/clean lists produce no hint. Hint paths are sanitized (control characters stripped), sensitive paths are excluded, and each list is capped (`20` paths max, showing an overflow count). The hint is best-effort: if the daemon isn't running, the MCP bridge silently skips it.

The daemon also includes `_agent_hint` in the `context_get_dirty` response directly, so agents that call `context_get_dirty` explicitly get the same guidance.

### ctx_dropped_tokens — Measuring Context Savings

The Context Tracker estimates how many tokens the agent saved by dropping clean files. Every time `get_dirty()` or `get_hint()` returns a list of clean files, their size is estimated (file bytes / 4) and accumulated in `ctx_dropped_tokens` (while `dirty` stays checkpoint-scoped, `clean` and `ctx_dropped_tokens` exclude both files edited since their last read with `write_seq > read_seq` and `externally_modified` files).

Additionally, on `set_checkpoint()`, files that were read since the last checkpoint but never dirtied are automatically accumulated — capturing context savings from files the agent read without modifying.

This metric is visible in:

- `toolrecall daemon --status` — shows `ctx_dropped=N`
- `context_get_stats()` — returns `ctx_dropped_tokens_total`
- Daemon ping response — includes `ctx_dropped_tokens` in `context_tracker` section
- Healthcheck output — reported as `tokens_not_read_from_disk` / `ctx_recent`

### The Two Context Metrics — Do Not Conflate

ToolRecall reports TWO distinct "context" numbers. They measure different things and are both correct:

| Metric | Where | Counts | Increments |
|--------|-------|--------|------------|
| **`tokens_not_sent_to_llm`** (cache tier) | `cache_stats.file_cache.tokens_saved_to_llm`, shown by `toolrecall stats` / TUI CONTEXT line | Every **cache hit** of an agent-tool read: content served from cache instead of being pasted into the LLM context again | **Per hit** — re-reading the same file 3× counts 3× (each hit = one avoided re-send) |
| **`ctx_dropped_tokens`** (tracker) | `context_get_stats()`, TUI ctx view, healthcheck | Each **file** whose content the agent can drop from context (read, not modified, banked once per checkpoint epoch) | **Per file, once per epoch** — repeat reads of an already-banked file add 0 |

Worked example — `README.md` (7,930 tok), read twice after a checkpoint:

- Cache tier: first read is a miss (+0, a miss is not a saving); repeat read is a hit (**+7,930** — that content was NOT sent to the LLM again).
- Tracker: the file enters the clean set once and is banked **once** (+7,930 total, second read adds 0 — the agent already dropped it; re-banking would double-count a drop already made).

**Which one to quote where:** the cache tier answers "how many tokens did caching keep out of the LLM window in total" (a savings rate). The tracker answers "what can the agent drop right now" (an action ledger). Never report tracker numbers as cumulative savings — they are deliberately de-duplicated per epoch.

**Canonical counter names (2026-09-26).** Each number has exactly one word per
claim, the same in the DB and in the stats JSON:

| Canonical | Means | Never quote it as |
|---|---|---|
| `io_tokens_saved` | IO offload: tokens served from cache instead of re-read from disk / re-fetched (latency/IO work avoided) | model-token savings |
| `tokens_saved_to_llm` | tokens that never entered the LLM context (the cost metric) | an IO number |

Renamed from `tokens_saved` / `context_tokens_saved` (in-place SQLite
`RENAME COLUMN`, values preserved, applied on first open of an older DB).
Aliases kept for existing consumers: `tokens_served_from_cache` /
`tokens_not_read_from_disk` = `io_tokens_saved`; `tokens_not_sent_to_llm` =
`tokens_saved_to_llm`.

### Source Gate — Which Reads Count as Context Savings

Only reads tagged `source="agent_tool"` count toward either context metric. The tagging happens at the source:

| Reader | Tag | Context-tier counted? | Why |
|--------|-----|----------------------|-----|
| Agent tools (`read_file`, `skill_view` via MCP bridge) | `agent_tool` | ✅ Yes | This content genuinely sits in the LLM context |
| Shim reads from agent processes (≤256KB text, non-library & non-system/PATH path) | `agent_tool` | ✅ Yes | Shim-read content reaches the context (it is what the agent saw); system/PATH reads (`/etc/`, `/.local/bin/`, etc.) stay `shim`, and stub counters record `"stub:shim"` / `"stub:bridge"` in `access_log.client` |
| Shim reads of library/infra trees (`site-packages`, `/.hermes/`, `/.toolrecall/`, sessions) | `shim` | ❌ No | Gateway/config/cache files — never in any LLM context |
| Untagged / internal daemon reads | *(none)* | ❌ No | Healthchecks, TUI, cron scripts |

The gate lives in `daemon.py::_handle_read` (only `agent_tool` calls `mark_read`) and in `cache.py` (`context_tokens` counted only on `agent_tool` hits), and `access_log` records the caller's `source` column (`agent_tool` vs `shim`). Harness metadata directories (`/.claude/`, `/.codex/`, `/.cursor/`, `/.gemini/`, `/tr-arms/`) are classified as non-context by `toolrecall/provenance.py`. Restore-path defense: persisted tracker snapshots are re-filtered through the ignore prefixes, so pre-gate poison cannot resurrect across restarts (85f3dc2).

**Known boundary case:** a gateway process that carries `HERMES_*` env tags its own reads `agent_tool` — but its config/cache reads under `~/.hermes/` are excluded by the library-path gate in `shim.py::_tag_source_for` (`/.hermes/` is a library marker), so they stay out of both context metrics. Gateway self-reads of files *outside* `~/.hermes/` (rare) would count; that is the honest boundary of the current design.

**Agent identity is a contract, not a vendor list (2026-11-11):** the gate's primary signal is now `TOOLRECALL_AGENT_ID` / `TOOLRECALL_AGENT_SESSION`, which any harness, adapter or hand-rolled loop can declare; the `_AGENT_ENV_MARKERS` prefix list is zero-config auto-detect only. Before this split the list was the sole gate, so a harness absent from it got neither `agent_tool` tagging nor the Lever-1 stub — the mechanism was silently absent for it. See `docs/AGENT_TRACKING.md`.

### What Gets Tracked

| Operation | Tracked as dirty? | Mechanism |
|-----------|------------------|-----------|
| `cached_write(path, content)` | ✅ Yes | File was written by the agent |
| `cached_patch(path, ...)` | ✅ Yes | File was patched by the agent |
| `read_file(path)` / `cached_read(path)` | ❌ No | Read-only — cannot change file state |
| `cached_terminal("git commit")` | ⚠️ No (limitation) | TR can't know which files the command changed |
| Agent-native writes (`write_file`, `patch` tools, plain `open('w')`) | ⚠️ Not in `dirty` — **but detected**: `get_dirty`/`get_stale` re-stat read-set mtimes and report them as `externally_modified` (stale entries carry `external: True`) | Outside TR's IPC — the read-set mtime comparison catches any out-of-band rewrite at query time (2026-09-17); a re-read clears the flag |

**Key insight:** The tracker is conservative. `dirty` itself tracks only writes that go through ToolRecall's IPC (`cached_write`, `cached_patch`) — that contract is unchanged. But out-of-band writes are no longer *invisible*: since 2026-09-17, files that were read and then modified outside the daemon surface as `externally_modified` (with `externals_detail`: read-time vs current mtime, size, est_tokens), and in `get_stale` as ordinary stale entries marked `external: True, write_seq: 0`. Dropping decisions should treat them exactly like dirty files — the context copy is provably outdated. Terminal-command writes (`git commit` etc.) remain a genuine limitation: TR cannot attribute individual files to a command, so call `context_set_checkpoint()` after such operations.

### Dirty + Clean: The Critical Distinction

The dirty/clean split solves the problem of "what can I safely forget?"

| Category | Meaning | Agent action | Risk if dropped |
|----------|---------|-------------|-----------------|
| **Dirty** | File was modified by the agent since checkpoint | **KEEP** — this is work in progress | Agent loses its own edits |
| **Clean** | File was read but not modified | **DROP from context** — re-read from cache if needed | None — cache hit gives same content in ~0.1ms |
| **Untracked** | File was never read | Not in context — no action needed | None |

### The Agent Pattern (How It Works in Practice)

```mermaid
sequenceDiagram
    participant Agent as Agent
    participant Daemon as ToolRecall Daemon
    
    Note over Agent,Daemon: Turn 1-3: Initial read phase
    Agent->>Daemon: read_file("task.md")
    Agent->>Daemon: read_file("cache.py")
    Agent->>Daemon: read_file("daemon.py")
    
    Agent->>Daemon: context_set_checkpoint("after_initial_read")
    Daemon-->>Daemon: Checkpoint 1: everything is clean
    
    Note over Agent,Daemon: Turn 4-7: Edit phase
    Agent->>Daemon: read_file("daemon.py")
    Agent->>Daemon: patch("cache.py", ...)
    Daemon-->>Daemon: Dirty: cache.py
    Agent->>Daemon: terminal("pytest")
    
    Agent->>Daemon: context_get_dirty()
    Daemon-->>Agent: dirty: ["cache.py"], clean: ["daemon.py", "config.py", "client.py", ...]
    
    Note over Agent: Drops clean files from context (~21K tokens reclaimed)
    Note over Agent: Keeps dirty file (cache.py) — has my edits
    
    Agent->>Daemon: context_set_checkpoint("after_drop")
    Daemon-->>Daemon: Checkpoint 2: everything is clean again
    
    Note over Agent,Daemon: Turn 8+: Continue
    Note over Agent: If daemon.py is needed again:
    Agent->>Daemon: read_file("daemon.py") → CACHE HIT (0.1ms)
```

## Architecture

### Module: `toolrecall/context_tracker.py`

A lightweight in-memory module. No new SQLite tables — checkpoints and dirty state are ephemeral (they reset on daemon restart, which is correct: after a restart, the agent hasn't read or written anything yet).

```python
class ContextTracker:
    """In-memory checkpoint-based dirty-file tracker."""
    
    def __init__(self):
        self._dirty: dict[str, dict] = {}  # path → {mtime, tick}
        self._checkpoint_counter: int = 0
        self._lock = Lock()
    
    def set_checkpoint(self, name: str = "") -> int:
        """Mark current state as clean. Returns checkpoint ID."""
    
    def mark_dirty(self, path: str) -> None:
        """Record a file write. Called by daemon on cached_write/cached_patch."""
    
    def get_dirty(self, checkpoint: int | None = None) -> dict:
        """Return {dirty: [...], clean: [...]} since checkpoint."""
    
    def get_stats(self) -> dict:
        """Full status."""
    
    def reset(self) -> dict:
        """Clear all state."""
```

### Integration Points

| File | Change |
|------|--------|
| `toolrecall/context_tracker.py` | **New file** — the ContextTracker class |
| `toolrecall/daemon.py` | + Import ContextTracker, instantiate in DaemonServer.__init__ | |
| | + Call `self._context.mark_dirty(path)` in `_handle_write` and `_handle_patch` | |
| | + 5 new handlers: `_handle_context_set_checkpoint`, `_handle_context_get_dirty`, `_handle_context_get_stats`, `_handle_context_reset`, `_handle_context_get_hint` | |
| | + 5 new routes in `_route()` | |
| | + `_format_context_hint()` — shared helper for hint generation | |
| `toolrecall/client.py` | + `context_set_checkpoint(name="")`, `context_get_dirty(checkpoint=None)`, `context_get_stats()`, `context_reset()` | |
| `toolrecall/mcp_bridge.py` | + 4 new MCP tools — exposed as MCP tools for any MCP agent | |
| | + Auto-trigger `context_get_hint` after every non-context tool call | |
| `tests/test_context_tracker.py` | **New file** — tests for all tracker operations |
| `hermes-agent` skill | Update pattern section |

### Daemon `_route()` Additions

```python
elif cmd == "context_set_checkpoint":
    return self._handle_context_set_checkpoint(request)
elif cmd == "context_get_dirty":
    return self._handle_context_get_dirty(request)
elif cmd == "context_get_hint":
    return self._handle_context_get_hint(request)
elif cmd == "context_get_stats":
    return self._handle_context_get_stats(request)
elif cmd == "context_reset":
    return self._handle_context_reset(request)
```

## Measured Results

- **Billed:** −31 % (\$6.30 → \$4.36, input + output tokens), −46 % prompt
  tokens, on a scripted 450-turn bugfix workload driven through Hermes
  (DeepSeek V4 Flash, separate billed keys).
- **Read-only best case:** 9.5× fewer request tokens per turn (8,077 vs 76,430
  at turn 10) and 7.4× longer before the context limit (140 vs 19 turns) — four
  files re-read in a loop, no writes, no harness-side compaction. Because the
  tracker shrinks the context itself, this holds with and without provider
  prefix caching.
- **Ordinary sessions:** across 240 real mixed Hermes sessions (48,125 turns),
  unchanged clean file content is ~11 % of per-turn input (median; 11.7 % by
  bytes), shrinking as sessions get longer (< 50 turns ≈ 22 %, ≥ 400 turns
  ≈ 9 %). In ordinary use the tracker is a 10–15 % per-turn reduction that
  delays compaction, not a 7× endurance multiplier.

The daemon cannot force an agent to drop anything: it supplies the list, the
agent acts on it. Append-only harnesses (Claude Code, Cursor) cannot use it.
All published numbers: [Results](RESULTS.md#context-tracker).

## The O(n²) Breakdown

> **Modeled, not measured.** The tables in this section assume an idealised
> re-read-heavy agent that drops every clean file every turn (~7 files per
> turn). They give an upper bound; the measured numbers are in
> [Measured Results](#measured-results).

How the Context Tracker + ToolRecall cache together solve the scaling problem —  
**the agent drops clean files every turn**, keeping only dirty (uncommitted) files across turns.

```python
# ── Model ─────────────────────────────────────────────
files_per_turn  = 7         # agent reads ~7 files/turn
avg_file_tokens = 5_000     # each ~5K tokens
read_tokens     = 35_000    # 7 × 5,000
output_tokens   = 15_000    # agent's own reasoning + code output
tokens_per_turn = 50_000    # total per-turn growth in baseline
turns           = 30
num_agents      = 10

# Baseline: everything accumulates
#   context_t = t × tokens_per_turn
#   attention_cost ∝ sum((context_t)^2 for t in 1..T)
baseline_per_agent = sum((t * tokens_per_turn)**2 for t in range(1, turns+1))
#   → ~1.3 × 10^12 attention pairs per agent

# With Context Tracker (every-turn drops):
#   Each turn starts fresh — context = this turn's read + output + dirty files
#   Dirty files = files written by agent but not yet committed
#   Typical: 1-3 dirty files × ~5K = ~15K
#   So per-turn context ≈ read_tokens + output_tokens + dirty_tokens ≈ 65K
#   This is THE SAME on turn 1 and turn 30.
per_turn_bounded = read_tokens + output_tokens + 3 * avg_file_tokens  # ≈ 65K
ct_per_agent = turns * per_turn_bounded**2
#   → ~1.3 × 10^11 attention pairs per agent
#   Reduction: (baseline - ct) / baseline ≈ 90%
```

| Agents × Turns | Baseline (attention pairs) | With Tracker (every-turn drops) | Reduction |
|:---:|:---:|:---:|:---:|
| 1 × 30 | 1.27T | 127B | **90%** |
| 5 × 30 | 6.35T | 635B | **90%** |
| 10 × 30 | 12.7T | 1.27T | **90%** |
| 20 × 30 | 25.4T | 2.54T | **90%** |
| 10 × 100 | 171T | 4.23T | **97.5%** |

The remaining ~10% is irreducibly needed: user instructions, dirty files (work in progress), and the agent's own output from the last turn.

**Key insight:** The 90% reduction is nearly independent of turn count because context is bounded per turn. The tracker prevents the *quadratic* scaling — each additional turn adds a constant, not a growing wedge.

**Without the pattern (agent never drops):**
Same as baseline — the tracker gives you the information, but you have to act on it. The daemon can't force the agent to drop clean files.

**Note:** If the agent writes many files each turn without committing or re-checkpointing, the dirty set grows and the per-turn ceiling drifts upward. The 90% is the *steady-state* figure — the tracker gives you the data to make informed drops, but it's a behavioral pattern, not a system enforcement.

### How ToolRecall and Context Tracker Complement Each Other

```mermaid
flowchart TB
    subgraph Without["Without ToolRecall cache"]
        W1["Agent drops file"]
        W2["Needs it again reads from disk"]
        W3["Cost per re-read: 1.5ms I/O + file content in context"]
        W4["Context drop is PAINFUL: re-read is slow"]
        W1 --> W2 --> W3 --> W4
    end

    subgraph With["With ToolRecall cache"]
        C1["Agent drops file"]
        C2["Needs it again reads from cache"]
        C3["Cost per re-read: 0.1ms + file content in context"]
        C4["Context drop is FREE: re-read is instant"]
        C1 --> C2 --> C3 --> C4
    end

    subgraph NoTracker["Without Context Tracker"]
        N1["Agent doesn't know which files are safe to drop"]
        N2["Keeps EVERYTHING in context just in case"]
        N3["O(n²) growth continues"]
        N1 --> N2 --> N3
    end

    subgraph WithTracker["With Context Tracker"]
        T1["Agent knows: clean = safe to drop, dirty = must keep"]
        T2["Drops all clean files at end of each turn"]
        T3["Context STAYS BOUNDED"]
        T1 --> T2 --> T3
    end
```

## Comparison: Context Tracker vs Other Approaches

| Approach | O(n²) mitigation | Complexity | Requires |
|----------|-----------------|------------|----------|
| **Do nothing** | ❌ None | Zero | — |
| **Manual `/compress`** | ⚠️ One-time reduction | CLI command per session | Hermes only |
| **Context Tracker + TR cache** | ✅ **~90% reduction, bounded context** | ~500 LOC, 4 MCP tools | ToolRecall daemon |
| **Anthropic context editing** (`clear_tool_uses_20250919`) | ✅ Bounded tool-result growth (harness-side) | Zero config; server-side clearing | API caller opts in; threshold/keep-N selection only — no per-file clean/dirty targeting |
| **Semantic compression** | ⚠️ Depends on quality, loses detail | LLM call per compress | Auxiliary model |
| **Provider-side caching** | ⚠️ Only input token cost, not compute | Zero (automatic) | Byte-identical payloads |
| **Reset session** | ✅ 100% (but start over) | Manual | Start from scratch |

## Limitations

| Limitation | Severity | Mitigation |
|-----------|----------|------------|
| **Terminal writes not tracked:** `git commit`, `rm`, `mv` change files but bypass the daemon's write handlers. The dirty list won't reflect them. | Medium | Agent should call `context_set_checkpoint()` after shell commands that modify files. TR detects the new mtime on next read — so the data is safe, but the dirty list is stale. |
| **External editor writes not tracked:** If the user edits a file outside the agent, TR sees the new mtime on read, but the dirty list from before the edit is inaccurate. | Low | Same as terminal: `context_set_checkpoint()` after external edits. |
| **Checkpoints are in-memory:** They don't survive daemon restart. | Low | On restart, checkpoint resets to 0 and dirty list is empty — the agent hasn't read/written anything yet, so this is correct behavior. |
| **Agent must cooperate:** The dirty/clean distinction only works if the agent actually drops clean files from context. Nothing enforces this. | Medium | This is a behavioral pattern, not a system enforcement. The agent's task instructions drive the behavior. |
| **Content hash vs mtime:** Dirty detection uses mtime (path-based), not content hash. Two writes with identical content that restore the original mtime would not appear dirty. | Very low | Writing identical content is an edge case. Even if it happens, the agent would re-read from cache — same content, no harm. |
| **`cached_terminal` with state-changing commands:** `terraform apply`, `npm install` change many files. TR can't know which ones. | Medium | Documented. Agent should checkpoint after such commands. |
| **Multiple agents sharing one daemon:** If two agents write the same file, both see it as dirty, but each only knows about their own checkpoints. | Low | Multi-agent scenarios must coordinate checkpoints or use separate daemons. |
| **No external transcript pruning in append-only harnesses:** the tracker's signal is only actionable in harnesses that let the agent rewrite its own message array. Claude Code hooks cannot prune earlier tool results (verified against current docs), and Anthropic's API context editing (`clear_tool_uses_20250919`) accepts only threshold/keep-N selection — no clean/dirty input. In those harnesses the tracker is inert; hints are off by default (checkpoint opt-in, `c66b16c`). | High for Claude Code-class agents | Use Anthropic's native context editing there; reserve the tracker for prunable harnesses (Hermes). See [AGENT_COMPATIBILITY.md](AGENT_COMPATIBILITY.md). |



After implementation, run:

```bash
# 1. Unit tests
python -m pytest tests/test_context_tracker.py -v

# 2. Full test suite (no regressions)
python -m pytest tests/ -v

# 3. Context Tracker specific benchmark
python tests/benchmark_on2.py

# 4. Manual end-to-end with daemon
toolrecall daemon --foreground &
python -c "
from toolrecall.client import *

# Set checkpoint
result = context_set_checkpoint('start')
print('Checkpoint:', result)

# Write a file (makes it dirty)
cached_write('/tmp/test.txt', 'hello world')
result = context_get_dirty()
print('Dirty:', result)

# Reset
context_reset()
result = context_get_dirty()
print('After reset:', result)
"
```
