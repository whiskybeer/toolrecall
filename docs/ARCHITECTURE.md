# ToolRecall Daemon Architecture

> Covers v0.8.x — One daemon, shared cache across any agent, any language, any framework. Per-feature versions are in the section headings and the CHANGELOG.

## 1. Overview

ToolRecall is a shared caching daemon for LLM agent tools. It pools MCP servers, caches
file reads, terminal output, and API responses, and enforces filesystem/terminal security
policy — all from a single background process.

**Key capabilities:**

| Capability | What it does |
|------------|-------------|
| **Shared warm cache** | One LRU + SQLite store, shared across all processes on a machine |
| **Persistent MCP sessions** | MCP Multiplexer keeps server processes alive — no cold start per call |
| **Forward proxy** | Caches API responses by body hash (hit = zero tokens to provider); opt-in request-body dedup stubs duplicate large blocks in `/v1/chat/completions` and `/v1/messages` bodies before billing |
| **OS-level shim** | `.pth` file patches `open()` in every Python process |
| **Context Tracker** | Tracks dirty/clean files, auto-hints agents which files to drop from context |
| **Security gate** | Path allowlist, terminal policy, sensitive-file blocklist — framework-agnostic |
| **LiteLLM proxy hook** | `async_pre_call_hook` dedup of repeated content blocks in gateway requests → `toolrecall/adapters/litellm.py`. opt-in, fails open, zero new deps. Experimental image-part dedup (data-URL screenshots and messages-style image blocks) behind `TOOLRECALL_DEDUP_MEDIA`, default off |
| **Framework adapters** | Drop-in wrappers for ADK, LangChain, LangGraph, Langfuse, herdr, Odysseus, LiteLLM, OpenEvolve |
| **Storage backends** | sqlite (default), libsql, or libsql-sync with Turso Cloud |
| **Replay mode** | Record agent sessions, replay deterministically in CI |

## 2. Design Principles

ToolRecall is built on 9 principles that guide every design decision:

