# Results

Every headline number ToolRecall publishes, with the workload, sample size and
billing basis it holds for. The write-ups behind them are in
[Benchmarks](BENCHMARK.md).

**Sign convention:** negative % = cheaper or fewer tokens, positive % = more
expensive or more tokens.

**How to read a number here:** "billed" means taken from the provider's own
cost or usage field, not estimated from token counts. `n=1 per arm` means one
run per configuration — a direction, not a confidence interval. A result holds
for the workload it names; it is not a forecast for yours.

## At a glance

| Where | What | Result | Scope |
|---|---|---|---|
| Headless repeat runs (CI, evals) | [Forward proxy replay](#forward-proxy-replay) | identical rerun **$0**; **−45 % / −72 %** cumulative after 2 / 4 runs | Claude Code `claude -p`, 5 SWE-bench Lite tasks, Sonnet; first run saves nothing |
| Long OpenAI/OpenRouter sessions | [Working Set eviction](#working-set-eviction) | **−44.5 %** billed, **−50.4 %** prompt tokens | Hermes, 4 DeepSWE tasks, n=1 per arm (baseline had 3 timeouts) |
| Long Claude Code sessions (opt-in) | [Working Set eviction](#working-set-eviction) | **−30.1 %** peak context; cost **+4.5 %** (CLI) | 40-issue Sonnet session, n=1 per arm — headroom, not savings |
| Stateless agents | [Context Tracker](#context-tracker) | **−31 %** billed, **−46 %** prompt tokens | scripted 450-turn bugfix workload, Hermes |
| Agents that re-paste files | [Input dedup](#input-dedup) | **−32.3 %** prompt tokens, **−30 %** billed | 8-turn SWE-bench Lite script, 80 requests per arm |
| Mixed public workloads | [Delta + eviction stack](#cross-domain-endurance) | **−9.9 %** to **−89.2 %** billed | 8 domains; ~0 % on short chat loops |
| Interactive Claude Code, Cursor, Codex | [Where it does nothing](#where-toolrecall-does-nothing) | **~0 %** tokens | short sessions; value is MCP pooling and the security gate |

## Forward proxy replay

The proxy answers a byte-identical request from its cache, so the provider is
never called. Interactive turns almost never repeat byte for byte, so the
saving comes from re-running the same task on unchanged code.

- **Claude Code** (`claude -p`, 5 SWE-bench Lite tasks, Sonnet): every call of
  an identical rerun replayed, **$0** for the rerun; **−45 %** cumulative after
  2 runs, **−72 %** after 4. The first run saves nothing (+0.7 %, within noise).
- **OpenCode** (`opencode run`): **−45.5 %** over 3 runs.
- **Limits:** any commit breaks replay in the default `claude-code` profile
  (git status and recent SHAs are in Claude Code's first prompt);
  `claude-code-nogit` replays commits that leave the files the run reads
  untouched. A replay repeats failures too.
- **GEPA prompt optimisation** (equal-work replay over the fork tree): agent LLM
  cost **−45 % to −78 %** on DeepSeek, **−21 % to −72 %** on Mistral, no score
  loss — `bench/results/GEPA_REAL_RESULTS.md`. Synthetic fork A/B: 79–83 %,
  25/25 byte-exact replays — `bench/results/GEPA_FORK_AB_RESULTS.md`.

Sources: [Agent Compatibility](AGENT_COMPATIBILITY.md#claude-code),
[Forward Proxy](FORWARD_PROXY.md).

## Working Set eviction

| Agent / provider | Result | Scope |
|---|---|---|
| Hermes / OpenRouter (default ON) | **−44.5 %** billed (`$0.3858` vs `$0.6946`), **−50.4 %** prompt tokens, **−50.8 %** peak context, **−30.8 %** wall time | 4 continuous DeepSWE tasks, `deepseek-v4.1-flash-1017`, n=1 per arm. The baseline hit 3 task timeouts (vs 0) and passed 3/4 vs 2/4, so part of the gap comes from the timeouts. |
| Hermes / OpenRouter | **−42.6 %** per-turn cost after a wave, 1-turn payback (`82.8k → 42.7k` active prompt) | 8 SWE-bench issues |
| Google ADK (via LiteLLM) / OpenRouter (default ON) | **−24.6 %** billed (`$0.078` vs `$0.103`), **−37 %** prompt tokens, **−41 %** peak context, **−31 %** solve wall time (`34.6` vs `50.4` min); tasks passed 10/12 vs 9/12 | 4 continuous DeepSWE tasks, `deepseek-v4.1-flash-1017`, **n=3 per arm**, same 1500 s / 60-call limits for every arm. Every Working Set run cheaper than every baseline run (exact 3-vs-3 test p=0.10, the minimum possible). Small profile `30k/10k/15k`: **−29.2 %** billed, 8/12 passed. |
| Claude Code, `30k` trigger (opt-in) | **−30.1 %** peak context (`131.4k` vs `188.0k`), **−21.3 %** prompt tokens; cost **−7.6 %** (5m) / **−4.1 %** (1h) at API list rates, **+4.5 %** in Claude CLI `cost_usd` (+16 turns); pass 36/40 vs 35/40 | one 40-issue Sonnet session, n=1 per arm |
| Claude Code, shipped `60k` `ttl: "1h"` default (opt-in) | **−21.4 %** prompt tokens; cost **+8 % to +13 %** on every pricing basis | 4 DeepSWE tasks, n=1 |

Anthropic 1h cache writes cost 20:1 against cache reads at API rates (~40:1 in
Claude CLI accounting), which is why eviction buys headroom there, not a lower
bill. Whether it postpones Claude Code's own auto-compaction has not been
measured. Details: [Working Set Eviction](WORKING_SET.md),
[Benchmarks Part 3](BENCHMARK.md#part-3--swe-bench-lite-sprints-hermes-antigravity-claude-code).

ADK numbers are billed at the Dec 1 2026 OpenRouter rates. The same token counts priced at the
Nov 30 rates give −33.1 % (default) / −38.9 % (small), at Gemini 4 Hydrogen list prices
−25.6 % / −30.0 % (a projection from tokens, not a Gemini run). Uncached input rose 40–50 %
because every wave rebuilds the provider cache. Before the `{"result": "<text>"}` fix ADK got no
evictions at all. Details: [Benchmarks §12](BENCHMARK.md#12-google-adk-deepswe-v11-3x3-working-set-default-vs-small-profile).

## Context Tracker

- **Billed:** **−31 %** (\$6.30 → \$4.36, input + output tokens), **−46 %**
  prompt tokens, on a scripted 450-turn bugfix workload driven through Hermes
  (DeepSeek V4 Flash, separate billed keys).
- **Read-only best case:** **9.5×** fewer request tokens per turn (8,077 vs
  76,430 at turn 10) and **7.4×** longer before the context limit (140 vs 19
  turns) — 4 files re-read in a loop, no writes.
- **Real sessions:** across 240 mixed Hermes sessions (48,125 turns), clean
  file content the tracker can drop is **~11 %** of per-turn input (median;
  11.7 % by bytes), shrinking as sessions get longer (< 50 turns ≈ 22 %,
  ≥ 400 turns ≈ 9 %). In ordinary use that is a 10–15 % per-turn reduction
  that delays compaction, not a 7× multiplier.
- Works only for agents that own their message loop. Details:
  [Context Tracker](CONTEXT_TRACKER.md).

## Input dedup

| Metric (80 requests per arm, SWE-bench Lite × 8 turns) | With dedup | Without | Saved |
|---|---|---|---|
| Prompt tokens | 282,688 | 417,256 | **−32.3 %** |
| Billed cost (OpenRouter) | $0.0134 | $0.0191 | **−30.0 %** |

Savings start at turn 4 and reach −49.9 % by turn 8. Token savings are
billing-verified; the effect on task success is not (the SWE-bench pass@1 A/B
was inconclusive). No effect on Claude Code, which does not re-send tool
output. Details: [Input Dedup](DEDUP.md).

## Cross-domain endurance

Delta + eviction stack, live billed, public trajectories and endurance suites:

| Workload | Billed cost |
|---|---|
| 20-task Playwright/ERP endurance run | **−89.2 %** (prompt tokens −92.5 %) |
| Enterprise ERP GUI trajectories | **−69.9 %** and **−61.2 %** |
| Web GUI / CMS | **−40.4 %** |
| Web research | **−28.1 %** |
| dbt SQL analytics | **−19.2 %** |
| Deep research | **−18.4 %** |
| SRE incident triage | **−9.9 %** |
| Short chat loops, one-off shell turns | **~0 %** |
| Django 5.1.4 endurance, realistic `offset`/`limit` reads | **−12.0 % to −41.3 %** |
| Django 5.1.4 endurance, heavy-context reads | **−76.6 % to −78.3 %** |
| 60-bug neutral repository | **−51.6 %** billed, −59.0 % prompt tokens |

The Django numbers ship with their run data
([Hermes Django summary](../bench/results/HERMES_DJANGO_SUMMARY.md)). The
public-trajectory suite is published on
[toolrecall.dev/benchmark](https://toolrecall.dev/benchmark.html) without raw
run data in this repository.

## Local primitives

Hermetic, no network or API key: `python3 bench/run_3_local_tests.py`.

| Primitive | Without | With ToolRecall | Effect |
|---|---|---|---|
| Subprocess latency (30 × `git rev-parse HEAD`) | 5.33 ms per call | 0.014 ms per call (cache hit) | ~380× faster |
| Prompt dedup (synthetic multi-turn re-read) | 1,829 tokens | 749 tokens | −59.1 % input tokens |
| Deterministic replay fork tree (20 trunk calls, 5 forks) | — | 3,200+ calls/s | 100 % byte-exact |

## Where ToolRecall does nothing

- **Interactive stateful CLIs and IDEs** (Claude Code, OpenCode, Antigravity,
  Cursor, Codex CLI, Cline): ~0 % token saving on short sessions (< 30k tokens
  with 5m caching, < 60k with `ttl: "1h"`). Their value is MCP process
  pooling, `PreToolUse` hooks and auditors, and the security gate.
- **File caching through MCP on Claude Code** *increases* cost 2.4×.
- **Shared cache across agents** saves disk reads and subprocesses, not model
  tokens: each agent still sends the content to its model.

Check your own setup: `toolrecall doctor claude`, then
[Observability](OBSERVABILITY.md) to watch real hit rates.
