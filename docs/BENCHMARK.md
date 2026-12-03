# Benchmarks

Every ToolRecall benchmark write-up, in one file. Headline numbers with their
scope and sample size are summarised in [Results](RESULTS.md); this page holds
the method, the per-run data and the caveats behind them.

| Part | Workload | Agents | Status |
|---|---|---|---|
| [0](#preview-savings-on-your-own-statedb-0-offline-replay) | `$0` offline counterfactual replay on your own `~/.hermes/state.db` | Hermes | runnable |
| [1](#part-1--three-arm-context-efficiency-benchmark) | Three-arm controlled benchmark: context growth, endurance, cache layer, billed cost | Hermes | measured |
| [2](#part-2--real-agent-debug-loop-early-n1) | Edit-heavy debug loop | Hermes | early, n=1 |
| [3](#part-3--swe-bench-lite-sprints-hermes-antigravity-claude-code) | SWE-bench Lite continuous sprints, Working Set + spill | Hermes, Antigravity, Claude Code | measured |
| [4](#part-4--commit0-long-horizon-crossover-tinydb--simpy) | Commit0 long-horizon crossover | Hermes, Claude Code | measured |
| [5](#part-5--factorial-protocol-all-context-levers-together) | Factorial protocol for all levers together | — | protocol |
| [6](#part-6--pre-registered-ab-plan-exploration-isolation--write-time-spill) | A/B plan: exploration isolation, write-time spill | — | pre-registered plan |

---

## Preview Savings on Your Own `state.db` ($0 Offline Replay)

Before enabling ToolRecall or spending any API budget, you can replay your existing local Hermes transcripts read-only (`?mode=ro`) to see what Working Set eviction would have saved across OpenRouter (`w=1.00`), Anthropic 5m (`w=1.25`), and Anthropic 1h (`w=2.00`) cache-write regimes:

```bash
PYTHONPATH="$PWD" python3 bench/replay_working_set_db.py \
  --state-db ~/.hermes/state.db \
  --top-sessions 15 \
  --min-gap 6 \
  --strategies baseline,working_set_files_only,working_set_extended
```

- Reads only `active = 1` messages from `~/.hermes/state.db` (`?mode=ro`) — never modifies your database.
- Accounts for exact prefix-cache invalidation (`cache_write` tokens rewritten on each eviction wave) and reports net billing-weighted input tokens `r * cache_read + w * cache_write` (`r = 0.10`) alongside `lossless_recovery_failures`.
- Once ToolRecall is running, use [`toolrecall fit`](CLI.md#toolrecall-fit) to measure realized vs. potential savings on your live proxy logs.

### Latest Verified Bundles (Dec 2026)

- **Paired Fork-Checkpoint A/B — `DeepInfra`-Pinned (`n=20`, `max_turns=120`, `deepseek/deepseek-v4.1-flash-1214`, `$2.5249` total spend):**
  [SUMMARY.md](../bench/results/2026-12-19-fork-ws-sig/SUMMARY.md) · [manifest.json](../bench/results/2026-12-19-fork-ws-sig/manifest.json) · [preregistration.md](../bench/results/2026-12-19-fork-ws-sig/preregistration.md).
  Result: **`3,565/3,565` rows `DeepInfra`**, `cost_usd` median **`+3.6%`** (`95% CI [−6.7%, +17.7%]`, Wilcoxon `p=0.2774`), `prompt_tokens` median `−0.0%` (`95% CI [−9.5%, +7.8%]`, `p=0.9854`), `peak_prompt` median `−6.1%` (`95% CI [−10.9%, +0.7%]`, `p=0.08255`), `fresh`/`cache_write` `+7.8%` (`p=0.1893`), total arm spend `$1.1607` vs `$1.1020` (`+5.3%`), solve rate `5.0%` (`1/20`, timeouts `14`) vs `10.0%` (`2/20`, timeouts `11`; impacted by cached-venv build errors), `7` waves / `112` msgs / `213k` saved, `reopen_rate=0.00% (0/112)`, `stub_imitation_count=0`, `cache_bust_tokens=0`. On `33:1` write:read prefix caching (`DeepInfra`), single-wave eviction buys headroom rather than cost savings, motivating provider-scoped `cache_ratio` gating.
- **Paired Fork-Checkpoint Long-Session (`n=10`, `max_turns=120`, `deepseek/deepseek-v4.1-flash-1214`, `$2.4831` total spend, unpinned):**
  [SUMMARY.md](../bench/results/2026-12-18-fork-ws-long/SUMMARY.md) · [manifest.json](../bench/results/2026-12-18-fork-ws-long/manifest.json) · [preregistration.md](../bench/results/2026-12-18-fork-ws-long/preregistration.md).
  Result: **26 eviction waves / 273 msgs evicted / `909k` saved**, `reopen_rate=0.00% (0/273)`, `stub_imitation_count=0`, `cache_bust_tokens=0`; `prompt_tokens` median `−15.5%` (`p=0.625`), `peak_prompt` `−12.5%` (`p=0.375`), `cost_usd` `+8.7%` (`p=0.2754` — **confounded** by a 6× mid-run OpenRouter provider-routing rate shift from `$0.002–$0.003` to `$0.014–$0.018/Mtok`).
- **Paired Fork-Checkpoint A/B — Working Set Isolated (`n=18`, DeepSWE, `deepseek/deepseek-v4.1-flash-1214`, `$2.2735` total spend):**
  [SUMMARY.md](../bench/results/2026-12-18-fork-ws-full/SUMMARY.md) · [manifest.json](../bench/results/2026-12-18-fork-ws-full/manifest.json) · [preregistration.md](../bench/results/2026-12-18-fork-ws-full/preregistration.md).
  Result: median `cost_usd` `−1.0%` (`95% CI [−12.4%, +9.1%]`, Wilcoxon `p=0.3692`), median `prompt_tokens` `−3.6%` (`p=0.0737`), median `peak_prompt` `−5.8%` (`p=0.0385`), total arm spend `$0.9298` vs `$1.0044` (`−7.4%`), `stub_imitation_count=0`, `reopen_rate=0.00%` (only 6 eviction waves fired across 18 `armB` tasks under `max_turns=50`).
- **Paired Fork-Checkpoint Pilot (`n=6`, `$0.6516` total spend):**
  [SUMMARY.md](../bench/results/2026-12-18-fork-ws-pilot/SUMMARY.md) — median `cost_usd` `−27.8%` (`p=0.1562`), `prompt_tokens` `−35.0%`, `stub_imitation_count=0`.
- **`$0` Local Execution Layer (strictly separate from LLM tokens):**
  [LOCAL_EXECUTION_SUMMARY.md](../bench/results/2026-12-17-local-exec/LOCAL_EXECUTION_SUMMARY.md) — slow-tool fan-out (`K=8`: `24 -> 3` live calls, `87.5%` hit rate, `p50 181.0 -> 8.2 ms`) and MCP multiplexer pooling (`N=12`: `24 -> 2` procs, `488.1 -> 56.2 MB` VmRSS, `120 -> 25` FDs, `10214.4 -> 1348.7 ms`).

---


## Part 1 — Three-Arm Context-Efficiency Benchmark

**Generated:** 2026-07-21 (v0.8.14 — review workload only; write simulation fix in v0.8.15 does not affect read-only results)
**Model:** `deepseek/deepseek-v4-flash` via OpenRouter
**Workload:** `review` (repeated reads of 4 core files: cache.py, daemon.py, config.py, client.py — each truncated to 100 + 100 lines, ~7K tokens total per turn)
**Arms:** naive (full history), prefix (full history + provider prefix caching), toolrecall (context tracker drops clean files)
**Total runs:** 6 (239 turns), seed=42 interleaved per arm
**Agent:** Hermes Agent (Nous Research)
**Billed costs:** Verified with separate API keys per arm via OpenRouter dashboard

---

### Headline

**ToolRecall costs less per turn and survives more turns — the two are connected.**  \
At equal work, TR sends 9.5× fewer tokens, which means lower per-turn cost ($0.00167 vs $0.00284 — 41% cheaper at matched turns). But the **primary value is endurance**: TR runs 140 turns vs naive's 17 (8.2×) and the prefix arm's 19 (7.4×). Below the context wall, prefix caching also reduces cost. Above the wall (when naive/prefix exhaust), TR is the only arm that keeps running.

> **⚠️ The 450-turn cost comparison is scripted and its per-turn data is not in this repo.** `bench/workloads.py` defines a 450-turn mixed read/write `bugfix` workload; on it the Context Tracker arm billed 31% less than naive (**\$6.30 → \$4.36**, input + output tokens, **−46% prompt tokens**, DeepSeek V4 Flash, one billed key per arm). This measures the **Context Tracker**, not the forward proxy. The section below is a separate 100-turn run of the same workload family (naive exhausts at turn 35), so the two are not directly comparable — the reproducible artifacts here are the review table above and `bench/results/benchmark_raw.csv`.
>
> **Key insight:** ToolRecall and prefix caching are **additive**, not competing. TR sends fewer tokens (volume wins), prefix caches discounts the tokens you do send (rate wins). Both contribute to the final bill. TR saves money with **any** provider, with or without prefix caching. See [Cost Savings](COST_SAVINGS.md).

> **⚠️ Scope of the 7.4× endurance figure:** This benchmark runs on **Hermes Agent**, which owns its message loop and drops clean files from context after each turn via the Context Tracker. **Append-only harnesses (Claude Code, Cursor) cannot do this** — the context tracker is inert in those environments, and this endurance figure does not transfer. See [AGENT_COMPATIBILITY.md](AGENT_COMPATIBILITY.md#claude-code) for details.
>
> **⚠️ Workload-composition scope:** the review arm re-reads 4 files each turn, so **~100 % of its per-turn growth is clean file content** — the tracker's ideal case. On **240 real mixed sessions (48,125 turns, Hermes-managed window)** the clean-file share of per-turn input is **median ~11 %** (bytes 11.7 %), falling to **~9 % past 400 turns**. Read the 7.4× as this benchmark's best case, not a general endurance figure.

| Metric | naive | prefix | toolrecall | Advantage |
|--------|-------|--------|------------|-----------|
| Turns to exhaustion | 17 | 19 | **140** | **7.4× longer** |
| Request tokens @ turn 10 (turn-matched) | 76,430 | 72,133 | **8,077** | **9.5× less** |
| Request tokens @ turn 17 (naive exhausts) | 134,570 | ~125K | **11,723** | **11.5× less** |
| Per-turn growth | ~8,000 | ~7,700 | **~915** (~580 probe-free) | **~8.7× slower** |
| Cache hit rate (benchmark tool cache) | 100% | 100% | **99.3%** | — |
| Billed cost per turn | — | $0.00284 | **$0.00167** | reference only |

The cost per turn is lower, but this is a **secondary effect** — the primary value is endurance. TR survives 140 turns vs naive's 17 (7.4× longer) because clean file content is dropped after each turn, keeping context bounded. Without TR, sessions hit the context wall at ~17-19 turns regardless of prefix caching savings.

---

### Context Growth (Per-Turn Request Tokens)

| Turn | naive | prefix | toolrecall | Ratio (naive/TR) |
|------|-------|--------|------------|------------------|
| 1 | 52 | 52 | 52 | 1.0× |
| 5 | 29,831 | 29,899 | 5,477 | 5.4× |
| 10 | 76,430 | 72,133 | 8,077 | **9.5×** |
| 15 | 118,657 | 109,396 | 10,680 | **11.1×** |
| 17 (naive exhausts) | 134,570 | — | 11,723 | **11.5×** |
| 19 (prefix exhausts) | — | 134,317 | 12,250 | — |
| 50 | — | — | 31,783 | — |
| 100 | — | — | 105,664 | — |
| 140 (TR exhausts) | — | — | 128,006 | — |

Both naive and prefix exhaust at ~17-19 turns (128K context limit). ToolRecall survives **140 turns** — the context tracker drops clean file content each turn, keeping growth at ~915 tok/turn full-run average (~580 probe-free) vs ~8,000 for naive/prefix. On the bugfix workload (mixed reads+writes), TR growth climbs to ~1,500/turn during write phases when dirtied files can't be dropped.

---

### Session Endurance

| Metric | prefix | toolrecall | Multiplier |
|--------|--------|------------|------------|
| Turns to exhaustion | 19 | **140** | **7.4×** |
| Prompt tokens @ exhaustion | 145,369 | **~103,965** | — |
| Growth rate (steady state) | ~8,000/turn | **~580/turn** | **14× less** |
| Projected tokens @ 200 turns | impossible | **~110K** | still usable |

---

### Cross-Domain & Django Endurance (published suite)

The eight-domain non-coding suite and the endurance runs are published on
[toolrecall.dev/benchmark.html](https://toolrecall.dev/benchmark.html). `bench/results/HERMES_DJANGO_SUMMARY.md`
ships the aggregated Django summary tables in this repo, while the raw `.json`/`.csv` run
artifacts referenced there and the public-trajectory raw data are not committed in this repository.

**Django 5.1.4 — 20 sequential bug fixes in one continuous session** (Hermes, `deepseek-v4.1-flash-1017`,
`temperature=0`, 0 prefix-cache busts, 3 seeds, `offset`/`limit` vs `--full-reads`):

| Configuration | Solved | Baseline cost | ToolRecall cost | Saving |
|---|---|---|---|---|
| Option A — realistic `offset`/`limit` reads | 20/20 (s1, s2) · 0/20 (s3) | $0.1129 – $0.1366 | $0.0802 – $0.1132 | **12.0% – 41.3%** (median +$0.0229, crossover ~turn 33) |
| Option B — heavy context (`--full-reads`) | 20/20 all seeds | $0.1811 – $0.2099 | $0.0425 – $0.0492 | **76.6% – 78.3%** (median +$0.1553, crossover turn 7) |

**60-bug neutral-repo endurance** (`--rounds 3`, ~300–357 turns): 60/60 solved in both arms,
$0.44616 → $0.21596 — **−51.6% billed cost, −59.0% prompt tokens**.

**`mcp_blob`** (14 turns, whole CI log + schema blobs, 3 seeds): peak context 46K → 36K
(**−21%** on every seed); ~11% cost saving on s1 and s3, break-even on s2.

Median billed saving across the eight-domain suite is **−34%** (range −9.9% to −89.2%). Where it
does not pay: short chat loops and one-off shell turns (~0%), and sessions shorter than ~33 turns,
which end before the crossover point.

---

### Cache Layer (Benchmark Tool Cache)

Measured during the benchmark runs — across all 6 runs (239 turns), every file read went through `toolrecall.client.cached_read()`.

| Arm | Hits | Misses | Hit Rate |
|-----|------|--------|----------|
| naive | 124 | 0 | 100% |
| prefix | 140 | 0 | 100% |
| toolrecall | **717** | **5** | **99.3%** |
| **ALL ARMS** | **981** | **5** | **99.5%** |

ToolRecall's 5 misses happened during warm-up (first read of each file after daemon start). Every subsequent read hit the cache. The 99.3% rate matches the production daemon's lifetime counters.

---

### Real Cost (Billed, Not Estimated)

Each arm used a **separate OpenRouter API key** — these are actual billed amounts from the provider dashboard, not token-model estimates.

| Arm | Total billed | Turns | Cost per turn | Exhausted? |
|-----|-------------|-------|---------------|------------|
| prefix | **$0.0539** | 19 | $0.00284 | Yes (turn 19) |
| toolrecall | **$0.0485** | 29 | $0.00167 | No (turn limit) |

ToolRecall did **52% more work for 10% less money**. Normalized to equal turns (19): prefix=$0.0539, TR=~$0.0317 — a **41% saving**. In longer sessions the gap widens because prefix exhausts while TR keeps going.

---

### Bugfix Workload (Mixed Reads + Writes)

The review workload is TR's best case. Real sessions also write files — patches, edits, git operations that dirty files and invalidate cache entries.

| Turn | naive | toolrecall | Ratio |
|------|-------|------------|-------|
| 10 | 37,214 | 4,955 | 7.5× |
| 20 | 73,048 | 10,432 | 7.0× |
| 30 | 113,396 | 15,925 | 7.1× |
| 35 (naive exhausts) | — | 18,614 | — |
| 100 | — | 54,986 | — |

**86% fewer tokens per turn at turn 30.** Naive exhausted at 35, TR completed all 100 turns with only 55K request tokens — 57% of context budget left. Writes reduce savings (86% vs 92% in review), but session still survives **~3× longer**.

---

### Production Session Estimate

Modeled from a real 13-hour development session (Hermes, 827 tool calls, MCP Multiplexer build):

| Scenario | Turns | Writes | Without TR | With TR | Savings |
|----------|-------|--------|------------|---------|---------|
| Real debug loop | 10 | 5 | 63,326 tok | 40,270 tok | **36.4%** |
| Read-only (extrapolated) | 50 | 0 | ~3.2M tok | ~55K tok | **~98%** |

The 36.4% is modeled (the "Without TR" column estimates what each call would have cost if the full tool output were sent). Hit rate was 89% across 827 calls.

---

### Methodology

Three arms, interleaved per seed: naive → prefix → toolrecall → naive → ...

| Arm | Behaviour | What it measures |
|-----|-----------|------------------|
| naive | Full conversation history every turn. No dropping. | Worst-case token growth — the snowball problem |
| prefix | Full history every turn, same as naive. Relies on provider prefix caching. | Honest baseline — what you get from just having your provider do prefix caching |
| toolrecall | After each turn, drops content of clean (read-only) files from context. | ToolRecall's mechanism — bounded context growth |

**Key metric:** `request_tokens` — self-counted via tiktoken (cl100k_base) before every LLM call. This measures what the provider actually receives, not what it bills for.

#### Industry context

[SWE-bench](https://www.swebench.com/) is the standard benchmark for coding agent task completion (patch resolution on real GitHub issues). [Hermes Agent](https://hermes-agent.nousresearch.com/docs) is regularly evaluated on SWE-bench Lite and SWE-bench Verified alongside Claude Code, Codex, and other agents. ToolRecall's benchmark is **complementary** — it measures *context efficiency* (token growth, session endurance, cache hit rate) rather than task completion, isolating the mechanism that determines whether long agent sessions stay viable.

#### Charts

- `fig1_context_growth.png` — per-turn request_tokens for all three arms
- `fig2_ratio.png` — prefix vs toolrecall side-by-side + ratio (dual panel)
- `fig3_warmup.png` — tool cache hit rate over time

---

### What NOT to Claim from This Benchmark

- **"ToolRecall saves 31% on any task."** These are scripted benchmarks on one model (DeepSeek V4 Flash). Real agent tasks vary in file sizes, write patterns, and reuse ratios.
- **"ToolRecall is cheaper than provider prefix caching."** This is naive vs TR, not "TR vs prefix caching." Prefix caching is available to both — the advantage comes from sending fewer total tokens, not from more efficient caching.
- **"Bounded context growth."** Context still grows linearly — just slower (~100-120 tok/turn vs ~200-300 for naive). It is not bounded in the mathematical sense.
- **"These completion tokens mean better/worse quality."** Completion counts varied erratically (−4% to +150%). This benchmark measures token consumption, not task quality — "completed" means the harness didn't hit the context cap, not that the task was solved correctly.
- **"Benchmark predicts production savings."** The scripted workloads rotate through a fixed file pool. Real-world workloads have longer file lists and inconsistent reuse patterns.

#### Reproduction

```bash
cd ~/toolrecall
rm -f ~/.toolrecall/benchmark.db*
PYTHONPATH=~/toolrecall /tmp/bench-env/bin/python3 bench/run_arm.py naive review --seed 42 --max-turns 500
PYTHONPATH=~/toolrecall /tmp/bench-env/bin/python3 bench/run_arm.py prefix review --seed 42 --max-turns 500
PYTHONPATH=~/toolrecall /tmp/bench-env/bin/python3 bench/run_arm.py toolrecall review --seed 42 --max-turns 500

# Analyze
PYTHONPATH=~/toolrecall /tmp/bench-env/bin/python3 bench/analyze.py
```

Requirements:
- ToolRecall daemon running (`toolrecall status`)
- `/tmp/bench-env` with tiktoken + numpy + pandas + matplotlib + scipy
- `OPENROUTER_API_KEY` in `~/.hermes/.env`

## Part 2 — Real-Agent Debug Loop (early, n=1)

**Setup:** a Hermes agent fixing bugs in ToolRecall's own code — 10 turns,
5 writes, one run (n=1), July 2026.

**Result:** 63,326 input tokens without ToolRecall → 40,270 with it (−36.4 %).

Every write invalidates the cached copy of the edited file, so an edit-heavy
session saves less than the read-only workloads above. This is a single early
run on an older release; the [Bugfix Workload](#bugfix-workload-mixed-reads--writes)
section and the SWE-bench parts below are the measured, repeated successors.


## Part 3 — SWE-bench Lite Sprints (Hermes, Antigravity, Claude Code)

**Runner:** `bench/ab_swebench_sprint.py` (and `bench/ab_deepswe.py` for DeepSWE v1.1)
**Delta convention:** Negative percentages (`-X%`) always mean **lower** cost, tokens, or wall time than baseline; positive percentages (`+X%`) mean **higher**.

---

#### 1. The Four Arms

All 4 arms solve the exact same N real Django SWE-bench Lite issues (default 5: `django__django-15738`, `15996`, `16595`, `16820`, `17087`), each checked out at its own `base_commit` under `<arm_dir>/repos/<instance_id>/` and graded independently by `grade_dj.py`:

1. **`continuous_baseline`** — 1 continuous session across all 5 issues (`--continue` on Hermes, `--conversation` on Antigravity, `--resume` on Claude Code), unmodified agent.
2. **`separate_5_sessions`** — 5 fresh sessions (1 issue per session), unmodified agent (manual `/clear` baseline).
3. **`continuous_compact`** — 1 continuous session + **zero-MCP Recall Compaction**:
   - **Hermes:** `toolrecall-spill` + `[spill] compact = true, file_dir = "<tr_data>/compact_out"` (no `mcp_servers.toolrecall` schema bloat; slices read via native `read_file`).
   - **Antigravity:** `.agents/hooks.json` with `TOOLRECALL_AGY_COMPACT=1` & `TOOLRECALL_AGY_COMPACT_FILES=1`.
   - **Claude Code:** `--settings claude_settings.json` with `TOOLRECALL_CC_COMPACT=1` & `TOOLRECALL_CC_COMPACT_FILES=1`.
4. **`continuous_isolation`** — `continuous_compact` + explicit per-issue subagent delegation (`delegate_task` on Hermes, `invoke_subagent` on Antigravity, `Agent` on Claude Code).

---

#### 2. Metrics Reported

- **Pass rate:** `passed_issues / total_issues` via official `~/bench-data/swe-dj/grade_dj.py` (`f2p=0 p2p=0`).
- **Token & cost comparison vs BOTH references:** `% vs continuous_baseline` AND `% vs separate_5_sessions`.
- **Wall-clock breakdown:** `bootstrap_s` (measured once before solving so isolated Hermes venv bootstrap doesn't skew `separate_5_sessions`), `solve_wall_s`, `total_wall_s`, and `per_issue_wall_s` (to observe context-latency growth across issues 1→5).

---

#### 3. Commands

```bash
# Dry-run across all 3 agents (real checkouts + official hidden tests, $0 LLM spend)
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents hermes,antigravity,claude --issues 2 --dry-run --out-dir /tmp/tr-sprint-dryrun

# Live run (example: one agent at a time or all 3 under explicit spend cap)
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents antigravity --issues 5 --live --confirm-spend --out-dir /tmp/tr-sprint-agy-live
```

---

#### 4. Measured Results & Conclusions (5-Issue vs 20-Issue)

Run on 2026-11-23 across **Claude Code (`sonnet`)**, **Antigravity (`gemini-4-hydrogen-medium`)**, and **Hermes (`deepseek/deepseek-v4.1-flash-1017`)**.

##### 5-Issue Sprint (`django__django-15738, 15996, 16595, 16820, 17087`)

| Agent | Arm | Pass | Cost / Weighted | vs Cont Base | Prompt Tok | Solve Wall | Compacted / Subagents |
|---|---|---:|---:|---:|---:|---:|---:|
| **Claude** | `continuous_baseline` | 3/5 | `$0.5422` | `0.0%` | `1,815,486` | `426.0s` | `0` / `0` |
| | `separate_5_sessions` | 3/5 | `$0.7681` | `+41.7%` | `1,898,257` | `561.0s` | `0` / `0` |
| | `continuous_compact` | 4/5 | `$0.6391` | `+17.9%` | `2,050,529` | `531.7s` | `3` / `0` |
| | `continuous_isolation` | 4/5 | `$0.6146` | `+13.3%` | `1,967,655` | `604.8s` | `3` / `0` |
| **Antigravity** | `continuous_baseline` | 3/5 | `944,542 wtok` | `0.0%` | `4,740,043` | `738.8s` | `0` / `0` |
| | `separate_5_sessions` | 3/5 | `1,212,822 wtok` | `+28.4%` | `4,491,853` | `1038.8s` | `0` / `0` |
| | `continuous_compact` | 3/5 | `1,077,033 wtok` | `+14.0%` | `6,108,511` | `852.1s` | `2` / `0` |
| | `continuous_isolation` | 3/5 | `1,160,911 wtok` | `+22.9%` | `4,850,560` | `749.1s` | `3` / `5` |
| **Hermes** | `continuous_baseline` | 5/5 | `$0.1044` | `0.0%` | `8,118,869` | `620.4s` | `0` / `0` |
| | `separate_5_sessions` | 5/5 | `$0.0653` | `-37.5%` | `3,896,460` | `903.7s` | `0` / `0` |
| | `continuous_compact` | 4/5 | `$0.0643` | `-38.4%` | `4,751,017` | `362.0s` | `15` / `0` |
| | `continuous_isolation` | 5/5 | `$0.0921` | `-11.8%` | `6,720,286` | `632.4s` | `13` / `0` |

##### 20-Issue Sprint (`15738`–`17087`, `181`–`364` turns depending on agent/arm)

| Agent | Arm | Pass | Cost / Weighted | vs Cont Base | Prompt Tok | Turns | Solve Wall | Compacted / Subagents |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **Claude** | `continuous_baseline` | 16/20 | `$1.7359` | `0.0%` | `8,207,919` | `115` | `2049.0s` | `0` / `0` |
| | `separate_5_sessions` *(20 sess)* | 15/20 | `$1.9762` | `+13.8%` | `3,543,972` | `140` | `2152.2s` | `0` / `0` |
| | `continuous_compact` | 17/20 | `$1.6931` | `-2.5%` | `8,454,459` | `118` | `2343.8s` | `3` / `0` |
| | `continuous_isolation` | 18/20 | `$1.9551` | `+12.6%` | `6,578,259` | `93` | `2211.7s` | `5` / `1` |
| **Antigravity** | `continuous_baseline` | 17/20 | `4,050,246 wtok` | `0.0%` | `28,907,814` | `181` | `2396.7s` | `0` / `0` |
| | `separate_5_sessions` *(20 sess)* | 17/20 | `3,254,101 wtok` | `-19.7%` | `10,824,760` | `350` | `3677.4s` | `0` / `0` |
| | `continuous_compact` | 17/20 | `4,554,088 wtok` | `+12.4%` | `34,173,703` | `216` | `2851.6s` | `8` / `0` |
| | `continuous_isolation` | 17/20 | `4,700,180 wtok` | `+16.1%` | `27,382,029` | `332` | `2469.2s` | `27` / `20` |
| **Hermes** | `continuous_baseline` | 20/20 | `$0.2233` | `0.0%` | `19,159,733` | `198` | `2324.8s` | `0` / `0` |
| | `separate_5_sessions` *(20 sess)* | 20/20 | `$0.1651` | `-26.1%` | `9,566,032` | `364` | `3652.7s` | `0` / `0` |
| | `continuous_compact` | 18/20 | `$0.5780` | `+158.8%` | `50,942,381` | `337` | `4296.7s` | `36` / `0` |
| | `continuous_isolation` | 20/20 | `$0.3203` | `+43.4%` | `27,479,348` | `243` | `2054.1s` | `11` / `0` |

##### Key Conclusions & Recommendations
- **Keep `[recall]` and `[spill]` opt-in (`enabled = false` by default):**
  - On **Antigravity**, compaction (`+12.4%` wtok) and isolation (`+16.1%` wtok, `20` subagents) added token overhead with zero pass-rate gain (`17/20` flat).
  - On **Hermes**, `toolrecall-spill` compaction caused extra `read_file` turns (`337` vs `198`), doubling output tokens and driving cost from `$0.2233` to `$0.5780` (`18/20`, `1` timeout). Fresh sessions were cheapest (`$0.1651`, `20/20`) while `continuous_isolation` was fastest (`2054.1s`, `20/20`, `$0.3203`).
  - On **Claude Code (`sonnet`)**, long 20-issue continuous runs improved with compaction (`17/20`, `$1.6931`) and isolation (`18/20`, `0` timeouts, `$1.9551`).
- See [COMPACTION_AND_ISOLATION.md](COMPACTION_AND_ISOLATION.md) for the ON/OFF decision guide and targeted opt-in use cases.

---

#### 5. 40-Issue Continuous SWE-bench Lite Crossover Results

Run on 2026-11-26 across all `40` verified Django instances in `~/bench-data/swe-dj/inst/` (`continuous_baseline` vs `continuous_compact` with native agent auto-compaction ON). For Hermes (`deepseek/deepseek-v4.1-flash-1017`), the spill threshold was raised from `4 KB` to `16 KB` (`--hermes-spill-max-bytes 16384`) alongside `--hermes-dedup`.

##### Summary Table

| Agent | Arm | Pass | Cost (`$`) | vs Baseline | Prompt Tok | vs Baseline | Turns | Max PT | Native Comp | Compacted | Dedup Tok | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Claude** (`sonnet`) | `continuous_baseline` | **34/40** | `$3.6493` *(1)* | `0.0%` | `18,989,769` | `0.0%` | `205` | `198,465` | `0` | `0` | `0` | `2328.6s` |
| | `continuous_compact` | 33/40 | **`$3.1270`** *(1)* | **`-14.3%`** | `18,206,312` | `-4.1%` | `189` | `176,526` | `0` | `4` | `0` | `2634.9s` |
| **Hermes** (`deepseek-v4.1-flash`) | `continuous_baseline` | **40/40** | `$0.8593` | `0.0%` | `79,655,904` | `0.0%` | `402` | `349,582` | `0` | `0` | `0` | `4100.2s` |
| | `continuous_compact` (`16KB`) | **40/40** | **`$0.7650`** | **`-11.0%`** | `68,950,646` | `-13.4%` | `378` | `348,359` | `0` | `2` | `0` | `4210.1s` |

*(1) Claude JSONL API-equivalent list-rate estimates: `$8.2814` baseline vs `$7.0204` (`-15.2%`) ToolRecall (`cache_read_ratio`: `99.11%` vs `99.08%`).*

##### Crossover Curves (Turn Buckets)

- **Claude Code (`sonnet`) — Sustained cost crossover: Turn `107`**

| Turn Bucket | Baseline Cum `$` | ToolRecall Cum `$` | Delta (`$`) | Cost Δ % |
|---|---:|---:|---:|---:|
| `1-50` | `$0.4548` | `$0.4404` | `-$0.0144` | `-3.2%` |
| `51-100` | `$1.1731` | `$1.1477` | `-$0.0254` | `-2.2%` |
| `101-150` | `$2.1842` | `$2.1541` | `-$0.0300` | `-1.4%` |
| `151-200` | `$3.4992` | `$3.1270` | `-$0.3722` | `-10.6%` |
| `201+` | `$3.6493` | `$3.1270` | `-$0.5223` | **`-14.3%`** |

- **Hermes (`deepseek/deepseek-v4.1-flash-1017`, `16 KB` threshold) — Sustained cost crossover: Turn `82`**

| Turn Bucket | Baseline Cum `$` | ToolRecall Cum `$` | Delta (`$`) | Cost Δ % |
|---|---:|---:|---:|---:|
| `1-50` | `$0.0290` | `$0.0319` | `+$0.0029` | `+10.0%` |
| `51-100` | `$0.0828` | `$0.0805` | `-$0.0023` | `-2.8%` |
| `101-150` | `$0.1566` | `$0.1509` | `-$0.0056` | `-3.6%` |
| `151-200` | `$0.2526` | `$0.2463` | `-$0.0062` | `-2.5%` |
| `201+` | `$0.8593` | `$0.7650` | `-$0.0943` | **`-11.0%`** |

##### Honest Conclusions from the 40-Issue Run
1. **Raising Hermes's spill threshold (`4 KB → 16 KB`) reversed the regression:** On 20 issues at `4 KB`, `36` spills forced extra `read_file` turns (`337` vs `198`, `$0.5780` vs `$0.2233`, `18/20`). At `16 KB` across 40 issues, only `2` giant payloads spilled, Hermes took **fewer** turns (`378` vs `402`), held **`40/40` (`100%`)**, and cut billed cost by **`-11.0%`** (`$0.7650` vs `$0.8593`, **`-13.4%` prompt tokens**), crossing over at **Turn `82`**.
2. **Claude Code stayed cheaper after Turn 107:** Compaction cut cumulative billed cost by **`-14.3%`** (`$3.1270` vs `$3.6493`, `189` vs `205` turns, `max_pt` `176.5k` vs `198.5k`), with `33/40` passed vs `34/40` baseline.
3. **Mechanisms observed honestly:** Even at 40 issues (`378–402` Hermes turns / `189–205` Claude turns, peak prompts `198k–350k`), neither baseline triggered a native compaction (`native_comp = 0`), and `dedup_tokens` on Hermes was `0` (distinct Django tickets rarely repeat unchanged `>= 800`-char blocks across issues). The cost gains came from avoiding the `4 KB` re-read penalty while trimming oversized payloads (`2` Hermes spills `> 16 KB`, `4` Claude compactions) so total turns and prompt growth stayed lower.

---

#### 6. `n=3` Paired 20-Issue Continuous SWE-bench Benchmark — Hermes Tier 1 Working Set + `16 KB` Spill

Run on 2026-11-27 on Hermes (`deepseek/deepseek-v4.1-flash-1017` via OpenRouter, `r ≈ 0.10` cached rate) comparing unmodified `continuous_baseline` against `continuous_compact` with **`16 KB` file-backed spill + Tier 1 `hermes-working-set`** (`trigger=60k`, `target=20k`, `min_batch=25k`, `cache_ratio=0.10`, `protect_last=6`, `expected_turns=20`, `evict_ephemeral=true`, `evict_superseded_files=true`, `min_ephemeral_chars=384`, sticky state enabled).

- **Design (`n=3` paired continuous sprints, 60 graded tasks per arm):**
  - `run1_ab_0_20`: AB order (`continuous_baseline,continuous_compact`), issues `1..20` (`--issue-offset 0`)
  - `run2_ba_20_40`: BA order (`continuous_compact,continuous_baseline`), issues `21..40` (`--issue-offset 20`, **disjoint** from Run 1: `0` overlap, covering all `40` unique Django instances across Runs 1+2)
  - `run3_ab_seed42`: AB order (`continuous_baseline,continuous_compact`), 20 shuffled issues (`--shuffle-seed 42`)

```bash
# Reproducible paired invocation (example: Run 2 BA disjoint half)
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents hermes --arms continuous_compact,continuous_baseline \
  --issues 20 --issue-offset 20 --live --confirm-spend --max-spend-usd 1.5 \
  --cleanup-arm-repos --hermes-spill-max-bytes 16384 --hermes-working-set \
  --swe-dir ~/bench-data/swe-dj --out-dir /tmp/tr-swe20-ws-n3/run2_ba_20_40
```

##### Per-Run Results

| Run (Order & Slice) | Arm | Pass | Cost (`$`) | USD Δ | Prompt Tok | PT Δ | Peak / End PT | Cache Read % | Turns | Out Tok | Spills | WS Evictions (Msgs, Est Tok) | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `run1_ab_0_20` (AB, `1..20`) | `continuous_baseline` | 20/20 | `$0.2472` | `0.0%` | `21,434,798` | `0.0%` | `171,366` | `99.24%` | `220` | `57,282` | `0` | `0` (`0`, `0`) | `1683.3s` |
| | `continuous_compact` | 20/20 | **`$0.1488`** | **`-39.8%`** | `11,769,141` | **`-45.1%`** | **`114,075`** | `97.71%` | `167` | `48,146` | `2` | `3` (`138`, `98,188`) | `1310.2s` |
| `run2_ba_20_40` (BA, `21..40`) | `continuous_baseline` | 20/20 | `$0.1762` | `0.0%` | `14,912,598` | `0.0%` | `159,067` | `98.97%` | `179` | `46,081` | `0` | `0` (`0`, `0`) | `1215.8s` |
| | `continuous_compact` | 19/20 | `$0.2401` | `+36.3%` | `19,592,730` | `+31.4%` | **`136,339`** | `98.66%` | `238` | `74,736` | `1` | `2` (`112`, `55,531`) | `1704.4s` |
| `run3_ab_seed42` (AB, `seed=42`) | `continuous_baseline` | 20/20 | `$0.2589` | `0.0%` | `22,738,278` | `0.0%` | `190,384` | `99.18%` | `224` | `53,428` | `0` | `0` (`0`, `0`) | `1189.7s` |
| | `continuous_compact` | 20/20 | **`$0.1358`** | **`-47.6%`** | `11,168,845` | **`-50.9%`** | **`96,683`** | `98.49%` | `186` | `39,422` | `1` | `1` (`76`, `30,702`) | `958.9s` |

- **Crossover turns:** Turn `117` (Run 1), Turn `127` temporary crossover before Turn 151+ stochastic expansion (Run 2), Turn `27` (Run 3).
- **Reliability audit:** `0` timeouts, `0` HTTP 400 / `tool_call_id` / schema stderr errors across all 6 arm logs, and **`0` `ws_evicted` page-ins** across all 3 ToolRecall runs (`1` `compact_out` spill page-in in Run 1; `0` in Runs 2 & 3). Sticky state matched evicted messages 1:1 (`138`, `112`, `76` keys).

##### `n=3` Summary (Mean ± Sample SD `[ddof=1]`, Range, and Pooled 60-Issue Totals)

| Metric | `continuous_baseline` (Mean ± SD) | `continuous_compact` (Mean ± SD) | Paired Δ Mean ± SD (Range) | Pooled (60 issues/arm) |
|---|---:|---:|---:|---|
| **Pass rate (`/20`)** | `20.00 ± 0.00` | `19.67 ± 0.58` | `-0.33 ± 0.58` (`19..20`) | `60/60` vs `59/60` |
| **Billed USD** | `$0.2274 ± $0.0448` | **`$0.1749 ± $0.0568`** | **`-17.0% ± 46.3%`** (`-47.6% .. +36.3%`) | `$0.6823` vs **`$0.5247`** (**`-23.1%`**) |
| **Prompt tokens** | `19,695,225 ± 4,192,840` | **`14,176,905 ± 4,699,836`** | **`-21.5% ± 45.9%`** (`-50.9% .. +31.4%`) | `59,085,674` vs **`42,530,716`** (**`-28.0%`**) |
| **Peak / End PT** | `173,606 ± 15,778` | **`115,699 ± 19,878`** | **`-32.3% ± 17.5%`** (`-14.3% .. -49.2%`) | Peak cut on **3/3 runs** |
| **Cache read %** | `99.13% ± 0.14%` | `98.29% ± 0.51%` | `-0.84pp` | Healthy (`97.7%–98.7%`) |
| **Turns** | `207.7 ± 24.9` | `197.0 ± 36.8` | — | `623` vs `591` turns |
| **Output tokens** | `52,264 ± 5,691` | `54,101 ± 18,395` | — | `156,791` vs `162,304` |
| **Solve wall (s)** | `1362.9s ± 277.8s` | `1324.5s ± 373.0s` | `-0.5% ± 35.2%` | `4088.8s` vs `3973.5s` (**`-2.8%`** faster) |
| **WS evictions** | `0` | `2.00 ± 1.00` waves (`108.7 ± 31.1` msgs) | `61,474 ± 34,133` est. tok/run | `6` waves, `326` msgs, `184,421` est. tok |

##### Honest Takeaways
1. **Peak context drops reliably (`3/3` runs, `-32.3% ± 17.5%`):** Even in Run 2 where the agent took `+59` more turns, Working Set held Peak PT `22.7k` lower than baseline (`136.3k` vs `159.1k`).
2. **Offline counterfactual replay predicts turn-matched runs accurately:** In Run 1 (`-39.8%` USD / `-45.1%` PT) and Run 3 (`-47.6%` USD / `-50.9%` PT), live reductions matched the `-36% to -51%` Tier 1 replay forecast, with zero re-read loops (`0` `ws_evicted` page-ins) and `97.7%–98.7%` cache read ratio.
3. **LLM trajectory variance dominates `n=1` cost on DeepSeek Flash (`SD ≈ ±46pp`):** In Run 2 (`run2_ba_20_40`), ToolRecall suffered `+62%` more output tokens (`74,736` vs `46,081`) and `238` vs `179` turns; forensically, issues `3/20` (`django__django-16631`, the sole `f2p=1` miss at `cum_turns=40`) and `7/20` had already added `+12` turns *before* Wave 1 ever fired (mid-issue `8/20`), and `16816`/`16820` (`33`/`24` vs `11`/`9` baseline turns) showed zero `ws_evicted` or `compact_out` re-reads. Pooling all 60 issues gives **`-23.1%` USD** (`$0.5247` vs `$0.6823`), **`-28.0%` prompt tokens**, **`-32.3%` mean peak PT**, **`59/60` vs `60/60` passed**, and **`-2.8%` faster wall time** at `$1.2070` total spend.

---

#### 7. 40-Issue Continuous SWE-bench Benchmark — Claude Code (`sonnet`) + Proxy Tier 1 Working Set

Run on 2026-11-28 using Claude Code (`sonnet` via subscription credentials routed through ToolRecall's opt-in HTTP forward proxy `ANTHROPIC_BASE_URL` for `continuous_compact`) across all `40` verified Django instances in `~/bench-data/swe-dj/inst/`. The `continuous_compact` arm paired Claude's `PreToolUse` compaction hook (`compacted_count=8`) with proxy Tier 1 Working Set eviction (`--claude-working-set`: `trigger=25,000`, `target=10,000`, `min_batch=10,000`, `cache_ratio=0.10`, `protect_last=6`, `expected_turns=20`, `evict_ephemeral=true`, `evict_superseded_files=true`, `min_ephemeral_chars=384`, sticky state enabled).

```bash
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents claude --arms continuous_baseline,continuous_compact --issues 40 \
  --live --confirm-spend --max-spend-usd 0 --cleanup-arm-repos \
  --claude-working-set \
  --swe-dir ~/bench-data/swe-dj --out-dir /tmp/tr-swe40-claude-ws
```

##### Summary Comparison (`40` Issues, `claude` / `sonnet`)

| Run / Arm | Pass | CLI Cost (`$`) | API List Est (`$`) | Prompt Tok | Cache Read % | Cache Write Tok | Peak PT | Turns | Out Tok | Hook Comp | WS Evictions (Blocks, Est Tok) | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Baseline (`2026-11-28`)** `continuous_baseline` | **36/40** | `$3.0272` | `$6.8016` | `17,699,845` | `99.07%` | `164,207` | `173,658` | `186` | `61,611` | `0` | `0` (`0`, `0`) | `1607.7s` |
| **WS + Hook (`2026-11-28`)** `continuous_compact` | **36/40** | `$4.4759` (`+47.9%`) | `$8.1973` (`+20.5%`) | `17,736,060` (`+0.2%`) | `97.23%` | `490,379` | **`140,443`** (**`-19.1%`**) | `219` (`+33`) | `78,884` (`+28.0%`) | `8` | `4` (`109`, `41,082`) | `1780.3s` |
| *Ref (Sec 5, `2026-11-26`)* `continuous_compact` *(hook only)* | *33/40* | *`$3.1270`* | *`$7.0204`* | *`18,206,312`* | *`99.08%`* | — | *`176,526`* | *`189`* | *`65,391`* | *`4`* | *`0`* | *`2634.9s`* |

- **Pass parity & reliability:** Both arms passed **`36/40`** (`django__django-16816` & `16820` passed only in ToolRecall; `15738` & `15996` passed only in baseline; `16502` & `16667` failed in both). Zero timeouts (`0/80` runs), `0` `stderr` bytes, `0` HTTP 400/422/proxy errors across all `220` proxied requests in `proxy_usage.csv`, **`0` `ws_evicted` page-ins**, and `109/109` evicted blocks matched 1:1 with `working_set_state.json`.

##### Turn Buckets & Wave Telemetry (`continuous_compact` Sustained Crossover: None Observed)

| Turn Bucket | Base Cum `$` | TR Cum `$` | CLI Δ (`$`) | Base API Est `$` | TR API Est `$` | Base Cache % | TR Cache % | TR `cw` Tok |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `1-50` | `$0.4498` | `$0.6091` | `+$0.1593` (`+35.4%`) | `$1.0106` | `$1.1155` | `97.6%` | `96.1%` | `75,709` |
| `51-100` | `$1.1479` | `$1.3657` | `+$0.2178` (`+19.0%`) | `$2.5792` | `$2.5012` | `98.9%` | `98.6%` | `42,407` |
| `101-150` | `$2.1359` | `$2.4242` | `+$0.2883` (`+13.5%`) | `$4.7991` | `$4.4397` (`-7.5%`) | `99.3%` | `97.7%` | `104,444` |
| `151-200` | `$3.0272` | `$3.7638` | `+$0.7366` (`+24.3%`) | `$6.8016` | `$6.8932` | `99.5%` | `97.6%` | `134,436` |
| `201+` *(19 turns)* | `$3.0272` | `$4.4759` | `+$1.4487` (`+47.9%`) | `$6.8016` | `$8.1973` | — | `94.7%` | `133,383` |

| Wave | Turn | JSONL Msg Slice | Blocks Evicted | PT Drop (`[t-1] → [t]`) | Proxy Est `tail_tokens` | Actual Anthropic `cr` | Actual Anthropic `cw` (`1.25×`) | Turn CLI `$` / API Est `$` |
|---:|---:|---|---:|---:|---:|---:|---:|---:|
| `1` | `49` | `3..114` | `27` | `54,658 → 40,547` (`-14,111`) | `8,146` | `11,014` | `29,529` | `$0.0632` / `$0.1158` |
| `2` | `123` | `128..309` | `29` | `98,609 → 81,459` (`-17,150`) | `22,303` | `11,014` | `70,443` | `$0.1498` / `$0.2743` |
| `3` | `172` | `313..422` | `25` | `118,822 → 105,806` (`-13,016`) | `14,720` | `11,014` | `94,788` | `$0.1968` / `$0.3605` |
| `4` | `214` | `433..536` | `28` | `140,443 → 127,307` (`-13,136`) | `9,631` | `11,014` | `116,291` | `$0.2408` / `$0.4411` |

##### Honest Takeaways & Root Cause of Cost Regression
1. **Peak context fell `-19.1%` without harming pass rate or cache-hit mechanics:** Working Set cut `Max PT` from `173,658` to `140,443`, held `36/40` pass parity, required `0` `ws_evicted` page-ins, and kept `0` HTTP/schema errors across `109` Anthropic `tool_result` block replacements.
2. **Anthropic explicit `cache_control` breakpoints broke the `tail_tokens` cost model on Waves 2–4:** Unlike OpenRouter/DeepSeek's positional KV prefix caching (Section 6, where Waves 2+ retain cached blocks up to `first_cut` with no `1.25×` write tax), Claude Code only places `cache_control: {"type": "ephemeral"}` at `tools + static system` (`11,014` tokens) and the sliding tail — not at mid-history wave boundaries. Consequently, mutating *any* later slice (`msg 128..309`, `313..422`, `433..536`) forced Anthropic `cache_read` all the way back to **`11,014`** on **all 4 waves**, charging **`311,051` `cache_write` tokens at `1.25×` (`$1.17` API list est for `cw` alone; `$1.19` total across those 4 turns)** vs the **`54,800` `tail_tokens`** assumed by `plan_eviction()`! Wave 4 alone paid `116,291` `cw` tokens at Turn `214` with only `5` turns remaining.
3. **Stochastic turn variance compounded the cache-write tax:** Before Wave 1 even fired at Turn `49`, `continuous_compact` had already taken `+10` turns (`48` vs `38`) and `+3,983` output tokens on issues `1..4`, finishing at `219` vs `186` turns (`+33` turns, `+17,273` output tokens). Between Turns `51` and `150`, working-set shrinkage temporarily pushed ToolRecall ahead of baseline in API list-rate spend (`$4.4397` vs `$4.7991`, `-7.5%`), before Wave 3 (`94.8k cw`), Wave 4 (`116.3k cw`), and late turn growth reversed it.
4. **Implication for Anthropic proxy eviction:** On providers using explicit `cache_control` breakpoints and `1.25×` cache-write billing (without rolling mid-history breakpoints injected right before `first_cut`), multi-wave proxy eviction must budget `tail_tokens ≈ resident_after - static_prefix` rather than `resident - prefix_before_cut` — otherwise Waves 2+ repeatedly re-bill the entire conversation prefix!

---

#### 8. 40-Issue Continuous SWE-bench Benchmark — Claude Code (`sonnet`) v2: Pinned Breakpoints + `tool_use` Eviction

Run on 2026-11-28 on Claude Code (`claude-sonnet-5-5` via subscription credentials routed through ToolRecall's forward proxy `ANTHROPIC_BASE_URL`) across all `40` verified Django instances in `~/bench-data/swe-dj/inst/`.

- **What changed from Section 7 (v1 → v2):**
  1. **Assistant `tool_use` input eviction (`evict_tool_inputs=true`, `min_tool_input_chars=384`):** Losslessly evicts bulky string fields (mainly long `Bash` heredoc commands) while keeping keys, paths, and `thinking` blocks + signatures untouched.
  2. **4-slot Anthropic pinned breakpoint (`pin_anthropic_breakpoint=true`):** Relocates Claude Code's redundant `messages[-2]` cache slot (`{"type": "ephemeral", "ttl": "1h"}`) to the frozen prior-wave boundary (`messages[pin_idx]`) so Wave 2+ hits the prior compacted prefix cleanly instead of falling back to `11k`.
  3. **Calibrated `2.0×` 1h-TTL cost gate & thresholds:** `trigger=30,000`, `target=10,000`, `min_batch=15,000`, `cache_ratio=0.10`, `protect_last=6`, `expected_turns=20`, paired with Claude `PreToolUse` compaction hooks (`compacted_count=11`).
- **Execution note:** Both arms ran at `7c8e305` on the same day. The initial paired run completed `continuous_baseline` cleanly (`35/40`) and aborted `continuous_compact` mid-issue `8` upon hitting the 5-hour subscription limit (`16:30 UTC` reset); `continuous_compact` was re-run completely fresh across all `40` issues immediately after the `16:30 UTC` reset.

```bash
# Baseline (7c8e305, /tmp/tr-swe40-claude-ws-v2)
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents claude --arms continuous_baseline --issues 40 \
  --live --confirm-spend --max-spend-usd 0 --cleanup-arm-repos \
  --swe-dir ~/bench-data/swe-dj --out-dir /tmp/tr-swe40-claude-ws-v2

# Compact v2 (7c8e305, /tmp/tr-swe40-claude-ws-v2-compact, post-16:30 UTC reset)
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents claude --arms continuous_compact --issues 40 \
  --live --confirm-spend --max-spend-usd 0 --cleanup-arm-repos \
  --claude-working-set \
  --swe-dir ~/bench-data/swe-dj --out-dir /tmp/tr-swe40-claude-ws-v2-compact
```

##### Summary Comparison (`40` Issues, `claude` / `sonnet`)

| Run / Arm | Pass | CLI Cost (`$`) *(1)* | 5m API Est (`$`) | 1h API Est (`$`) *(2)* | Prompt Tok | Cache Read % | `cw` (`1h`) Tok | Peak PT | Turns | Out Tok | WS Evictions (Items, Est Tok) | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Baseline v2 (`7c8e305`)** | 35/40 | **`$3.3099`** | `$7.4540` | `$7.8557` | `19,450,720` | `99.08%` | `178,522` | `187,973` | `191` | `66,790` | `0` (`0`, `0`) | `1616.3s` |
| **WS v2 + Hook (`7c8e305`)** | **36/40** | `$3.4588` (`+4.5%`) | **`$6.8872`** (**`-7.6%`**) | **`$7.5366`** (**`-4.1%`**) | **`15,313,198`** (**`-21.3%`**) | `98.19%` | `288,589` | **`131,367`** (**`-30.1%`**) | `207` (`+16`) | `73,791` (`+10.5%`) | `3` (`139`: `54` `ti:` + `85` `tr`, `50,011`) | `2343.5s` |
| *Ref: WS v1 (Sec 7)* | *36/40* | *`$4.4759`* | *`$8.1973`* | — | *`17,736,060`* | *`97.23%`* | *`490,379`* | *`140,443`* | *`219`* | *`78,884`* | *`4` (`109`, `41,082`)* | *`1780.3s`* |
| *Ref: 3-Baseline Mean (Nov 26–28)* | *35.0/40* | *`$3.3288`* | *`$7.5123`* | *`$7.9112`* | *`18,713,445`* | *`99.08%`* | *`177,248`* | *`186,699`* | *`194.0`* | *`67,374`* | *`0`* | — |

*(1) Claude CLI `modelUsage["claude-sonnet-5-5"]` effective rates solved exactly from all 4 Nov-28 runs: `~$0.10/M` cache read, `~$4.00/M` 1h cache write (`40:1` ratio), `~$10.00/M` output. (2) Standard Sonnet 4.x 1h-TTL list pricing: `$3/M` input, `$6.00/M` 1h cache write (`20:1` ratio), `$0.30/M` cache read, `$15/M` output.*

- **Reliability & pass diff:** ToolRecall v2 passed **`36/40`** vs **`35/40`** baseline (`16229`, `16910` compact-only pass; `15738` base-only pass; `16502`, `16667`, `16816` failed in both). Zero timeouts (`0/40`), `0` `stderr` bytes, `0` `is_error` tickets, `0` unexpected warnings/errors in `toolrecall.log`, **`0` `ws_evicted` page-ins**, and all `139` evicted items (`54` `tool_use` inputs + `85` `tool_result` blocks) matched `working_set_state.json`.

##### Pinned Breakpoint & Wave Verification (`proxy_usage.csv` & `working_set_decisions.jsonl`)

| Wave | Proxy Req | Items (`54` `ti:` + `85` `tr` total) | PT Drop (`prev_pt → pt`) | Pin Msg Idx | Actual Anthropic `cr` | Actual Anthropic `cw` (`1h`) | Post-Wave `cr %` |
|---:|---:|---|---:|---:|---:|---:|---|
| `1` | `req 84` | `56` (`18,979` est tok) | `85,637 → 56,880` (`-28,757`) | — | `11,020` *(static sys+tools)* | `45,858` | `req 85`: `56,878` (`98.0%`) |
| `2` | `req 146` | `41` (`15,496` est tok) | `107,379 → 88,227` (`-19,152`) | `175` | **`56,878`** *(exact Wave 1 hit!)* | `31,345` | `req 147`: `88,223` (`99.3%`) |
| `3` | `req 194` | `42` (`15,536` est tok) | `131,367 → 109,677` (`-21,690`) | `303` | **`88,223`** *(exact Wave 2 hit!)* | `21,452` | `req 195`: `109,675` (`99.8%`) |

- Total `cache_write` across the 3 wave turns fell to **`98,655`** tokens vs **`311,051`** across 4 waves in v1 (**`-68.3%`**).

##### Turn Buckets (`baseline` vs `compact_v2`)

| Turn Bucket | Base CLI `$` | TR v2 CLI `$` | CLI Δ | Base 1h API `$` | TR v2 1h API `$` | 1h API Δ | Base Cache % | TR Cache % | TR `cw` Tok |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `1-50` | `$0.4717` | `$0.4981` | `+5.6%` | `$1.1754` | `$1.1120` | `-5.4%` | `97.6%` | `97.1%` | `53,443` |
| `51-100` | `$1.1932` | `$1.2875` | `+7.9%` | `$2.8957` | `$2.8817` | `-0.5%` | `99.0%` | `97.4%` | `87,931` |
| `101-150` | `$2.2436` | `$2.2171` | `-1.2%` | `$5.3712` | `$4.8990` | **`-8.8%`** | `99.2%` | `98.3%` | `73,847` |
| `151-200` | `$3.3099` | `$3.3114` | `+0.0%` | `$7.8557` | `$7.2308` | **`-8.0%`** | `99.5%` | `98.8%` | `67,935` |
| `201+` *(7 turns)* | `$3.3099` | `$3.4588` | `+4.5%` | `$7.8557` | `$7.5366` | **`-4.1%`** | — | `99.3%` | `5,433` |

##### Honest Takeaways
1. **Both v2 fixes worked as engineered:** Pinned mid-history breakpoints eliminated the `11k` full-history cache cliff (`cr = 56,878` on Wave 2 and `88,223` on Wave 3, cutting total `cw` from `490.4k` in v1 to `288.6k`), and `tool_use` eviction safely removed `54` bulky command/edit inputs alongside `thinking` blocks with `0` API errors, **`-21.3%` prompt tokens** (`15.31M` vs `19.45M`), **`-30.1%` peak context** (`131.4k` vs `188.0k`), and **`36/40`** pass rate.
2. **Why CLI `cost_usd` (`+4.5%`) differed from standard Sonnet 4.x API cost deltas (`-7.6%` 5m / `-4.1%` 1h):**
   - Claude Code CLI bills `claude-sonnet-5-5` with `ttl: "1h"` at an empirical **`40:1` write-to-read ratio** (`$4.00/M` `cw1h` vs `$0.10/M` `cr`, vs `$10.00/M` output). At `40:1`, saving `3.62M` cached reads (`-$0.3610`) was slightly outweighed by `+110.1k` extra 1h cache writes (`+$0.4399` → `+$0.0789` net input) plus `+7,001` extra output tokens across `+16` extra turns (`+$0.0705`) for `+$0.1489` total.
   - Against standard Sonnet 4.x API list rates (`12.5:1` 5m / `20:1` 1h), v2 turned v1's `+20.5%` regression into **`-7.6%`** (5m) and **`-4.1%`** (1h) net dollar savings *even with* `+16` extra turns.
3. **Practical implication for Anthropic `1h`-TTL sessions:** A single wave busting `20k–45k` tail tokens at `40:1` write/read cost needs ~40 post-wave turns per cut just to break even on cached reads alone unless the session is already very large/long (`> 100k–200k` PT, where preventing native auto-compaction or staying under `200k` long-context tiers dominates). That is why Anthropic Working Set now defaults to **OFF (`working_set_anthropic = false`)** — opt in explicitly when you want lossless context headroom on marathon sessions.

---

#### 9. 8-Issue Unified Forward-Proxy Verification — Hermes (`deepseek-v4.1-flash`)

Run on 2026-11-28 after replacing the separate Hermes Working Set plugin and unifying both Hermes (`/chat/completions`) and Claude Code (`/messages`) onto ToolRecall's forward-proxy Working Set policy (`[forward_proxy] working_set = true` / `--working-set`). OpenAI/OpenRouter defaults (`trigger=60,000`, `target=20,000`, `min_batch=25,000`, `cache_write_ratio=1.0`, `evict_tool_inputs` now opt-in after §10) and Anthropic defaults (`30,000 / 10,000 / 15,000` `5m`, `60,000 / 20,000 / 25,000` `1h`, `pin_anthropic_breakpoint=true`, now opt-in via `working_set_anthropic = true`) are selected per request wire format.

```bash
# Paired smoke test (463a03b, /tmp/tr-swe8-hermes-proxy-ws)
set -a; [ -f ~/.hermes/.env ] && . ~/.hermes/.env; set +a
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents hermes --arms continuous_baseline,continuous_compact --issues 8 \
  --live --confirm-spend --max-spend-usd 0.50 --cleanup-arm-repos \
  --hermes-spill-max-bytes 16384 --working-set \
  --swe-dir ~/bench-data/swe-dj --out-dir /tmp/tr-swe8-hermes-proxy-ws
```

##### Summary Comparison (`8` Issues, `hermes` / `deepseek-v4.1-flash-1017` via OpenRouter)

| Run / Arm | Pass | Cost (`$`) | USD Δ | Prompt Tok | PT Δ | Peak PT | Cache Read % | Turns | Out Tok | WS Evictions (Items, Est Tok) | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Baseline (`463a03b`)** | 8/8 | `$0.0897` | `0.0%` | `7,287,323` | `0.0%` | `120,567` | `98.41%` | `108` | `27,572` | `0` (`0`, `0`) | `1013.6s` |
| **Proxy WS (`463a03b`)** | **8/8** | **`$0.0528`** | **`-41.1%`** | **`4,067,297`** | **`-44.2%`** | **`82,848`** (`-31.3%`) | `97.32%` | `77` | `18,531` | `1` (`68`: `7` `ti:` + `61` `tool`, `38,649`) | `372.6s` |
| *Ref: Earlier 8-issue plugin smoke* | *8/8 vs 8/8* | *`$0.0574` vs `$0.0739`* | *`-22.4%`* | *—* | *`-27.5%`* | *—* | *`97.43%`* | *—* | *—* | *`1` (`64`)* | *—* |

##### Wave Verification (`proxy_usage.csv` & `working_set_decisions.jsonl`)

| Turn | Prompt Tok (`pt`) | Cache Read (`cr`) | Cache Read % | `cw` Tok | Turn Cost (`$`) | Note |
|---:|---:|---:|---:|---:|---:|---|
| `t=75` | `82,848` | `82,560` | `99.7%` | `0` | `$0.001014` | Pre-eviction turn |
| `t=76` | **`42,727`** (`-40,121` / `-48.4%`) | `12,672` | `29.7%` | `0` | `$0.001316` | Proxy WS wave: `68` items evicted (`38,649` est tok; `+$0.000302` one-time prefix rewrite) |
| `t=77` | `44,163` | **`42,752`** | **`96.8%`** | `0` | **`$0.000582`** (`-42.6%` vs `t=75`) | Immediate re-cache; paid back rewrite cost on next turn |

- **Telemetry audit (`continuous_compact`):** `working_set_decisions.jsonl` recorded `76` `"source": "proxy"` decisions (`74` pre-trigger below `60,000`, `1` allowed wave with `resident_before=60,107 -> resident_after=23,950`, `tail_tokens=17,287`, `payback_ratio=0.2236`, `cache_write_ratio=1.0`, and `1` post-wave check at `24,978 < 60,000`). `working_set_state.json` contained `68` keys (`7` `ti:` `tool_calls` input keys + `61` `tool` response keys) and **`0` `__ws_pin__:` keys**. All `16` `*.stderr.txt` logs were `0` bytes, `0` `ws_evicted` page-ins occurred, and `toolrecall.log` had `0` unexpected warnings or proxy errors.
- **Honest attribution caveat:** Because OpenAI/OpenRouter defaults start at `trigger_tokens = 60,000`, the compact arm only crossed `60k` on Turn `76` of `77` (issue `8/8`). Most of the aggregate `-41.1%` / `-44.2%` gap on an 8-issue sprint came from turn-count variance on issue 1 (`django__django-15738`: `109` baseline vs `52` compact messages), whereas Turns `75–77` directly prove the unified proxy Working Set cuts active context by nearly half (`82.8k → 42.7k`), preserves tool inputs + outputs cleanly, and pays back its prefix rewrite in `1` turn (`-42.6%` per-turn cost from Turn `77` onward).

---

#### 10. DeepSWE v1.1 Paired Continuous Benchmark — Hermes & Claude Code

Run on 2026-11-29 using our Docker-free DeepSWE v1.1 harness (`bench/ab_deepswe.py`) executing the unmodified upstream `tests/grader.py` against 4 oracle-verified pure-Python tasks (`vulture-persistent-analysis-cache`, `cattrs-partial-structuring-recovery`, `tomlkit-toml-table-converters`, `bandit-incremental-cache-control`) with leak hardening active (`-t terminal,file,todo`, disabled web/browser toolsets, `curl`/`wget` shims, proxy egress guard + `NO_PROXY`, neutralized `repo_{idx}` paths, zero `exact_oracle_matches`). Working Set used built-in thresholds with zero custom `working_set.json` overrides (`60k/20k/25k` OpenAI; `60k/20k/25k` Anthropic `ttl: "1h"`).

```bash
# Hermes continuous (hardened, /tmp/tr-pybench4-hermes)
.venv/bin/python bench/ab_deepswe.py \
  --agents hermes --arms baseline,working_set --mode continuous \
  --tasks vulture-persistent-analysis-cache,cattrs-partial-structuring-recovery,tomlkit-toml-table-converters,bandit-incremental-cache-control \
  --task-timeout 600 --live --confirm-spend --max-spend-usd 1.50 \
  --deepswe-dir ~/bench-data/deep-swe --cache-dir ~/bench-data/deep-swe-envs \
  --out-dir /tmp/tr-pybench4-hermes

# Claude Code continuous (subscription $0 cap, /tmp/tr-deepswe4-claude)
.venv/bin/python bench/ab_deepswe.py \
  --agents claude --arms baseline,working_set --mode continuous \
  --tasks vulture-persistent-analysis-cache,cattrs-partial-structuring-recovery,tomlkit-toml-table-converters,bandit-incremental-cache-control \
  --task-timeout 600 --live --confirm-spend --max-spend-usd 0 \
  --deepswe-dir ~/bench-data/deep-swe --cache-dir ~/bench-data/deep-swe-envs \
  --out-dir /tmp/tr-deepswe4-claude
```

##### Summary Comparison (`4` DeepSWE Tasks Continuous)

| Agent (Model / Tier) | Arm | Pass | Cost (`$`) | Cost Δ | 5m API (`$`) | 1h API (`$`) | Prompt Tok | PT Δ | Peak PT | Cache Read % | Turns | WS Waves (Items, Est Tok) | Blobs (`ws_evicted/`) | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| **Hermes** (`deepseek-v4.1-flash-1017`, `60k` OpenAI) | `baseline` | **3/4** | `$0.6946` | `0.0%` | `$0.6946` | `$0.6946` | `56,926,870` | `0.0%` | `428,761` | `99.49%` | `226` | `0` (`0`, `0`) | `0` | `2202.4s` (`3` timeouts) |
| **Hermes** (`deepseek-v4.1-flash-1017`, `60k` OpenAI) | `working_set` | `2/4` *(1)* | **`$0.3858`** | **`-44.5%`** | **`$0.3858`** | **`$0.3858`** | **`28,253,759`** | **`-50.4%`** | **`210,860`** (`-50.8%`) | `98.52%` | `215` | `4` (`222`: `75` `ti:` + `147` `tr`, `126,275`) | `194` (`380,500` B) | **`1522.9s`** (**`-30.8%`**, `0` timeouts) |
| **Claude Code** (`sonnet`, `60k` `ttl: "1h"`) | `baseline` | **2/4** | `$1.6998` | `0.0%` | `$2.8423` | `$3.1621` | `4,225,179` | `0.0%` | `151,583` | `96.63%` | `50` | `0` (`0`, `0`) | `0` | `619.4s` (`0` timeouts) |
| **Claude Code** (`sonnet`, `60k` `ttl: "1h"`) | `working_set` | **2/4** | `$1.9211` | `+13.0%` | `$3.0658` (`+7.9%`) | `$3.4898` (`+10.4%`) | **`3,320,646`** | **`-21.4%`** | **`118,343`** (`-21.9%`) | `94.95%` | `58` | `1` (`37`: `15` `ti:` + `22` `tr`, `43,815`) | `37` (`175,313` B, `1` pin, `0` page-ins) | `925.3s` (`0` timeouts) |

*(1) On Hermes `working_set`, task 1 (`vulture`) missed 4 `tests/test_config.py` P2P checks (`291/295`) **before Wave 1 ever fired** (`cattrs` `69/69`, `tomlkit` `60/60`, `bandit` `84/88` F2P / `275/275` P2P).*

##### Findings Driving Post-Benchmark Policy Changes
1. **Provider-split defaults (`working_set = true` OpenAI/OpenRouter; `working_set_anthropic = false` opt-in for Anthropic/Claude):** On Hermes/OpenRouter (`1.0×` cache write), Working Set cut total spend by **`-44.5%`**, total prompt tokens by **`-50.4%`**, peak prompt size by **`-50.8%`**, and wall time by **`-30.8%`** while eliminating all 3 task timeouts (`600s` cap). On Claude Code (`ttl: "1h"` `20:1` API / `40:1` CLI write:read), Wave 1 cut real context **`118,343 → 47,855`** (`-70,488` real Anthropic tokens; Task 4 post-wave cache reads fell **`-49.0%`** per turn and CLI cost **`-9.5%`** per turn), but `+8` extra turns and Wave 1's `36,841`-token `1h` rewrite late in the 4-task run left total CLI cost **`+13.0%`** higher — confirming §8's finding that Anthropic Working Set should be **opt-in** for lossless marathon headroom rather than default ON.
2. **Preventing assistant `ti:` stub imitation (`evict_tool_inputs = false` by default):** In Hermes `working_set` logs after Waves 2–3, `deepseek-v4.1-flash-1017` imitated ~50 prior evicted assistant `write_file`/`terminal` stubs in its own history (`[toolrecall working-set] Prior ... input evicted`) and emitted hallucinated stub placeholders as new tool-call arguments on 3 turns (`state.db` IDs `207`, `253`, `305`), before self-correcting into smaller chunks. Moving `evict_tool_inputs` to opt-in (`False` default) eliminates that failure mode while continuing to evict bulky `tool` / `tool_result` outputs cleanly.
3. **Reliability & leak audit:** `0` non-empty stderr files (`0` HTTP 400/5xx or proxy errors), `0` `exact_oracle_matches`, and `0` leaks (`leak_mentions=0` on both `working_set` runs and Claude `baseline`; `1` false-positive substring match on Hermes `baseline` from the Python virtualenv directory name).


---

#### 11. Working-Set Model-Cooperation Prompts & Eager Boundary Evaluation *(Evaluated & Reverted — Net Negative vs. Silent Proxy)*

> **Status: Experimental code evaluated and reverted (2026-11-29).**  
> Prompt-guided model cooperation (`inject_prompt`, `AGENTS.md`/`CLAUDE.md` guidance, `<!-- ws:task-done -->` / `<!-- ws:release -->` markers, and eager `task-done` boundary cuts) was tested across Hermes (`10`- and `15`-issue sprints) and Claude Code (`10`-issue sprint). Across follow-up runs it proved **net negative vs. silent proxy working-set (`none`)** due to output-token inflation (`+33%–60%` at matched turn counts) and premature boundary cuts triggering extra waves and a page-in. The code was reverted so Working Set remains purely silent.

##### 11a. 10-Issue Hermes Smoke (`none` vs. `inject` vs. `agents`)

Run on 2026-11-28 on Hermes (`deepseek/deepseek-v4.1-flash-1017` via OpenRouter) across the first `10` verified Django instances in `~/bench-data/swe-dj/inst/` (`django__django-15738, 15851, 15902, 15996, 16041, 16046, 16139, 16229, 16255, 16379`) with `--hermes-spill-max-bytes 16384 --working-set --cleanup-arm-repos`.

| Arm / Prompt Mode | Pass | Cost (`$`) | USD Δ vs Base | USD Δ vs `none` | Prompt Tok | PT Δ vs Base | Peak PT | Cache Read % | Turns | Out Tok | Mean Asst Chars | WS Waves (`Items`, `Est Tok`) | `file_released` | Markers (`td` / `rel`) | `ws_evicted` Page-ins | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|---:|---:|
| `continuous_baseline` | **10/10** | `$0.0996` | `0.0%` | — | `8,244,664` | `0.0%` | `108,564` | `98.72%` | `125` | `28,787` | `65.3` | `0` (`0`, `0`) | `0` | `0 / 0` | `0` | `748.1s` |
| `ws (none)` | **10/10** | `$0.0908` | `-8.8%` | `0.0%` | `7,005,595` | `-15.0%` | `85,784` | `98.06%` | `125` | `34,437` | `75.0` | `1` (`79`, `39,071`) | `0` | `0 / 0` | `0` | `783.9s` |
| `ws (inject)` | **10/10** | `$0.0924` | `-7.3%` | `+1.8%` | `7,299,263` | `-11.5%` | `85,762` | `98.15%` | `134` | `31,744` | **`58.4`** | `1` (`87`, `34,506`) | **`6`** | **`10 / 0`** | `0` | `664.1s` |
| `ws (agents)` *(1)* | **10/10** | **`$0.0730`** | **`-26.8%`** | **`-19.6%`** | **`5,688,642`** | **`-31.0%`** | `83,297` | `97.86%` | **`106`** | **`25,803`** | `63.7` | `1` (`78`, `35,872`) | `0` | `0 / 0` | `0` | **`466.5s`** |
| *Ref: `ws (none_rep2)` (2)* | *10/10* | *`$0.0821`* | *`-17.5%`* | *`-9.5%`* | *`6,246,897`* | *`-24.2%`* | *`82,163`* | *`97.78%`* | *`115`* | *`32,152`* | *`79.8`* | *`1` (`67`, `40,284`)* | *`0`* | *`0 / 0`* | *`0`* | *`428.7s`* |

*(1) Loaded from `sprint_root/AGENTS.md` (`Turn 1 PT = 13,268` vs `12,396` in `ws (none)`). (2) Initial `agents` run prior to staging `sprint_root/AGENTS.md`: Hermes ignores `HERMES_HOME/AGENTS.md` (`Turn 1 PT = 12,396`, identical to `ws (none)`), making it a valid second `none` replicate under identical inputs.*

##### 11b. 10-Issue Claude Code (`sonnet`) A/B (`none` vs. `inject` + Eager Boundary)

Run on 2026-11-29 on Claude Code (`claude` CLI, `sonnet`, `/tmp/tr-swe10-claude-ws-ab/`) across the same `10` Django issues with `--claude-working-set --max-spend-usd 0` and eager `task-done` boundary triggering enabled.

| Arm / Prompt Mode | Pass | CLI Cost (`$`) | 5m API Est (`$`) | 1h API Est (`$`) | Prompt Tok | Peak PT | Cache Read % | `cw` (`1h`) Tok | Turns | Out Tok | Mean Asst Chars | Markers (`td`) | Eager Checks | WS Waves | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `ws (none)` | **8/10** | **`$0.6849`** | **`$1.2324`** | **`$1.3723`** | **`2,364,729`** | **`62,217`** | `97.36%` | `62,215` | **56** | **`20,556`** | **`457.3`** | `0/10` | `0` | `0` | **`432.1s`** |
| `ws (inject)` | **8/10** | `$0.7127` (`+4.1%`) | `$1.3479` (`+9.4%`) | `$1.4779` (`+7.7%`) | `2,786,484` (`+17.8%`) | `66,639` | **`97.92%`** | **`57,807`** | `61` (`+5`) | `20,836` | `526.4` (`+15.1%`) | **`10/10`** | `8` (`max 14,189 < 15k`) | `0` | `793.5s` |

- Zero HTTP 400/OAuth errors, `0` `is_error`, and `0` `stderr` bytes; static Turn-1 `system[1]` injection (`+256` PT on Turn 1: `20,545` vs `20,289`) preserved Anthropic prefix caching (`Turn 2` `cr = 20,543`, overall `97.92%`), and Sonnet emitted `<!-- ws:task-done -->` on `10/10` issues. However, accumulated evictable context peaked at `14,189` tokens (`< 15,000` `min_batch_tokens`), and `inject` took `+5` extra turns with `+15.1%` longer assistant text (`+4.1%` higher CLI `$`).

##### 11c. 15-Issue Hermes Follow-Up (`run1_0_15`, Eager Boundary ON, Issues `1..15`)

Run on 2026-11-29 on Hermes (`deepseek/deepseek-v4.1-flash-1017`, `/tmp/tr-swe15-ws-prompt-n3/run1_0_15/`) across `15` Django issues (`django__django-15738..16485`) with eager `task-done` boundary triggering enabled. Slice 2 (`run2_15_30`) was halted early once the regression mechanism was unambiguous.

| Arm / Prompt Mode | Pass | Cost (`$`) | USD Δ vs `none` | Prompt Tok | Peak PT | Cache Read % | Fresh Input | Turns | Out Tok | Mean Asst Chars | WS Waves (`tb`) | Evicted (`Msgs`, `Est Tok`, `file_rel`) | Markers (`td` / `rel`) | `ws_evicted` Page-ins | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---:|---:|
| `ws (none)` | **15/15** | **`$0.1033`** | `0.0%` | **`8,372,307`** | **`86,033`** | `98.15%` | **`154,835`** | **149** | **`31,098`** | **`60.3`** | `1` (`0`) | `81`, `37,103`, `0` | `0 / 0` | **`0`** | **`750.5s`** |
| `ws (inject)` | **15/15** | `$0.1206` | `+16.7%` | `9,560,549` | `98,975` | **`98.29%`** | `163,173` | `155` | `41,494` (`+33.4%`) | `96.3` (`+60%`) | `1` (`0`) | `76`, `39,493`, `0` | `0 / 0` | `0` | `1108.3s` |
| `ws (agents)` | **15/15** | `$0.1284` | `+24.3%` | `9,752,484` | `106,214` | `97.66%` | `228,388` (`+47.5%`) | `150` | `49,885` (`+60.4%`) | `97.6` (`+62%`) | `3` (`1`) | `137`, `87,019`, **`7`** | **`15 / 0`** | **`1`** | `1104.9s` |

##### Why Prompting & Eager Boundary Cuts Lost (and Were Reverted)
1. **Output-token inflation (`+33%–60%`) erased input savings:** Instructing the model to record `file:line` anchors/conclusions and append `<!-- ws:task-done -->` caused it to generate substantially longer replies at essentially matched turn counts (`150` vs `149` turns in `run1_0_15`: `49,885` vs `31,098` output tokens; `41,494` in `inject`). Because output tokens cost ~10×–50× cached input tokens, extra output spend immediately overwhelmed any working-set prompt shrinkage.
2. **Eager task-boundary cuts caused extra waves and our first page-in:** In `run1_0_15 / agents`, the eager `[task-boundary]` wave fired early as designed (`43.9k → 14.7k`, `tail=7.6k`, `7` `file_released`), but early eviction led to `3` total waves (`228.4k` fresh input tokens vs `154.8k` in `none`) and the **first observed `ws_evicted` page-in** (`1` vs `0` across all silent runs). Silent `none` waited and performed `1` clean wave at `60k`.
3. **Engineering takeaways preserved:** Static Turn-1 injection in Anthropic `system[1]` and OpenAI `messages[0]` is mechanically prefix-cache-safe (`97.92%–98.29%` `cr`, `0` API errors), and future Hermes sprint harnesses should note that Hermes reads `AGENTS.md` from `cwd` (`sprint_root`) down from git root rather than `HERMES_HOME/AGENTS.md` (`prompt_builder.py`). Silent proxy Working Set (`none`) remains the clear winner.





#### 12. Google ADK, DeepSWE v1.1, 3x3: Working Set default vs. small profile

Run on 2026-12-01. A real Google ADK `LlmAgent` (tools: `terminal`, `read_file`, `write_file`,
`patch`, `search_files`) solved the same 4 DeepSWE tasks as §10 as consecutive turns of one
session, through LiteLLM and an isolated forward proxy (own daemon, port and DB per arm). Model
`deepseek/deepseek-v4.1-flash-1017` via OpenRouter. Task loading, checkouts, network guards and
grading reuse `bench/ab_deepswe.py`; grading is the unmodified official verifier. The runner
itself lives outside the repository.

- **Arms:** `baseline` (Working Set off), `working_set` (shipped `60k/20k/25k`), `ws_small`
  (`30k/10k/15k` via `working_set.json`). 3 runs per arm, interleaved, order rotated per run.
- **Limits, identical for every arm:** 60 model calls and 1500 s per task, terminal tool
  300 s (cap 600 s), proxy upstream timeout 180 s. Every result row records its limits and the
  code it ran on (`main@4d9ea06` plus the ADK `{"result": "<text>"}` fix).
- **Cost** is the provider-billed `usage.cost`. OpenRouter cut this model's price between the
  pilot (2026-11-30) and this run, so dollars are also shown re-priced from exact token counts.

| Arm | Billed (Dec 1) | Range | Prompt tok | Uncached in | Output | Peak ctx | Solve wall | Total time | Passed |
|---|---:|---|---:|---:|---:|---:|---:|---:|---|
| `baseline` | `$0.1033` | `$0.0911–0.1186` | `50.3M` | `399k` | `227k` | `391k` | `50.4` min | `52.8` min | 3, 3, 3 |
| `working_set` | **`$0.0779` (−24.6 %)** | `$0.0754–0.0792` | `31.6M` | `555k` | `179k` | `229k` | **`34.6`** min | `36.8` min | 2, 4, 4 |
| `ws_small` | **`$0.0731` (−29.2 %)** | `$0.0716–0.0755` | `28.4M` | `595k` | `167k` | `205k` | **`32.8`** min | `34.8` min | 2, 3, 3 |

Same tokens re-priced: Nov 30 OpenRouter rates −33.1 % / −38.9 %; Gemini 4 Hydrogen list prices
−25.6 % / −30.0 % (projection, no Gemini run). Waves per run: 4 (default), 6–11 (small); 0
page-ins logged.

**Batch 1 Findings** *(see Batch 2 below: the output-token and solve-wall differences did not replicate)*
1. **Cost and size:** every Working Set run was cheaper and smaller than every baseline run. With
   3 vs 3 runs the exact two-sided permutation test cannot go below p=0.10; cost, prompt tokens,
   peak context, solve time and output all reached it.
2. **Quality:** no difference detectable. Tasks passed 9/12, 10/12, 8/12 (p=1.0); every arm
   passed 99.4–99.9 % of required tests; misses were 1–5 tests and moved between tasks and runs.
   Three runs cannot rule out a small effect.
3. **Time:** about 3/4 of the saving is model wait. Per-call latency grows with prompt size
   (mean 5.7 s at 50–100k, 11.5 s above 300k tokens, all runs pooled); the baseline sent 131–133
   of 240 calls above 200k tokens, Working Set 11–47. At the same prompt size calls were about
   equally fast in every arm.
4. **Output tokens:** a controlled replay sent 9 real captured baseline contexts, unchanged and
   after each eviction profile, 6 times each to the same model. Mean output 900 / 1048 / 941
   tokens (default Δ +148, 95 % CI −432..+785; small Δ +41, CI −520..+639): no measurable effect.
   The first action re-read an evicted file in 4/54 (default) and 3/54 (small) samples vs 0/54;
   no stub imitation.
5. **Before the fix** ADK got no evictions at all (`no clean file bodies in the request` on every
   request): ADK through LiteLLM wraps a `str` tool return as `{"result": "<text>"}`.

**Pilot, kept for the record (2026-11-30, 2 runs per arm, default profile only):** −4.9 % billed
at that day's rates, +9.9 % at the Dec 1 rates. Its 600 s task limit cut runs short (timeouts in
both arms) and its contexts stayed smaller, so it is not comparable. It is the reason the main
run fixed the limits and re-prices dollars from tokens.

**Not covered:** ADK's native Gemini path (Working Set does not read `contents` requests), other
models or providers, Hermes with `30k/10k/15k`, and sessions that stay under the trigger.

##### Batch 2 (2026-12-02–03, full output traces) & Pooled 6 vs. 6

A second `3×3` batch (`baseline` vs. `working_set` `60k/20k/25k`, identical limits and code) saved full model output traces (`trace.jsonl`) to test whether Batch 1's **`−21.3%`** output-token drop and **`−31.4%`** solve-wall speedup replicated and whether a rewrite-vs-patch mechanism explained them. Archived at `~/bench-data/adk-dsw-2026-12/`.

- **Operational confounders disclosed:**
  1. **Machine load (`9–10` on 2 vCPUs):** Initial `rep0` and `rep2` baselines ran under heavy concurrent benchmark/disk-scan load (`rep0` stretched to `69.8` min vs `47.9` min in Batch 1; `rep2` hit a `1500s` task timeout). Both were rerun at low load (`< 1.0`) as `rep0 rerun` (`51.8` min, `3/4` pass) and `rep2 rerun` (`41.0` min, `3/4` pass); `rep1 baseline` ran under load and scored `0/4` (missing `1–5` tests per task).
  2. **OpenRouter mid-run price switch:** OpenRouter silently switched upstream providers between adjacent arms in Batch 2 (`~$0.001/M` cached on `rep0 ws` & `rep1 base` → `$0.08–$0.09/arm` vs `~$0.010/M` cached on `rep1 ws`, `rep2 ws`, and `rerun` baselines → `$0.36–$0.52/arm`), making raw `cost_usd_billed` incomparable across runs. All dollar comparisons below are recomputed from exact `proxy_usage.csv` tokens.

| Batch (means, `n` clean/arm) | Arm | Pass | Prompt Tok | Uncached In | Output Tok | Peak Ctx | LLM Wait (s/call) | Tool Time | Solve Wall | Dec 1 OR (`20:1`) | Gemini 4 Hyd (`20:1`) | Nov 30 OR (`3.6:1`) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Batch 1** (`n=3`, Dec 1) | `baseline` | `3, 3, 3` | `50.32M` | `399k` | `227.0k` | `391k` | `37.8m` (`9.83s`) | `11.9m` | `50.4m` | `$0.1033` | `$6.05` | `$0.6271` |
| | `working_set` | `2, 4, 4` | `31.57M` (`−37.3%`) | `555k` (`+39%`) | `178.7k` (`−21.3%`) | `229k` (`−41.5%`) | `27.8m` (`7.15s`) | `5.3m` | `34.6m` | **`−24.6%`** *(in `−27.3%`)* | **`−25.6%`** | **`−33.1%`** *(in `−35.7%`)* |
| **Batch 2 clean** (`n=3`, Dec 2–3) | `baseline` | `3, 0, 3` | `42.76M` | `334k` | `186.8k` | `336k` | `32.3m` (`8.44s`) | `14.0m` | `48.3m` | `$0.0865` | `$5.08` | `$0.5297` |
| | `working_set` | `3, 3, 3` | `32.07M` (`−25.0%`) | `581k` (`+74%`) | `189.2k` (`+1.3%`) | `240k` (`−28.6%`) | `29.9m` (`7.88s`) | `5.0m` | `35.8m` | **`−6.4%`** *(in `−12.2%`)* | **`−8.5%`** | **`−18.7%`** *(in `−23.0%`)* |
| **Pooled 6 vs 6** (`n=6` clean) | `baseline` | `15/24` | `46.54M` | `367k` | `206.9k` | `364k` | `35.1m` (`9.13s`) | `13.0m` | `49.3m` | `$0.0949` | `$5.56` | `$0.5784` |
| | `working_set` | `19/24` | `31.82M` (`−31.6%`) | `568k` (`+55%`) | `184.0k` (`−11.1%`) | `235k` (`−35.5%`) | `28.8m` (`7.51s`) | `5.1m` | `35.2m` | **`−16.3%`** *(in `−20.4%`)* | **`−17.8%`** | **`−26.5%`** *(in `−29.9%`)* |

*(Sensitivity: including the loaded `rep0` baseline [`48.13M` prompt, `193.0k` out, `395k` peak, `69.8m` solve, `2/4` pass] raises Batch 2 baseline output to `188.9k` vs `189.2k`; *(in)* shows input-only cost delta excluding output tokens.)*

**Updated Batch 2 + Pooled Findings**
1. **Output-token drop did NOT replicate:** Batch 2 output was flat (`186.8k` vs `189.2k`, `+1.3%`, exact permutation `p = 0.90`; pooled `206.9k` vs `184.0k`, `−11.1%`, `p = 0.125` NS). Identical `baseline rep0` generated `273.4k` output in Batch 1 and `179.7k` in Batch 2 (`±40%` run-to-run variance).
2. **Edit-style and long-context-verbosity hypotheses refuted:** Output-trace analysis (`trace_shape.py`) showed both arms patched `60–75` times, wrote `4–10` new files, performed `0` whole-file rewrites of existing files, and spent most output on prose narration (`430–580k` chars) rather than code (`130–160k` chars). Within-arm `corr(prompt_tokens, completion_tokens)` across Batch 1 was **negative in 9 of 9 runs** (`−0.039` to `−0.166`).
3. **Per-call LLM speed did NOT replicate:** Per-request model wait was nearly equal in Batch 2 (`8.44s` vs `7.88s/call`, `−7.5%`). Solve-wall time remained shorter in Batch 2 (`48.3m` vs `35.8m`), but the gap sat in **tool execution time** (`14.0m` vs `5.0m`, baseline ran more test commands under load), not faster LLM inference. **Do not cite `−21%` output tokens or `−31%` solve wall time as Working Set effects.**
4. **Input reduction and peak headroom DID replicate, and pricing ratio governs the net bill:** Across all `6` clean runs per arm, Working Set reliably cut prompt tokens (**`−31.6%`**) and peak context (**`−35.5%`**) with `0` page-ins (`3–4` waves/run in Batch 2, `87–103` evicted msgs). Because eviction raises uncached cache-rebuild input (`+55%` pooled, `+74%` Batch 2), a `20:1` uncached:cached rate (Dec 1 OpenRouter / Gemini 4 Hydrogen) with flat output (`~45%` of total spend) compresses Batch 2's `−25.0%` prompt cut to `−12.2%` input-only and **`−6.4%`** total (`−8.5%` Gemini list projection), whereas at `3.6:1` (Nov 30 rates) the same tokens yield **`−18.7%`** (`−26.5%` pooled).

---

#### 13. Claude Code (`sonnet`) 3-Tier × 3-Rep Working Set Matrix (`i5`, `i20`, `i40`)

Run on 2026-12-01–02 (`~/bench-data/ws-sonnet`, `claude-sonnet-5-5`, `--shuffle-seed 1`) across `5`, `20`, and `40` Django SWE-bench Lite issues × `3` interleaved repetitions (`AB`, `BA`, `AB`; `18` valid runs total, quota-gated between runs so no session hit the 5-hour rate limit mid-run).

- **Arms:** Both arms ran `continuous_compact` with the `PreToolUse` compaction hook and routed through the forward proxy: **Arm A** (`--claude-proxy`, Working Set OFF) vs. **Arm B** (`--claude-working-set --ws-trigger-tokens 30000`, `target=10000`, `min_batch=15000`, `ttl: "1h"`, `pin_anthropic_breakpoint=true`, and **`evict_tool_inputs=true`** — note the shipped global default is `evict_tool_inputs=false`).

##### Tier Summary (`n=3` per Arm per Tier)

| Tier | Arm | Pass | CLI (`$`) | 5m API (`$`) | 1h API (`$`) | Prompt Tok | Cache Read % | `cw` (`1h`) Tok | Out Tok | Peak PT | Calls | Waves | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`i5`** | `A` (no WS) | `5.00/5` | `$0.310` | `$0.530` | `$0.610` | `0.84M` | `95.3%` | `35.6k` | `9.9k` | `43.0k` | `30.3` | `0.0` | `3.3m` |
| | `B` (WS `30k`) | `5.00/5` (`+0.00`) | `$0.321` (**`+3.6%`**) | `$0.568` (`+7.2%`) | `$0.644` (`+5.6%`) | `0.94M` (`+11.8%`) | `96.1%` | `33.7k` (`−5.3%`) | `10.9k` (`+10.2%`) | `44.8k` (`+4.2%`) | `32.7` | `0.0` | `3.6m` (`+10.6%`) |
| **`i20`** | `A` (no WS) | `17.67/20` | `$1.407` | `$3.058` | `$3.302` | `6.78M` | `98.2%` | `108.4k` | `41.4k` | `115.8k` | `126.3` | `0.0` | `27.3m` |
| | `B` (WS `30k`) | `18.00/20` (`+0.33`) | `$1.778` (**`+26.3%`**) | `$3.250` (`+6.3%`) | `$3.690` (**`+11.7%`**) | `6.31M` (`−6.9%`) | `96.7%` | `195.5k` (**`+80.3%`**) | `43.5k` (`+5.1%`) | **`92.1k`** (**`−20.5%`**) | `129.0` | `1.7` | `21.7m` (`−20.5%`) |
| **`i40`** | `A` (no WS) | **`35.00/40`** | `$3.228` | `$7.562` | `$7.951` | `19.38M` | `99.0%` | `172.9k` | `73.3k` | `179.3k` | `230.7` | `0.0` | `27.0m` |
| | `B` (WS `30k`) | **`32.67/40`** (**`−2.33`**) | `$3.212` (**`−0.5%`**) | `$6.997` (**`−7.5%`**) | `$7.502` (**`−5.7%`**) | `16.76M` (`−13.5%`) | `98.5%` | `224.3k` (`+29.8%`) | `76.0k` (`+3.6%`) | **`149.9k`** (**`−16.4%`**) | `237.7` | `1.3` | `30.2m` (`+12.1%`) |

##### Per-Run Breakdown (`18` Valid Runs)

| Run | Pass | CLI (`$`) | 5m API (`$`) | 1h API (`$`) | Prompt Tok | Cache Read % | `cw` (`1h`) Tok | Out Tok | Peak PT | Calls | Waves (Items, Est Tok) | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|
| `i5-A-r1` | `5/5` | `$0.2683` | `$0.4297` | `$0.5162` | `659,613` | `93.82%` | `38,459` | `6,195` | `38,461` | `26` | `0` | `86.3s` |
| `i5-A-r2` | `5/5` | `$0.2984` | `$0.5231` | `$0.5935` | `856,508` | `96.07%` | `31,308` | `10,111` | `42,408` | `31` | `0` | `156.8s` |
| `i5-A-r3` | `5/5` | `$0.3631` | `$0.6372` | `$0.7207` | `1,002,680` | `96.00%` | `37,118` | `13,346` | `48,218` | `34` | `0` | `344.3s` |
| `i5-B-r1` | `5/5` | `$0.3786` | `$0.6698` | `$0.7544` | `1,087,224` | `96.30%` | `37,589` | `13,793` | `48,689` | `35` | `0` | `153.0s` |
| `i5-B-r2` | `5/5` | `$0.2573` | `$0.4660` | `$0.5314` | `836,440` | `96.25%` | `29,038` | `7,243` | `40,138` | `31` | `0` | `208.8s` |
| `i5-B-r3` | `5/5` | `$0.3274` | `$0.5688` | `$0.6466` | `891,803` | `95.81%` | `34,579` | `11,633` | `45,679` | `32` | `0` | `287.7s` |
| `i20-A-r1` | `17/20` | `$1.3807` | `$2.8683` | `$3.0993` | `6,267,550` | `98.20%` | `102,677` | `40,473` | `113,777` | `119` | `0` | `1135.9s` |
| `i20-A-r2` | `18/20` | `$1.4378` | `$3.3505` | `$3.6054` | `7,502,373` | `98.34%` | `113,276` | `45,197` | `124,376` | `134` | `0` | `1833.0s` *(1 to)* |
| `i20-A-r3` | `18/20` | `$1.4036` | `$2.9551` | `$3.2011` | `6,559,794` | `98.16%` | `109,329` | `38,576` | `109,331` | `126` | `0` | `1952.8s` |
| `i20-B-r1` | `17/20` | `$1.8856` | `$3.3475` | `$3.8474` | `6,379,403` | `96.36%` | `222,182` | `42,719` | `93,338` | `131` | `2` (`81`, `31,912`) | `679.8s` |
| `i20-B-r2` | `18/20` | `$1.7130` | `$3.3073` | `$3.6741` | `6,832,655` | `97.45%` | `163,024` | `44,284` | `92,736` | `134` | `1` (`69`, `22,994`) | `1576.6s` |
| `i20-B-r3` | `19/20` | `$1.7356` | `$3.0955` | `$3.5481` | `5,722,718` | `96.29%` | `201,146` | `43,631` | `90,153` | `122` | `2` (`80`, `32,171`) | `1656.8s` |
| `i40-A-r1` | `35/40` | `$3.0268` | `$7.1659` | `$7.5372` | `18,190,379` | `98.99%` | `165,024` | `72,439` | `174,099` | `220` | `0` | `1332.4s` |
| `i40-A-r2` | `34/40` | `$3.1764` | `$7.3634` | `$7.7412` | `18,699,032` | `99.00%` | `167,919` | `74,707` | `179,019` | `227` | `0` | `1386.9s` |
| `i40-A-r3` | `36/40` | `$3.4806` | `$8.1575` | `$8.5752` | `21,237,269` | `99.03%` | `185,649` | `72,764` | `184,876` | `245` | `0` | `2132.9s` |
| `i40-B-r1` | `32/40` | `$3.2555` | `$6.9886` | `$7.5241` | `16,364,738` | `98.42%` | `238,002` | `80,052` | `139,704` | `244` | `2` (`88`, `31,983`) | `2481.2s` |
| `i40-B-r2` | `32/40` | `$3.1434` | `$6.8472` | `$7.3381` | `16,403,706` | `98.55%` | `218,194` | `74,659` | `155,912` | `227` | `1` (`56`, `21,558`) | `1353.1s` |
| `i40-B-r3` | `34/40` | `$3.2357` | `$7.1552` | `$7.6428` | `17,520,318` | `98.65%` | `216,729` | `73,153` | `154,021` | `242` | `1` (`60`, `22,056`) | `1605.2s` |

##### Honest Takeaways
1. **Confirms `working_set_anthropic = false` (headroom-only, not a cost saver):** On `i5` (`0` waves), both arms behave identically (`5/5`, `+3.6%` CLI noise). On `i20`, Working Set cut peak prompt context by **`−20.5%`** across `3/3` reps (`90.2–93.3k` vs `109.3–124.4k`), but `1h` cache writes jumped **`+80.3%`**, driving CLI cost **`+26.3%`** higher (`+11.7%` 1h API). On `i40`, CLI cost broke even (`−0.5%`, `$3.212` vs `$3.228`; `−5.7%` 1h API / `−7.5%` 5m API) and peak context fell **`−16.4%`** (`139.7–155.9k` vs `174.1–184.9k`) with `0` `ws_evicted` page-ins across all 18 runs.
2. **Consistent `i40` pass-rate drop (`−2.33` issues, `3/3` reps) with `evict_tool_inputs=true`:** Every `i40` Working Set run scored lower than every `i40` baseline run (`32, 32, 34` vs `35, 34, 36`). Unlike shipped `main` (`evict_tool_inputs = false`), this benchmark branch ran with `evict_tool_inputs = true`, which strips prior assistant edit/bash inputs and likely contributed to the regression on longer horizons.
3. **Zero page-ins & wall-time outlier:** Across all `9` Working Set runs, `ws_page_ins` was `0`; `i40-B-r1` (`41.4m` solve wall vs `22.6m` / `26.8m`) was an execution outlier.

## Part 4 — Commit0 Long-Horizon Crossover (`tinydb` + `simpy`)

**Runner:** `bench/ab_commit0_crossover.py`  
**Run Date (UTC):** 2026-11-26  
**Benchmark:** Official Commit0 (`commit-0/tinydb` @ `ed761a72`, `200` official tests + `commit-0/simpy` @ `25496719`, `139` official tests excluding `test_benchmark.py` / `test_version.py`; total `339` tests), run continuously across 12 sequential module milestones (`--max-turns 50` per milestone, `480s` milestone timeout). Native agent auto-compaction was left **ON** in both arms.

---

#### 1. Headline Results (Live Measured)

> **Honest result:** Neither agent showed a cost crossover on `tinydb` + `simpy` (`68–122` turns was not long enough to trigger native auto-compaction on either baseline, so baseline cache-read stayed `97.7%–98.6%`). ToolRecall did lift both agents to **`339/339` (`100.0%`)** pass rate and cut Claude Code's wall time by **`29.4%`**, at `+6.1%–+19.0%` higher cost on Claude and `+65.0%` higher cost on Hermes (`122` vs `100` turns).

| Agent | Arm | Total Pass | `tinydb` | `simpy` | Cost (`$`) | JSONL Est (`$`) | Prompt Tok | Cache Read % | Turns | Native Compactions | Compacted | Dedup Tok | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Claude Code** (`sonnet`) | `baseline` | `336/339` (`99.1%`) | `200/200` | `136/139` | `$1.0517` *(1)* | `$2.1853` | `3,822,653` | `97.7%` | `69` | `0` | `0` | `0` | `953.9s` (`1` timeout) |
| **Claude Code** (`sonnet`) | `toolrecall` | **`339/339` (`100.0%`)** | `200/200` | **`139/139`** | `$1.2519` | `$2.3188` | `4,546,657` | `97.8%` | `68` | `0` | `4` | `0` | **`673.1s`** (`0` timeouts) |
| **Hermes** (`deepseek-v4.1-flash`) | `baseline` | `335/339` (`98.8%`) | `200/200` | `135/139` | **`$0.1230`** | — | `8,812,295` | `98.6%` | `100` | `0` | `0` | `0` | `1304.8s` |
| **Hermes** (`deepseek-v4.1-flash`) | `toolrecall` | **`339/339` (`100.0%`)** | `200/200` | **`139/139`** | `$0.2030` | — | `15,859,077` | `98.7%` | `122` | `0` | `0` | `0` | `1307.7s` |

*(1) Claude `baseline` milestone 8 (`simpy_2_core_util`) timed out at `480.2s`, omitting CLI stdout `total_cost_usd` for that invocation; `JSONL Est ($)` sums unscaled Sonnet list-rate estimates across all session JSONL turns (`+6.1%` delta: `$2.3188` vs `$2.1853`).*

---

#### 2. Bucketed Crossover Tables

##### Claude Code (`sonnet`, CLI-scaled cumulative `$`)
- **Sustained cost crossover (`toolrecall < baseline`):** None observed (`69` baseline turns, `max_pt = 103,740`; `68` ToolRecall turns, `max_pt = 109,920`).

| Turn Bucket | Baseline Cum `$` | ToolRecall Cum `$` | Delta (`$`) | Savings % | Base Cache % | TR Cache % |
|---|---:|---:|---:|---:|---:|---:|
| `1-50` | `$0.6937` | `$0.8389` | `+$0.1451` | `-20.9%` | `97.4%` | `97.2%` |
| `51-100` | `$1.0517` | `$1.2519` | `+$0.2002` | `-19.0%` | `98.6%` | `98.7%` |

##### Hermes (`deepseek/deepseek-v4.1-flash-1017`, OpenRouter billed via proxy)
- **Sustained cost crossover (`toolrecall < baseline`):** None observed (`100` baseline chat turns, `max_pt = 168,724`; `122` ToolRecall chat turns, `max_pt = 227,618`).

| Turn Bucket | Baseline Cum `$` | ToolRecall Cum `$` | Delta (`$`) | Savings % | Base Cache % | TR Cache % | TR Dedup Tok |
|---|---:|---:|---:|---:|---:|---:|---:|
| `1-50` | `$0.0377` | `$0.0569` | `+$0.0192` | `-50.8%` | `97.2%` | `97.0%` | `0` |
| `51-100` | `$0.1230` | `$0.1494` | `+$0.0264` | `-21.4%` | `99.1%` | `99.1%` | `0` |
| `101-150` | `$0.1230` | `$0.2030` | `+$0.0800` | `-65.1%` | — | `99.3%` | `0` |

---

#### 3. Why No Cost Crossover Occurred Here

1. **Session length stayed below native compaction thresholds:** Completing both `tinydb` (`~83 KB`) and `simpy` (`~122 KB`) took only `68–69` turns on Claude (`max_pt ~104–110k`) and `100–122` chat turns on Hermes (`max_pt ~169–228k`). Neither baseline hit native auto-compaction (`0` resets), so neither baseline experienced a prefix-cache bust.
2. **Greenfield sequential writing rarely repeats identical `>= 800`-char blocks:** Inspecting Hermes `state.db` messages across both arms with `dedup_messages(..., min_chars=800, protect_last=0)` (both raw and normalized) yielded **`0` duplicate blocks** — because files change after each milestone's edits rather than being re-read unchanged.
3. **High-threshold (`32 KB`) spill stayed quiet on Hermes:** The largest Hermes tool outputs were `20,154` bytes (baseline) and `23,350` bytes (ToolRecall), so `0` outputs exceeded `32,768` bytes (`compacted=0`), whereas extra exploration turns (`122` vs `100`) increased ToolRecall's spend from `$0.1230` to `$0.2030`.
4. **Where ToolRecall helped cleanly:** On Claude Code, `TOOLRECALL_CC_COMPACT=1` (`8 KB` Bash threshold, file outline compaction `OFF`) compacted `4` noisy `pytest` outputs, eliminated baseline's `480s` `simpy_2_core_util` stall (`673.1s` vs `953.9s`, `-29.4%` wall time), and raised correctness to **`339/339` (`100.0%`)**. Both agents hit **`100.0%`** with ToolRecall (`339/339` vs `336/339` Claude / `335/339` Hermes).

---

#### Benchmark Shape Summary

Measured footprint of the Commit0 `tinydb` + `simpy` continuous-session workload:

- **Turns:** `68–69` (Claude Code), `100–122` chat turns (Hermes)
- **Peak prompt tokens:** `104k–110k` (Claude Code), `169k–228k` (Hermes)
- **Native baseline compactions:** `0` (both agents stayed under auto-compaction ceilings)
- **Prefix cache-read ratio:** `97.7%–98.7%`
- **Tool payload & repetition profile:** Largest Hermes tool output was `23.4 KB` (`0` payloads `> 32 KB`, `0` spills); identical `>= 800`-char repeated blocks across full `state.db` logs were `0` (raw and normalized); Claude compacted `4` Bash payloads (`51 KB` total)
- **Takeaway on benchmark shape:** Workloads below native compaction ceilings with non-repeating sequential writes do not exercise ToolRecall's cost-reduction levers; `>200k` / `250–400+` turn continuous sessions (or workloads with repeated unchanged file reads) are required to test cost crossover.

---

#### 4. To Force a True `>200k` Compaction Crossover Test Next

If you want to directly test the **prefix-cache reset crossover** hypothesis, run a workload where the unmodified baseline actually crosses its context ceiling and triggers native auto-compaction:
- Expand Commit0 from 2 small repos (`tinydb` + `simpy`, ~`70–120` turns) to **4–5 Commit0 libraries** in one continuous session (`networkx`, `python-prompt-toolkit`, `parsel`, `tinydb`, `simpy` — `~250–450+` turns) and enable forward-proxy Working Set eviction (`[forward_proxy] working_set = true` / `--working-set`), **or**
- Run the repo's hot-file repeated-read matrix ([bench/crossover/README.md](../bench/crossover/README.md)).


## Part 5 — Factorial Protocol: All Context Levers Together

**Runner:** `bench/ab_factorial_all.py`
**Live spend status:** **Not run** (`--replay-db` and `--dry-run` verified at `$0`; `--live` requires `--confirm-spend` and explicit user authorization).

---

#### 1. Arms Compared Side-by-Side

| Arm | Configuration | Mechanism |
|---|---|---|
| `baseline` | Standard `AGENTS.md`, `[spill].enabled = false`, `context.engine = "compressor"` | Unmodified Hermes control |
| `isolation` | 6-line `delegate_task` rule in `AGENTS.md` | Exploration Isolation (`feat/exploration-isolation-skill`) |
| `spill` | `[spill].enabled = true`, `[spill].compact = false` + `toolrecall-spill` | Write-time head+tail preview + `recall_get` (`feat/spill-output-blobs`) |
| `compact_spill` | `[spill].enabled = true`, `[spill].compact = true` + `toolrecall-spill` | Write-time `toolrecall.compact` (command summary / AST outline) + head+tail fallback + lossless `recall_get` |
| `working_set` | `context.engine = "compressor"`, `[forward_proxy] working_set = true` (`TOOLRECALL_FORWARD_WORKING_SET=1`; OpenAI defaults `trigger=60k`, `target=20k`, `min_batch=25k`, `r=0.10` or custom JSON override) | Unified forward-proxy batched lossless eviction of old clean tool payloads & bulky tool-call inputs |
| `combined` | `isolation` + `compact_spill` | Additive combination of subagent isolation + semantic/AST write-time spill |
| `all_stacked` *(optional)* | `isolation` + `compact_spill` + `working_set` | Full stack including Working-Set |

---

#### 2. Hermetic Isolation Guarantees (Zero Cross-Talk or Prod Contamination)

Every run allocates isolated per-run paths and validates them before launching any subprocess:
- Dedicated foreground ToolRecall daemon + forward proxy on an ephemeral localhost port (`!= 8569`) and short `/tmp/tr_fac_*/tr.sock` UDS path.
- Isolated `HOME=<run_dir>/tr_home` for the daemon so `proxy_usage.csv`, `cache.db`, `knowledge.db`, and logs stay strictly in `<run_dir>/tr_home/.toolrecall/`.
- Isolated `HERMES_HOME` / `AGENT_HOME` (`state.db`, `AGENTS.md`, `config.yaml` with `model.base_url: http://127.0.0.1:<ephemeral_port>/v1`, staged plugins).
- Explicit hermetic overrides for forward-proxy Working Set: `TOOLRECALL_FORWARD_WORKING_SET`, `TOOLRECALL_WORKING_SET_CONFIG`, `TOOLRECALL_WORKING_SET_DECISIONS`, `TOOLRECALL_WORKING_SET_STATE`, and `TOOLRECALL_TRANSPORT` point strictly inside the per-run dir — never `~/.toolrecall/working_set_state.json` or `/run/user/<uid>/toolrecall.sock`.
- Cyclic arm order rotation per run index + alternating API keys (`TOOLRECALL_AB_KEY_A` / `TOOLRECALL_AB_KEY_B`) and hard cumulative cap (`--max-spend-usd <= 5.0`).

---

#### 3. Usage Commands

##### A. Offline Read-Only Counterfactual Replay ($0)
```bash
.venv/bin/python bench/ab_factorial_all.py \
  --replay-db --days 14 --state-db ~/.hermes/state.db \
  --out-dir /tmp/tr-factorial-replay
```

##### B. Hermetic Fixture + Plugin Dry Run ($0)
```bash
.venv/bin/python bench/ab_factorial_all.py \
  --runs 2 --dry-run --out-dir /tmp/tr-factorial-dryrun
```

##### C. SWE-bench Lite Dry Run & Live Pilot (4 Core Arms)
Default `--arms` runs the 4 high-signal arms (`baseline,compact_spill,isolation,combined`), with optional `--suite swebench` using official hidden tests (`~/bench-data/swe-dj/grade_dj.py`):
```bash
# Dry-run on real SWE-bench Lite checkouts + official hidden grader ($0)
.venv/bin/python bench/ab_factorial_all.py \
  --suite swebench --runs 1 --dry-run --out-dir /tmp/tr-swebench-dryrun

# Live billed SWE-bench Lite pilot (only when authorized)
TOOLRECALL_AB_KEY_A="..." TOOLRECALL_AB_KEY_B="..." \
.venv/bin/python bench/ab_factorial_all.py \
  --suite swebench --runs 5 --live --confirm-spend --max-spend-usd 5.0 \
  --out-dir /tmp/tr-swebench-live
```

---

#### 4. Reporting Rules
- Never publish `--replay-db` counterfactuals or `--dry-run` synthetic rows as billed live savings.
- Track total cost (`Σ cost_usd`) including both parent and child subagents on `isolation`/`combined`/`all_stacked`.
- Never count `cache_read_tokens` as ToolRecall savings.


## Part 6 — Pre-Registered A/B Plan: Exploration Isolation & Write-Time Spill

**Status:** Pre-registered design + dry-run verified harness (`bench/ab_isolation_spill.py`).
**Live API spend status:** **Not run** (`--live` requires explicit `--confirm-spend` and operator approval).

---

#### 1. Why These Two Tracks (and Not Proxy Dedup or File-Only Working Set)

Offline audits over `~/.hermes/state.db` (761 sessions) and `mcp-replay-bench` parquets eliminated the other two candidates before any API spend:

- **File-only Working Set (`working-set-v1.md`)** matched only 4.3% (median) of long Hermes sessions and fired on 0/124 over-target sessions under the cache-aware guard.
- **Forward-proxy request-body dedup (`dedup-cache-aware-v1.md`)** saw only **0.11%–0.51%** duplicate outputs in live Hermes sessions (Hermes already dedups `read_file`/`skill_view` natively).

The two pools that actually dominate live Hermes context bytes (14-day audit, 111 sessions, 12.00 MB live):
1. **Exploration bursts (`>=3` contiguous non-edit calls):** **74.1%** of live bytes, with **0** `delegate_task` calls.
2. **Oversized (`>4 KB`) non-edit tool outputs:** **42.9%** of live bytes.

---

#### 2. Track A — Exploration Isolation (`feat/exploration-isolation-skill`)

- **Arm A (Control):** Standard `~/.hermes/AGENTS.md` (no delegation rule).
- **Arm B (Treatment):** Same `AGENTS.md` plus the 6-line `exploration-isolation` rule (`>=5–8` read/search/terminal calls → `delegate_task` with `<=400`-word structured summary return contract).

| Hypothesis | Metric (per session) | Pass threshold | Falsifier (reject if holds) |
|---|---|---|---|
| **H1 (Net cost)** | `Σ cost_usd` (**parent + ALL child subagents combined**) | **≥15% lower** median in Arm B | Drops **<10%** |
| **H2 (Context longevity)** | Turns per compaction / compactions per session | **≥1.5×** turns/compaction (or compactions drop) | No improvement |
| **H3 (Quality parity)** | Blinded rubric pass rate + wall time | Pass rate ≥ Arm A; wall time `<= +25%` | Any pass rate drop or wall time `> +25%` |

- **Early stop:** If Arm B records `0` `delegate_task` calls in the first 2 treatment runs, halt immediately and tune the prompt rule before collecting more runs.

---

#### 3. Track B — Write-Time Output Spilling (`feat/spill-output-blobs`)

- **Arm A (Control):** `[spill].enabled = false`.
- **Arm B (Treatment):** `[spill].enabled = true` (`max_bytes = 4096`, `ttl = 86400`) + `toolrecall-spill` Hermes `transform_tool_result` plugin, run single-agent (no `delegate_task`).

| Hypothesis | Metric | Pass threshold | Falsifier (reject if holds) |
|---|---|---|---|
| **H1 (Billed savings)** | `Σ cost_usd` and `Σ prompt_tokens` | **≥10% lower** on long runs | Drops **<10%** |
| **H2 (Zero prefix bust)** | Provider prefix `cache_read / prompt_tokens` | Drops **≤5 percentage points** vs Arm A | Drops **>5 pp** |
| **H3 (Lossless utility)** | `recall_get` page-in rate & rubric pass rate | Page-in `<50%` of spilled blobs; pass rate ≥ Arm A | Page-in `>=50%` or any pass rate drop |

---

#### 4. Shared Controls & Experimental Protocol

1. **Deterministic local fixture tasks (`bench/ab_isolation_spill.py`):**
   - `t1_branch_audit` — 8-module Python package with 3 seeded defects + noisy build logs (`report.json` output).
   - `t2_bug_triage_fix` — multi-module Python package + verbose test suite emitting >12 KB trace before 2 failing assertions (`pytest` fix).
   - `t3_db_forensics` — SQLite `events.db` (5,000 rows + 3 anomaly classes) + noisy text dump (`findings.json` output).
2. **Interleaved pairing:** Alternate `A → B` and `B → A` per run index so upstream latency / cache state never biases one arm.
3. **Sample size:** Minimum `n = 5` runs per arm per track for any live claim; report **median + IQR**.
4. **Isolation & billed truth:**
   - Each arm run gets its own dedicated ToolRecall daemon + embedded forward proxy bound to a dynamically allocated ephemeral localhost port (`!= 8569`) and a short temp UDS socket (`/tmp/tr_ab_*/tr.sock`), managed by `HermeticToolRecallStack`.
   - The daemon subprocess runs with `HOME=<run_dir>/tr_home` so `proxy_usage.csv`, `cache.db`, `knowledge.db`, and `toolrecall.log` write strictly inside `<run_dir>/tr_home/.toolrecall/` — **never** touching shared `:8569`, `/run/user/<uid>/toolrecall.sock`, `~/.toolrecall/`, or `~/.hermes/`.
   - Hermes runs with `HERMES_HOME` and `AGENT_HOME` pinned to `<run_dir>/hermes_home` (isolated `state.db`, generated `config.yaml` with `model.base_url: http://127.0.0.1:<ephemeral_port>/v1`), `OPENAI_BASE_URL` / `OPENROUTER_BASE_URL` pinned to that ephemeral proxy URL, `TOOLRECALL_SHIM_DISABLE=1`, and separate provider API keys per arm (`TOOLRECALL_AB_KEY_A`, `TOOLRECALL_AB_KEY_B`).
   - Safe to execute in parallel alongside production Hermes sessions and other A/B experiments with zero double-measuring or cross-contamination.
   - **Track B Arm B preflight:** Before any live spend, `_run_live_hermes` verifies `plugins/hermes-toolrecall-spill` was staged into `<run_dir>/hermes_home/plugins/toolrecall-spill` and the hermetic daemon `ping` reports `spill_enabled is True`.
5. **Hard spend cap:** Runner halts immediately if cumulative `cost_usd >= $5.00` (enforced inside `--live` loop).
6. **Blinded grading:** `grade_task(task_id, workspace_dir)` inspects only final workspace artifacts on disk and never receives arm identity.

---

#### 5. Do Not Claim

- **Never** publish `--dry-run` synthetic telemetry as measured savings or API proof.
- **Never** omit child subagent costs when reporting Track A (`Σ cost_usd` must include parent + all child runs).
- **Never** present provider prefix-cache reads (`cache_read_tokens`) as ToolRecall savings.
- **Never** generalize percentages beyond the exact tested harness, model, and date.
