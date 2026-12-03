# Results

Every headline number ToolRecall publishes, with the workload, sample size and
billing basis it holds for. The write-ups behind them are in
[Benchmarks](BENCHMARK.md); the reporting rules and withdrawn claims are in
[Claims](claims.md).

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
| Paired fork-checkpoint Working Set (`--no-dedup`) | [Working Set eviction](#working-set-eviction) | **−1.0 %** median billed (`p=0.37`), **−5.8 %** peak prompt (`p=0.038`), **−7.4 %** total spend | 18 paired DeepSWE forks, `max_turns=50`, `deepseek-v4.1-flash-1214` (only 6 eviction waves fired) |
| Long Claude Code sessions (opt-in) | [Working Set eviction](#working-set-eviction) | **−30.1 %** peak context; cost **+4.5 %** (CLI) | 40-issue Sonnet session, n=1 per arm — headroom, not savings |
| Long OpenAI/OpenRouter sessions | [Working Set eviction](#working-set-eviction) | **−44.5 %** billed, **−50.4 %** prompt tokens (n=1); **−23.1 %** billed pooled (n=3 paired) | Hermes, 4 DeepSWE tasks (n=1, baseline had 3 timeouts); 60-issue SWE-bench sprint (`n=3` paired) |
| Google ADK (via LiteLLM), Working Set | [Working Set eviction](#working-set-eviction) | **−16.3 %** (`20:1` rates) to **−26.5 %** (`3.6:1` rates) repriced; **−31.6 %** prompt, **−35.5 %** peak | 4 DeepSWE tasks, `n=6`/arm across two 3×3 batches (Batch 1 `−24.6 %`, Batch 2 `−6.4 %`) |
| Long Claude Code sessions (opt-in) | [Working Set eviction](#working-set-eviction) | **−16 % to −30 %** peak context; cost **−0.5 % to +26.3 %** (CLI) | `n=3` 3-tier matrix (`i5`/`i20`/`i40`) + `n=1` 40-issue run — headroom, not savings |
| Stateless agents | [Context Tracker](#context-tracker) | **−31 %** billed, **−46 %** prompt tokens | scripted 450-turn bugfix workload, Hermes |
| Agents that re-paste files | [Input dedup](#input-dedup) | **−32.3 %** prompt tokens, **−30 %** billed | 8-turn SWE-bench Lite script, 80 requests per arm |
| Mixed public workloads | [Delta + eviction stack](#cross-domain-endurance) | **−9.9 %** to **−89.2 %** billed | 8 domains; ~0 % on short chat loops |
| Live mixed traffic (B3, one box) | [Live measured traffic](#live-measured-traffic-b3) | **1.2–1.6 %** of weekly bill (`97.6 %` provider `cache_read`) | Hermes + Claude Code, OpenRouter/DeepSeek, 7 days ([Claims](claims.md)) |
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
| Paired fork-checkpoint Working Set isolated, **`DeepInfra`-pinned** (`--no-dedup`, `n=20`) | **+3.6 %** median `cost_usd` (`95% CI [−6.7 %, +17.7 %]`, Wilcoxon `p=0.2774`), **−0.0 %** median `prompt_tokens` (`95% CI [−9.5 %, +7.8 %]`, `p=0.9854`), **−6.1 %** median `peak_prompt` (`95% CI [−10.9 %, +0.7 %]`, `p=0.08255`), **+7.8 %** `fresh`/`cache_write` (`p=0.1893`); total arm spend `$1.1607` vs `$1.1020` (**+5.3 %**); solve rate `5.0 %` (`1/20`, timeouts `14`) vs `10.0 %` (`2/20`, timeouts `11`); `reopen_rate=0.00% (0/112)`, `stub_imitation_count=0`, `cache_bust_tokens=0` | 20 paired Python DeepSWE forks (`max_turns=120`, `timeout_s=1200`, `deepseek/deepseek-v4.1-flash-1214`, **`3,565/3,565` rows `DeepInfra`**, `$2.5249` total spend). On `DeepInfra`'s `33:1` write:read cache (`$0.00294/Mtok` read vs `$0.098/Mtok` fresh), single-wave eviction (`7` waves / `112` msgs / `213k` saved) buys headroom, not lower cost; solve rates were impacted by cached-venv build errors (`pdm`/`hatchling`/`Cython`). Bundle: [`bench/results/2026-12-19-fork-ws-sig/`](../bench/results/2026-12-19-fork-ws-sig/SUMMARY.md). |
| Paired fork-checkpoint Working Set isolated (`--no-dedup`, `n=18`, unpinned) | **−1.0 %** median `cost_usd` (`95% CI [−12.4 %, +9.1 %]`, Wilcoxon `p=0.3692`), **−3.6 %** median `prompt_tokens` (`p=0.0737`), **−5.8 %** median `peak_prompt` (`p=0.0385`), **+7.2 %** `cache_write` (`p=0.0814`); total arm spend `$0.9298` vs `$1.0044` (**−7.4 %**); solve rate `5.6 %` vs `5.6 %` (1/18 each, timeouts 4 vs 2); `stub_imitation_count=0`, `reopen_rate=0.00%` | 18 paired Python DeepSWE forks on `deepseek/deepseek-v4.1-flash-1214` (`trigger_tokens=60000`, `max_turns=50`, AB/BA alternation, `$2.2735` total spend). Only 6 eviction waves fired across all 18 `armB` runs (most turns stayed below `60k` or in wave cooldown), and several DeepSWE graders failed due to missing build deps in cached venvs. Bundle: [`bench/results/2026-12-18-fork-ws-full/`](../bench/results/2026-12-18-fork-ws-full/SUMMARY.md). |
| Paired fork-checkpoint long-session (`--no-dedup`, `n=10`, `max_turns=120`, unpinned) | **+8.7 %** median `cost_usd` (`CI [−21.8 %, +71.5 %]`, `p=0.2754`; **confounded** by 6× OpenRouter provider-routing rate shift `$0.002–$0.003` → `$0.014–$0.018/Mtok`), **−15.5 %** median `prompt_tokens` (`p=0.625`), **−12.5 %** `peak_prompt` (`p=0.375`), **+27.6 %** `fresh`/`cache_write` (`p=0.0645`); **26 waves / 273 msgs evicted / 909k saved**; `reopen_rate=0.00% (0/273)`, `stub_imitation_count=0`, `cache_bust_tokens=0`; solve rate `10.0 %` vs `10.0 %` | 10 paired Python DeepSWE forks (`max_turns=120`, `timeout_s=1200`, `$2.4831` total spend). Unpinned OpenRouter routing shifted unit rates mid-run, motivating the `DeepInfra`-pinned `n=20` rerun above. Bundle: [`bench/results/2026-12-18-fork-ws-long/`](../bench/results/2026-12-18-fork-ws-long/SUMMARY.md). |
| Paired fork-checkpoint pilot (`--no-dedup`, `n=6`) | **−27.8 %** median `cost_usd` (`p=0.1562`), **−35.0 %** `prompt_tokens`, **−13.0 %** `peak_prompt`, **−20.5 %** turns; solve rate `16.7 %` vs `33.3 %`; `stub_imitation_count=0` | Pilot subset (`$0.6516` total spend) preceding the `n=18` full run. Bundle: [`bench/results/2026-12-18-fork-ws-pilot/`](../bench/results/2026-12-18-fork-ws-pilot/SUMMARY.md). |
| Hermes / OpenRouter | **−42.6 %** per-turn cost after a wave, 1-turn payback (`82.8k → 42.7k` active prompt) | 8 SWE-bench issues |
| Google ADK (via LiteLLM) / OpenRouter (default ON) | **−16.3 %** repriced at Dec 1 `20:1` rates (**−20.4 %** input-only), **−26.5 %** at Nov 30 `3.6:1` rates (**−29.9 %** input-only), **−17.8 %** at Gemini 4 Hydrogen list prices; **−31.6 %** prompt tokens, **−35.5 %** peak context; pass `19/24` vs `15/24` | 4 continuous DeepSWE tasks, `deepseek-v4.1-flash-1017`, **n=6 clean runs/arm** across two 3×3 batches (1500 s / 60-call limits). **Batch 1 (Dec 1, n=3):** `−24.6 %` Dec 1 (`−33.1 %` Nov 30), `−37.3 %` prompt, `−41.5 %` peak; `ws_small` `30k/10k/15k` `−29.2 %` Dec 1 (`8/12` pass). **Batch 2 (Dec 2–3, n=3 clean):** `−6.4 %` Dec 1 (`−12.2 %` input-only), `−18.7 %` Nov 30, `−25.0 %` prompt, `−28.6 %` peak. Batch 1's `−21.3 %` output and `−31.4 %` solve-wall drops did **not** replicate in Batch 2 (output `+1.3 %`, LLM wait `8.44 → 7.88 s/call`). |
| Claude Code, `30k` trigger `ttl: "1h"` matrix (opt-in, `evict_tool_inputs=true`) | **`i5`:** `5/5` both, CLI `+3.6 %` (`0` waves). **`i20`:** **−20.5 %** peak context, `−6.9 %` prompt, `cw` `+80.3 %`, cost **+26.3 %** CLI / **+11.7 %** 1h API, pass `18.0 vs 17.7/20`. **`i40`:** **−16.4 %** peak, `−13.5 %` prompt, `cw` `+29.8 %`, cost **−0.5 %** CLI / **−5.7 %** 1h API / **−7.5 %** 5m API, pass **`32.7 vs 35.0/40`** (`−2.33` issues/run) | 3-tier × 3-rep (`5`, `20`, `40` issues; `18` quota-gated runs) on `claude-sonnet-5-5` ([Benchmarks §13](BENCHMARK.md#13-claude-code-sonnet-3-tier--3-rep-working-set-matrix-i5-i20-i40)). Note `evict_tool_inputs=true` on the benchmark branch vs shipped `false` default. |
| Claude Code, `30k` trigger (opt-in, n=1) | **−30.1 %** peak context (`131.4k` vs `188.0k`), **−21.3 %** prompt tokens; cost **−7.6 %** (5m) / **−4.1 %** (1h) at API list rates, **+4.5 %** in Claude CLI `cost_usd` (+16 turns); pass 36/40 vs 35/40 | one 40-issue Sonnet session, n=1 per arm |
| Claude Code, shipped `60k` `ttl: "1h"` default (opt-in) | **−21.4 %** prompt tokens; cost **+8 % to +13 %** on every pricing basis | 4 DeepSWE tasks, n=1 |

Anthropic 1h cache writes cost 20:1 against cache reads at API rates (~40:1 in
Claude CLI accounting), which is why eviction buys headroom there, not a lower
bill. Whether it postpones Claude Code's own auto-compaction has not been
measured. Details: [Working Set Eviction](WORKING_SET.md),
[Benchmarks Part 3](BENCHMARK.md#part-3--swe-bench-lite-sprints-hermes-antigravity-claude-code).

ADK dollar figures above are repriced from exact `proxy_usage.csv` tokens because OpenRouter
changed prices after Batch 1 and switched upstream providers mid-run during Batch 2 (`$0.001/M` vs
`$0.010/M` cached). Under `20:1` uncached:cached rates (Dec 1 OpenRouter or Gemini 4 Hydrogen
list prices, projection only — no Gemini run), rebuilding the prefix cache (`uncached +55 %` pooled,
`+74 %` Batch 2) offsets half the cached-read savings when output tokens are flat. Before the
`{"result": "<text>"}` fix ADK got no evictions at all. Details:
[Benchmarks §12](BENCHMARK.md#12-google-adk-deepswe-v11-3x3-working-set-default-vs-small-profile).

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

The [Hermes Django summary](../bench/results/HERMES_DJANGO_SUMMARY.md) ships the
aggregated summary tables only; the raw `.json`/`.csv` run artifacts named
inside it (like the public-trajectory suite on
[toolrecall.dev/benchmark](https://toolrecall.dev/benchmark.html)) are not
committed in this repository.

## Local primitives

> **Scope note:** Strictly `$0` local execution-layer metrics (wall-clock latency, subprocess/HTTP avoidance, `/proc` RSS & FD pooling). Zero LLM-token or billing claims.

Hermetic, no network or API key: `python3 bench/run_3_local_tests.py` and `python3 bench/bench_local_execution.py` (verified bundle: [`bench/results/2026-12-17-local-exec/`](../bench/results/2026-12-17-local-exec/LOCAL_EXECUTION_SUMMARY.md)).

| Primitive | Without | With ToolRecall | Effect |
|---|---|---|---|
| Subprocess latency (30 × `git rev-parse HEAD`) | 5.33 ms per call | 0.014 ms per call (cache hit) | ~380× faster |
| Prompt dedup (synthetic multi-turn re-read) | 1,829 tokens | 749 tokens | −59.1 % input tokens |
| Deterministic replay fork tree (20 trunk calls, 5 forks) | — | 3,200+ calls/s | 100 % byte-exact |
| Slow-tool multi-agent fan-out (`K=8`, `R=3`) | 5.340 s wall (`p50 181.0 ms`), 24 live calls | 0.562 s wall (`p50 8.2 ms`), 3 live calls | 87.5 % cache hit rate, ~9.5× faster wall |
| MCP multiplexer pooling (`N=12` sessions) | 24 procs, 488.1 MB VmRSS, 120 FDs, 10,214.4 ms attach | 2 procs, 56.2 MB VmRSS, 25 FDs, 1,348.7 ms attach | −88.5 % RSS, −79.2 % FDs, ~7.6× faster attach |

## Live measured traffic (B3)

On real mixed sessions on one box (`Hermes` + `Claude Code`, OpenRouter/DeepSeek,
provider prompt caching active), 7-day avoided cost after filtering ToolRecall's
own `config.toml` self-reads (`0d25f63`) was **`$0.0458 / $3.7075 = 1.2 %`**
(snapshot 2026-12-02 13:45 UTC; `1.4 %` at 13:55 UTC) and
**`$0.0746 / $4.4890 = 1.6 %`** (`5,378` requests, snapshot 2026-12-03 07:01 UTC).
Because **`97.6 %`** of live input tokens on the measured day (`302.9M / 310.3M`)
were already provider `cache_read` and only **`3.7 %`** of repeat-read tokens
converted to stubs, live percentage savings sit in low single digits rather than
naive-baseline benchmark territory. Full breakdown: [Claims](claims.md).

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