| Principle | Meaning | How it's enforced |
|-----------|---------|------------------|
| **Local** | Data stays on your machine unless you explicitly opt into sync | No telemetry, no default cloud. Sync requires triple opt-in (backend + sync_enabled + credentials). One default network call: the update check does a plain GET of the package index (PyPI, or `[update] index_url`) at most once per `check_interval_hours` and uploads nothing from your machine. Opt out with `[update] enabled = false` or `TOOLRECALL_UPDATE_CHECK=0`; updates are never installed unless `auto_apply = true` |
| **Secure** | Security gate is independent of any identity layer | Path allowlist, terminal allowlist, sensitive-file blocklist work regardless of who's calling |
| **Agnostic** | The cache core, keys and security gate know no agent | UDS transport, env-var config, MCP bridge, HTTP bridge, Go client — any language, any agent. Agent-specific *adapters* ship in the package and are the stated exception: forward-proxy canonicalization profiles (`hermes`, `claude-code`, `antigravity`), `toolrecall proxy attach` (edits an agent's `config.yaml`; Hermes is the default target) and the Antigravity / Claude Code hook adapters. Nothing in `keys.py` or the cache layer depends on one |
| **0-deps** | Pure Python stdlib, no external dependencies | 562 KB wheel, 1.8 MB installed. SQLite, threading, http.server, json — all stdlib. libSQL is an optional extra |
| **Deterministic** | Same input always produces the same cache result | Cache keys are pure (path hash, content hash, command hash, work-unit artifact digest), derived via the Layer-0 contract (`toolrecall/keys.py`). Agent_id, timestamps, session IDs excluded — a work result's timestamp lives in its ledger row, never in its key |
| **Replayable** | Recorded sessions can be replayed identically | Replay mode reads by cache key. Same keys in replay as recording. No ambient state leaks |
| **Zero-trust** | Caller-provided metadata is never treated as authenticated | Agent_id, source labels are stats-only. Not security primitives, not cache key components |
| **Fail-closed** | If the daemon is unreachable, gated operations are refused | Terminal, `cached_shell_exec`, write and patch return `daemon_unavailable`. Reads fall back to in-process access **only inside `mcp.allowed_paths`** — an empty list refuses everything, as in the daemon. Cache-management calls (`cache_status`, `cache_invalidate`, `forget_run`, work-unit store) fall back to the caller's own cache file; the `allow_invalidate` switch is enforced by the daemon, so it does not apply to that fallback |
| **Transparent** | Every cache hit, stub and rewrite is declared and visible in stats; behaviour is configurable | Every cacheable pattern is declared in code, TTLs are configurable, `ttl=0` bypasses caching. Defaults are conservative, not all-off. **On by default:** unchanged-file stubs and incremental reads in the MCP bridge, wire-prefix stabilization in the proxy, the failure ledger, context hints, the cognitive / AST argument scans, the update check, and daemon auto-start by CLI commands that need it. **Off by default:** request-body dedup (it rewrites what the provider receives), the egress guard, the Recall tier, the shared network daemon, auto-installing updates, and the OS-level shim (present only where `toolrecall shim --install` put its `.pth`) |

### The Layer-0 contract: content-addressable tool I/O

Every key ToolRecall derives — request keys and content digests alike — comes from one module, `toolrecall/keys.py`:

| Function | Answers | Consumers |
|----------|---------|-----------|
| `content_digest(data)` | *What is the identity of these bytes?* | Dedup stubs (text + image), shim file/terminal stubbing |
| `work_key(data, stage=, params=)` | *What is the identity of this unit of work?* | Evaluator/optimizer memo ledgers (adapter-side) |
| `tool_key(tool, args, kwargs)` | *What is the identity of this call?* | Adapter cache lookups, replay |

Three rules make this a Layer-0 primitive rather than a helper: it is **pure** (no I/O, no clock, no config reads), **deterministic across processes and sessions** (one encoding policy, canonical serialization), and **byte-stable** (a key written today must be honored forever — golden vectors in `tests/golden_keys.json` pin the format). Same bytes → same key, everywhere. This is content addressing in the same sense as git objects or CAS storage: identity derives from content, not from location, name, or time — and it is the property every layer above stands on: cache hits across sessions, dedup stubs that reference earlier turns, and deterministic replay. Adapters must not hand-roll hashers; route through `keys.py` so a key produced by one component is honored by every other.

## 3. System Architecture

The daemon sits between agents and the OS, intercepting file I/O, MCP tool calls, and API requests:

```mermaid
flowchart TB
    subgraph User
        U["End User"]
    end
    subgraph AgentSystem
        A["LLM Agent\n(Aider - Codex - Hermes)"]
        S["ToolRecall Shim"]
        AD["ToolRecall Adapters\n(ADK - LangChain - herdr - Odysseus)"]
    end
    subgraph Daemon["ToolRecall Daemon"]
        DC["Daemon Core\ncache + IPC"]
        CT["Context Tracker"]
        MPX["MCP Multiplexer"]
        SQ["Cache Storage\n(sqlite | libsql | libsql-sync)"]
    end
    subgraph Proxy
        FP["Forward Proxy\nlocalhost:8569"]
    end
    subgraph ModelSystem
        M["LLM Model"]
    end
    subgraph OSLayer
        O["OS / Filesystem\nDisk - Network - Terminal"]
    end

    U -->|Prompt| A
    A -->|Response| U
    A -->|Inference| M
    M -->|Generated Output| A
    A -->|Can I drop file| CT
    CT -->|Yes: clean - No: dirty| A
    A -->|open - read - write| S
    S -->|Lookup - Store - Invalidate| SQ
    S -->|Native I-O| O
    O -->|File content| S
    A -->|MCP tools| MPX
    MPX -->|persistent sessions| O
    A -->|API calls via redirect| FP
    FP -->|Cache check| SQ
    FP -->|Forward| O
    AD -->|UDS| DC
```

| Component | What it does | Key file |
|-----------|-------------|----------|
| **Daemon Core** | UDS IPC, request dispatch, RPC handler mixins, `RuntimeContext` wiring, ThreadPoolExecutor | `daemon.py`, `daemon_handlers/`, `runtime.py` |
| **Cache Storage** | Hybrid in-memory LRU + SQLite WAL + shared SWR/TTL pipeline + domain facades + telemetry | `engine/` (`pipeline.py`), `caching/`, `telemetry/`, `storage/` (facade: `cache.py`) |
| **Forward Proxy** | Intercepts API calls by URL redirection (`localhost:8569`), caches by body hash, canonicalizers, usage logging | `proxy/` (`server.py`, `canon.py`, `prefix.py`, `usage.py`, `dedup_policy.py`, `debug.py`) |
| **MCP Multiplexer** | Keeps persistent MCP server sessions — no cold start per tool call | `mcp/multiplexer.py` (`MCPClientSession`, `MCPMultiplexer`) |
| **Context Tracker** | Tracks dirty/clean files, auto-hints agents via MCP bridge | `context_tracker.py` |
| **OS-level Shim** | Patches `builtins.open` in every Python process | `shim.py`, `tr_shim.pth` |
| **Framework Adapters** | Drop-in wrappers for ADK, LangChain, LangGraph, Langfuse, herdr, Odysseus | `adapters/` |
| **Security Gate** | Path allowlist, terminal policy, sensitive-file blocklist, cognitive/AST injection scan | `security/gate.py` (`SecurityGate`) |
| **Configuration** | Layered TOML + `TOOLRECALL_*` env loader + narrow subsystem views | `config/` (`defaults.py`, `storage.py`, `network.py`, `mcp.py`, `runtime.py`, `views.py`) |
| **CLI** | Setup, daemon lifecycle, stats/trends, indexing, shim, doctor | `cli/` (`setup.py`, `daemon.py`, `stats.py`, `docs.py`, `shim.py`, `doctor.py`) |
| **Extras** | Optional bundled MCP servers, TUI dashboard, venv helper, and auto-updater | `extras/` (aliased at historical top-level paths) |

### 3.1 The Problem

Before the daemon, ToolRecall had three independent access paths — each with its own caching process:

```mermaid
flowchart LR
    subgraph Before["Before (v0.7.0--v0.7.2): Three Independent Caches"]
        H["Hermes\nIn-Memory LRU\nSQLite"]
        M["MCP Server\nIn-Memory LRU\nSQLite"]
        P["HTTP Proxy\nIn-Memory LRU\nSQLite"]
    end
    H -. "same cache.db" .-> DB1["cache.db"]
    M -. "same cache.db" .-> DB1
    P -. "same cache.db" .-> DB1
```

**Problems:**
1. LRUs are *not synchronized*. One process caches file A in-memory; another reads it from SQLite (7ms) despite it being available in 0.001ms.
2. Every process starts cold — three independent LRUs, each warming from scratch.
3. Each MCP server instance loads its own Python + dependencies (~200ms startup, ~60MB RAM combined).

**Today's daemon solves all three with a single warm cache shared across processes.**

### 3.2 The Solution: One Daemon, Five Access Paths

> **Tool naming convention:** The MCP bridge exposes native tool names (`read_file`,
> `write_file`, `patch`, `terminal`) that agents recognize naturally. Internally, these map
> to daemon commands (`cached_read`, `cached_write`, `cached_patch`, `cached_terminal`).
> Both names work in the MCP bridge. The Python API (`from toolrecall.client import cached_read`)
> uses the `cached_*` names directly.

```mermaid
flowchart TB
    subgraph Daemon["ToolRecall Daemon"]
        direction TB
        LRU["In-Memory LRU\n20MB, warm"]
        SQL["Singleton Connection\nRLock-guarded, WAL\nstorage backend: sqlite | libsql"]
        IPC["IPC Server\nUDS Socket\n/run/user/$UID/tc.sock"]
        MPX["MCP Multiplexer\ndaemon-managed persistent\nMCP server sessions"]
    end

    subgraph Bridges["Access Paths"]
        direction LR
        C1["Python Client\nfrom toolrecall.client\nimport *"]
        C2["MCP Bridge\ntoolrecall mcp\nstdio -- UDS"]
        C3["HTTP Bridge\ntoolrecall serve\nHTTP GET/POST -- UDS"]
        C4["Forward Proxy\\ntoolrecall serve\\nlocalhost:8569 -- upstream API"]
    end

    DS["OS-level Shim\ntoolrecall shim --install\n(patches builtins.open)"]

    Daemon -- "UDS" --> Bridges
    DS -- "auto-caches every\nPython process" --> Daemon
```

### 3.3 Access Paths

**Daemon** (`toolrecall daemon`):
- A Python process, started with the system (systemd user unit)
- Holds LRU + SQLite + UDS Server + MCP Multiplexer
- Processes requests: `{cmd: "read", path: "/x"} -> {content: "...", cached: true}`
- Optionally manages persistent MCP server sessions (multiplexer)
- Runs for days/weeks — Cache remains warm across sessions

**Python Client** (`from toolrecall.client import cached_*`):
- Forwards to the Daemon instead of maintaining its own LRU + SQLite
- `cached_read(path)` -> JSON over UDS -> Daemon checks LRU -> replies
- **Fallback:** If no Daemon is running, uses direct SQLite (legacy behavior)
- Available functions: `cached_read`, `cached_write`, `cached_patch`, `cached_terminal`,
  `cached_shell_exec`, `cached_run`, `cached_exec`, `cached_skill`, `cached_browser_*`, `cached_api_*`

**MCP Bridge** (`toolrecall mcp`):
- Reads stdin (JSON-RPC), translates to UDS call, writes response to stdout
- **Thin, not logic-free**: besides the protocol translation it keeps per-session
  state for unchanged-file stubs and incremental reads (`stub_core.py`,
  `incremental.py`), attaches the deterministic request key, and appends context
  hints. Cache, security and policy decisions still live in the daemon
- **Auto-hint mode**: after every `tools/call` response, appends a Context Tracker
  hint (`context_get_hint`) so the agent knows which files to drop from context

**HTTP Bridge** (`toolrecall serve`):
- HTTP-Request -> UDS call -> HTTP-Response
- No internal SQLite, no LRU
- Language-agnostic — any HTTP client can use it

**Forward Proxy** (`toolrecall serve`):
- Runs on `localhost:8569` — set `OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1`
- Forwards API requests to the real provider, caches responses by body hash
- **Cache hit** -> zero tokens consumed, provider never contacted
- **Cache miss** -> forward to provider, store response, return it
- **Stream passthrough** -> SSE responses relayed chunk-by-chunk; usage data
  extracted from final SSE event for accurate prompt/completion token logging
- **Auth-based routing**: reads Authorization header to determine upstream
- **Path-based routing** fallback: `/v1/chat/completions` -> api.openai.com

**Network Daemon** (`[network] enabled=true`, A6 — opt-in, default OFF):
- TCP listener alongside the UDS socket (default `127.0.0.1:8570`); lets a
  whole team share one warm daemon-owned cache
- Auth: HMAC-SHA256 challenge-response per connection (token never crosses
  the wire); optional TLS (stdlib `ssl`); threat model in SECURITY.md §9
- Authorization: remote requests resolve policy ONLY from
  `[network.clients."<token-id>"]` — default-deny, global `[mcp]` settings
  never apply remotely; the server overwrites `request["client"]` with the
  authenticated token-id (no policy spoofing)
- **Cache semantics across machines — read this before deploying:**
  - **File reads (`cached_read`)** are keyed by absolute path. An entry
    cached on machine A is only a *correct* hit for machine B when both
    resolve the same file content: shared filesystem (NFS/sshfs mount), or
    identical repos pinned to the same commit. Otherwise machine B gets
    machine A's bytes under its own path — the hit rate looks great and the
    content is wrong. Gate file-cache sharing on a shared FS or identical
    checkouts; when in doubt, use `cache_invalidate` after pulls.
  - **Terminal entries (`cached_terminal`)** are cwd-scoped by design (A1):
    a cross-machine hit requires the same cwd. Different machines rarely
    share cwd strings, so terminal sharing mostly benefits CI runners with
    identical layouts (`whoami`, `hostname`-style entries are host-dependent
    and will MISS — correct, since the answer differs per host).
  - **API-proxy entries** (forward proxy, `cached_api_*`) are body-hash
    keyed and host-agnostic — they benefit fully from team sharing.
  - **MCP entries** are request-hash keyed; benefit fully when the same
    servers/args are used team-wide.
  - Savings accounting stays per-request and honest: a hit is only counted
    when the served content is what the requester would have gotten.

**OS-level Shim** (`toolrecall shim --install`):
- Installs `tr_shim.pth` into site-packages. Every Python process auto-caches:
  - `builtins.open` (read-only) -> `cached_read` before touching disk
- Subprocess/terminal calls are **NEVER intercepted (Option B)**. Routing them
  through the daemon ran them in the daemon's cwd/env and replayed the wrong
  output, so the shim does not patch subprocess/terminal; terminal output runs
  natively. `cached_terminal` remains available explicitly.
- Transparent — zero agent-side configuration needed
- Disable per-process with `TOOLRECALL_SHIM_DISABLE=1`

**Comparison: Bridges vs Shim**

| Aspect | MCP / HTTP / Proxy Bridge | OS-level Shim |
|--------|--------------------------|---------------|
| **Scope** | Agent connects explicitly | All Python processes worldwide |
| **Config** | MCP config per agent | One `toolrecall shim --install` |
| **Control** | Agent chooses to use cached tools | Transparent — agent never knows |
| **Fallback** | Native tools always available | Shim bypasses native tools |
| **Disable** | Remove from MCP config | `TOOLRECALL_SHIM_DISABLE=1` env |

## 4. Components

### 4.0 Module Map

All shipped modules, grouped by layer — one line each. The module
docstring is the authoritative detail; `tests/test_module_integrity.py`
guards both this table's precondition (every module has a docstring) and
that every `toolrecall/*.py` path cited in `docs/` exists, while
`tests/test_architecture_boundaries.py` enforces one-way layer imports
via AST inspection.

**Daemon core, runtime wiring & IPC**

| File | Purpose |
|------|---------|
| `toolrecall/daemon.py` | Daemon core: UDS/TCP IPC dispatch, single-instance lock, lifecycle |
| `toolrecall/daemon_handlers/` | Domain-grouped daemon RPC handler mixins (`admin.py`, `cache.py`, `context.py`, `mcp.py`) |
| `toolrecall/runtime.py` | `RuntimeContext`: explicit dependency container wiring `Config`, narrow config views, `SecurityGate`, `MCPMultiplexer`, and `ContextTracker` |
| `toolrecall/security/gate.py` | `SecurityGate`: path allowlist, terminal policy, cognitive & AST injection checks (re-exported from `toolrecall.security` and `toolrecall.daemon`) |
| `toolrecall/client.py` | Daemon-first client with fallback to direct operations |
| `toolrecall/transport.py` | Platform-agnostic IPC (UDS on POSIX, TCP on Windows) |
| `toolrecall/resilience.py` | Request coalescing, retry with jitter, circuit breaker |
| `toolrecall/healthcheck.py` | Generalized, self-contained daemon/cache healthcheck |
| `toolrecall/network_auth.py` | HMAC-SHA256 challenge-response for the shared network daemon |
| `toolrecall/network_tls.py` | Optional TLS for the shared network daemon |

**Layer 0–1: Keys, engine, storage & config**

| File | Purpose |
|------|---------|
| `toolrecall/keys.py` | Canonical key derivation — the Layer-0 primitive |
| `toolrecall/normalizer.py` | Deterministic JSON normalization for cache key generation |
| `toolrecall/jcs.py` | RFC 8785 JSON Canonicalization Scheme (stdlib implementation) |
| `toolrecall/path_utils.py` | Shared path validation (daemon + client) |
| `toolrecall/_db.py` | SQLite singleton: connection lifecycle, key hashing, sensitive-path blocklist |
| `toolrecall/storage/` | Storage backend layer (sqlite, libsql, libsql-sync) |
| `toolrecall/engine/` | Layer-1 local caching engine: `db.py` (schema/recovery/integrity), `lru.py` (RAM LRU), `ttl.py` (SWR/adaptive TTL), `pipeline.py` (shared SWR & adaptive TTL helpers), `gc.py` (invalidation/GC) |
| `toolrecall/telemetry/` | Hit/miss accounting, agent stats, stat banking, tool usage counters (`stats.py`) |
| `toolrecall/caching/` | Isolated Layer-2 domain caching facades: `files.py`, `terminal.py`, `mcp.py`, `api.py`, `browser.py`, `work_ledger.py` |
| `toolrecall/cache.py` | Backwards-compatible facade re-exporting `engine/`, `telemetry/`, and `caching/` with live attribute forwarding |
| `toolrecall/config/` | Modular configuration subpackage: `defaults.py`, `storage.py`, `network.py`, `mcp.py`, `runtime.py`, `views.py` (`Config`, narrow subsystem views, `load_config`, `save_config`) |
| `toolrecall/toml_serializer.py` | Zero-dependency TOML serializer (replaces tomli-w) |

**Caching layers, replay & shim**

| File | Purpose |
|------|---------|
| `toolrecall/ttl_policy.py` | TTL policy: SWR tiers, adaptive/file/fuzzy TTL resolution |
| `toolrecall/recall.py` | Recall tier: persist non-reproducible content, restore on demand |
| `toolrecall/replay.py` | Record/replay of agent tool calls for deterministic testing |
| `toolrecall/replay_cli.py` | `toolrecall replay` subcommands |
| `toolrecall/shim.py` | Transparent OS-level file-read cache shim (patches `builtins.open`) |
| `toolrecall/shim_stub.py` | Unchanged-file stub state machine for the OS-level shim |
| `toolrecall/shim_timeouts.py` | Client-side shim read-path timeout accounting (`shim_timeouts.jsonl`) |
| `toolrecall/lazylog.py` | Deferred `logging.getLogger` so modules loaded into every Python process (the shim) skip the ~35 ms `import logging` until a message is emitted |
| `toolrecall/venvs.py` | Backwards-compatible alias for `toolrecall/extras/venvs.py` (Python venv discovery + `.pth` shim helper) |
| `toolrecall/home_dirs.py` | Agent home and ToolRecall data-dir resolution (stdlib-only) |
| `toolrecall/agent_home.py` | Deprecated thin alias re-exporting `toolrecall.home_dirs` |

**Forward proxy & dedup**

| File | Purpose |
|------|---------|
| `toolrecall/proxy/` | Forward proxy subpackage: `server.py` (`ForwardProxyHandler`), `canon.py` (provider canonicalizers), `prefix.py` (fingerprinting/stabilization), `usage.py` (CSV/SSE usage), `attribution.py` (agent/model/session attribution for the usage log — never part of a key), `dedup_policy.py`, `working_set_policy.py` (per-provider Working Set trigger/target policy, sticky state), `debug.py` (`toolrecall debug` demo server) |
| `toolrecall/working_set.py` | Working Set eviction engine: lossless, cache-aware eviction of clean file bodies and completed tool outputs from proxied requests; archives evicted blobs under `~/.toolrecall/ws_evicted/` |
| `toolrecall/spill.py` | Spill-at-write-time: oversized tool outputs are stored in `recall_cache` before they enter context and replaced by a pointer for `recall_get` paging |
| `toolrecall/compact.py` | Agent-agnostic progressive-disclosure compaction of noisy shell output and large file reads; full output kept verbatim on disk (used by the Claude Code / Antigravity hook adapters) |
| `toolrecall/dedup.py` | Request-level duplicate-content dedup (transport-neutral core) |
| `toolrecall/dedup_stats.py` | Per-tool dedup token savings ledger (`dedup_stats.jsonl`) |
| `toolrecall/tee_settle.py` | Tee-settle registry: closes the stream-cache store race in-process |
| `toolrecall/keytrace.py` | Explain why forward-proxy replay missed (`toolrecall keytrace`) |
| `toolrecall/trend.py` | Daily hit-rate trend from the access log |

**Context Tracker**

| File | Purpose |
|------|---------|
| `toolrecall/context_tracker.py` | Checkpoint-based dirty/clean tracking, compaction handoff manifest, and wire-verified cost attribution |

**MCP multiplexer & bundled servers**

| File | Purpose |
|------|---------|
| `toolrecall/mcp/multiplexer.py` | Persistent stdio MCP subprocess pool (`MCPClientSession`, `MCPMultiplexer`, scoped env, leak guard) |
| `toolrecall/mcp_bridge.py` | stdio ↔ UDS protocol adapter, plus bridge-side unchanged-file stubs, incremental reads and context hints |
| `toolrecall/stub_core.py` | Shared unchanged-file stub and delta diff state machine (bridge + shim surfaces) |
| `toolrecall/incremental.py` | Session-scoped append-only incremental file read suppression (`incremental_reads`) |
| `toolrecall/failures.py` | Opt-in cross-agent normalized failure signature ledger + FTS5 search |
| `toolrecall/egress.py` | Opt-in outbound credential and private key egress guard (`off|warn|redact|block`) |
| `toolrecall/mcp_registry.py` | MCP server-name → command registry |
| `toolrecall/mcp_catalog.py` | Gateway MCP tool catalog builder and exclusion filter |
| `toolrecall/mcp_cache_fs.py` | Cached read/write MCP server via ToolRecall SQLite |
| `toolrecall/extras/` | Optional non-core modules: bundled MCP servers (`mcp_docs.py`, `mcp_fetch.py`, `mcp_github.py`, `mcp_seqthink.py`, `mcp_time.py`), `tui_top.py`, `updater.py`, `venvs.py` (each aliased at `toolrecall/<name>.py`) |
| `toolrecall/mcp_fetch.py` | Backwards-compatible alias for `toolrecall/extras/mcp_fetch.py` (stdlib-only HTTP fetch MCP server) |
| `toolrecall/mcp_github.py` | Backwards-compatible alias for `toolrecall/extras/mcp_github.py` (stdlib-only GitHub MCP server) |
| `toolrecall/mcp_seqthink.py` | Backwards-compatible alias for `toolrecall/extras/mcp_seqthink.py` (stdlib-only sequential-thinking MCP server) |
| `toolrecall/mcp_time.py` | Backwards-compatible alias for `toolrecall/extras/mcp_time.py` (stdlib-only time MCP server) |
| `toolrecall/mcp_docs.py` | Backwards-compatible alias for `toolrecall/extras/mcp_docs.py` (stdlib-only FTS5 knowledge-search MCP server) |

**Framework adapters**

| File | Purpose |
|------|---------|
| `toolrecall/adapters/` | Framework and agent adapters: `google_adk.py`, `langchain.py`, `langgraph.py`, `langfuse.py`, `litellm.py`, `herdr.py`, `odysseus.py`, `warp.py` (`tr-warp-edge`), `gepa.py`, `openevolve.py`; agent hooks and auditors: `claude_code.py` (`tr-cc-hook`), `claude_code_audit.py`, `antigravity.py`, `antigravity_hooks.py`, `antigravity_audit.py`, `antigravity_compact.py`. Usage: [`toolrecall/adapters/README.md`](../toolrecall/adapters/README.md) |

**CLI, UI & support**

| File | Purpose |
|------|---------|
| `toolrecall/cli/` | Modular CLI subpackage: `__init__.py` (`main`), `setup.py`, `daemon.py`, `stats.py`, `docs.py`, `shim.py`, `doctor.py` |
| `toolrecall/__main__.py` | Enables `python -m toolrecall` |
| `toolrecall/docs.py` | FTS5 knowledge base |
| `toolrecall/docs_sources.py` | Remote documentation source fetcher and syncer |
| `toolrecall/tui_top.py` | Backwards-compatible alias for `toolrecall/extras/tui_top.py` (`toolrecall top` TUI dashboard) |
| `toolrecall/turso_cli.py` | Turso Cloud integration CLI commands |
| `toolrecall/updater.py` | Backwards-compatible alias for `toolrecall/extras/updater.py` (auto-updater, opt-out) |
| `toolrecall/logging_setup.py` | Central stdlib-only logging, zero sensitive data |
| `toolrecall/__init__.py` | Package marker + public exports |

### 4.1 Daemon Core

The daemon uses a singleton connection wrapped in a `_DBConnection` class,
protected by a `threading.RLock()`. The backend storage layer is isolated in `toolrecall/storage/`.

**Single-instance lock (v0.8.18+):** `run_daemon` acquires an atomic `flock` on
the socket path *before* binding. Earlier, `bind_socket` unconditionally
unlinked/rebound the UDS, so repeated `toolrecall daemon` calls could stack
orphaned instances (all listening on fd 6). The flock serializes racing starts —
a second instance detects the held lock and exits with "already running" — and
is auto-released on process death (no stale-lock trap). It is per-socket, so
tests using temp sockets keep independent locks. Regression tests:
`tests/test_daemon_pid_guard.py::TestDaemonSingleInstanceLock`.

**Before (v0.7.0--v0.7.2): Connection-per-call**

Each function opened its own SQLite connection via `_get_db()`, did work, and closed it.
With the daemon's 16-thread `ThreadPoolExecutor`, this caused:
- "database is locked" — multiple connections competing for WAL write-locks
- Transaction conflicts — `cannot start a transaction within a transaction`
- Stats recording failures — `_record()` used a separate persistent connection that never released its write-lock

**After (v0.7.3+): Singleton + RLock**

```mermaid
flowchart LR
    DB["_get_db()"]
    RLock["Acquire RLock (recursive)"]
    Init["Lazy-init singleton _db_real"]
    Return["Return _DBConnection(_db_real)"]
    Work["Caller does work"]
    Close[".close() -> commit + release RLock"]
    Del["__del__ -> release on GC (safety net)"]

    DB --> RLock --> Init --> Return --> Work --> Close
    Work -. "on exception" .-> Del
    Close -. "on forgotten close" .-> Del
```

**Design decisions:**

| Decision | Why |
|----------|-----|
| **Singleton** (`_db_real`) | Eliminates WAL lock contention between connections |
| **RLock** not `Lock` | `_record()` is called from within `cached_read()` which already holds the lock — RLock allows re-entry |
| **`__del__` safety** | If an exception path skips `.close()`, the destructor releases the lock. Prevents deadlocked threads |
| **`close()` = commit** | Repurpose `conn.close()` to `commit + release` instead of actually closing the handle |
| **`_stats_conn` removed** | Old persistent stats connection held its own WAL lock. Now all recording uses `_get_db()` |

**Thread safety guarantees:**
- 16 daemon worker threads -> serialized on RLock, no DB-level contention
- One process = one connection = zero "database is locked"
- Direct Python CLI calls (`cached_read()` from terminal) still open their own connection and may block — by design: the daemon owns the cache

### 4.2 Storage Backend (v0.8.14+)

Connection creation is delegated to `toolrecall/storage/` — the single swap point below the singleton. Everything above it sees one sqlite3-compatible connection.

```mermaid
flowchart TB
    subgraph Above["Above the seam (backend-agnostic)"]
        direction LR
        D["Daemon\nsync worker asks:\nstorage.sync_configured()?"]
        C["cache.py\nget_stats() asks:\nstorage.stats_info()"]
        DB["_db()\nsingleton + RLock\n(unchanged)"]
    end

    subgraph Storage["toolrecall/storage/ -- the swap point"]
        F["open_backend(cfg)\nresolve name -> makedirs\n-> connect -> chmod 0600"]
        SQ["sqlite.py\nstdlib, DEFAULT\nSUPPORTS_SYNC = false"]
        LS["libsql.py\nOPTIONAL extra\npip install toolrecall[libsql]\nSUPPORTS_SYNC = true"]
        LSS["libsql_sync.py\nOPTIONAL extra\npip install toolrecall[libsql-sync]\nSUPPORTS_SYNC = true\nREQUIRES sync_url + token"]
    end

    subgraph Disk["Disk"]
        F1["cache.db"]
        F2["cache-libsql.db\n(separate file -- switching\nback is always safe)"]
    end

    T["Turso Cloud\n(triple opt-in: backend\n+ sync_enabled + credentials)"]

    D --> DB
    C --> Storage
    DB --> F
    F -->|"backend = sqlite default"| SQ --> F1
    F -->|"backend = libsql"| LS --> F2
    F -->|"backend = libsql-sync"| LSS --> F2
    LS -. "db_sync() -- only when\nsync_configured()" .-> T
    LSS -. "db_sync() -- only when\nsync_configured()" .-> T
    F -. "unknown backend:\nwarn + fall back to sqlite" .-> SQ
```

**Design decisions:**

| Decision | Why |
|----------|-----|
| Swap at connection creation | The backend choice belongs at the seam below the singleton — not in a repository layer that backends don't need |
| Lazy backend import | `storage/__init__.py` imports a backend module only when selected |
| Everything optional | sqlite is default; libsql is an extra; Turso sync is further opt-in |
| `sync_configured()` as single source of truth | Daemon and `db_sync()` ask the same function — policy can't drift |
| Not in `adapters/` | Adapters face frameworks *above* the daemon; storage faces disk *below* it |
| Separate DB file per backend | Switching backends can never corrupt the other's file |

**Adding a backend:** one module in `storage/` exposing `connect(cfg, db_path)`,
`SUPPORTS_SYNC`, and optionally `sync_configured(cfg)` / `stats_info(cfg)`,
plus one entry in `_BACKENDS`. `daemon.py` and `cache.py` need zero changes.

### 4.3 OS-level Shim (v0.7.0+)

The OS-level shim provides a 5th access path at the Python interpreter level.

```bash
toolrecall shim --install
```

This installs `tr_shim.pth` into site-packages. Every Python process auto-imports
`toolrecall.shim`, which patches:

- `builtins.open` (read-only) -> `cached_read` before touching disk

Subprocess/terminal calls are intentionally NOT patched (**Option B, shipped in
v0.8.19**; the shim no longer intercepts `subprocess.run`/`Popen`). Routing them
through the daemon's cwd/env produced and replayed wrong
output. `cached_shell_exec` / `cached_terminal` remain available as explicit
daemon-side calls but are no longer wired into the shim once on v0.8.19+.

```python
# tr_shim.pth contains one line:
import toolrecall.shim

# shim.py then:
#   builtins.open = _shim_open           # routes read-mode through cache
#   (subprocess.run / Popen are left untouched — run natively)
#   TOOLRECALL_SHIM_DISABLE=1  -> skip shim per-process
```

**Key difference:** The shim works at the interpreter level — zero agent-side
configuration. Aider, Codex CLI, scripts, even Hermes itself benefit immediately.

### 4.4 MCP Multiplexer (v0.8.10+)

The MCP Multiplexer (`MCPMultiplexer` in `daemon.py`) manages persistent MCP
server sessions inside the daemon:

```mermaid
flowchart LR
    subgraph Before["Without Multiplexer"]
        A1["Agent\ntool call"] --> S1["spawn MCP server\n200ms startup"]
        A2["Agent\nnext call"] --> S2["spawn MCP server\n200ms startup again"]
    end

    subgraph After["With Multiplexer"]
        D["Daemon"] --> M["MCP Multiplexer\nkeeps sessions alive"]
        M --> T["time server\n(persistent)"]
        M --> G["GitHub server\n(persistent)"]
        M --> F["fetch server\n(persistent)"]
    end
```

| Feature | Details |
|---------|---------|
| **Persistent sessions** | MCP server processes run inside the daemon — no cold start per call |
| **Transparent cache** | Multiplexed tool results cached with configurable TTL (`default_ttl: 60`) |
| **Idle timeout** | Server auto-terminates after `idle_minutes` of no use (default 15) |
| **Allowlist** | `servers` config restricts which servers the daemon manages |
| **Per-server config** | TTL, args, env overrides per server via `servers_config` |

Configuration:

```toml
[mcp_multiplex]
enabled = true
servers = ["time", "fetch", "github"]
idle_minutes = 15
transparent_cache = true
default_ttl = 60

[mcp_multiplex.servers_config]
time = { ttl = 120 }
fetch = { ttl = 300 }
```

Note: The multiplexer handles `mcp_cache` stats — every tool call through the
multiplexer records hit/miss to `mcp_cache`.

### 4.5 Context Tracker

The Context Tracker (`toolrecall/context_tracker.py`) tracks which files the
agent has read vs. modified. It lives inside the daemon.

| File Status | Meaning | Can drop from context? |
|-------------|---------|----------------------|
| **Clean** | Agent read the file but never wrote to it | Yes — re-read from SQLite (~7ms) |
| **Dirty** | Agent wrote to the file | No — edits must stay in context |
| **Unknown** | File not yet tracked | N/A — first read will cache it |

**How it works:**

When the daemon starts, it sets an auto-checkpoint (`daemon_start`). Agents can query:

| Command | What it does |
|---------|-------------|
| `context_set_checkpoint(name)` | Mark current state as new baseline |
| `context_get_dirty()` | Returns `{dirty: [...], clean: [...], ctx_dropped_tokens: N}` |
| `context_get_hint()` | Returns formatted hint text for agent prompts |
| `context_get_stats()` | Cumulative stats including `ctx_dropped_tokens_total` |
| `context_reset()` | Wipe all tracking state |

**ctx_dropped_tokens (v0.8.12+):**

When clean files are dropped from context, the tracker estimates saved tokens:
```
ctx_dropped_tokens += len(file_content) / 4
```

Exposed in daemon ping response, `--status` output, and `context_get_stats()`.

**Auto-hint through MCP Bridge (v0.8.10+):**

The MCP bridge calls `context_get_hint()` after every `tools/call` response:

```
Clean files (re-read from cache if needed):
  - /app/src/main.py
  - /app/src/utils.py

Dirty files (keep in context -- you edited them):
  - /app/src/api.py
```

**MCP cache stats (v0.8.14+):**

The daemon records `mcp_cache` hits/misses per MCP bridge tool call, independent
of file/terminal cache stats, via `_cache_record("mcp_cache", hit=bool, path=...)`.

### 4.6 Framework Adapters (v0.8.9+)

Drop-in adapters for popular agent frameworks. All communicate with the daemon over UDS:

| Adapter | What it wraps | Setup |
|---------|--------------|-------|
| **Google ADK** | `@cached_tool` decorator for `@FunctionTool` | `pip install toolrecall`, then `@google_adk.cached_tool(ttl=300)` |
| **LangChain / LangGraph** | `ToolRecallCache` (LLM cache) + `cached_tool` (tool cache) | `pip install langchain-core` |
| **Langfuse** | `@cached_tool` decorator; cache verdicts reported into Langfuse span metadata | `pip install toolrecall` (langfuse is the app's own dependency) |
| **herdr** | `tr` binary + MCP bridge — every pane inherits the cache | Build `tr`, run `toolrecall mcp` |
| **Odysseus** | `@cached_tool` / `@cached_async_tool` decorators (the `install_*_cache()` hooks are unimplemented placeholders) | `pip install toolrecall` |
| **LiteLLM proxy** | `async_pre_call_hook` content dedup on gateway requests | Add `toolrecall.adapters.litellm.handler` to `litellm_settings: callbacks` in your proxy config |

> Note: unlike the adapters above, the **LiteLLM proxy hook** is *standalone* — it
> hooks gateway requests directly and composes with, but does **not** require, the
> daemon (see `toolrecall/adapters/litellm.py`).

See `toolrecall/adapters/README.md` for full documentation.

```mermaid
flowchart TB
    subgraph Frameworks
        ADK["ADK\n@cached_tool"]
        LC["LangChain\nCache + Callback"]
        HR["herdr\ntr / MCP"]
        OD["Odysseus\n@cached_tool"]
    end

    subgraph DaemonConnection
        UDS["Unix Domain Socket\n/run/user/$UID/tc.sock"]
    end

    subgraph Core
        DC["ToolRecall Daemon\n(cache + storage)"]
    end

    ADK --> UDS
    LC --> UDS
    HR --> UDS
    OD --> UDS
    UDS --> DC
```

## 5. Data Flow & Costs

### 5.1 Sequence Diagrams

**Scenario 1 — File Read (Cache Hit)**

```mermaid
sequenceDiagram
    participant User as "End User"
    participant Agent as "LLM Agent"
    participant Model as "LLM Model"
    participant Shim as "ToolRecall Shim"
    participant SQLite as "SQLite Cache"

    User->>Agent: Prompt requiring file.py
    Agent->>Shim: open("file.py", "r")
    Shim->>SQLite: Hash(path) → Lookup
    SQLite-->>Shim: Return Cached Content
    Shim->>Agent: Return Content (0 tokens, no disk I/O)
    Agent->>Model: Inference (file already in context)
    Model-->>Agent: Generated Response
    Agent->>User: Final Answer
```

Result: **0 tokens** for the file. ~0.6ms (LRU) / ~7ms (SQLite).

**Scenario 2 — File Read (Cache Miss)**

```mermaid
sequenceDiagram
    participant User as "End User"
    participant Agent as "LLM Agent"
    participant Shim as "ToolRecall Shim"
    participant SQLite as "SQLite Cache"
    participant OS as "OS"

    User->>Agent: Prompt requiring file.py
    Agent->>Shim: open("file.py", "r")
    Shim->>SQLite: Hash(path) → Lookup
    SQLite-->>Shim: Cache Miss
    Shim->>OS: Execute native open()
    OS-->>Shim: Return File Content
    Shim->>SQLite: Store(hash, content)
    Shim->>Agent: Return Content
    Agent->>Model: Inference (file in context)
    Model-->>Agent: Generated Response
    Agent->>User: Final Answer
```

Result: **file_size x ~0.25 tokens** consumed. Disk I/O + first write to cache.

**Scenario 3 — File Write**

```mermaid
sequenceDiagram
    participant User as "End User"
    participant Agent as "LLM Agent"
    participant Shim as "ToolRecall Shim"
    participant OS as "OS"
    participant SQLite as "SQLite Cache"

    User->>Agent: Prompt to edit file.py
    Agent->>Shim: open("file.py", "w")
    Shim->>OS: Execute native write to disk
    OS-->>Shim: Success
    Shim->>SQLite: Invalidate(hash)
    Shim->>Agent: Return Success
    Agent->>Model: Inference (modified file in context)
    Model-->>Agent: Generated Response
    Agent->>User: Final Answer
```

Result: **file_size x ~0.25 tokens** consumed. Cache entry invalidated.

**Scenario 4 — Context Hint (auto-trigger)**

```mermaid
sequenceDiagram
    participant User as "End User"
    participant Agent as "LLM Agent"
    participant CT as "Context Tracker"
    participant Model as "LLM Model"

    User->>Agent: Prompt
    Agent->>Agent: Tool calls produce result
    Agent->>CT: What can I drop?
    CT-->>Agent: Clean: main.py, utils.py / Dirty: api.py
    Agent->>Agent: Drop clean files, keep dirty in context
    Agent->>Model: Inference (reduced context)
    Model-->>Agent: Generated Response
    Agent->>User: Final Answer
```

Result: **~90% context reduction** on clean files. Re-read from SQLite if needed (~7ms).

**Scenario 5 — Forward Proxy (API Cache Hit)**

```mermaid
sequenceDiagram
    participant User as "End User"
    participant Agent as "LLM Agent"
    participant FP as "Forward Proxy"
    participant SQLite as "SQLite Cache"

    User->>Agent: Prompt (uses LLM API)
    Agent->>FP: API call via base_url redirect
    FP->>SQLite: Check body hash
    SQLite-->>FP: Cache HIT — return cached response
    FP->>Agent: Cached response (zero tokens, no upstream call)
    Agent->>User: Final Answer
```

Result: **0 tokens consumed**. Provider never contacted. ~7ms local cache lookup.

**Scenario 6 — Forward Proxy (Stream Passthrough)**

```mermaid
sequenceDiagram
    participant User as "End User"
    participant Agent as "LLM Agent"
    participant FP as "Forward Proxy"
    participant SQLite as "SQLite Cache"
    participant OS as "OS"

    User->>Agent: Prompt (streams LLM response)
    Agent->>FP: API call with stream:true
    FP->>SQLite: Check body hash — MISS
    FP->>OS: Forward to upstream API
    OS-->>FP: SSE stream relayed chunk-by-chunk
    FP->>Agent: Streamed response (usage logged from final SSE event)
    Agent->>User: Streamed answer
```

Result: Full token cost. SSE relayed with accurate usage logging from final event.

### 5.2 Token Costs

| Scenario | Token Cost | Latency | Cache type |
|----------|-----------|---------|-----------|
| **File read (Cache Hit)** | **0 tokens** | ~0.6ms (LRU) / ~7ms (SQLite) | file_cache |
| **File read (Cache Miss)** | **file_size x ~0.25 tokens** | File I/O + inference time | file_cache |
| **File write** | **file_size x ~0.25 tokens** | Write + inference time | file_cache |
| **Terminal (Cache Hit)** | **0 tokens** for the output | ~0.6ms | terminal_cache |
| **MCP tool (Cache Hit)** | **0 tokens** for the result | ~7ms | mcp_cache |
| **Browser snapshot (Hit)** | **0 tokens** for the page | ~7ms | browser_cache |
| **API call (Cache Hit)** | **0 tokens -- provider never contacted** | ~7ms | api_cache |
| **API call (Cache Miss)** | Full prompt + completion cost | Upstream API latency | api_cache |
| **API call (Stream passthrough)** | Full prompt + completion cost | SSE stream latency | api_cache (usage logged) |
| **Context drop (clean file)** | ~90% reduction -- re-read from SQLite on next access | ~7ms re-read | context_tracker |

## 6. Target Audience

### 6.1 Hermes users
| Today | Daemon Architecture |
|-------|---------------------|
| Cold cache per session | Cache always warm (Daemon runs for days) |
| MCP Server needs extra RAM | MCP Bridge is <10MB |
| Hermes Restart = Cache cold | Daemon survives Hermes restarts |

### 6.2 Developers embedding ToolRecall
| Today | Daemon Architecture |
|-------|---------------------|
| Must `from toolrecall import cached_read` | Use UDS from any language (curl, nc, Go, Rust) |
| Python-only | Any language via UDS or HTTP bridge |

### 6.3 Framework adapter users (ADK, LangChain, LangGraph, Langfuse, herdr, Odysseus)
| Today | Daemon Architecture |
|-------|---------------------|
| Framework-specific caching per tool | Shared cache across all frameworks |
| Manual cache config per framework | Drop-in adapter -- daemon handles everything |
| No shared state between frameworks | All adapters talk to the same daemon over UDS |

### 6.4 Claude Code / Cursor / Codex (MCP multiplex + forward proxy only)
| Today | Daemon Architecture |
|-------|---------------------|
| MCP Server is a distinct process (200ms) | MCP Bridge starts in <10ms |
| Every run = new cold cache | Daemon runs, cache warm |
| Each tool call spawns a new MCP process | **MCP Multiplexer** keeps persistent sessions |

> MCP Multiplex and forward proxy are safe with these agents. File/terminal caching
> can conflict with native state tracking. Claude Code streams every request, so the
> proxy only caches it under the `claude-code` canonicalization profile — useful for
> headless repeat runs, not interactive sessions. See [Agent Compatibility](AGENT_COMPATIBILITY.md#claude-code).

### 6.5 CI/CD
| Today | Daemon Architecture |
|-------|---------------------|
| Every CI Step starts its own cache | One Daemon per Build Host |
| Cache never gets warm | Cache persists across Step boundaries |

### 6.6 Turso Cloud users
| Today | Daemon Architecture |
|-------|---------------------|
| Local SQLite only | libsql-sync backend + Turso Cloud sync |
| Cache dies with the machine | Sync cache state to Turso, restore on new hosts |

## 7. Comparison

### 7.1 Before vs After
| Aspect | Before (3 independent caches) | After (one daemon) |
|--------|------------------------------|-------------------|
| **Architecture** | 3 equal processes | 1 Center + 4 Bridges + 1 Shim |
| **Cache-Sharing** | Only SQLite (7ms) | LRU + SQLite (0.001ms + 7ms) |
| **RAM** | ~60MB (3 x LRU) | **~11MB idle**, ~130MB with MCP servers |
| **MCP Startup** | ~200ms (uv run python -m ...) | ~5ms (Python stdio -> socket) |
| **MCP Sessions** | Process per call | Persistent multiplex (daemon-managed) |
| **Language Binding** | Python only | Python + MCP + HTTP + Shim (any language via UDS) |
| **Fault Tolerance** | One dies, others live | Daemon dies -> all dead (requires systemd) |
| **Complexity** | 3 Modules side-by-side | 1 Core + 4 thin Bridges + 1 Shim |
| **API caching** | None | Body-hash forward proxy with auth-based routing |
| **Context dropping** | Manual | Auto-checkpoint + auto-hint through MCP bridge |

### 7.2 UDS vs HTTP vs Direct Import

| Approach | Latency | Sharing | Complexity |
|----------|---------|---------|------------|
| **Direct import** (`from toolrecall import cached_read`) | 0.001ms + 0ms overhead | Per process, no sharing | None |
| **Daemon + UDS** | ~0.1ms per call | Shared across all processes | One daemon, UDS socket |
| **HTTP Bridge** | ~0.5ms per call | Any HTTP client | Port-based, network stack |

**Question:** Not "faster or slower" but "one process or multiple?" A daemon is only
needed when multiple processes share the cache. In practice: 0.1ms UDS overhead is
nothing compared to 3-10s LLM API calls.

| Scenario | Optimal Path |
|----------|--------------|
| Single Process (only Hermes) | Direct Import |
| Multi Process (Hermes + MCP + HTTP) | Daemon |
| CI/CD / Microservices | Daemon |

## 8. Deployment & Configuration

### 8.1 Installation

```bash
pipx install toolrecall
toolrecall setup                 # One-shot: config -> systemd -> daemon start
toolrecall daemon --foreground & # Alternative: foreground mode
```

Optional paths:
```bash
# OS-level shim
toolrecall shim --install

# MCP bridge -- add to agent MCP config:
# {
#   "mcpServers": {
#     "toolrecall": {
#       "command": "toolrecall",
#       "args": ["mcp"]
#     }
#   }
# }

# Forward proxy (set OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1)
toolrecall serve

# Extra storage backends
pip install toolrecall[libsql]       # libSQL local backend
pip install toolrecall[libsql-sync]  # libSQL + Turso Cloud sync
```

### 8.2 Env Overrides

Set these **before starting your agent** (not the daemon):

| Env | Default | Affects | Effect |
|-----|---------|---------|--------|
| `TOOLRECALL_SHIM_DISABLE=1` | *(not set)* | OS-level shim | Disable per-process |
| `TOOLRECALL_TRANSPORT` | UDS auto | Client IPC | Override transport path |
| `TOOLRECALL_FORWARD_PORT=9090` | `8569` | Forward proxy | Change the proxy port |
| `TOOLRECALL_FORWARD_TIMEOUT` | `30` | Forward proxy | Upstream timeout (seconds) |
| `TOOLRECALL_FORWARD_STREAM_TIMEOUT` | `300` | Forward proxy | Streaming timeout (seconds) |
| `TOOLRECALL_MCP_MULTIPLEX_ENABLED` | *(config)* | MCP multiplexer | Enable/disable persistent MCP sessions |
| `TOOLRECALL_MCP_MULTIPLEX_SERVERS` | *(config)* | MCP multiplexer | Server allowlist |
| `TOOLRECALL_MCP_MULTIPLEX_DEFAULT_TTL` | `60` | MCP multiplexer | Default cache TTL for multiplexed tools |
| `TOOLRECALL_MCP_MULTIPLEX_TRANSPARENT_CACHE` | `true` | MCP multiplexer | Enable/disable transparent caching |

### 8.3 Proxy Usage Logging

The forward proxy logs every request to `~/.toolrecall/proxy_usage.csv`:

| Field | Source | Example |
|-------|--------|---------|
| `cache_status` | HIT / MISS / STREAM | HIT |
| `target_host` | Upstream API hostname | api.openai.com |
| `prompt_tokens` | Actual or estimated | 523 |
| `completion_tokens` | From provider usage | 412 |
| `cache_read_tokens` | Provider prefix-cache read | 128 |
| `cache_write_tokens` | Provider prefix-cache write | 0 |

### 8.4 Auth-based Proxy Routing

When `Host` is localhost (SDK redirect), the proxy determines the real upstream:

| Method | Priority | How it works |
|--------|----------|-------------|
| **X-Target-Host header** | 1 (highest) | Explicit override for SDK usage |
| **Authorization header prefix** | 2 | `sk-or-` -> OpenRouter, `sk-ant-` -> Anthropic, `xai-` -> xAI |
| **Path prefix** | 3 | `/v1/chat/completions` -> api.openai.com |
| **Host header** | 4 (lowest) | Direct when not localhost |

## Reference

### A. Cache Invalidation Rules

| Cache Type | Invalidation | How it works |
|------------|-------------|--------------|
| **File cache** | **mtime-based** (automatic) | `os.path.getmtime()` checked on every `cached_read()`. File modified -> next read fetches fresh from disk. Per-path trust windows via `[cache.file_ttls]` (opt-in). |
| **Terminal cache** | **TTL-based** | Only cached for static commands (hostname, whoami, pwd...). Default TTL 300s. Optional stale-while-revalidate + adaptive TTL (hit-streak stretch) — see [CONFIG_REFERENCE](CONFIG_REFERENCE.md). |
| **MCP cache** | **TTL-based** | External MCP server responses. Configurable per server. Default 60s. Optional SWR via `cached_mcp()` refetch. |
| **Browser cache** | **TTL-based** | Browser page snapshots. Default TTL 300s. |
| **Skill cache** | **Content-based** | Skill files cached by name. Invalidated on disk change. |
| **API cache** | **Request-body hash** | Forward proxy responses. Same body -> same response. Optional serve-stale-only SWR (LLM completions are never auto-replayed). |
| **Write invalidation** | **Explicit** | Every `cached_write()` / `cached_patch()` deletes stale cache entries. |

### B. Full Cache Coverage

| Mechanism | What gets cached | Invalidation | Token saving |
|-----------|----------------|-------------|-----------|
| **File cache** | First disk read per file | `mtime` changes | Smaller context -> provider prefix-cache discounts |
| **Terminal cache** | Static commands (hostname, whoami...) | TTL-based (300s) | Same output never re-sent to LLM |
| **MCP cache** | External MCP server responses | TTL-based (60s default) | Repeated results served from local cache |
| **Browser cache** | Browser page snapshots | TTL-based (300s) | Same page never re-scraped |
| **Skill cache** | Skill files from disk | Content-based | Loaded once, reused across sessions |
| **Script/Code cache** | `cached_run`, `cached_exec` output | `ttl=0` disables caching | Same as file cache |
| **API cache** | Full API responses | Body hash | **Zero tokens consumed** on hit |
| **Forward proxy** | Upstream API replies | Body hash + method routing | Zero provider tokens on hit |
| **Context Tracker** | Dirty/clean file state | SQLite `tracker_state` (TTL `persist_ttl`) | ~90% reduction -- drop clean files |

### C. Cache API Reference

**Script & Code Cache:**
```python
from toolrecall import cached_run, cached_exec
result = cached_run("/path/to/script.sh", args="--flag value", ttl=300)
result["output"], result["exit_code"], result["cached"]
result = cached_exec("print('hello')", ttl=60)
```

**Browser Cache:**
```python
from toolrecall import cached_browser_check, cached_browser_store
result = cached_browser_check("browser:page:https_example_com:snapshot")
cached_browser_store("browser:page:https_example_com:snapshot", content)
```

**Skill Cache:**
```python
from toolrecall import cached_skill
skill = cached_skill("my-skill", skill_dirs=["~/.hermes/skills"])
```

**Context Tracker:**
```python
from toolrecall.client import (
    context_set_checkpoint, context_get_dirty,
    context_get_hint, context_get_stats, context_reset,
)
cp = context_set_checkpoint("start")
result = context_get_dirty()  # returns {dirty: [...], clean: [...], ctx_dropped_tokens: N}
hint = context_get_hint()
stats = context_get_stats()
context_reset()
```

See [Context Tracker](CONTEXT_TRACKER.md) for the full workflow.

### D. Key Files

| File | Role |
|------|------|
| `toolrecall/shim.py` | OS-level patch module (patches `builtins.open`) |
| `toolrecall/tr_shim.pth` | `.pth` file auto-imported by site-packages |
| `toolrecall/engine/` | Layer-1 local caching engine (`db.py`, `lru.py`, `ttl.py`, `pipeline.py`, `gc.py`) |
| `toolrecall/caching/` | Layer-2 domain caching facades (`files.py`, `terminal.py`, `mcp.py`, `api.py`, `browser.py`, `work_ledger.py`) |
| `toolrecall/telemetry/` | Cache hit/miss accounting, agent stats, stat banking (`stats.py`) |
| `toolrecall/cache.py` | Backwards-compatible facade re-exporting `engine/`, `telemetry/`, and `caching/` |
| `toolrecall/client.py` | Python client (MCP bridge + direct imports) |
| `toolrecall/context_tracker.py` | Context Tracker (dirty/clean file state + ctx_dropped_tokens) |
| `toolrecall/daemon.py` | Daemon core + IPC dispatch |
| `toolrecall/daemon_handlers/` | Domain-grouped RPC handler mixins (`admin.py`, `cache.py`, `context.py`, `mcp.py`) |
| `toolrecall/runtime.py` | `RuntimeContext` dependency container for daemon services |
| `toolrecall/security/gate.py` | `SecurityGate` — injection scan (cognitive + AST), read-path/terminal/MCP policy checks |
| `toolrecall/mcp/multiplexer.py` | `MCPClientSession` + `MCPMultiplexer` — persistent stdio MCP pool |
| `toolrecall/proxy/` | Forward proxy (`server.py`, `canon.py`, `prefix.py`, `usage.py`, `attribution.py`, `dedup_policy.py`, `working_set_policy.py`, `debug.py`) |
| `toolrecall/working_set.py` | Working Set eviction engine used by the forward proxy |
| `toolrecall/cli/` | Modular CLI subcommands (`setup.py`, `daemon.py`, `stats.py`, `docs.py`, `shim.py`, `doctor.py`) |
| `toolrecall/config/` | Modular configuration (`defaults.py`, `storage.py`, `network.py`, `mcp.py`, `runtime.py`, `views.py`) |
| `toolrecall/extras/` | Optional bundled MCP servers, TUI, venv helper, and updater (aliased at `toolrecall/<name>.py`) |
| `toolrecall/mcp_bridge.py` | MCP stdio bridge (JSON-RPC to UDS) |
| `toolrecall/path_utils.py` | Shared path allowlist validation (daemon + client) |
| `toolrecall/storage/` | Storage backend layer (sqlite, libsql, libsql-sync) |
| `toolrecall/transport.py` | UDS transport client/server |
| `toolrecall/adapters/` | Framework adapters and agent hooks/auditors (see §4.0) |

### E. FAQ

1. **Who manages the Daemon?** Managed via user systemd (`systemctl --user`).
2. **Fallback if daemon dies?** Yes, `cached_read` falls back to direct SQLite, implemented in `client.py`.
3. **UDS Path?** `XDG_RUNTIME_DIR` (e.g., `/run/user/1000/toolrecall.sock`).
4. **Auth?** UDS has only Filesystem-Permissions (`chmod 700`). Enough for single-user dev machines.
5. **Multiuser?** Two users need separate sockets — `XDG_RUNTIME_DIR` inherently isolates users.
