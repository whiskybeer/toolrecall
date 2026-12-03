# ToolRecall + Google ADK (Agent Development Kit)

> **Date:** July 2026 · ADK Python 2.x (google/adk-python; `@cached_tool` benchmarked on 2.15.1)
> **Principle:** ToolRecall is agent-agnostic. Paths 1–2 need no ADK code changes.

## Table of Contents

- [Why ADK?](#why-adk)
- [Four Integration Paths](#four-integration-paths)
  - [1. Forward Proxy — no code, maximum impact](#1-forward-proxy--no-code-maximum-impact)
  - [2. Agent-Agnostic Runtime Patch — file-read level](#2-agent-agnostic-runtime-patch--file-read-level)
  - [3. Embedded Library — deepest integration](#3-embedded-library--deepest-integration)
  - [4. `@cached_tool` — cache ADK tool results](#4-cached_tool--cache-adk-tool-results)
- [ADK-Specific Considerations](#adk-specific-considerations)
- [Measured Impact](#measured-impact)
- [Measured: Working Set on a real ADK agent](#measured-working-set-on-a-real-adk-agent)
- [Limitations](#limitations)

---

> **Stateful harness? Use the Antigravity rules instead.** ADK's file-cache
> and proxy wins assume the **stateless** harness ADK itself provides (full
> history resent every `run_async()`). If you run ADK *inside* a stateful
> agent that manages its own context (Antigravity SDK, Claude Code, Warp),
> the harness that owns the context window decides: file caching off (2.4×
> trap), proxy per that harness's capability. See
> [Antigravity vs Google ADK](antigravity.md#antigravity-vs-google-adk--stateful-vs-stateless).

---

## Why ADK?

ADK (Python) has **no built-in caching** for tool outputs. Every tool call runs through `run_async()` fresh — even when the agent reads the same file 10× in a debug loop. The runner has no `key → value` memory at the tool level.

ADK relies on **Agent Runtime** for **long-running agents (up to 7 days)**. The longer a session runs, the more tool calls repeat (same config, same status, same file).

ToolRecall fills this gap — without changing ADK internally.

---

## Four Integration Paths

### 1. Forward Proxy — no code, maximum impact

| Aspect | Value |
|--------|-------|
| **ADK changes** | ❌ None |
| **Token savings** | **100%** on API cache hit |
| **Setup** | `toolrecall serve` + set `GEMINI_BASE_URL` |
| **Limit** | Caches only byte-identical API requests |

ADK sends tool results back to Gemini. When the agent sends the same prompt + same history in a long-running session, the **Forward Proxy answers from the local cache** — Gemini is never contacted.

**Setup:**

```bash
# Start daemon (once)
toolrecall daemon &

# Start forward proxy
toolrecall serve

# Point ADK at the proxy
export GEMINI_BASE_URL=http://127.0.0.1:8569/t/generativelanguage.googleapis.com
```

This works because ADK (like all modern frameworks) respects `GEMINI_BASE_URL` / `OPENAI_BASE_URL` as the API base URL.

**When it applies:**
- Agent repeatedly polls the same status endpoint (long-running)
- Repeated generation with identical prompt
- Batch processing: same request, different params → cache miss, but **same responses** → hit

### 2. Agent-Agnostic Runtime Patch — file-read level

| Aspect | Value |
|--------|-------|
| **ADK changes** | ❌ None |
| **What it caches** | `builtins.open()` in read mode (subprocesses run natively) |
| **Setup** | `.pth` file installed via `toolrecall shim --install` |

See the [Hermes Transparent Cache guide](HERMES_TRANSPARENT_CACHE.md) for full documentation on the OS-level `.pth` shim.

Patching happens at the Python level: **every** `open(path, 'r')` in ADK, in custom tools, in MCP server processes is automatically routed through ToolRecall.

**Example — ADK `FunctionTool` reading a file:**

```python
# ADK code — ToolRecall patches builtins.open()
# Requires: pip install google-adk
from google.adk.tools.function_tool import FunctionTool

@FunctionTool
def read_config() -> str:
    with open("config.yaml") as f:  # ← TR intercepts here
        return f.read()
```

The patch covers:
1. `builtins.open()` in read mode → mtime-validated caching (file reads)
2. `subprocess.run()` / `subprocess.Popen()` are left untouched since v0.8.19 — caching
   command output at this layer is lossy (see
   [Hermes Transparent Cache](HERMES_TRANSPARENT_CACHE.md)). For cached commands, call
   `cached_terminal` through the client or the MCP bridge.
3. Security: binary files, `.env`, `.ssh` etc. are never cached

**ADK advantage:** Because ADK is written in Python and defines tools as Python functions, **every tool call benefits automatically** — no tool needs to know TR exists.

### 3. Embedded Library — deepest integration

| Aspect | Value |
|--------|-------|
| **ADK changes** | ⚡ Minimal — wrappers around ADK tools |
| **Setup** | `from toolrecall import cached_read, cached_write` in custom tools |
| **Control** | Full — invalidation, mtime-check, write dedup |

See the [CLI Reference](CLI.md) and [API usage in `toolrecall/cache.py`](https://github.com/whiskybeer/toolrecall/blob/main/toolrecall/cache.py) for the full API.

**Wrapper pattern for ADK `FunctionTool`:**

```python
# Requires: pip install google-adk
from google.adk import Agent
from google.adk.tools.function_tool import FunctionTool
from toolrecall import cached_read, cached_write, invalidate_file
import os

@FunctionTool
def read_file(path: str) -> str:
    """Read a file with caching."""
    result = cached_read(path)
    if "error" in result:
        raise RuntimeError(result["error"])
    return result["content"]

@FunctionTool
def write_file(path: str, content: str) -> str:
    """Write a file — skips if content is identical."""
    result = cached_write(path, content)
    if "error" in result:
        raise RuntimeError(result["error"])
    return f"Written {len(content)} bytes"
```

**MCPToolset wrapper pattern:**

ADK's `MCPToolset` wraps MCP tools into ADK tools. The Forward Proxy caches *API responses*, but not the MCP tool calls themselves. For the latter you'd need an MCP proxy between ADK and the MCP server — ToolRecall's MCP Bridge doesn't apply directly because ADK brings its own `mcp` client.

| Path | Works? | Reason |
|------|:---:|--------|
| TR MCP Bridge (direct) | ❌ | ADK uses its own mcp session, not TR |
| TR Forward Proxy | ✅ | Caches API responses before they reach Gemini |
| TR Embedded Library | ✅ | In `FunctionTool` wrappers for file operations |
| TR `@cached_tool` | ✅ | Tool results (API/search/DB lookups), with write guard and state replay |
| TR Agent-Agnostic Patch | ✅ | Catches `open()` inside MCP server processes |

### 4. `@cached_tool` — cache ADK tool results

| Aspect | Value |
|--------|-------|
| **ADK changes** | ⚡ One decorator per tool |
| **Setup** | `from toolrecall.adapters.google_adk import cached_tool` (daemon running) |
| **Caches** | Return values of tools that call APIs, search or query — code the `open()` shim can't see |
| **Saves** | Tool execution time, external API calls and rate-limit budget. **Not LLM tokens** — the model sees the same result either way. |

```python
from toolrecall.adapters.google_adk import cached_tool

@cached_tool(ttl=300, scope="tracker")
def get_issue(issue_id: int, tool_context: ToolContext) -> dict:
    """Fetch an issue."""
    tool_context.state["last_issue"] = issue_id   # replayed on a cache hit
    return tracker_api(issue_id)

@cached_tool                       # default scope
def read_config(path: str) -> str: ...

@cached_tool                       # name says "write": always runs, then drops its scope
def apply_fix(path: str, old: str, new: str) -> str: ...
```

A wrong cache hit is a bug, not a missed saving, so the decorator is conservative:

| Rule | Behaviour |
|------|-----------|
| **Key** | `<module>.<qualname>` + bound arguments (defaults applied). `f("a")`, `f(q="a")` and `f("a", limit=<default>)` share one entry; same-named tools in different modules never collide. |
| **Context parameter** | `ToolContext` (found by annotation, or the name `tool_context`) is injected by ADK per call and is **not** part of the key. Writes the tool makes to `tool_context.state` are recorded on a miss and re-applied on a hit. A tool that *reads* state to compute its result must not be cached (`read_only=False`). |
| **Writes** | Cacheability comes from the daemon's MCP classifier (`mcp_tool_is_cacheable`) plus extra verbs (`apply`, `fix`, `save`, `add`, …). A non-cacheable tool always runs and then drops every cached entry **in its scope**. Override with `read_only=True` / `False`. |
| **Scope** | Tools without `scope=` share one default scope, so any write evicts all of them. Give independent lookups their own scope (`scope="tracker"`) to keep them across writes elsewhere; a write never touches another scope, so keep a read and the writes that affect it in the same scope. |
| **Fidelity** | Only results that survive a JSON round trip unchanged are stored. Tuples, dataclasses, `bytes`, sets and non-string dict keys are returned live and not cached, so a hit never has a different type from a miss. Non-JSON arguments bypass the cache for that call. |
| **Daemon down** | Runs live; nothing is read, written or invalidated. |

**When it pays off.** Use it for tools that are slow, billed or rate-limited *and* called repeatedly with the same arguments, across turns, sessions or agents, and whose results don't change within the TTL (package registries, issue trackers, documentation search, config services). Skip it for fast local tools: a cache hit costs about 0.8 ms, more than a plain local function call, so caching `read_file` is a net loss — use the `open()` shim for files. Skip it for tools whose result changes between calls.

**Measured — real HTTP tools** (a PyPI lookup and a GitHub repo-stats call, 3 packages per session, the same request repeated in 5 sessions; DeepSeek V4.1 Flash via OpenRouter; own database per arm, TTL 600 s):

| Arm | Tool calls | Real HTTP calls | Time inside live tools | Median session wall time | LLM input tokens |
|-----|:--:|:--:|:--:|:--:|:--:|
| no cache | 30 | 30 | 3.8 s | 2.55 s | 6597 |
| `@cached_tool` | 30 | **6** | 0.5 s | 2.16 s | 6588 |

The first session fills the cache; sessions 2–5 made no HTTP calls. Wall time barely moves because the LLM round trips dominate and these public APIs answer in 0.1–0.4 s; the tool time saved is about 0.5 s per session. The practical gains are the external calls not made (GitHub's unauthenticated limit is 60 requests per hour) and the latency of slower or billed APIs. LLM tokens do not change. One model, n = 5 sessions, repeated identical requests, so this is the best case for a cache.

**Measured — correctness** (fix-a-bug agent with a write tool, same model, 4 sessions per arm; one remote lookup per session with a simulated 150 ms latency):

| Arm | Sessions fixed | Tool calls | LLM input tokens | Live remote lookups |
|-----|:--:|:--:|:--:|:--:|
| no cache | 4/4 | 24 | 17.1k | 4 |
| `@cached_tool` before the fix (every tool cached, no write guard) | **1/4** | 55 | 49.2k | 4 |
| `@cached_tool`, default scope | 4/4 | 24 | 17.9k | 4 |
| `@cached_tool`, lookup in its own scope | 4/4 | 24 | 17.7k | **1** |

Before the fix, a cached `apply_fix` was skipped and a re-read returned the old file, so the model kept retrying (3 of 4 sessions never fixed the file, 2.9× the input tokens). With the default scope a repeated session gets no hits, because the write in each session evicts the lookup. That is safe, and it is what `scope=` is for. One model, one task: this shows the failure mode and the fix, not a general saving.

---

## ADK-Specific Considerations

### Long-Running Agents (7 days)

ADK's Agent Runtime runs for up to 7 days. During that time:

- **Without TR:** Every turn sends the same context + tool results → full token cost
- **With TR (Forward Proxy):** Byte-identical API responses are cached. **Gemini prefix caching** + TR Forward Proxy = double savings
- **With TR (Agent-Agnostic):** Files the agent keeps reading across days (config, status, logs) are read from disk only once

### MCP in ADK

ADK's `MCPToolset` supports **stdio**, **SSE**, and **StreamableHTTP** for MCP servers. The MCP architecture in ADK:

1. `MCPToolset.__init__()` → creates `MCPSessionManager`
2. `get_tools()` → lists tools via MCP protocol
3. Each tool call → `run_async()` → MCP server via `MCPSessionManager`

ToolRecall **cannot** insert itself between ADK and the MCP server (ADK has no plugin hook for MCP calls). However:

- **The Forward Proxy caches the Gemini API responses** that contain the MCP results
- **The Agent-Agnostic Patch caches `open()` calls inside the MCP server process** itself (when the MCP server runs in Python)

### Multi-Agent Orchestration

ADK 2.0 has **graph-based workflows** and the **Coordinator-Specialist pattern**. With one coordinator + N specialists:

- **Without TR:** Every specialist reads the same files → N× token cost
- **With TR (Forward Proxy):** Each specialist is a separate LLM call → API cache only hits on identical requests
- **With TR (Agent-Agnostic):** All specialists share the same daemon → file cache is shared → first read caches, all subsequent hits

---

## Measured Impact

Measured so far: the two `@cached_tool` benchmarks in
[section 4](#4-cached_tool--cache-adk-tool-results), and Working Set eviction in the
forward proxy on a real ADK agent ([below](#measured-working-set-on-a-real-adk-agent)).
The percentage table that used to be here was an extrapolation, not a measurement, and
was removed. The `open()` shim has no measured ADK result yet.

| Question | Answer |
|----------|--------|
| Does `@cached_tool` reduce LLM tokens? | **No.** The model receives the same tool result whether it came from the cache or the live call (6597 vs 6588 input tokens in the HTTP benchmark). |
| What does it save? | Tool executions: external API calls, their latency, and rate-limit budget. |
| Where do LLM-token savings come from? | The forward proxy: Working Set eviction (**−16.3 %** at `20:1` rates / **−26.5 %** at `3.6:1` rates across `n=6` clean runs/arm, **−31.6 %** prompt tokens, see below) and byte-identical replay; and the context tracker. Not tool caching. |

---

## Measured: Working Set on a real ADK agent

A real ADK `LlmAgent` (terminal, read, write, patch and search tools) solved 4 DeepSWE v1.1 tasks in
one continuous session, graded by the official verifier. Model `deepseek-v4.1-flash-1017` through
LiteLLM and the forward proxy across **two 3×3 batches** (`n=6` clean runs per arm for `60k/20k/25k`, interleaved, same `1500 s` / `60`-call limits).

| Batch & Arm | Repriced Dec 1 (`20:1`) | Repriced Nov 30 (`3.6:1`) | Prompt tok | Uncached in | Output tok | Peak ctx | Solve wall | Passed (per run) |
|---|---|---|---|---|---|---|---|---|
| **Batch 1** — Working Set off (`n=3`) | `$0.103` | `$0.627` | `50.3M` | `399k` | `227k` | `391k` | `50.4 min` | `3, 3, 3` |
| **Batch 1** — `60k/20k/25k` (`n=3`) | **`$0.078` (−24.6 %)** | **`$0.420` (−33.1 %)** | `31.6M` (`−37.3 %`) | `555k` (`+39 %`) | `179k` (`−21.3 %`) | `229k` (`−41.5 %`) | `34.6 min` | `2, 4, 4` |
| **Batch 1** — `30k/10k/15k` (`n=3`) | **`$0.073` (−29.2 %)** | **`$0.383` (−38.9 %)** | `28.4M` (`−43.6 %`) | `595k` (`+49 %`) | `167k` (`−26.4 %`) | `205k` (`−47.5 %`) | `32.8 min` | `2, 3, 3` |
| **Batch 2 clean** — Working Set off (`n=3`) | `$0.087` | `$0.530` | `42.8M` | `334k` | `187k` | `336k` | `48.3 min` | `3, 0, 3` |
| **Batch 2 clean** — `60k/20k/25k` (`n=3`) | **`$0.081` (−6.4 %)** | **`$0.431` (−18.7 %)** | `32.1M` (`−25.0 %`) | `581k` (`+74 %`) | `189k` (`+1.3 %`) | `240k` (`−28.6 %`) | `35.8 min` | `3, 3, 3` |
| **Pooled 6 vs 6** — `60k/20k/25k` (`n=6`) | **`−16.3 %`** *(in `−20.4 %`)* | **`−26.5 %`** *(in `−29.9 %`)* | **`−31.6 %`** | **`+55 %`** | `−11.1 %` *(NS)* | **`−35.5 %`** | `−28.7 %` | `19/24` vs `15/24` |

- Requires the ADK `{"result": "<text>"}` tool-result fix: before it, ADK sessions got no evictions.
- **Output tokens and per-call speed did not replicate in Batch 2:** Output was flat (`189k` vs `187k`, `p=0.90`) and LLM wait per call was nearly equal (`7.88 s` vs `8.44 s`; Batch 2's wall difference sat in tool execution under load, not faster inference). Reliable effects are **−31.6 % prompt tokens** and **−35.5 % peak context**.
- **Pricing sensitivity:** Uncached input rose `+39 %` to `+74 %` (each wave rebuilds the provider cache). At `20:1` uncached:cached rates (Dec 1 OpenRouter / Gemini 4 Hydrogen projection `−17.8 %` pooled) with flat output, net dollar savings are smaller than at `3.6:1` (Nov 30 OpenRouter).
- Recommended for ADK: the small profile `30k/10k/15k` via `working_set.json` (see [Working Set](WORKING_SET.md)). Note: ToolRecall now also supports ADK's native Gemini REST path (`contents`/`functionResponse` and `usageMetadata` telemetry; unit-tested with mock upstream), though that path has **not** yet been measured in a live ADK benchmark (`0` live runs), nor have other models or sessions staying under the trigger.

Full write-up: [Benchmarks §12](BENCHMARK.md#12-google-adk-deepswe-v11-3x3-working-set-default-vs-small-profile).

## Limitations

1. **No direct MCP call cache** — ADK has no plugin hook for MCP `call_tool`. The Forward Proxy caches API results, not the MCP transport layer.
2. **Gemini prefix caching can partially replace TR** — Google caches frequently-used prefixes server-side. TR still provides value: (a) TR caches *complete* responses (not just prefixes), (b) TR works locally → 0 latency, (c) TR also caches non-Gemini providers (if ADK is used with third-party models).
3. **Embedded Library requires manual wrapping** — for maximum control, each tool must be wrapped individually. The Agent-Agnostic Patch is the simpler path.
4. **MCP servers in non-Python languages** — ADK supports MCP servers in any language. The Agent-Agnostic Patch only patches Python processes. Node.js/Rust/Go MCP servers are not covered.