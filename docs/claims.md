# Claims & Reporting Rules

This file governs what may be claimed about ToolRecall's token, cost, and time savings, and what must not be claimed. Every published number carries its **workload**, **baseline**, and **provider-caching state** together with the sample size and measurement date.

*(Sign convention across ToolRecall docs and benchmarks: negative `%` = cheaper, fewer tokens, or shorter; positive `%` = costlier, more tokens, or longer.)*

## 0. The Three-Field Rule

A savings percentage is meaningless without three fields attached:

1. **Workload** — what the agent actually did (tasks, turn/call counts, sample size `n`, and model/harness).
2. **Baseline** — which counterfactual is compared:
   - **B1 (naive / no ToolRecall):** unmodified agent with Working Set / dedup / tracker OFF (note: provider prompt caching may still be ON on live APIs, or OFF in synthetic naive-baseline replays).
   - **B2 (provider-cached):** explicit equal-work A/B over a hot provider prefix cache (`per-arm` billing truth).
   - **B3 (live measured):** billed dollars (`usage.cost`) vs counterfactual on real mixed production traffic.
3. **Provider-caching state** — whether provider prefix caching was active, what share of input it absorbed, and the **uncached:cached** (or **cache-write:cache-read**) price ratio.

A number missing any of the three is **not publishable**.

| Regime | What it measures | Typical result |
|---|---|---|
| **B1 naive (synthetic / replay)** | No tool-result reuse, no provider prompt cache | −30 % to −32 % on re-read-heavy scripts |
| **B1/B2 Working Set (OpenAI / OpenRouter, `1.0×` cache write)** | Batched prefix-cache-aware eviction past `60k` resident tokens (`n=3` to `n=6` per arm) | **−16 % to −27 %** repriced (ADK 6v6, depends on `20:1` vs `3.6:1` cached discount); **−23.1 %** pooled on Hermes 60-issue SWE-bench |
| **B1/B2 Working Set (Anthropic `ttl: "1h"`, `20:1`–`40:1` write)** | Batched eviction with pinned breakpoint (`n=1` to `n=3` per arm) | **−16 % to −30 %** peak context; cost **−0.5 % to +26.3 %** CLI (headroom, not cost savings) |
| **B3 live measured (one box, mixed traffic)** | Billed dollars on real Hermes + Claude Code traffic | **1.2–1.6 %** of weekly bill (`97.6 %` input already provider `cache_read`) |

---

## 1. Reconciled Claim Register

