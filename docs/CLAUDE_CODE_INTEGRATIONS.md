# Claude Code Integrations

What ToolRecall does for **Claude Code**, what it measurably saves, and what it
does not. Every number below comes from live Claude Code runs or from replaying
real local transcripts; methodology and raw figures are in
[bench/results/CLAUDE_CODE_INTEGRATIONS_REPORT.md](../bench/results/CLAUDE_CODE_INTEGRATIONS_REPORT.md).

> **Verdict.** ToolRecall helps **Claude Code** mainly in one situation clearly (repeat headless runs) and one opt-in headroom situation (marathon sessions):
> 1. **Repeat headless runs of the same task** (CI re-runs, eval/benchmark iteration, agent regression tests): forward-proxy replay serves repeated calls from cache at $0 (**−45%** after 2 runs, **−72%** after 4 on SWE-bench Sonnet; first run no saving).
> 2. **Opt-in context headroom on marathon sessions (`working_set_anthropic = true`):** Because Claude Code uses `ttl: "1h"` prompt caching (`20:1` write:read at API list rates; `~40:1` under Claude CLI quota accounting) and already dedups unchanged reads natively, proxy **Working Set eviction is OFF by default for Anthropic/Claude** (`TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC=0`). Opting in cuts peak context (**−30.1%** on 40 SWE-bench issues; **−21.9%** on 4-task DeepSWE) and prompt tokens (**−21.3%** / **−21.4%**). Treat it as headroom, not a saving: cost is roughly neutral to worse (**−7.6%** 5m / **−4.1%** 1h API cost but **`+4.5%`** CLI 1h cost on 40 issues at the `30k` trigger; **`+7.9%`** 5m / **`+10.4%`** 1h API and **`+13.0%`** CLI cost on 4 DeepSWE tasks at the shipped `60k` `ttl: "1h"` default). Every figure is one run per arm. *(Sign convention: negative `%` = cheaper / fewer tokens; positive `%` = costlier / more tokens.)*
>
> For **short one-off or interactive sessions** (`< 30k` tokens 5m / `< 60k` 1h), Working Set does not fire even when enabled and token savings are ~0%: Claude Code already stubs unchanged re-reads, and repeated identical tool output rarely occurs in real sessions (0 of 3,015 tool results in 193 local sessions).
>
> **Scope note on Claude Desktop:** This document applies to the **Claude Code CLI** (`claude` in terminal). For Anthropic's **Claude Desktop** GUI app, see [AGENT_COMPATIBILITY.md](AGENT_COMPATIBILITY.md#claude-code-cli-vs-claude-desktop-gui-app) — Claude Desktop connects as an MCP client for server multiplexing, but cannot use the forward proxy or CLI hooks because it routes traffic internally without proxy base URL support.

### Quick Decision Matrix: Should you use ToolRecall with Claude Code CLI?

| Your Claude Code Setup & Workflow | ToolRecall Value | Why |
|-----------------------------------|:----------------:|-----|
| **Short / Medium Interactive Chat (solo)** | ❌ **Skip for token savings** | Working Set is **OFF by default** for Anthropic/Claude; Claude Code's native prompt cache and `file_unchanged` stubs already handle short/medium runs. |
| **Marathon Interactive / Continuous Sessions** (`ANTHROPIC_BASE_URL` + `working_set_anthropic = true`) | ⚠️ **Opt-in headroom (`−30%` peak; cost neutral to worse)** | Shrinks peak context `−30.1%` and prompt tokens `−21.3%` (`36/40` vs `35/40` pass, n=1). API cost moved `−7.6%` (5m) / `−4.1%` (1h) on 40 issues while `ttl: "1h"` CLI cost `+4.5%`; at the `60k` default on 4 DeepSWE tasks, cost rose `+8%` to `+13%`. Effect on native auto-compaction not measured. |
| **Headless CI / Batch Evals / Nightly Loops** (`claude -p`) | 🟢 **High (−45% to −96% cost)** | Forward-proxy stream replay caches identical requests and answers repeats with zero LLM API cost. |
| **Multiple Sessions with Local STDIO MCPs** (Postgres, Git, Playwright) | 🟢 **High (−70% RAM)** | MCP multiplexer pools local daemon subprocesses across all open terminal windows instead of spawning copies. |
| **Multi-Agent Fleets** (Claude Code alongside Hermes, Antigravity, Cline) | 🟢 **High** | Unified host-wide rate limits, FTS5 skills indexing, and centralized `toolrecall top` token telemetry. |

