# Agent Compatibility

Not all agents benefit equally from ToolRecall. This document explains **who wins, who loses, and how to configure each one correctly**.

---

## Decision Table

Pick your agent and integration layer. The table tells you what value to expect and any caveats.

| Agent | MCP Bridge | Forward Proxy | Shim | Value | Notes |
|-------|-----------|---------------|------|-------|-------|
| **Hermes** | ✅ | ✅ (cache + dedup + Working Set) | ✅ | **High** | Optimized for Hermes — stateless, small context = biggest win. Context Tracker emits drop-clean hints, and forward-proxy Working Set eviction (**default ON**, opt out via `working_set = false`) cuts billed cost **−44.5%** (`−50.4%` prompt tokens, `0` vs `3` timeouts on DeepSWE; `−42.6%` per-turn cost after cleanup with 1-turn payback on OpenRouter/DeepSeek). |
| **OpenCode** | ✅ Multiplexer-only (`--multiplexer-only`) | ⚠️ Headless repeats | ❌ N/A (Node.js) | **Selective** | OpenCode uses its own native `read`/`edit`/`bash`/`grep`/`glob` tools, so MCP file caching is skipped (`--multiplexer-only` default). On single-shot coding tasks without third-party stdio MCP servers, `--multiplexer-only` adds ~1.4k schema tokens/turn with no token saving. Value comes from pooling slow third-party stdio MCP servers across sessions and forward-proxy replay on headless/eval repeats. |
| **Cline** | ✅ | ✅ | ❌ N/A (Node.js) | **Selective** | VS Code extension (TypeScript) that keeps its own conversation state. Value comes from the MCP bridge (pooled servers, security gate) and forward-proxy replay on headless repeats; expect ~0% token saving on short interactive sessions. |
| **Aider** | ❌ No MCP support | ✅ | ✅ | **Medium** | Python program; use the forward proxy (`--openai-api-base`) and the shim. Diff-patch based, fewer tool re-reads. |
| **Google ADK** | ✅ | ✅ | ✅ | **High** | Python SDK, no built-in tool caching; shim catches `open()` in tools. |
| **Claude Code (CLI)** | ❌ Not for file cache — use multiplexer + proxy only | ✅ Headless repeats (`claude-code`) + opt-in WS headroom | ❌ | **Selective** | Short/medium sessions (`< 30k` 5m / `< 60k` `ttl: "1h"`): ~0% token saving (Working Set is **default OFF** for Anthropic/Claude; Claude Code already dedups unchanged re-reads). **Marathon sessions (opt-in `working_set_anthropic = true`):** headroom, not cost: peak context `−16.4%` to `−30.1%`, total prompt tokens `−21.3%` (40 issues, n=1: `−4.1%` 1h API / `+4.5%` CLI; `n=3` 3-tier matrix with `evict_tool_inputs=true`: `i20` `+26.3%` CLI, `i40` `−0.5%` CLI / `32.7` vs `35.0/40` pass; `60k` 1h on 4 DeepSWE tasks: `+8%` to `+13%`). **Headless repeats:** proxy replay (`claude-code` profile) replays identical reruns at `$0` (`−45%` / `−72%` cumulative after 2 / 4 runs). File caching via MCP increases cost `2.4×` — `toolrecall setup` registers multiplexer-only. |
| **Claude Desktop (App)** | ✅ Multiplexer only (`claude_desktop_config.json`) | ❌ N/A (no proxy base URL) | ❌ | **Low** | MCP server multiplexing (shares subprocesses to cut RAM) and local skill/doc FTS5 search (`docs_search`) only. Electron app with internal auth does not support proxy routing or CLI lifecycle hooks. Like Claude Code, it is an append-only chat interface — do not route file tools through MCP. |
| **Codex CLI** | ⚠️ Multiplex only (static tools) | ✅ | ❌ N/A (Node.js) | **Selective** | MCP bridge for static tool multiplexing only; skip file caching. |
| **Cursor** | ✅ Multiplexer only (`~/.cursor/mcp.json`) | ✅ | ⚠️ Safe but redundant | **Low** | Cursor manages context natively. `toolrecall setup` configures `~/.cursor/mcp.json` with `--multiplexer-only` to pool MCP servers host-wide, plus :8569 for proxy dedup. |
| **Warp** | ❌ N/A | ✅ via the warp adapter ([Warp](#warp) section below) | ❌ N/A (Rust) | **Selective** | Strong for platform workloads (agent fleets, Factories replay, cross-model evals); skip the file cache — Warp manages its own context. Requires a public HTTPS endpoint (Warp's backend calls your endpoint; localhost is rejected). |
| **Antigravity** | ✅ Multiplexer-only (`--multiplexer-only`) + Hooks + Replay + FTS | ❌ N/A interactive (Google-hosted); ✅ headless/eval | ⚠️ SDK only, opt-in | **Selective** | Configured with `--multiplexer-only` by default to pool MCP servers and provide 0.6ms skills search without file cache schema bloat (avoiding 2.4× cost trap). Lifecycle hooks (`toolrecall hook antigravity` / `.agents/hooks.json`) provide WAF security gate, disk drift detection, and context staleness alerts. SDK tools are plain callables → `@cached_tool` with subagent pooling (`tag_agent_role`) and Recall Tier pointers (`@recall_pointer`). Forward proxy `antigravity` canonical profile normalizes volatile metadata and sorts parallel tool results across OpenAI and Gemini wire formats for $0 headless reruns. Diagnostic audit (`toolrecall audit antigravity`) and environment doctor (`toolrecall doctor antigravity`). |

---

## Hermes (Nous Research) — ✅ Best-in-class

ToolRecall is **built for Hermes** — the tools `read_file`, `terminal`, `mcp_call` are available directly (native MCP names). The internal daemon commands are `cached_read`, `cached_terminal`, etc. — both names work in the MCP bridge.

**Why it works:**
- Hermes is a stateless agent with limited context budget
- Repeated file reads and terminal calls inflate prompt size fast
- Context Tracker provides per-turn hints for which files to drop
- Compaction signal: Hermes calls `context_compacted` from its compression boundary, so the MCP bridge never serves a dangling `"File unchanged; see earlier read"` stub after a summary. This is the harness-side half of the contract — the daemon/bridge stay agent-agnostic (see [CONTEXT_TRACKER.md](CONTEXT_TRACKER.md))
- **Forward-proxy Working Set (default ON, no plugin needed):** Active automatically whenever traffic routes through `:8569` (opt out via `[forward_proxy] working_set = false`, `TOOLRECALL_FORWARD_WORKING_SET=0`, or `X-ToolRecall-No-Working-Set: 1`). Batch-evicts old completed tool outputs and superseded reads once resident context reaches OpenAI/OpenRouter's `60k` trigger (`20k` target, `25k` min batch; `evict_tool_inputs` stays opt-in via `working_set.json` so models never imitate evicted input stubs), and auto-prunes archived blobs past `7` days / `50 MB`. Across 4 continuous DeepSWE tasks, it cut billed cost **−44.5%**, prompt tokens **−50.4%**, peak context **−50.8%**, and wall time **−30.8%** (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts); in an 8-issue live OpenRouter verification, post-eviction per-turn cost dropped **−42.6%** on the very next turn (`82.8k → 42.7k`, 1-turn cache-rewrite payback) — see [BENCHMARK_SWEBENCH_SPRINT.md §9–10](BENCHMARK.md#9-8-issue-unified-forward-proxy-verification--hermes-deepseek-v41-flash).

**Config:**
```bash
pipx install toolrecall && toolrecall setup
# or: uv tool install toolrecall && toolrecall setup
# Tools available natively in Hermes — no extra config needed.
```

> **⚠️  Shim venv:** If you used `pipx` or `uv tool install`, `toolrecall setup` auto-detects
> the Hermes venv and installs the `.pth` shim there. If this fails, or you skipped `setup`,
> run manually:
> ```bash
> toolrecall shim --install --venv ~/.hermes/hermes-agent/venv
> ```

---

## OpenCode — ⚠️ Selective

OpenCode is a Node.js agent (the Python shim doesn't apply) with its own built-in `read`, `edit`, `bash`, `grep`, and `glob` tools. Because it prefers those native tools and manages its own edits, **do not expect token savings on single-shot coding tasks**:

- On a clean coding task without third-party MCP servers, `--multiplexer-only` adds ~1.4k schema tokens per turn (`mcp_call`, `mcp_list_servers`, `docs_search`, `docs_get_page`) with no token reduction.
- **Where it helps:**
  - **MCP multiplexing:** OpenCode has no built-in MCP daemon pool — ToolRecall keeps third-party stdio MCP servers (GitHub, Postgres, etc.) persistent across sessions.
  - **Forward proxy (`:8569`):** HTTP-level request caching/replay on repeated headless or eval runs.

`toolrecall setup` configures `~/.config/opencode/opencode.jsonc` with `--multiplexer-only` by default:
```jsonc
// ~/.config/opencode/opencode.jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "toolrecall": {
      "type": "local",
      "command": ["toolrecall", "mcp", "--multiplexer-only"],
      "enabled": true
    }
  }
}
```

`toolrecall setup` writes this automatically.

---

## Cline — ⚠️ Selective

Cline is a VS Code extension written in TypeScript. The `.pth` shim only patches
`open()` in Python processes, so it does nothing for Cline itself. Cline keeps its own
conversation state, so the Context Tracker's drop hints don't apply either. The MCP
bridge and the forward proxy work.

**Config:** `toolrecall setup` writes the MCP entry automatically — to
`~/.config/Code/User/globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json`
when the VS Code extension is installed, otherwise to `~/.config/cline/mcp_settings.json`:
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


---

## Aider — ✅ Medium value

Aider's architecture is diff-patch based: it reads files, produces diffs, applies them. Fewer repeated tool calls than agents that iterate via tool loops.

Aider has no MCP support, so the MCP bridge does not apply. Two paths work:

**Forward proxy** — for OpenAI-compatible models, point Aider at the proxy:

```bash
aider --openai-api-base http://localhost:8569/v1    # or AIDER_OPENAI_API_BASE
```

Identical requests replay from the cache (useful for scripted reruns), and long
sessions get Working Set eviction. Aider's options have no Anthropic base-URL
setting.

**Shim** — Aider is a Python program, so the `.pth` shim caches its `open()`
file reads when installed into Aider's venv:

```bash
toolrecall shim --install --venv <aider's venv>    # e.g. ~/.local/share/pipx/venvs/aider-chat
```

Worth it for projects with large files read repeatedly.

---

## Google ADK — ✅ High value

Google's Agent Development Kit (ADK) is a Python framework with no built-in tool-output caching. Every tool call runs through `run_async()` fresh — even repeated reads of the same file.

**Why it works:**
- ADK tools are plain Python functions, so the `.pth` shim transparently caches `open()` reads inside them (subprocesses run natively).
- The MCP Bridge gives ADK access to shared, persistent MCP server subprocesses (time, fetch, GitHub, etc.).
- For deepest integration, wrap tools with `cached_read`, `cached_write`, etc.

**Config:**
```bash
pipx install toolrecall && toolrecall setup
# No per-agent config needed for the shim.
```

For detailed ADK-specific patterns, see [ToolRecall + Google ADK](google-adk.md).

---

<a id="claude-code"></a>

## Claude Code — ⚠️ Default OFF for Working Set; headless repeats & opt-in headroom pay off

> [!NOTE]
> **Who benefits?** If you use Claude Code for **short or medium interactive terminal chats (`< 30k` 5m / `< 60k` 1h)**, skip Working Set — it is **OFF by default for Anthropic/Claude** (`working_set_anthropic = false`) because Claude already has native prompt prefix caching and `file_unchanged` stubs, and `ttl: "1h"` cache writes cost `20:1` (`40:1` CLI). ToolRecall pays off for Claude Code on **repeat headless runs of the same task on unchanged code** (`claude -p`: identical rerun replays at $0, −45% / −72% cumulative after 2 / 4 runs), **local STDIO MCP pooling** (one shared process per server across sessions), **multi-agent environments**, and (when you opt in with `working_set_anthropic = true` for reversible headroom on marathon sessions) **−16.4% to −30.1% peak context** (`−21.3%` prompt tokens over 40 issues, n=1: `−4.1%` 1h API / `+4.5%` CLI; in an `n=3` 3-tier matrix with `evict_tool_inputs=true`, `i20` cut peak `−20.5%` at `+26.3%` CLI and `i40` cut peak `−16.4%` at `−0.5%` CLI / `32.7` vs `35.0/40` pass; and `+8%` to `+13%` at the `60k` 1h default on 4 DeepSWE tasks). Run `toolrecall doctor claude` to check your setup.

| Feature | Verdict | Evidence |
|---------|---------|----------|
| **Forward Proxy Working Set** (`[forward_proxy] working_set_anthropic = true`, **opt-in; default OFF**) | ⚠️ Opt-in headroom on marathon sessions via `ANTHROPIC_BASE_URL` | Measured on 40-issue continuous Sonnet sprint (at `30k`, n=1): **`−30.1%`** peak context (`131.4k` vs `188.0k`), **`−21.3%`** total prompt tokens (`15.31M` vs `19.45M`), **`−7.6%`** (5m) / **`−4.1%`** (1h) standard API cost (`+4.5%` CLI `40:1` 1h cost; `36/40` vs `35/40`, `0` re-opens). In an **`n=3` 3-tier matrix** (`i5`/`i20`/`i40` at `30k`, `evict_tool_inputs=true`): `i20` cut peak `−20.5%` at **`+26.3%`** CLI (`+11.7%` 1h API), `i40` cut peak `−16.4%` at **`−0.5%`** CLI (`−5.7%` 1h API, pass `32.7` vs `35.0/40`, `0` page-ins). On 4-task DeepSWE (`60k` `1h`, n=1): `−21.4%` prompt tokens, `+7.9%` / `+10.4%` API and `+13.0%` CLI cost. Left OFF by default for Anthropic — [Benchmarks §8 & §13](BENCHMARK.md#13-claude-code-sonnet-3-tier--3-rep-working-set-matrix-i5-i20-i40) |
| **Forward Proxy replay** | ✅ Headless repeats only — needs the `claude-code` profile | Identical warm reruns **−96%** vs cold (short task, n=8, 7/8 fully replayed). Real SWE-bench tasks (Sonnet): every identical rerun replayed fully (3–21 turns, $0); cumulative −45% after 2 runs, −72% after 4 (n=20/arm); one-off runs save nothing. When replay is partial (a non-deterministic tool output forks the run), that rerun still saved −77% (42/48 calls replayed) — a floor for broken replays, not a per-rerun average. Requires the Anthropic stream-cache fix (`message_stop`); see the correction under [Measured](#measured-where-toolrecall-can-and-cannot-save). Setup: `toolrecall hook claude ci-env`; misses explained by `toolrecall keytrace` |
| **Request-body dedup** (proxy, with `normalize_output`) | ⚠️ Cost-neutral — nothing to stub on real workloads | 0 stubs in 3,015 tool results from 193 local sessions; +0.7% (noise) on a task built to repeat pytest output |
| **Staleness hook** (`PostToolUse`, `toolrecall hook claude`) | ⚠️ Small correctness aid | −10% cost when a build step silently rewrites a read file (saves the rejected-edit round trip); neutral otherwise (n=6/arm) |
| **Read gate / unchanged re-read stub** | ❌ Redundant | Claude Code returns a native `file_unchanged` result for unchanged re-reads |
| **MCP Multiplexer** | ✅ Verified — shares subprocesses across sessions | Works as documented |
| **File/terminal cache via MCP** | ❌ Tested: **2.4× cost increase** | Numbers and methodology in "The Numbers" and "Root causes" below |
| **Context tracker** | ❌ No benefit — but now silent by default (see below) | Same report; opt-in mechanism in `c66b16c` |

### The Numbers

A controlled A/B test (Claude Code Sonnet 5, edit-heavy task, n=2 per arm, adoption forced) showed:

| Metric | Native | With TR file cache | Δ |
|--------|-------:|-------------------|---:|
| Turns | 32 | 56 | **1.8×** |
| Cost (USD) | $0.57 | $1.34 | **2.4×** |
| Wall time | 61 s | 187 s | **3.1×** |

Cost is **real billed API usage** (`total_cost_usd` from each run's Claude API JSON; means of 2 runs/arm: A=$0.644/$0.490, B=$1.122/$1.555). n=2 per arm, one model (Sonnet 5), one edit-heavy task, adoption forced — adequate for a directional 2.4× result, not for effect-size precision.

> **Scope note — this is a different result from the prefix-caching benchmark.** The 2.4× is about *ToolRecall's file cache being routed through MCP as tools inside Claude Code*, an append-only harness that can't drop context. The provider-prefix-caching finding is an *API-layer* result on stateless agents where the Context Tracker can drop clean files — there, provider prefix caching is orthogonal and complements TR. One does not contradict the other; they describe different cache layers for different harnesses.

**Root causes:**
1. **`patch` has no `replace_all`** — a 29-site rename became 58 sequential single-occurrence patch calls vs. a few native `replace_all` edits. Each extra turn re-bills the full growing context under Anthropic prompt caching.
2. **Edits fight the cache** — every `patch` invalidates the file's entry; verification re-reads mostly missed (21% hit rate).
3. **Stub savings are structurally small** — ~15K tokens avoided vs ~690K extra context tokens billed (~45×).
4. **Native Read is preferred** — when both native `Read` and MCP `cached_read` are available, Claude Code uses native Read exclusively. Forcing it to use MCP tools via `--disallowedTools Read` makes sessions more expensive.

### Why File Caching Doesn't Help Append-Only Harnesses

Claude Code's transcript is **append-only from the model's side**. Every turn appends to the message array — there's no harness-level compaction mechanism exposed to the model. Adding a file cache that returns stubs saves ~15K tokens of file content but adds dozens of MCP tool round-trips plus the full re-billing of prompt-cached context on each extra turn.

This means:
- **The 7.4× endurance figure does NOT transfer.** Context grows unboundedly — same as baseline.
- Adding ToolRecall's MCP file-caching tools means **your sessions cost 2.4× more and run 3.1× slower.**

### Context hints are now silent by default

Since `c66b16c` (per-client context-hint policy + checkpoint opt-in), the
bridge only appends 🧹 drop-clean hints **after the client has called
`context_set_checkpoint` once**. Claude Code never calls the checkpoint
tools, so:

- **No hint text is ever appended** to Claude Code tool results — the old
  default emitted ~60 B + a stale-file block after every non-context call,
  which append-only transcripts re-billed at full token cost. That overhead
  is gone with zero configuration.
- The per-client table (`[mcp.clients."claude-code"] emit_context_hints = false`)
  makes the silence explicit in mixed-agent daemons (e.g. Warp hosting
  Claude Code alongside Hermes), but it is **not required** — the default
  behavior is already silent for any client that never checkpoints.

The tracker still provides **no benefit** to Claude Code: an append-only
harness cannot act on drop-clean instructions, so hints would be inert even
if emitted. The gain here is removal of overhead, not a new capability.

### Why there is no fix from ToolRecall's side (verified against the platform docs)

The tracker's clean/dirty decision engine is sound; the blocker is that no
external surface can act on it in Claude Code:

- **Hooks cannot prune retroactively.** Every Claude Code hook is
  forward-looking or observational: `PreToolUse` can modify a tool *input*,
  `PostToolUse` can only *add* context via `additionalContext` (the wrong
  direction). No hook can remove or rewrite a `tool_result` from an earlier
  turn.
- **API context editing is harness-owned.** Anthropic's `clear_tool_uses_20250919`
  (context-management beta) does clear old tool results server-side — but only
  the API caller (Claude Code itself) can set it, and selection is
  threshold / keep-N (`trigger`, `keep`, `clear_at_least`, `exclude_tools`);
  it deliberately accepts no per-file clean/dirty signal.

So the only layer that can cut the token bill in an append-only harness —
retroactive transcript pruning — belongs to the harness/API and takes no
external input. **If you want this class of savings in Claude Code, turn on
Anthropic's context editing / let Claude Code compact** — that is the native
version of what the tracker provides, and it is the better tool there. The
tracker's value stays in harnesses where the agent prunes its own context
(e.g. Hermes). See also [CONTEXT_STALE.md](CONTEXT_STALE.md) for the
file-level stale signal ToolRecall exposes to harnesses that *can* use it.

### Measured: where ToolRecall can and cannot save

Full numbers and method: [bench/claude_code_replay/RESULTS.md](../bench/claude_code_replay/RESULTS.md).

**Interactive sessions — no saving available.** Across 76 local Claude Code
transcripts (1,307 API calls), 68% of cost was cache reads of the ~100k-token
context and only ~15% came from tool results at all. There were 0 unchanged
re-reads (Claude Code answers those natively with a ~90-char `file_unchanged`
result), 0 identical large Bash outputs, and 1 compaction. The largest fixed
cost is the session baseline (system prompt + tools + instruction files, 30% of
all context tokens; 13.7% of weighted cost per `toolrecall audit claude-code`) —
that is trimmed in your own config, not by a cache.

**Headless repeats — replay works with the `claude-code` profile.** Same task,
8 runs through a hermetic proxy:

| Profile | Calls replayed | Runs fully replayed | Usage vs cold run |
|---|---:|---:|---:|
| `hermes` (generic) | 6 / 24 | 0 / 8 | −24% |
| `claude-code` | 16 / 24 | 4 / 8 | **−62%** |

On real tasks (Sonnet, official hidden-test grading), the saving shrinks with
session length:

| Workload (warm repeats) | Usage saved |
|---|---:|
| Short task, agent only reads and edits (3–4 calls) | −100% |
| Short task, agent runs tests (5–8 calls) | −69% |
| 5-issue backlog in one session (33–38 calls) | **−18%** |

> **Correction (stream cache).** The replay figures in this section were served from
> Claude Code's *non-streaming fallback* retries: the proxy's stream tee only accepted
> OpenAI-style `[DONE]` streams and discarded every Anthropic stream, which ends with
> `message_stop`. After the fix, streamed calls are cached and replayed directly:
> identical warm reruns of a short task cost −96% vs the cold run (n=8, 7 of 8 fully
> replayed, 0 first-call misses; the partial run broke on an `ls -l` minute rollover,
> found with `toolrecall keytrace`). The longer-session figures above have not been
> re-measured on the stream path. Details:
> [bench/results/CLAUDE_CODE_INTEGRATIONS_REPORT.md](../bench/results/CLAUDE_CODE_INTEGRATIONS_REPORT.md).

Every request carries the whole conversation, so the first non-deterministic
tool output (pytest temp-dir numbers, `grep -r` order, Python `set` order) ends
replay for the **rest of the session**. Replay saves the prefix before that point.

Two conditions decide whether replay pays off, both measured: **same commit**
(Claude Code sends the 5 most recent commits with the first message, so any new
commit — even an empty one — gets 0 replay; reruns of that commit replay fully),
and **deterministic tool output** (with `PYTHONHASHSEED=0`, the 5-issue session
went from −18% to −65%; 2 of 3 repeats replayed all 38 calls).

Safety controls for the profile passed (other checkout dir, edited source,
other model → no false replay; 79 replayed calls audited, 0 false matches), and a
same-proxy no-cache baseline gives −61% / −67% on two short django tasks.

Limits, all measured:
- **Replay returns the earlier answer.** Right for CI re-runs on unchanged
  inputs, harness regression tests, demos. Wrong for evals that sample the model
  (pass@k, variance) — replay hides the variance being measured.
- **The first run is always paid in full.** Savings over N runs approach
  1 − 1/N only when every warm run replays completely; quote warm-run figures.
- **Tool-output determinism sets the ceiling.** Any time-dependent byte in a
  tool result (`ls -l` mtimes in a fresh checkout) forks the chain from that call.
- **Pin MCP servers** (`--strict-mcp-config`): claude.ai connector tools load
  asynchronously and change the tool list between runs.
- Claude Code's `total_cost_usd` counts replayed calls as billed; read the
  proxy's `HIT` rows instead.

### What to Use Instead

- **Forward proxy replay for headless repeats** — CI re-runs and regression runs of `claude -p` with the `claude-code` profile (config below). Not for interactive sessions and not for sampling evals.
- **Request-body dedup** — the one cost lever that is compatible with an append-only harness (see below).
- **MCP multiplexer only** — if you run 5+ MCP servers, TR's multiplexer shares one subprocess per server across all sessions. Add TR as the single MCP entry point, but **don't route file tools through it**.
- **Hook-based integrations (WAF, Staleness alerts)** — see [CLAUDE_CODE_INTEGRATIONS.md](CLAUDE_CODE_INTEGRATIONS.md) for the roadmap of five safe integration mechanisms that respect prompt caching.

### Request-body dedup: compatible, but little to stub

Measured on 76 local transcripts: 0 identical large tool outputs, and Claude
Code already stubs unchanged re-reads itself — expect a near-zero saving in
interactive sessions. The mechanism below stays correct for workloads that do
repeat large payloads.

Request-body dedup (`[forward_proxy] dedup`, default **off**) rewrites
duplicate large text blocks *inside the request body* — the same file coming
back as a `tool_result` again — to a short stub, before the provider sees it.
It is compatible with an append-only harness because it never asks the model
or the harness to drop anything retroactively; it only shortens what is sent
*this* turn:

- **Keep-first, stub-later** — within a request, earlier messages are never
  rewritten. Across turns the byte-prefix stays stable only if the duplicate is
  stubbed on its *first* send, so run with `TOOLRECALL_DEDUP_PROTECT_LAST=0`:
  with the default (`2`) a duplicate arriving inside the protected tail goes out
  in full, is cached, and is stubbed one turn later — rewriting already-cached
  bytes and forcing the suffix to be cache-written again (~1.25×) instead of read
  (~0.1×). Keep-first keeps the full copy either way, so nothing is lost
  (`tests/test_dedup_anthropic.py::TestProtectedTailVsCache`).
- **Marker-preserving** — blocks are shallow-copied and only the text leaf is
  replaced, so `cache_control`, `tool_use_id` and every other key survive
  byte-exact. This matters: a gateway that *strips* `cache_control` while
  returning success makes the entire conversation history bill as uncached
  input on every turn. ToolRecall never touches those markers.
- **Tail-protected** — `TOOLRECALL_DEDUP_PROTECT_LAST` (default 2) keeps the
  newest messages full, so the block carrying Claude Code's cache breakpoint
  is never stubbed.

**Honest scope — read before quoting a number.** The mechanism is tested on
the Anthropic wire shape (`/v1/messages` dedup, prefix stability,
`cache_control` preservation in `tests/test_dedup_anthropic.py`). The sibling
chat-completions path is billing-verified at **−32.3% prompt tokens /
−30.0% billed** (SWE-bench Lite × 8 turns, LiteLLM/OpenRouter). The
`/v1/messages` path is now measured on Claude Code and removed nothing — see
"Measured 2026-10" below.

### Measured 2026-10: Claude Code A/B on SWE-bench (Sonnet 5.5, headless)

Headless `claude -p` fixed real SWE-bench Lite issues, graded by the official
FAIL_TO_PASS / PASS_TO_PASS tests. Costs are Claude Code's own
`total_cost_usd` (list-price equivalent; subscription auth).

- **Single issues** (3 pytest issues × 3 runs per arm): native $0.043 vs full
  ToolRecall setup (proxy + dedup, MCP server, context-tracker CLAUDE.md)
  $0.055 per task, bugs fixed 8/9 vs 9/9; sessions of 3–8 turns. Dedup removed
  0 tokens, and Claude Code never called a ToolRecall MCP tool.
- **Backlog sessions** (one resumed session fixes five django/db/migrations
  issues in a row, 34–50 turns, 2 sessions per arm): native $0.54, proxy +
  dedup only $0.54, `docs_search` MCP + CLAUDE.md $0.65, the same with
  built-in search blocked $0.67. Dedup again removed 0 tokens: test output
  differs in its timing line and file reads differ in range. Claude Code called
  `docs_search` 1–6 times per session even when told to and with grep blocked,
  switching to `sed`/`cat`/`python -c` instead; the extra tool schemas and
  instructions grew peak context (74–88k vs 56–68k tokens).

The first run of this A/B also exposed a proxy bug: the streaming passthrough
forwarded `Accept-Encoding`, so Claude Code received gzip bytes it could not
parse and re-sent every turn non-streaming (billed twice, reported once).
Fixed in v0.8.22 — do not point `ANTHROPIC_BASE_URL` at an
older proxy.

### Config (multiplexer + proxy only, no file caching)

```json
// ~/.claude/settings.json — add toolrecall for multiplexing ONLY
{
  "mcpServers": {
    "toolrecall": {
      "command": "toolrecall",
      "args": ["mcp"]
    }
  }
}
```

For headless repeat runs (CI, regression), route Claude Code through the proxy
with the `claude-code` canonicalization profile and pinned MCP servers:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com
export ANTHROPIC_CUSTOM_HEADERS="X-ToolRecall-Canonicalize: claude-code"
claude -p "..." --strict-mcp-config --mcp-config '{"mcpServers":{}}'
```

Without the header, Claude Code's (always streaming) requests are relayed but
never cached.

Claude Code's own endpoint is Anthropic-shaped, so point `ANTHROPIC_BASE_URL`
at the same proxy and opt in to request-body dedup:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com
export TOOLRECALL_FORWARD_DEDUP=1   # or [forward_proxy] dedup = true in toolrecall.toml
```

For an A/B baseline arm, per-request opt-out is the header
`X-ToolRecall-No-Dedup: 1`.

> **Bottom line:** For **short interactive Claude Code sessions** (`< 30k` `5m` / `< 60k` `ttl: "1h"`),
> ToolRecall does not reduce token cost — Claude Code already handles redundant
> reads itself, Working Set is **default OFF** for Anthropic/Claude, and measured
> transcripts had nothing left for dedup to remove. On **marathon sessions** routed
> through `ANTHROPIC_BASE_URL` when you explicitly opt in (`working_set_anthropic = true`
> or `TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC=1`), proxy Working Set uses `60k/20k/25k`
> on `ttl: "1h"` (vs `30k/10k/15k` on `5m`) and cuts peak context **−16.4% to −30.1%** (`−21.3%` prompt
> tokens over 40 issues, n=1; `−13.5%` on `i40` in `n=3`). Cost is neutral to worse: **−7.6%** (5m) / **−4.1%** (1h)
> at Sonnet API rates (`+4.5%` CLI across 40 issues, n=1, `36/40` vs `35/40`, `0` re-opens); in the `n=3` 3-tier matrix
> (`evict_tool_inputs=true`), `+26.3%` CLI on `i20` and `−0.5%` CLI on `i40` (`32.7` vs `35.0/40`); and `+8%` to `+13%` / `−21.4%` prompt tokens on 4-task DeepSWE at `60k`. Otherwise its Claude Code
> value is **headless repeat runs** (forward-proxy replay with the `claude-code` profile:
> −69% on warm repeats of short real tasks that run tests, but only −18% on a 5-issue
> session — savings stop at the first non-deterministic tool output), **MCP
> multiplexing**, and **caching expensive external tools**. File caching through
> MCP has been empirically tested and makes sessions **2.4× more expensive** —
> do not route file tools through ToolRecall with Claude Code. Context hints are
> silent by default (checkpoint opt-in).

### Claude Code (CLI) vs. Claude Desktop (GUI App)

Anthropic provides two distinct client interfaces: the terminal-based **Claude Code CLI** (`claude`) and the desktop GUI app **Claude Desktop** (`Claude.app`). They interact with ToolRecall very differently:

| Dimension | Claude Code (CLI) | Claude Desktop (GUI App) |
|---|---|---|
| **Interface** | Terminal CLI agent for autonomous coding | Desktop chat GUI for human conversation |
| **Layer 3: MCP Multiplexing** | ✅ Yes (`~/.claude.json` / `settings.json`) | ✅ Yes (`claude_desktop_config.json`) |
| **Local Docs / Skill Search** | ✅ Yes (`docs_search` FTS5 in 0.6ms) | ✅ Yes (`docs_search` FTS5 in 0.6ms) |
| **Layer 4: Forward Proxy Replay** | ✅ Yes (`ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com`) | ❌ No (closed Electron networking, direct to api.anthropic.com) |
| **Test Output Deduplication** | ✅ Yes (normalizes pytest durations/tempdirs) | ❌ N/A (no terminal test runner loop) |
| **Lifecycle Hooks (Drift Alerts)** | ✅ Yes (`toolrecall hook claude` / `PostToolUse`) | ❌ No (no hook ecosystem) |
| **File Caching Tools (`cached_read`)** | ❌ **Do NOT use** (causes 2.4× cost increase) | ❌ **Do NOT use** (append-only chat context) |

#### Why Claude Desktop cannot use the Forward Proxy or Hooks:
1. **No Proxy Base-URL Override:** Claude Desktop is a compiled Electron app that connects directly to Anthropic's hosted infrastructure using internal session authentication. Unlike the CLI, it does not respect `ANTHROPIC_BASE_URL` for LLM completions.
2. **Interactive Chat vs. Autonomous Loops:** Claude Desktop is driven by human chat prompts. It does not run multi-turn automated bash/test loops where repeated test tracebacks and background file modifications occur.
3. **No Lifecycle Hook API:** Claude Code 2.1+ exposes native `PreToolUse` and `PostToolUse` event hooks. Claude Desktop provides an MCP client runtime but lacks agent lifecycle hooks.

#### Configuring Claude Desktop with ToolRecall:
To use ToolRecall as a shared MCP multiplexer and local doc search engine in Claude Desktop, register it in:
- **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`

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
This saves host RAM by sharing back-end MCP server subprocesses across desktop sessions and enables fast FTS5 retrieval over indexed documentation.

---

## Codex CLI — ⚠️ Use selectively

Codex CLI is Node.js (shim N/A). The MCP bridge is useful for multiplexing static tool servers.

**Config:** Use the MCP config format Codex CLI expects. ToolRecall acts as a multiplexing endpoint for read-only tools (time, fetch).

**Avoid:** Do not route file reading/editing through ToolRecall — Codex manages its own file state.

---

## Cursor — ⚠️ Low value

Cursor has its own tool-execution plumbing. The shim is safe (Python process) but largely redundant — Cursor manages its own state aggressively.

**Recommended:** Skip file caching for Cursor sessions. The forward proxy adds value (API cost savings), and `toolrecall setup` configures `~/.cursor/mcp.json` automatically with `--multiplexer-only` to pool MCP servers host-wide without redundant file stubs.

---

<a id="warp"></a>

## Warp — ⚠️ Selective — strong for platform workloads

[Warp](https://www.warp.dev/) routes agent inference through its own backend, so ToolRecall integrates via the **custom inference endpoint** surface — not env vars, not the shim (Warp is Rust). The `warp` adapter exposes a small public HTTPS edge that fronts the ToolRecall forward proxy.

**Where it wins (platform layer):**

| Warp capability | Why ToolRecall helps |
|---|---|
| Agent fleets / orchestration | Identical calls across fleet runs are served from cache — $0 repeats, additive to provider prefix caching |
| Factories (self-improvement loops) | Recorded-and-replayed tool/API results make runs deterministic instead of re-crawling a changed web |
| Cross-model evals & routing | Every model arm sees identical tool results — score models, not tool noise. The dedup hook is model-agnostic, so savings survive routing |
| **File cache** | ❌ Skip it — Warp manages its own context (same category as Claude Code/Cursor) |

**Honest limits:** the response cache does not survive model switches (a different model is a different request by definition). Custom inference endpoints don't apply to Warp Cloud Agents. Requests carry your provider API key in-flight through Warp's backend and your edge — the adapter suppresses all access logging.

**Setup:**

```bash
# 1. Start the edge (proxies to the TR forward proxy on 127.0.0.1:8569)
tr-warp-edge --provider api.openai.com --port 8571 --auth-token "$(openssl rand -hex 32)"

# 2. Publish the edge at a public HTTPS URL — Warp's backend must be able to
#    reach it; localhost/private addresses are rejected by Warp.
cloudflared tunnel --url http://127.0.0.1:8571

# 3. Register the public URL in Warp: Settings > inference endpoint,
#    model identifier(s), and your provider API key (stored on-device).
```

> **⚠ Always set `--auth-token` (or `TOOLRECALL_EDGE_TOKEN`) when the edge is
> reachable beyond loopback.** A quick-tunnel URL (`*.trycloudflare.com`) is
> public-by-obscurity, not private: anyone who learns the URL can POST through
> the edge. The token makes the edge reject unauthenticated requests with 401
> before any relay. On loopback only, auth is optional.

Verified locally: identical request twice through edge → proxy → daemon = one upstream call, second response served with `X-ToolRecall-Cache: HIT` (see `tests/test_warp_fullchain.py`).

---

## Antigravity — ⚠️ Selective — multiplexer, hooks, SDK pooling, no interactive LLM path

Google Antigravity (2.0 / IDE / CLI) consumes MCP config externally
(`~/.gemini/config/mcp_config.json` global, `.agents/mcp_config.json`
workspace) — the same integration shape as OpenCode, and unlike ADK the
bridge CAN sit between Antigravity and other MCP servers. `toolrecall setup`
configures `--multiplexer-only` by default, pooling external servers and providing
0.6ms BM25 skills search without adding file tool schema bloat to prompts.

The `google-antigravity` SDK registers custom tools as plain callables, so
[`@cached_tool`](antigravity.md#path-2-antigravity-sdk-decorator--subagent-pooling)
works with subagent role tagging (`tag_agent_role`) and Recall Tier pointer
compression (`@recall_pointer`).

### Antigravity Surface Breakdown: IDE (Desktop) vs. CLI (agy) vs. SDK

| Surface | ToolRecall Value | Why & Recommended Setup |
|---|:---:|---|
| **Antigravity Desktop (IDE Chat)** | ⚠️ **Selective** | No LLM base-URL override. Do not enable MCP file caching. **Use:** MCP Multiplexing (−70% RAM across windows), lifecycle hooks (`.agents/hooks.json`), and 0.6ms local FTS5 skills search (`docs_search`). |
| **Antigravity CLI (`agy` interactive)** | ⚠️ **Selective** | Same Google-hosted inference path as IDE chat. Shares `~/.gemini/config/mcp_config.json`. **Use:** MCP Multiplexer, lifecycle hooks (`toolrecall hook antigravity`), token auditor (`toolrecall audit antigravity`), and `tr` terminal tool wrapper. |
| **Antigravity Headless / Eval Loops** | 🟢 **High** | Uses `export TOOLRECALL_CANONICALIZE_DEFAULT=antigravity` to strip volatile timestamps (`<ADDITIONAL_METADATA>`), session UUIDs, settings changes, and normalize parallel tool results across OpenAI and Gemini wire formats for 100% warm replay in CI. |
| **Antigravity Python SDK (`google-antigravity`)** | 🟢 **High** | Wrap expensive tools with `@antigravity.cached_tool(ttl=300, freshness=True)` and `@antigravity.recall_pointer`. Shared daemon cache pool deduplicates identical calls during subagent handovers. |

**Works:** SDK tool caching (web/GitHub/DB lookups), session replay via the
bridge (`toolrecall replay record`), lifecycle hooks (`toolrecall hook antigravity`
for WAF gate, disk drift detection, and staleness alert injection), FTS over
skills/plugins/artifacts (`toolrecall index-antigravity`), transcript auditing
(`toolrecall audit antigravity`), environment doctor (`toolrecall doctor antigravity`),
and opt-in MCP multiplex response cache (`ttl = 0` on write-tool servers).

**Doesn't:** No forward proxy / API caching for interactive chat — Antigravity has no base-URL
override on its IDE/CLI chat surfaces; inference is Google-hosted by design. (The proxy's
`antigravity` canonical profile applies only to headless eval harnesses and SDK pipelines).
Do NOT enable MCP file caching: Antigravity manages its own context (stateful, edit-heavy)
— the same measured 2.4× cost trap as Claude Code. Use `--multiplexer-only`.

[Full docs →](antigravity.md)

---

## Multi-Agent Workspaces & Fleet Attribution — ✅ Universal

When running multiple agents on the same machine (for example, Hermes in a terminal, Claude Code for edits, and Antigravity in the IDE), all agents can safely share the same running ToolRecall daemon.

**How it works:**
- **Shared Cache:** Cache keys are pure content hashes (`keys.py`), independent of agent identity. When Agent A reads a file or warms an API response, Agent B immediately gets a 100% cache hit.
- **Per-Agent Attribution:** Set `TOOLRECALL_AGENT_ID=<slug>` in each agent's environment before launch. ToolRecall records hits, misses, and token savings in `agent_cache_stats` without splitting cache keys.
- **Monitoring & Auditing:** Run `toolrecall agent ls` or `toolrecall stats --by-agent` to see the exact token savings and hit rates broken down per agent framework.

See [Agent Tracking](AGENT_TRACKING.md) for full setup, schema details, and cross-machine Turso sync.

## Integration Layer Reference

| Layer | What it does | Requires | Best for |
|-------|-------------|----------|----------|
| **MCP Bridge** (`toolrecall mcp`) | Single MCP entry point → daemon → multiplexed servers + caching | MCP-compatible agent | Any agent. The default. |
| **Forward Proxy** (`:8569`) | Caches API responses by body hash | SDK pointed at `http://localhost:8569` | Any agent making API calls. Saves $ in dev loops. |
| **Python Shim** (`.pth` file) | Transparently caches read-mode `open()` (subprocesses run natively) | Python agent, pipx or `toolrecall shim --install` | Python agents without native TR support. Marked experimental. |
| **Go Client** (`tr` binary) | Direct UDS connection to daemon | `go build` in `go-client/` | Shell scripts, CI/CD, non-Python agents, herdr panes. |