| # | Claim | Workload | Baseline | Provider-caching state & pricing | Evidence (instrument · date) | Quotable? |
|---|---|---|---|---|---|---|
| C1 | Re-reading an unchanged file returns a stub: bridge `28,327 B → 276 B`, shim `20,064 B → 245 B` | Single unchanged file re-read on both surfaces, `v0.8.29` | n/a — I/O fact, not a dollar saving | n/a — no model call | Wire capture + `access_log` (`mcp_dedup`) · 2026-12-02 | ✅ Always as "mechanism works", never as a saving |
| C2 | **−32.3 % prompt tokens, −30.0 % billed** | 8-turn SWE-bench Lite script, 80 requests/arm (`bench/litellm_dedup`) | **B1 naive** (unmodified request bodies) | **OFF** in naive comparison; repeat copies stubbed before provider | [BENCHMARK.md](BENCHMARK.md) / [RESULTS.md](RESULTS.md#input-dedup) | ✅ Only with *"re-read-heavy script, naive baseline"* |
| C3a | **−23.1 % billed** pooled (`$0.5247` vs `$0.6823`; paired `−17.0 % ± 46.3 %`, range `−47.6 % .. +36.3 %`), **−28.0 % prompt tokens**, **−32.3 % ± 17.5 % peak context**, pass `59/60` vs `60/60` | Hermes (`deepseek-v4.1-flash-1017`), `n=3` paired 20-issue continuous SWE-bench sprints (`60` issues/arm) | **B1** unmodified Hermes continuous baseline | **ON** (`98.3–99.1 %` cache read, OpenRouter `1.0×` write) | [BENCHMARK.md §6](BENCHMARK.md#6-n3-paired-20-issue-continuous-swe-bench-benchmark--hermes-tier-1-working-set--16-kb-spill) · 2026-11-27 | ✅ With paired SD (`±46 pp`) and flat output (`+3.5 %`) / wall (`−0.5 % ± 35.2 %`) |
| C3b | **−44.5 % billed**, **−50.4 % prompt tokens**, **−50.8 % peak context**, pass `2/4` vs `3/4` | Hermes (`deepseek-v4.1-flash-1017`), 4 continuous DeepSWE tasks, `n=1`/arm | **B1** unmodified Hermes | **ON** (`98.5–99.5 %` cache read); baseline hit `3` timeouts vs `0` | [BENCHMARK.md §10](BENCHMARK.md#10-deepswe-v11-paired-continuous-benchmark--hermes--claude-code) · 2026-11-29 | ⚠️ Only with **`n=1` and 3-timeout disclosure** |
| C4a | **Batch 1:** **−24.6 %** (`Dec 1` `20:1`), **−33.1 %** (`Nov 30` `3.6:1`), **−25.6 %** (`Gemini 4 Hydrogen` `20:1` proj.), **−37.3 % prompt**, **−41.5 % peak** *(output `−21.3 %` & wall `−31.4 %` did NOT replicate)* | Google ADK via LiteLLM (`deepseek-v4.1-flash-1017`), 4 continuous DeepSWE tasks, `n=3`/arm | **B1** unmodified ADK | **ON** (~`98–99 %` cache read; uncached `+39 %`) | [BENCHMARK.md §12](BENCHMARK.md#12-google-adk-deepswe-v11-3x3-working-set-default-vs-small-profile) · 2026-12-01 | ⚠️ Must disclose Batch 2 non-replication of output & wall time |
| C4b | **Batch 2 (clean, with full output traces):** **−6.4 %** (`Dec 1` `20:1`, input-only **−12.2 %**), **−18.7 %** (`Nov 30` `3.6:1`, input-only **−23.0 %**), **−8.5 %** (`Gemini 4 Hydrogen` proj.), **−25.0 % prompt**, **−28.6 % peak**, uncached `+74 %`, output **`+1.3 %`** (`p=0.90`), LLM wait `8.44 → 7.88 s/call` | Google ADK via LiteLLM (`deepseek-v4.1-flash-1017`), 4 continuous DeepSWE tasks, `n=3` clean/arm (`rep0` & `rep2` baseline rerun at low load) | **B1** unmodified ADK | **ON** (`~98–99 %` cache read; OpenRouter shifted upstream rate `10×` mid-run, so repriced from exact tokens) | [BENCHMARK.md §12](BENCHMARK.md#12-google-adk-deepswe-v11-3x3-working-set-default-vs-small-profile) · 2026-12-02–03 | ✅ Primary evidence on why `20:1` vs `3.6:1` ratio & output variance matter |
| C4c | **Pooled ADK (Batch 1+2 clean, `n=6`/arm):** **−16.3 %** (`Dec 1` `20:1`, input-only **−20.4 %**), **−26.5 %** (`Nov 30` `3.6:1`, input-only **−29.9 %**), **−17.8 %** (`Gemini 4 Hydrogen` proj.), **−31.6 % prompt**, **−35.5 % peak**, output `−11.1 %` (`p=0.125`, NS), pass `19/24` vs `15/24` *(includes loaded `r1` `0/4`)* | Google ADK via LiteLLM, 4 DeepSWE tasks, `n=6`/arm pooled (`20:1` vs `3.6:1` schedules) | **B1** unmodified ADK | **ON** (`98–99 %` cache read; uncached `+55 %`) | [BENCHMARK.md §12](BENCHMARK.md#12-google-adk-deepswe-v11-3x3-working-set-default-vs-small-profile) · 2026-12-03 | ✅ **Strongest aggregate ADK Working Set datapoint** |
| C5 | **Claude Code Working Set (`ws_trigger=30k`, `ttl: "1h"`, `evict_tool_inputs=true`, `n=3`/tier):** `i5` (0 waves): `5/5`, CLI `+3.6 %` / 1h `+5.6 %`; `i20`: **−20.5 % peak**, `−6.9 %` prompt, CLI **`+26.3 %`** / 1h `+11.7 %`, pass `18.0` vs `17.7/20`; `i40`: **−16.4 % peak**, `−13.5 %` prompt, CLI **`−0.5 %`** / 5m `−7.5 %` / 1h `−5.7 %`, pass **`32.7` vs `35.0/40`** | Claude Code (`claude-sonnet-5-5`), `5`/`20`/`40` Django SWE-bench issues × 3 interleaved reps (`18` runs total, quota-gated) | **B2** forward proxy + compaction hook, Working Set OFF | **ON** (`ttl: "1h"`, `20:1` API / `40:1` CLI write:read; `cw` `+80.3 %` on `i20`, `+29.8 %` on `i40`) | [BENCHMARK.md §13](BENCHMARK.md#13-claude-code-sonnet-3-tier--3-rep-working-set-matrix-i5-i20-i40) · 2026-12-01–02 | ✅ Proves Anthropic WS is **headroom-only, default OFF** |
| C6 | **−31 % billed** (`$6.30 → $4.36`), **−46 % prompt tokens** | Scripted 450-turn bugfix workload, Hermes Context Tracker (`deepseek-v4-flash`) | **B1** naive full-history | **OFF** in naive baseline | [BENCHMARK.md Part 1](BENCHMARK.md#part-1--three-arm-context-efficiency-benchmark) | ✅ Only with *"scripted workload, Context Tracker"* |
| C7 | **7-day avoided $0.0458 / $3.7075 = 1.2 %** (Dec 2 13:45 UTC); **1.4 %** (13:55 UTC); **$0.0746 / $4.4890 = 1.6 %** (Dec 3 07:01 UTC) | Real mixed Hermes + Claude Code sessions on one box (`2026-11-26` → `12-03`, `5,378` reqs) | **B3** actual bill vs equal-work counterfactual after removing plumbing (`0d25f63`) | **ON** — `97.6 %` of input tokens (`302.9M / 310.3M` on Dec 1) were provider `cache_read` | `proxy_usage.csv` + `toolrecall-stats-context.py` · 2026-12-02–03 | ✅ Only with *"one box, one week, mixed traffic, provider caching ON"* |

---

## 2. The Live Datapoint in Full (`B3`)

Snapshot from the daily summary (`proxy_usage.csv` billed truth + `access_log` equal-work avoided tokens **after** subtracting `config.toml` self-reads fixed in `0d25f63`):

| Day | Reqs | Billed (`usage.cost`) | Avoided (before fix) | Avoided (after fix) | Saved share | Note |
|---|---:|---:|---:|---:|---:|---|
| 2026-11-29 *(partial from 16:33 UTC)* | 763 | `$1.0905` | `$0.3393` | **`$0.0068`** | 0.6 % | 97 % of prior stub rows were `config.toml` |
| 2026-11-30 | 1,430 | `$1.0802` | `$0.5545` | **`$0.0003`** | 0.0 % | 66 % of stub tokens were plumbing |
| 2026-12-01 | 1,619 | `$0.5400` | `$0.1803` | **`$0.0117`** | 2.1 % | `97.6 %` provider `cache_read` (`302.9M / 310.3M`) |
| 2026-12-02 | 1,203 | `$1.3092` | — | **`$0.0559`** | 4.1 % | Includes diagnostic probes + full day |
| 2026-12-03 *(to 07:01 UTC)* | 17 | `$0.0012` | — | `$0.0000` | 0.0 % | Partial morning |
| **Σ 7d (snapshot 2026-12-03 07:01 UTC)** | **5,378** *(incl. 346 unmeasurable 11-27/28)* | **`$4.4890`** | *(Dec 2 13:45: `$1.0740` / `$3.7075`)* | **`$0.0746`** *(Dec 2: `$0.0458` = `1.2 %`)* | **1.6 %** | Moving 7-day snapshot (`1.2–1.6 %`) |

### Why live savings are ~1–2 % while benchmarks report ~16–30 %

1. **Provider caching already absorbs most repeats:** On Dec 1, `302.9M` of `310.3M` prompt tokens (**97.6 %**) were provider `cache_read`, billed ~10×–20× cheaper than fresh input. On Dec 1–2, the naive counterfactual estimate was only **1.02×–1.07×** the actual bill — leaving single-digit headroom.
2. **Low repeat-to-stub conversion:** On Dec 1, `5,377` of `10,288` read rows (`29.6M` of `50.6M` tokens) were repeat reads of the same path within 300 s, yet only `172` stubs (`1.09M` tokens = **3.7 %** of repeat tokens) materialized because Working Set eviction, shell/test outputs that never re-enter prompts, and TTL/armor gates filter most repeats.
3. **Plumbing inflation was caught and fixed:** Before `0d25f63`, `toolrecall` importing itself caused repeated `24 KB` `config.toml` reads through the shim (`1,696` rows / `~8.0M` tokens), inflating the 7-day headline **24×** (`23.5 % → 1.2 %`).

---

## 3. Time & Output-Token Claims Audit

1. **ADK Batch 1's `−21.3 %` output reduction and `−31.4 %` solve-wall speedup are NOT publishable claims:**
   - **Batch 2 did not replicate either effect:** Mean output was `186.8k` (baseline) vs `189.2k` (Working Set), **`+1.3 %`** (`p = 0.90`). Mean per-call LLM wait was `8.44 s` vs `7.88 s` (`−7.5 %`). Across all `6` clean runs/arm pooled, output is `−11.1 %` (`p = 0.125`, not significant).
   - **Baseline stochasticity explains Batch 1:** Identical `baseline rep0` produced `273.4k` output in Batch 1 and `179.7k` in Batch 2 (`±40 %` run-to-run variance).
   - **Mechanisms tested and rejected:**
     - *Long-context verbosity:* Within-arm `corr(prompt_tokens, completion_tokens)` was **negative in 9 of 9 Batch 1 runs** (`−0.039` to `−0.166`).
     - *Rewrite-vs-patch split:* Full output traces (`trace.jsonl`) showed `0` whole-file rewrites in both arms, `60–75` patches and `4–10` new files in both arms, and `430–580k` chars of assistant prose vs `130–160k` chars of code.
     - *One-step controlled replay (`54` calls/arm):* Mean output was `900` (orig) vs `1,048` (`60k`, `95 % CI −432..+785`) vs `941` (`30k`, `95 % CI −520..+639`).
   - **Decomposition of Batch 1 wall time:** `68 %` of Batch 1's `−31.4 %` wall gap came from lower output volume, and Batch 2's wall difference (`48.3m` vs `35.8m`) sat entirely in tool execution (`14.0m` vs `5.0m`), not model speed.
2. **Hermes equal-output control confirms flat wall time:** In `BENCHMARK.md` §6 (`n=3`, 60 issues), output tokens were `+3.5 %` (`52.3k` vs `54.1k`) and solve wall time was **`−0.5 % ± 35.2 %`** (pooled `−2.8 %`) despite `−28.0 %` prompt tokens and `−32.3 %` peak context.
3. **What IS real on time:** **Structural headroom** — lower peak context (`−28.6 %` to `−41.5 %` ADK; `−32.3 %` Hermes; `−16.4 %` to `−30.1 %` Claude) keeps sessions below context ceilings and avoids native compaction stalls or timeouts, rather than accelerating per-turn generation.

---

## 4. What We Must NOT Claim

- ❌ **Bare `"30 % savings"` without workload + naive/provider-cache qualifiers.** On live mixed traffic on this box with hot provider caching, the same stack saves **1.2–1.6 %**.
- ❌ **ADK `−21 %` output reduction or `−31 %` wall-time speedup.** Neither replicated in Batch 2.
- ❌ **Proxy counters (`ctx_dropped`, cache hit counts, stub tokens) as dollar savings.** Only per-arm billed usage or token-repriced counterfactuals count.
- ❌ **Plumbing-inflated totals.** Never include `config.toml` loads, `__pycache__`, or diagnostic probes.
- ❌ **Raw cross-day OpenRouter `cost_usd` comparisons without repricing.** OpenRouter changed DeepSeek V4.1 Flash pricing twice between Nov 30 (`$0.036/$0.010/$0.50`), Dec 1 (`$0.020/$0.001/$0.20`), and Dec 2–3 (upstream switching mid-run between `$0.001/M` and `$0.010/M` cached).
- ❌ **`"ToolRecall saves ~25–30 % on any provider"` as a magnitude promise.** Directionally true for input volume, but under a `20:1` uncached:cached discount (Dec 1 OpenRouter, Gemini 4 Hydrogen) and flat output, net savings compress (`−6.4 %` in ADK Batch 2; `−16.3 %` pooled; `−0.5 %` to `+26.3 %` CLI on Claude `1h`).

---

## 5. Arithmetic & Methodological Traps

- **`prompt_tokens` already includes `cache_read_tokens`** (and on Anthropic proxy logs, `cache_write_tokens` / `cache_read_tokens` accounting must be checked per provider). Never compute `cache_read / (prompt + cache_read)` — the share is `cache_read / prompt`.
- **Uncached:cached price ratio governs Working Set ROI:** Rebuilding the provider prefix cache costs `uncached - cached` per evicted wave. At `3.6:1` (Nov 30 OR), ADK Batch 2 input-only cost fell `−23.0 %`; at `20:1` (Dec 1 OR / Gemini 4 Hydrogen), the exact same tokens cut input-only cost by `−12.2 %` (`−6.4 %` / `−8.5 %` total with flat output).
- **Machine-load confounding:** Running parallel benchmarks or heavy `pytest`/disk scans on a 2-vCPU box inflates tool/wall times and can trigger spurious test timeouts (`rep0`/`rep2` Batch 2 baselines).
- **Wording that survives scrutiny:**

> *"Across two 3×3 DeepSWE runs on Google ADK (`deepseek-v4.1-flash-1017`), Working Set cut prompt tokens by **31.6 %** and peak context by **35.5 %**, reducing repriced input cost by **20.4 %** (`−16.3 %` total at 20:1 cached pricing, `−26.5 %` at 3.6:1 pricing); an earlier `−21 %` output / `−31 %` wall-time gap did not replicate in the second batch. On live mixed traffic on one cache-heavy box (`97.6 %` provider cache reads), weekly savings were **1.2–1.6 %** of the bill."*
