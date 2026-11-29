# ToolRecall Framework Adapters

> Drop-in caching for agent frameworks — without modifying the framework itself.

ToolRecall adapters bridge ToolRecall's SQLite-backed cache into popular agent development frameworks. Each adapter is a thin wrapper around `toolrecall.cache`, talks to the daemon over UDS, and handles framework-specific types and lifecycle transparently.

---

## Available Adapters

| Adapter | Tool | LLM | Setup |
|---------|------|-----|-------|
| **Google ADK** | ✅ `@cached_tool` decorator | ✅ Forward proxy (auto) | `pip install toolrecall` |
| **Google Antigravity** | ✅ `@cached_tool` decorator + MCP bridge | ❌ N/A (no base-URL override — Google-hosted inference) | `pip install toolrecall` + `toolrecall setup` |
| **LangChain / LangGraph** | ✅ `cached_tool` (LangChain `BaseTool` / LangGraph node functions) | ✅ `ToolRecallCache` BaseCache / `get_saver()` BaseCheckpointSaver | `pip install langchain-core` / `toolrecall[langgraph]` |
| **Langfuse** | ✅ `@cached_tool` decorator (verdicts in span metadata) | — (tool layer; LLM calls stay with your provider) | `pip install toolrecall` (langfuse = app's own dep) |
| **herdr** | ✅ `tr` binary + MCP bridge | — (shell-level) | Build `tr`, `toolrecall mcp` |
| **Odysseus** | ✅ `install_agent_cache()` + `install_mcp_cache()` | ✅ Forward proxy (auto) | `pip install toolrecall` |
| **LiteLLM Proxy** | ✅ `async_pre_call_hook` dedup | — (gateway-level) | `pip install toolrecall` (+ LiteLLM) |
| **Warp** | ❌ N/A (Rust) | ✅ `tr-warp-edge` public endpoint | `pip install toolrecall` + tunnel |
| **OpenEvolve** | ✅ evaluator memo (work ledger) | — (evaluator-side, not a gateway) | `pip install toolrecall` + `TOOLRECALL_OPENEVOLVE_MEMO=1` |
| **GEPA** | ✅ fork-tree tool replay across candidates | — (use the forward proxy for LLM calls) | `pip install toolrecall` (gepa = app's own dep) |

---

## Google ADK — `@cached_tool` Decorator

```python
from toolrecall.adapters import google_adk
from google.adk.tools.function_tool import FunctionTool


@FunctionTool
@google_adk.cached_tool(ttl=300)
def search_web(query: str) -> str:
    return external_api_call(query)  # Only on cache miss
```

The decorator wraps any `@tool` function. On repeat calls with identical args, the cached result returns in ~0.6ms — zero API calls, zero tokens.

- **Async-safe:** `async def` tools get async wrappers automatically
- **No framework monkey-patching:** ~30 lines, works with any ADK version
- **Namespace:** `adk` — keys don't collide with other adapters
- **Graceful bypass:** Daemon not running → function executes live, no crash

[Full docs →](../../docs/google-adk.md)

---

## Google Antigravity — `@cached_tool` + MCP Bridge

Same decorator pattern as ADK, for the Antigravity SDK (tools are plain
callables):

```python
from toolrecall.adapters import antigravity


@antigravity.cached_tool(ttl=300)
async def search_web(query: str) -> str:
    return await external_api_call(query)  # runs only on cache miss


config = LocalAgentConfig(tools=[search_web])  # plain callable — done
```

- **ToolContext excluded:** SDK-injected conversation state never enters the key
- **No endpoint override in Antigravity** → LLM column N/A; the bridge, replay,
  and FTS indexing do the work instead
- `toolrecall setup` auto-writes `~/.gemini/config/mcp_config.json`
  (merge-preserving; Windows `.exe`/`.cmd` shims detected)

[Full docs →](../../docs/antigravity.md)

---

## LangChain / LangGraph — `ToolRecallCache` + `cached_tool`

Two integration points:

### LLM Cache (BaseCache subclass)

```python
from langchain.globals import set_llm_cache
from toolrecall.adapters.langchain import ToolRecallCache

set_llm_cache(ToolRecallCache())

# Every LLM call now checks ToolRecall's local SQLite first.
# Cache hit → returns instantly. Cache miss → calls LLM, stores result.
```

- Compatible with any LangChain LLM provider (OpenAI, Anthropic, Google, local…)
- Persistent SQLite — survives restarts
- TTL-based expiration (daemon default or custom)

### Tool Cache (`cached_tool`)

```python
from langchain_core.tools import tool
from toolrecall.adapters.langchain import cached_tool


@tool
def search(query: str) -> str:
    """Search the docs."""
    ...


search = cached_tool(search, ttl=300)

# Same tool + same input → cached result, the tool body does not run.
```

- Returns a wrapped copy of any `BaseTool`; the original is not modified
- Keyed by tool name + parsed tool **input** (never the output)
- Input validation, callbacks and `ToolMessage` formatting still run on a hit
- Sync and async (`invoke` / `ainvoke`); errors and non-JSON results are not cached
- Best-effort: daemon down or cache errors → the tool runs live, never raises

`ToolRecallCallbackHandler` is **store-only**: a LangChain callback cannot skip
tool execution, so it only records string results under the same input key
that `cached_tool` reads. Use `cached_tool` to actually save tool calls.

### Lazy Base Binding

The module is importable **without** `langchain_core` installed. Base class inheritance (`BaseCache`, `BaseCallbackHandler`) is resolved lazily on first use via `_ensure_base()`; `cached_tool()` imports `langchain_core` on call. If LangChain is absent, both raise a clear `ImportError` with install instructions.

**Namespace:** `langchain`

[Full docs →](../../docs/langchain.md)

---

## Odysseus — `install_agent_cache()` + `install_mcp_cache()`

Agent tool and MCP server caching for the [Odysseus AI workspace](https://github.com/pewdiepie-archdaemon/odysseus).

Two integration points:

### Agent Tool Cache

```python
from toolrecall.adapters.odysseus import install_agent_cache

# Wrap tool_execution.py with transparent caching
install_agent_cache()
```

Every tool block execution (shell, script, search, web_fetch, etc.) is cached by
tool name + arguments hash. Repeat calls serve from cache — zero re-execution.

### MCP Server Cache

```python
from toolrecall.adapters.odysseus import install_mcp_cache

# Wrap McpManager for cached MCP server results
from src.mcp_manager import McpManager

mgr = McpManager()
install_mcp_cache(mgr)
```

Built-in MCP servers (email, memory, rag, image_gen) return cached results for
repeat calls with identical arguments.

- **Graceful bypass:** ToolRecall daemon not running → all calls pass through
- **Namespace:** `odysseus` — isolated from other adapters
- **Async-safe:** `@cached_async_tool` decorator for async tool functions
- **No new dependencies:** uses `toolrecall.cache` — already installed

[Full docs →](../../docs/odysseus.md)

---

## LangGraph — `ToolRecallCheckpointSaver` + `@cached_tool`

Two integration points: a `BaseCheckpointSaver` (graph state checkpoints) and a tool decorator (node tool calls). Install the extra: `pip install toolrecall[langgraph]`.

### Graph Checkpoints (BaseCheckpointSaver)

```python
from toolrecall.adapters.langgraph import get_saver

graph = builder.compile(checkpointer=get_saver(ttl=86400))

# Standard LangGraph threading + time travel:
cfg = {"configurable": {"thread_id": "run-1"}}
graph.invoke(inputs, config=cfg)
hist = list(graph.get_state_history(cfg))  # full checkpoint history
graph.invoke(
    None,
    config={
        **cfg,
        "configurable": {"checkpoint_id": hist[2].config["configurable"]["checkpoint_id"]},
    },
)
# ^ resumes from checkpoint #2: state restored from ToolRecall's cache
```

- Thread state survives process restarts (SQLite-backed, per-thread/per-namespace keys)
- `checkpoint_id` in config restores that exact node — the fork/resume primitive tree-search and mutation-loop orchestrators branch from
- History, pending writes, parent linkage (`parent_config`) all preserved
- Graceful bypass: daemon down → writes are no-ops, reads return None (never raises)

### Node Tool Cache

```python
from toolrecall.adapters.langgraph import cached_tool


@cached_tool(ttl=300)
def search_web(query: str) -> str:
    return external_api_call(query)  # runs only on cache miss
```

Same contract as the ADK adapter: async-safe, namespaced under `langgraph` (no key collisions), best-effort — daemon down means live execution.

**Limitations (v1):** sync-path only for state serialization via a JSON serde (pass a custom `serde` for non-JSON channel values); `delete_thread` is logical (index cleared, rows age out via TTL).

### Lazy Base Binding

Same pattern as the LangChain adapter: the module imports without `langgraph` installed; `get_saver()` raises a clear `ImportError` otherwise.

[Full docs →](../../docs/langgraph-adapter.md)

---

## Langfuse — `@cached_tool` with verdicts in your traces

Same decorator contract as ADK/LangGraph, plus verdict reporting: every cache
hit/miss is written into the current Langfuse span's metadata
(`metadata.toolrecall`), so the trace shows which tool calls were served
deterministically and which were billed.

```python
from toolrecall.adapters.langfuse import cached_tool


@cached_tool(ttl=300)
def search_web(query: str) -> dict:
    return external_api_call(query)
```

Works without langfuse installed (reporting silently skips); composes with
`@langfuse.observe()` and dataset experiments. No pip extra required.

[Full docs →](../../docs/langfuse-adapter.md)

---

## herdr — Terminal Multiplexer Integration

ToolRecall works with all 21 agents herdr supports. Two paths:

```
# Path 1: tr binary (universal — any agent, any pane)
tr read path/to/file       # Cached file read
tr term "hostname"          # Cached terminal command

# Path 2: MCP bridge (for MCP-capable agents)
toolrecall mcp              # Exposes cached tools via MCP
```

- **tr binary:** Go client, build once, put on `$PATH`. Every agent pane inherits it.
- **MCP bridge:** `toolrecall setup` writes config automatically for Hermes, OpenCode, etc.
- **Shared cache:** What one pane caches, another can hit.

[Full docs →](../../docs/herdr.md)

---

## LiteLLM Proxy — Pre-Call Content Dedup

> **dedup** = **deduplication**: stripping byte-identical *duplicate* content that
> appears more than once in a single request. In agent loops the same file
> contents / tool output get re-sent every turn; the hook keeps the first copy
> and stubs later repeats. Only redundant copies are removed — nothing the model
> hasn't already seen is dropped (keep-first preserves provider prefix caching).

```yaml
# proxy_config.yaml — the config used for the benchmark
model_list:
  - model_name: deepseek
    litellm_params:
      model: openrouter/deepseek/deepseek-v4-flash
      api_key: os.environ/OR_KEY
litellm_settings:
  callbacks: toolrecall.adapters.litellm.handler
general_settings:
  master_key: sk-bench
```

Only the `litellm_settings.callbacks` line is required; the rest is a sample model setup.

Deduplicates repeated large content blocks within a single chat completion request.
Typically hits when agent loops re-send identical tool output or file contents every
turn. Keep-first strategy preserves provider prefix caching.

- **~280 lines**, no deps beyond toolrecall + litellm
- **Keep-first**: earlier messages never rewritten — provider prefix caching keeps hitting
- **Deterministic**: same messages + same config = same output
- **Protected tail**: last N messages (default 2) never stubbed
- **Env config**: `TOOLRECALL_DEDUP_MIN_CHARS`, `TOOLRECALL_DEDUP_PROTECT_LAST`, `TOOLRECALL_DEDUP_DISABLED`

**Measured (billing-verified, OpenRouter):** on an accumulating agent loop over
10 real SWE-bench Lite instances (80 requests/arm, DeepSeek V4 Flash), the hook
cut **−32.3% prompt tokens / −30% billed cost**, with prefix caching preserved
(effective $/M unchanged). See the [benchmark & methodology](../../bench/litellm_dedup/README.md); the config above is what it ran.

> **Honesty:** the −32% is token/cost savings. Task quality (pass@1) is
> **unverified** — the hook stubs content, and a quality A/B requires a model
> that can actually solve the tasks; a baseline model scored 0 so no dedup
> effect on pass@1 could be measured. The hook removes wasted tokens; it does
> not claim to improve answers.

> **⚠ Known limitation:** LiteLLM currently bypasses `async_pre_call_hook` on the
> Anthropic-format `/v1/messages` endpoint ([#27518](https://github.com/BerriAI/litellm/issues/27518)).
> Route through `/v1/chat/completions` for the hook to fire.

> **Layer note:** Gateway dedup is *lossy compression* — it stubs and hopes the model
> doesn't need the bytes back. For *lossless recall* (serve exact bytes on demand,
> freshness tracking, cross-session state), use the [ToolRecall daemon](../../README.md).

---

## Warp — Public Edge for Custom Inference Endpoints

Warp routes agent inference through its own backend and requires any custom
endpoint to be **publicly reachable over HTTPS** (localhost is rejected). The
Warp adapter runs a small stdlib-only edge that fronts the ToolRecall forward
proxy: it accepts Warp's requests, annotates them with the real provider host
(`X-Target-Host`), strips hop-by-hop headers, and relays byte-faithfully —
so identical requests across agent runs are served from the TR cache.

```bash
# 1. Edge in front of the TR proxy (127.0.0.1:8569) — with ingress auth
tr-warp-edge --provider api.openai.com --port 8571 --auth-token "$(openssl rand -hex 32)"

# 2. Publish it — Warp's backend must reach it over the public internet
cloudflared tunnel --url http://127.0.0.1:8571

# 3. Warp: Settings > inference endpoint > public URL + model ID + provider key
```

> **⚠ Auth on public edges is not optional.** A quick-tunnel URL is
> public-by-obscurity, not private. Set `--auth-token` / `TOOLRECALL_EDGE_TOKEN`
> so unauthenticated requests are 401-rejected before any relay. Full trust
> model, layer map, and blast-radius table: [SECURITY.md §8](../../SECURITY.md).

**Best for** agent fleets, Factories replay, and cross-model evals (every model
arm sees identical tool results). **Skip the file cache** — Warp manages its own
context. Response cache does not survive model switches; cloud agents are excluded
by Warp. Full compatibility matrix: [AGENT_COMPATIBILITY.md](../../docs/AGENT_COMPATIBILITY.md).

---

## OpenEvolve — Evaluator Memo on the Work Ledger

A candidate program's bytes are the entire input to `evaluate(program_path)`, so
a repeat of an already-evaluated candidate can be served instead of paid for
again:

```python
from toolrecall.adapters import openevolve as tr_oe


def evaluate(program_path):
    return {"combined_score": my_score(program_path)}


tr_oe.wrap_evaluator(globals())  # in the eval script, after evaluate() is defined
```

- **Opt-in:** `TOOLRECALL_OPENEVOLVE_MEMO=1`. Without it the wrappers are a pure
  pass-through — no behaviour change. Wrapping is idempotent and accepts
  `globals()` or a module object.
- **Reuse policy is explicit:** pass `samples=K` (pay for K attempts, serve from
  K+1 — K is a re-roll count of *your* sampler, or derive it with
  `policy_from_config(cfg, field="…")`; OpenEvolve 0.3.2 has no re-roll field, so
  K=1 there) or `allow_reuse=<callable>` (`reuse_after(K)`, `never_reuse`);
  passing both raises. The ceiling is the hit rate, and the hit rate is the
  sampling design: a 100-iteration A/B with the memo flipped saved **21.8 %** of
  evaluator spend at K=1 and **12.1 %** at K=3.
- **Nothing is silent:** a served hit logs `HIT`; a hit withheld by the policy
  logs `WITHHELD` with the attempt count and the threshold. `mode="shadow"`
  never serves — it pays for every evaluation and counts would-be hits into a
  caller-owned `stats` dict, so K can be chosen from data before behaviour
  changes.
- **Impure evaluators are refused:** `wrap_evaluator(..., impure=True)` raises
  rather than memoize a sandbox score that depends on more than the candidate.
- **Environment dependence:** fold the environment into `params=` (the Bazel
  `--action_env` idiom) or bound the entry with `ttl=`. An automatic environment
  fingerprint is deliberately not built.
- **Counted where you look:** hits and misses land in the `work_cache`
  category — visible in `toolrecall top` and the healthcheck.
- **Prior art, not novelty:** fitness caching is an established research field and
  content-addressed memoization is standard (`joblib.Memory`, Bazel's action
  cache, OpenEvolve's own `code_hash` diversity cache). What this adapter adds is
  placement — a harness-neutral key from `keys.work_key`, a persistent ledger,
  and an explicit policy. Details and sources: [`openevolve.py`](./openevolve.py).

### OpenEvolve LLM-Judge Memoization & Duplicate Admission Guard

- `wrap_llm_feedback(target=None, mode="shadow"|"serve", ...)`: Memoizes OpenEvolve's
  `use_llm_feedback` judge calls in the work ledger. Outside user's `evaluate()`,
  evaluator hits previously re-billed the judge per child. Keyed on candidate code
  bytes + judge model ensemble/prompts + parameters. Default `mode="shadow"` counts
  potential hits before opting into `mode="serve"`.
- `admit_unique(stats=None)`: `population_strategy.admit` hook that refuses exact
  byte-copies of island members. Skips both the embedding and the novelty judge call
  on the mutation ensemble for duplicate candidates.

---

## GEPA — `evaluate` Adapter over the Replay Fork Tree

[GEPA](https://github.com/gepa-ai/gepa) evaluates many candidate prompts on the
same task inputs. `ToolRecallGepaAdapter` runs each rollout on its own branch of a
replay fork tree. Element *i* of candidate *k* forks from candidate *k−1*'s
element-*i* node. A tool call whose `(tool, args)` an ancestor already recorded is
served from the tree, and only calls the new prompt changed execute for real.

```python
import gepa
from toolrecall.adapters.gepa import (
    ToolRecallGepaAdapter,
    intercept_tool_call,
    record_tool_response,
)


def read_file(path, ctx):
    hit = intercept_tool_call("read_file", {"path": path}, ctx["tree_id"], ctx["node_id"])
    if hit["replay_hit"]:
        return hit["data"]
    data = open(path).read()  # real execution
    record_tool_response("read_file", {"path": path}, data, ctx["tree_id"], ctx["node_id"])
    return data


def task(task_input, ctx):  # ctx["candidate"] holds the prompt texts
    return my_agent(
        task_input,
        ctx["candidate"]["system_prompt"],
        tools={"read_file": lambda p: read_file(p, ctx)},
    )


adapter = ToolRecallGepaAdapter(task_input_fn=task, scorer=my_score)
adapter.propose_new_texts = None  # use GEPA's reflection LM (see below)
result = gepa.optimize(
    seed_candidate={"system_prompt": "..."},
    trainset=train,
    valset=val,
    adapter=adapter,
    reflection_lm=my_reflection_lm,
    max_metric_calls=60,
)
```

- **Zero-dep:** the adapter implements GEPA's adapter protocol structurally
  (`evaluate`, `make_reflective_dataset`) and never imports gepa.
- **Proposer:** the class ships a deterministic `propose_new_texts` (used by the
  zero-API e2e test, `tests/run_gepa_e2e_standalone.py`). GEPA always prefers an
  adapter's own proposer, so set `adapter.propose_new_texts = None` on the
  instance to get GEPA's LLM reflection.
- **Tools must be pure:** a replayed call returns what an ancestor recorded. Route
  only calls whose result depends on `(tool, args)` alone (file reads at a fixed
  revision, deterministic lookups) through `intercept_tool_call`. Writes and
  time-dependent calls must execute directly.
- **Failed rollouts score 0.0** with an `{"error": ...}` output; `evaluate` never
  raises into the optimizer loop.
- **LLM calls are not covered here.** A changed prompt changes every LLM request
  body, so only identical re-evaluations can hit. Point the task LM at the
  forward proxy to catch those.
- **Introspection:** `tree_summary()`, `inherited_calls(node_id)`, `cleanup()`.
- **Measured:** replaying one real `gepa.optimize()` schedule with and without
  ToolRecall (equal work), agent LLM cost fell 45–78% on deepseek and 21–72% on
  mistral (6 runs). 25–59% of tool calls were replayed, with no loss in score.
  The saving is largest when GEPA re-runs the same prompt:
  [`GEPA_REAL_RESULTS.md`](../../bench/results/GEPA_REAL_RESULTS.md). Synthetic
  fork workload: 82–83%, [`GEPA_FORK_AB_RESULTS.md`](../../bench/results/GEPA_FORK_AB_RESULTS.md).
  Design and cost model: [Tree Search](../../docs/TREE_SEARCH.md).

---

## Architecture

```
┌──────────────────────────────────────────────────┐
│  Your Agent / Framework                           │
│  ┌──────────┐  ┌──────────┐  ┌───────────────┐  │
│  │  ADK     │  │ LangChain │  │  herdr pane   │  │
│  │ @cached  │  │ Cache+tool│  │  tr / MCP     │  │
│  └────┬─────┘  └────┬─────┘  └───────┬───────┘  │
│       │              │                │           │
└───────┼──────────────┼────────────────┼───────────┘
        │              │                │
        ▼              ▼                ▼
┌──────────────────────────────────────────────┐
│  ToolRecall Daemon (UDS)                      │
│  ┌────────────┐  ┌────────────────────────┐  │
│  │ Cache core │  │  SQLite (single conn)  │  │
│  └────────────┘  └────────────────────────┘  │
└──────────────────────────────────────────────┘
```

All adapters communicate with the daemon over Unix Domain Sockets. The daemon manages the single SQLite connection — adapters never open a direct DB handle, eliminating lock contention.

---

## Dev Setup

```bash
cd toolrecall
make setup  # Installs all deps

# Test all adapters
make test
# or just the adapter module
pytest tests/test_adapters.py -v
```