---

## 1. The Claude Code contract

1. **The transcript is append-only.** External tools cannot drop or rewrite earlier
   turns of a Claude Code session.
2. **Prompt caching is prefix-exact.** Changing an earlier block invalidates the
   provider cache and re-bills the history as a cache write (1.25×).
3. **Claude Code already handles redundant reads.** An unchanged re-`Read` returns a
   short `file_unchanged` stub, and an `Edit` to a file changed since it was read is
   rejected with "File has been modified since read" — a stale edit is never applied.

> [!WARNING]
> Routing Claude Code's file reads through ToolRecall's MCP cached-read tools
> (`cached_read`) measured a **2.4× cost increase** and a 3.1× slowdown (see
> [AGENT_COMPATIBILITY.md](AGENT_COMPATIBILITY.md#claude-code)). ToolRecall must never
> replace native file tools in Claude Code; `toolrecall setup` therefore registers
> Claude Code as multiplexer-only.

---

## 2. Repeated headless runs — forward-proxy replay (the saving)

Claude Code streams every request. With the `claude-code` canonicalization profile
the proxy keys requests without per-run identifiers (session metadata, test-runner
durations) and stores each completed stream; an identical later request is replayed
from cache and never reaches the provider.

```bash
toolrecall hook claude ci-env > tr-ci.sh   # proxy URL, profile header, PYTHONHASHSEED=0, pinned MCP
source tr-ci.sh
claude -p "<task>" "${TR_CLAUDE_FLAGS[@]}"
```

Replay holds only while the requests stay identical:

- **Same commit.** Claude Code sends recent commits and git status with the first
  request; a new commit changes call 1 and nothing replays.
- **Deterministic tool output.** The first output that differs (an `ls -l` mtime, a
  random port, unordered set printing) ends replay for the rest of the session.
- **Not for evals that sample the model:** a replayed call returns the earlier answer.
- **Handled by the profile:** Claude Code's `Bash` tool schema varies per session
  (background-timeout default 600000 vs 1800000 ms) and parallel tool results arrive in
  completion order; the `claude-code` profile keys both order- and variant-independently.
- **A replayed rerun returns the cached run's outcome**, right or wrong: it is a cheap
  repeat, not a new attempt.

**Why did replay stop?** Start the proxy with `TOOLRECALL_KEY_TRACE_DIR=<dir>` and run
`toolrecall keytrace <dir>`. For each miss it prints the first differing field against
the closest earlier request, e.g.:

```
#10   MISS msgs=4    first difference at .messages[3].content[0].content
        earlier: … 4096 Jan  1 10:00 .\ndrwxr-xr-x 3 …
        now:     … 4096 Jan  1 10:01 .\ndrwxr-xr-x 3 …
```

The trace holds prompts and tool output: it is local, opt-in and never changes keys.

> **Correction.** Stream caching for Anthropic (Claude Code) traffic only works since
> the `message_stop` fix: the stream tee used to accept only OpenAI-style `[DONE]`
> streams and discarded every Claude Code stream. The earlier replay results in
> [bench/claude_code_replay/RESULTS.md](../bench/claude_code_replay/RESULTS.md) were
> served from non-streaming fallback retries, not from the stream cache.

---

## 2b. Marathon sessions — opt-in proxy Working Set eviction (default OFF for Anthropic)

Even when interactive turns never repeat byte-for-byte, long Claude Code sessions
accumulate old completed bash/search outputs and superseded file reads that stay pinned
in every turn's prompt. While forward-proxy **Working Set eviction** is default ON for
OpenAI/OpenRouter agents, it is **OFF by default for Anthropic/Claude** because Claude
Code's `ttl: "1h"` cache writes cost `20:1` vs reads at API list rates (`~40:1` in Claude
CLI quota accounting), making cost savings sensitive to remaining session length. Opt in
explicitly when you want reversible context headroom (a smaller peak prompt). Whether
this postpones Claude Code's own auto-compaction has not been measured:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com
export TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC=1   # or [forward_proxy] working_set_anthropic = true in toolrecall.toml
claude
# Disable per request via X-ToolRecall-No-Working-Set: 1.
```

Keep that export **per-shell**: an `ANTHROPIC_BASE_URL` override in
`~/.claude/settings.json` is *global* and silently disables `claude remote-control`,
which refuses any base URL other than `api.anthropic.com` and exits at once. For
Remote Control, pass `--settings` **after** the verb — `toolrecall hook claude
rc-settings --out <file>` writes the overlay — and keep hooks/MCP, because
`--settings` merges rather than replaces. Sessions spawned that way use the
official endpoint, so they are not cache-replayed; the bridge is Anthropic-mediated.

- **TTL-aware triggers (`30k` for 5m vs `60k` for `ttl: "1h"`):**
  - Standard Anthropic `5m` TTL uses `trigger=30,000`, `target=10,000`, `min_batch=15,000`.
  - When `ttl: "1h"` blocks are detected (Claude Code's prompt-cache mode), opted-in defaults
    step up to **`trigger=60,000`, `target=20,000`, `min_batch=25,000`**.
    *Why:* Waiting until `60k` resident (~`115k–130k` real prompt tokens) leaves short and
    medium sessions untouched and fires larger, higher-leverage cuts on marathon runs.
    *Evidence:* the `60k` tier was derived from the `30k` run below; its only direct
    measurement is the 4-task DeepSWE run (n=1), where it cost more on every pricing basis.
- **4-slot pinned breakpoint & concurrent interactive tabs:** Anthropic caps
  `cache_control` at 4 slots, and Claude Code puts redundant breakpoints near the
  tail (`messages[-2]`). The proxy relocates that redundant slot to pin the boundary
  just before the current cut (`pin_anthropic_breakpoint=true`) and isolates each
  conversation's pin key under `__ws_pin__:` in `working_set_state.json`, so parallel
  interactive Claude tabs stay independent and Wave 2+ reuses the prior wave's cache
  instead of falling back to system+tools.
- **Reversible eviction & automatic disk pruning:** Evicts bulky `tool_result` outputs
  (`>= 384` chars) and superseded file reads while keeping recent turns (`protect_last=6`),
  paths/tool names, assistant `tool_use` inputs (opt-in via `"evict_tool_inputs": true`),
  and `thinking` blocks + signatures intact. Archived blobs under `~/.toolrecall/ws_evicted/`
  auto-prune past `7` days / `50 MB` / `2,000` files.
- **Measured benchmarks (opt-in active):**
  - **40-issue continuous Sonnet sprint** (at `30k` trigger, one run per arm, [BENCHMARK_SWEBENCH_SPRINT.md §8](BENCHMARK.md#8-40-issue-continuous-swe-bench-benchmark--claude-code-sonnet-v2-pinned-breakpoints--tool_use-eviction)):
    **−30.1% peak context** (`131,367` vs `187,973`), **−21.3% total prompt tokens**
    (`15.31M` vs `19.45M`), **−7.6%** cost at standard `5m` API rates (`$6.89` vs `$7.45`),
    **−4.1%** cost at standard `1h` API rates (`$7.54` vs `$7.86`), **`36/40`** pass vs `35/40`,
    and **`0` re-opens**. Under Claude CLI's `40:1` 1h accounting, `+16` extra turns put CLI
    `cost_usd` at **`+4.5%`** (`$3.46` vs `$3.31`).
  - **4-task continuous DeepSWE (`60k` `ttl: "1h"`):** **`2/4` vs `2/4`** pass, **−21.4%**
    prompt tokens (`3.32M` vs `4.23M`), **−21.9%** peak context (`118.3k` vs `151.6k`),
    **`0` re-opens**, with **`+13.0%`** CLI cost (`$1.92` vs `$1.70`; also **`+7.9%`** 5m and
    **`+10.4%`** 1h at API list rates, one run per arm) because Wave 1 fired
    late in the session (`+8` turns total; Task 4 post-wave reads fell `−49.0%` per turn). See
    [FORWARD_PROXY.md](FORWARD_PROXY.md#working-set-eviction).

---

## 3. Where interactive-session tokens go — `toolrecall audit claude-code`

```bash
toolrecall audit claude-code --days 30
```

Read-only report from `~/.claude/projects/*/*.jsonl`: the exact fixed starting context
per session (system prompt, tool definitions, instruction files, skill/MCP/agent
listings), its share of list-price-weighted cost, and the parts you control ranked by
cost share. On the reference machine (25 sessions, 2,428 calls) the starting context
was 13.7% of cost; the controllable parts (skill listing, instruction files, MCP
instructions) were ~2.3%, and each 1,000 always-loaded tokens cost ~0.3%. The audit
shows what trimming would buy before anyone spends effort on it.

---

## 4. Hook adapter (`toolrecall.adapters.claude_code`)

```bash
toolrecall hook claude print-config   # settings.json snippet
```

### Staleness alert (`PostToolUse`)

Records each file Claude reads or edits. After a `Bash` call it checks those files
and, if a shell command changed one on disk, adds `additionalContext` telling Claude
to re-read it. The agent's own `Edit`/`Write` never counts as drift. The daemon's
global stale list (shared across agents) is merged only with
`TOOLRECALL_CC_DAEMON_STALE=1`.

Measured (Haiku, n=6 per arm): when a build step silently rewrites a file Claude has
read, the hook saves the rejected-edit round trip (**−10% cost**, 6 vs 8 turns);
when the prompt already tells Claude to inspect the file, it is neutral (−1.2%, within
noise). It is a small correctness aid, not a general token saver.

### WAF gate (`PreToolUse`, opt-in `TOOLRECALL_CC_WAF=1`)

Denies `Bash`/`Write`/`Edit` calls touching `.env` files or SSH keys and a few
destructive command patterns (`rm -rf /`, `curl … | sh`, fork bomb). Not cost-related;
not benchmarked.

---

## 5. Request-body dedup with output normalization (not recommended for Claude Code)

`[forward_proxy] dedup = true` plus the `claude-code` profile (or
`TOOLRECALL_DEDUP_NORMALIZE=1`) stubs tool outputs that repeat an earlier one apart from
timings, timestamps, temp paths or addresses (keep-first, so cached prefixes stay
stable). The stub keeps the output's own last line.

Measured: on a task built to repeat identical pytest output three times it is
**cost-neutral** (+0.7%, n=6; the model writes more output about the collapsed runs),
and replaying 193 real sessions found **nothing to stub**. Leave it off for Claude Code.

---

## 6. MCP: multiplexer only & auto-indexed FTS5 search

`toolrecall setup` registers Claude Code with `--multiplexer-only`: Claude Code shares
one daemon and process pool across MCP servers without ToolRecall's file tools (avoiding
the 2.4× cost trap).

Under `--multiplexer-only`, ToolRecall exposes `docs_search` and `docs_get_page`:
- During `toolrecall setup`, Claude Code's commands (`~/.claude/commands`, `~/.claude/skills`),
  project instructions (`CLAUDE.md`), and memory are auto-indexed into SQLite FTS5.
- Claude Code can query indexed skills and guidelines in 0.6ms via `docs_search("<query>")`.
- Manual re-index: `toolrecall index-claude` or `toolrecall index --all`.
- **Caveat (not a token saver on coding tasks):** In measured SWE-bench backlog runs
  ([AGENT_COMPATIBILITY.md](AGENT_COMPATIBILITY.md#measured-2026-10-claude-code-ab-on-swe-bench-sonnet-55-headless)),
  adding `docs_search` MCP + instructions increased cost by +20% to +24% (\$0.54 → \$0.65–\$0.67)
  because the extra tool schemas grew peak context (74–88k vs 56–68k tokens) while Claude Code
  still used bash (`sed`/`cat`/`python -c`). Use `--multiplexer-only` when you want pooled
  local stdio MCP servers or skill lookup, not to reduce coding-task spend.
