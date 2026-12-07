# Working Set Eviction — Consolidated Benchmark Summary

> **Scope:** Single-file, truthful summary of every ToolRecall **Working Set eviction** benchmark across **Hermes Agent**, **Claude Code**, **Google ADK (via LiteLLM)**, and **Antigravity CLI (`agy` BYOK, native Gemini)** — plus live mixed-traffic context (B3), exact token counts, cache-hit rates, rebuild premiums, operational confounders, and explicit non-claims.
>
> **Sign convention:** negative `%` = fewer tokens, lower cost, or shorter time; positive `%` = more tokens, higher cost, or longer time.
>
> **How to read sample sizes & billing:**
> - `n=1` is a directional observation, not a confidence interval.
> - Pass counts are reported as exact counts (`X/N`) as a non-inferiority guard, never as an efficacy claim.
> - Where providers changed rates mid-experiment (OpenRouter Batch 2) or use placeholder reference rates (`gemini-4-hydrogen` priced at `gemini-2.5-flash` `$0.30/$0.03/$2.50`), both the exact token counts and pricing basis are stated explicitly.

---

## 1. Executive Summary (Truthful Verdict)

**Working Set eviction is not a universal cost-saver.** Across 4 harnesses and >80 live benchmark runs, its net bill impact is governed by three variables:
1. **Provider prefix-cache pricing ratio (`uncached : cached` or `cache_write : cache_read`)** — rebuilding the tail after an eviction wave costs `(write_or_uncached - cached)` per tail token.
2. **Baseline cache-hit rate** — when provider caching already covers `96%–99.5%` of prompt tokens, each evicted token saves only `1/10` to `1/40` of an uncached token.
3. **Whether the session hits a hard context-window or compaction wall** — when baseline times out or triggers lossy native compaction, headroom dominates; when baseline cruises smoothly below the ceiling, cache-rebuild tax and stochastic re-reads dominate.

### Master Cross-Harness Comparison

| Harness & Provider | Cache Economics | Workload & Sample Size | Peak Context Δ | Prompt Tokens Δ | Cost Impact (Billed / Repriced) | Verdict |
|---|---|---|---|---:|---:|---|
| **Hermes** (OpenRouter / DeepSeek, GLM, Luna, Qwen3) | `1.0×` write (`3.6:1–10:1`); `1.25×` write (Luna); `1:1` uncached (Qwen3) | `n=3` 20-iss SWE-bench (`60`/arm); `n=3` Commit0 `128k` (`deepseek-chat`, `5481`/arm); Commit0 `GLM`, `Luna`, `Qwen3` | **`-30.9%` to `-50.8%`** (`-3.9%` at `128k` cap) | **`-28.0%` to `-69.5%`** (`-23.7%` fresh at `128k`) | SWE-bench `n=3`: **`-23.1%`**; Commit0 `128k` `n=3`: **`-8.1%`** (`-80%` compactions); Commit0: **`-48.7%`** (GLM `n=1`), **`-74.1%`** (Luna `n=1`), **`-54.7%`** (Qwen3 `1:1`) | **Saves money & avoids compactions/cliffs** on marathon builds, `128k` caps, & `1:1–5:1` models |
| **Hermes — Non-Sweet-Spot Controls** (LongMemEval & SRE `0`-wave) | `5:1` (`GLM`), `10:1` (`Luna`) | LongMemEval `30`q (`30/30` waves); SRE 18-ticket `n=3` (`0` waves) | `-53.6%` (LongMemEval L1) | `-49.4%` L1; `+66.4%` L2 recall turn | LongMemEval recall: `14/30` vs `17/30` (`p=0.453`), `53.3%` page-ins; SRE `0`-wave `-20%`/`-67%` = **pure model variance** | **Do not use for episodic recall**; always audit `ws_waves > 0` |
| **Google ADK** (LiteLLM / OpenRouter / DeepSeek) | `1.0×` write; repriced at `20:1` vs `3.6:1` | `n=6` clean/arm across two `3×3` DeepSWE batches | **`-35.5%`** pooled (`-41.5%` B1, `-28.6%` B2) | **`-31.6%`** pooled (`-37.3%` B1, `-25.0%` B2) | **`-16.3%`** at `20:1` (`-20.4%` in-only); **`-26.5%`** at `3.6:1` (`-29.9%` in-only). Batch 2 alone: `-6.4%` (`20:1`) / `-18.7%` (`3.6:1`) | **Reliable input/peak cut**; net USD depends strongly on `3.6:1` vs `20:1` ratio |
| **Claude Code** (Anthropic `sonnet`, opt-in) | `ttl: "1h"` write:read **`20:1`** API / **`40:1`** CLI | `n=3` × 3-tier matrix (`i5`/`i20`/`i40`, `18` runs) + `n=1` 40-issue v1/v2 + `n=1` 4-task DeepSWE | **`-16.4%` to `-30.1%`** | **`-6.9%` to `-21.4%`** | `i20`: **`+26.3%`** CLI (`+11.7%` 1h); `i40`: **`-0.5%`** CLI (`-5.7%` 1h / `-7.5%` 5m); `60k` DeepSWE: **`+13.0%`** CLI (`+10.4%` 1h) | **Headroom only (opt-in)**; `20:1–40:1` write tax erases cost savings |
| **Antigravity (`agy` BYOK)** (Native Gemini, opt-in) | `10:1–20:1` implicit cache (`95.8%–98.2%` baseline hit up to `385k`, `0` compactions) | Live Pilot 2 (`n=2`, `30k`) + Track A Chain 1 (`5` tasks `--resume`, `60k`) on `gemini-4-hydrogen` | **`-17.6%` to `-46.7%`** | **`-4.7%` to `-22.3%`** | **`+9.0%` to `+18.9%`** input-only (`+5.7%` to `+23.4%` total) | **Opt-in (`working_set_gemini = false`)** |
| **Local `llama.cpp` (ROCm)** (Hermes + Qwen4-35B-A3B, `128k`–`192k`) | Positional KV prefix cache (`95–97%` hit; hybrid checkpoints) | Zero-variance 94-turn timing/policy replay + R1/R2/V1 Commit0 (`tinydb`+`simpy`) | `-9.1k` to `-23.5k` avg depth | — | **Wave costs `120–150s` re-prefill; decode flat (`22→19 t/s`).** Net `+3%` to `+11%` slower unless it avoids a `4–8 min` compaction (`R1`: `~2–3%` net) | **Do not enable on KV-cached `llama.cpp` unless compaction-aware** |
| **Live Mixed Traffic (B3)** (Hermes + Claude, 1 box) | `97.6%` provider `cache_read` on real daily traffic | 7-day rolling window (`5,378` reqs, post-`0d25f63` plumbing fix) | — | — | **`-1.2%` to `-1.6%`** of weekly bill (`$0.0458–$0.0746` avoided on `$3.71–$4.49`) | **Reality check:** hot provider caching leaves single-digit headroom in ordinary mixed traffic |

---

## 2. Hermes Agent Benchmarks (OpenRouter / DeepSeek, `1.0×` Cache Write)

All Hermes Working Set runs used `deepseek/deepseek-v4.1-flash-1017` via OpenRouter (`1.0×` uncached input cost on cache rebuild — no `1.25×` or `2.0×` write surcharge) with default thresholds `trigger=60,000`, `target=20,000`, `min_batch=25,000`, `protect_last=6`, sticky state enabled, and `16 KB` file-backed spill.

### 2.1 `n=3` Paired 20-Issue Continuous SWE-bench (`60` Issues/Arm, 2026-11-27)

Three paired continuous sprints (`run1_ab_0_20` issues `1..20`, `run2_ba_20_40` disjoint issues `21..40` in reversed BA order, `run3_ab_seed42` shuffled seed 42). Zero timeouts, zero HTTP 400/schema errors, and **`0` `ws_evicted` page-ins** across all 6 runs.

| Run (Order & Slice) | Arm | Pass | Billed USD | USD Δ | Prompt Tok | PT Δ | Peak PT | Cache Read % | Turns | Out Tok | WS Waves (`Msgs`, `Est Tok`) | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|
| `run1_ab_0_20` (AB, `1..20`) | `baseline` | `20/20` | `$0.2472` | `0.0%` | `21.43M` | `0.0%` | `171,366` | `99.24%` | `220` | `57,282` | `0` | `1683.3s` |
| | `working_set` | `20/20` | **`$0.1488`** | **`-39.8%`** | `11.77M` | **`-45.1%`** | **`114,075`** | `97.71%` | `167` | `48,146` | `3` (`138`, `98,188`) | `1310.2s` |
| `run2_ba_20_40` (BA, `21..40`) | `baseline` | `20/20` | `$0.1762` | `0.0%` | `14.91M` | `0.0%` | `159,067` | `98.97%` | `179` | `46,081` | `0` | `1215.8s` |
| | `working_set` | `19/20` | `$0.2401` | `+36.3%` | `19.59M` | `+31.4%` | **`136,339`** | `98.66%` | `238` | `74,736` | `2` (`112`, `55,531`) | `1704.4s` |
| `run3_ab_seed42` (AB, `seed=42`) | `baseline` | `20/20` | `$0.2589` | `0.0%` | `22.74M` | `0.0%` | `190,384` | `99.18%` | `224` | `53,428` | `0` | `1189.7s` |
| | `working_set` | `20/20` | **`$0.1358`** | **`-47.6%`** | `11.17M` | **`-50.9%`** | **`96,683`** | `98.49%` | `186` | `39,422` | `1` (`76`, `30,702`) | `958.9s` |
| **Pooled / Mean ± SD (`n=3`)** | **`working_set` vs `base`** | **`59/60` vs `60/60`** | **`$0.5247` vs `$0.6823`** | **`-23.1%` pooled** (`-17.0% ± 46.3%`) | **`42.53M` vs `59.09M`** | **`-28.0%` pooled** (`-21.5% ± 45.9%`) | **`-32.3% ± 17.5%`** (cut `3/3`) | `98.29%` vs `99.13%` | `591` vs `623` | `162.3k` vs `156.8k` (`+3.5%`) | `6` waves (`326` msgs, `184.4k` tok) | **`-2.8%` pooled** (`-0.5% ± 35.2%`) |

- **Honest takeaways:** Peak context fell on **3/3 runs** (`-32.3% ± 17.5%`), even in Run 2 where stochastic turn growth (`+59` turns, `+62%` output — beginning *before* Wave 1 fired on issue `8/20`) pushed Run 2 cost to `+36.3%`. Wall time was flat (`-0.5% ± 35.2%`) when output tokens were flat (`+3.5%`).

### 2.2 `n=1` Unified Forward-Proxy Smoke (8 Issues) & DeepSWE v1.1 (4 Continuous Tasks)

| Benchmark (Date) | Arm | Pass | Billed USD | USD Δ | Prompt Tok | PT Δ | Peak PT | Cache Read % | Turns | WS Waves (`Items`, `Est Tok`) | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|
| **8-Issue Proxy WS** (2026-11-28, `n=1`) | `baseline` | `8/8` | `$0.0897` | `0.0%` | `7.29M` | `0.0%` | `120,567` | `98.41%` | `108` | `0` | `1013.6s` |
| | `proxy_ws` | `8/8` | **`$0.0528`** | **`-41.1%`** | **`4.07M`** | **`-44.2%`** | **`82,848`** (`-31.3%`) | `97.32%` | `77` | `1` (`68`, `38,649`) | `372.6s` |
| **DeepSWE v1.1** (2026-11-29, `4` tasks, `n=1`) | `baseline` | `3/4` | `$0.6946` | `0.0%` | `56.93M` | `0.0%` | `428,761` | `99.49%` | `226` | `0` | `2202.4s` (`3` timeouts) |
| | `working_set` | `2/4` *(1)* | **`$0.3858`** | **`-44.5%`** | **`28.25M`** | **`-50.4%`** | **`210,860`** (`-50.8%`) | `98.52%` | `215` | `4` (`222`, `126,275`) | **`1522.9s`** (`-30.8%`, `0` timeouts) |

*(1) On DeepSWE `working_set`, Task 1 (`vulture`) missed 4 P2P checks (`291/295`) **before Wave 1 ever fired**.*

- **8-issue attribution caveat:** The `60k` trigger only fired on Turn `76` of `77`, so most of the aggregate `-41.1%` gap came from Turn-1/Issue-1 turn variance (`109` vs `52` msgs). However, Turns `75 → 76 → 77` directly verified single-turn payback on `1.0×` OpenRouter: `82.8k → 42.7k` active prompt (`+$0.000302` rewrite on `t=76`), immediately re-cached at `96.8%` on `t=77` (`$0.000582` vs `$0.001014`, **`-42.6%` per-turn cost**).
- **DeepSWE `evict_tool_inputs` finding:** Evicting assistant `write_file`/`terminal` inputs caused `deepseek-v4.1-flash-1017` to imitate its own `[toolrecall working-set] Prior ... input evicted` stubs on 3 turns after Waves 2–3. This led to flipping `evict_tool_inputs = false` by default.
- **DeepSWE timeout disclosure:** Baseline hit `3` timeouts (`600s` task cap) vs `0` in `working_set`, so part of the `-44.5%` / `-30.8%` gap reflects timeout avoidance.

### 2.3 Commit0 Extended (`tinydb`, `simpy`, `pyjwt`, `marshmallow` — Dec 5, 2026)

Using `bench/ab_commit0_crossover.py --working-set-only` (isolated Forward-Proxy Working Set `60k/20k/25k`, `evict_tool_inputs = false`, `[spill]`/`dedup` OFF) across `22` sequential milestones (`1,827` official pytest checks; `16` milestones / `599` checks for `Qwen3` 3-repo). For `GLM-5.3-Flash` and `GPT-6-Luna`, both arms forked from an identical Milestone-6 `tinydb` checkpoint (`state.db` + `repos/`).

| Model & Regime | Arm | Pass | Billed USD | Prompt Tok | Peak PT | Out Tok | Cache Hit | Turns | WS Waves (`Evicted`) | Native Comp | Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| **`z-ai/glm-5.3-flash`** (`5:1`, `1.0×` cw, forked `7..22`) | `baseline` | `1827/1827` | `$0.1880` | `22.72M` | `255,684` | `64.6k` | `98.60%` | `110` | `0` | `0` | `1603.8s` |
| | `working_set` | `1827/1827` | **`$0.0964`** (`-48.7%`) | `11.36M` (`-50.0%`) | **`176,587`** (`-30.9%`) | `38.5k` | `98.12%` | `78` | **`1`** (`52` msgs, `45.4k` tok) | `0` | `1018.9s` |
| **`openai/gpt-6-luna`** (`10:1`, `1.25×` cw, forked `7..22`) | `baseline` | `1827/1827` | `$2.4220` | `121.09M` | `520,881` | `186.5k` | `99.28%` | `368` | `0` | **`1`** | `2542.1s` |
| | `working_set` | `1827/1827` | **`$0.6274`** (`-74.1%`) | `36.88M` (`-69.5%`) | **`272,488`** (`-47.7%`) | `97.4k` | `95.18%` | `206` | **`8`** (`359` msgs, `288.0k` tok) | `1` *(1 to)* | `2328.8s` |
| **`qwen/qwen3-coder-30b-a3b-instruct`** (`1:1` uncached, `1..16`) | `baseline` | `129/599` | `$1.9970` | `13.05M` | `162,279` | `66.2k` | **`0.00%`** | `160` | `0` | **`1`** | `1266.1s` |
| | `working_set` | **`140/599`** | **`$0.9046`** (`-54.7%`) | `5.90M` (`-54.8%`) | **`85,590`** (`-47.3%`) | `33.0k` | **`0.00%`** | `116` | **`1`** (`55` msgs, `26.8k` tok) | **`0`** | `571.2s` |

- **Variance-free Layer 1 counterfactual replay on the recorded `baseline` `state.db` transcripts (`replay_working_set_db.py`, `working_set_extended`):**
  - **Luna (`539` turns):** `193.40M → 69.02M` prompt tokens (**`-64.3%`**), `811.3k → 269.4k` peak (**`-66.8%`**, staying under Luna's `>272k` `2×` long-context pricing cliff), `19` waves (`566` msgs), **`-61.3%`** net weighted input at `r=0.10` (`-63.7%` at `r=0.36`).
  - **GLM (`180` turns):** `14.48M → 8.63M` prompt tokens (**`-40.4%`**), `138.6k → 78.7k` peak (**`-43.2%`**), `2` waves (`84` msgs), **`-35.4%`** net weighted input at `r=0.10` (`-39.4%` at `r=0.36`).
- **Takeaway:** Even after stripping turn-count variance, Working Set delivers `-35%` to `-61%` mechanical input savings on multi-repo marathon builds, prevents native compaction on `Qwen3` (`0` vs `1`), and keeps `GPT-6-Luna` below its `>272k` `2×` price tier.

### 2.4 `n=3` Commit0 4-Repo `128k` Compaction-Avoidance Replication (`deepseek-chat`, Dec 6, 2026)

Three interleaved replications (`AB / BA / AB`) across all `22` Commit0 milestones (`1,827` checks/run = `5,481` checks/arm) on direct DeepSeek (`deepseek-chat`, `context_length = 131,072`, `10:1` implicit prefix cache, `$0.28/M` miss, `$0.028/M` hit, `$0.42/M` out; actual `/user/balance` delta across all 6 runs: `$0.49` total).

| Rep (Order) | Arm | Pass | Turns | Prompt Tok | Fresh In Tok | Out Tok | Cache Hit | Peak PT | Native Comp | WS Waves | Est. USD (`$0.28/$0.028/$0.42`) | Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `Rep 1` (AB) | `baseline` | `1827/1827` | `113` | `7.10M` | `198,263` | `37,613` | `97.2%` | `98,142` | `1` | `0` | `$0.2646` | `569.2s` |
| | `working_set` | `1827/1827` | `125` | `7.66M` | `125,809` (`-36.5%`) | `33,278` (`-11.5%`) | `98.4%` | `90,287` | **`0`** | `1` | `$0.2601` (`-1.7%`) | `768.2s` |
| `Rep 2` (BA) | `baseline` | `1823/1827` | `108` | `6.62M` | `281,675` | `64,855` | `95.7%` | `99,995` | `2` | `0` | `$0.2835` | `1403.5s` |
| | `working_set` | **`1827/1827`** | `113` | `6.90M` | `261,722` (`-7.1%`) | `50,711` (`-21.8%`) | `96.2%` | `97,832` | **`1`** | `1` | `$0.2805` (`-1.1%`) | `1327.1s` |
| `Rep 3` (AB) | `baseline` | `1827/1827` | `120` | `7.65M` | `269,421` | `58,968` | `96.5%` | `97,073` | `2` | `0` | `$0.3068` | `1146.6s` |
| | `working_set` | `1827/1827` | `100` | `6.51M` | `184,582` (`-31.5%`) | `38,481` (`-34.7%`) | `97.2%` | `95,630` | **`0`** | `2` | `$0.2448` (`-20.2%`) | `592.2s` |
| **Mean ± SD (`n=3`)** | **`ws` vs `base`** | **`5481` vs `5477`** | `113` vs `114` | `7.02M` vs `7.12M` (`-1.4%`) | **`190.7k ± 68.2k` vs `249.8k ± 45.0k` (`-23.7%`)** | **`40.8k ± 8.9k` vs `53.8k ± 14.3k` (`-24.1%`)** | `97.3%` vs `96.5%` | `94.6k` vs `98.4k` (`-3.9%`) | **`0.33` vs `1.67` (`-80.0%`)** | `1.33 ± 0.58` | **`$0.2618` vs `$0.2850` (`-8.1%`)** | `895.8s` vs `1039.8s` (`-13.8%`) |

- **Key takeaway (`128k` compaction avoidance):** When constrained to a `128k` (`131,072`) context window, `baseline` repeatedly hit Hermes's native `<CONTEXT_SUMMARY>` compaction (`5` compactions across `3` runs, destroying cached prefixes and forcing full fresh-token re-fills; `1823/1827` on Rep 2). Working Set avoided native compaction on `2/3` runs (`1` total vs `5`, **`-80.0%`**), achieved **`5481/5481` (`100.0%`)** pass parity, and cut fresh input (`-23.7%`), output (`-24.1%`), and list-price USD (`-8.1%`) on **`3/3` replications**.

### 2.5 LongMemEval Coupled Recall (`30` Questions) & SRE 18-Ticket Variance Control (Dec 4–5, 2026)

1. **LongMemEval Tool-Backed (`30` stratified questions, `longmemeval_s_cleaned.json`, `z-ai/glm-5.3-flash`, `eval_longmemeval_ws.py`):**
   - **Layer 1 ingestion (`30/30` fired waves, `60` waves total, `990–993` bodies evicted):** `-49.41%` prompt tokens (`96.95M → 48.92M`), `-53.64%` peak (`128.0k → 59.3k`), **`60.0%` (`27/45`)** of ground-truth answer sessions evicted before the recall turn. Theoretical input deltas ranged from **`-49.41%`** (`1:1` vLLM) and **`-39.45%`** (`5:1` GLM) down to **`-5.22%`** (`40:1` Claude CLI `1h`).
   - **Layer 2 live recall (`$0.2263` total billed):** `baseline` **`17/30` (`56.7%`)** vs `working_set` **`14/30` (`46.7%`)** (`12` both pass, `5` base-only, `2` ws-only, `11` both fail, McNemar `p = 0.453` NS); **`53.33%` page-in rate** (`171` `read_file` calls), `+66.35%` recall-turn prompt tokens, `+169.87%` recall-turn output tokens, `-27.71%` recall-turn billed USD (`$0.0949` vs `$0.1313`). **Conclusion:** Working Set is **not** a substitute for episodic memory/RAG.
2. **SRE 18-Ticket Log Triage (`n=3` × 2 models, `216/216` passed, `$1.6474` total billed, `ab_sre_log_triage.py`):**
   - **`0` Working Set waves fired** on all 6 `working_set` runs (`glm-5.3-flash` peaked at `47.6k` resident; `gpt-6-luna` peaked at `50.6k` resident on `working_set` via `grep`, vs `389k–391k` on `rep1`/`rep3` `baseline` via `read_file`).
   - Observed `-20.06%` (GLM) and `-66.59%` (Luna) prompt deltas were **100% pure `0`-wave tool-choice variance**, proving why `ws_eviction_waves > 0` must always be audited.

### 2.6 Reverted Experiment: Model-Cooperation Prompts & Eager Boundary Cuts (2026-11-28–29)

Testing prompt-guided cooperation (`inject_prompt`, `AGENTS.md`, `<!-- ws:task-done -->`, eager task-boundary cuts) on Hermes (`10`- and `15`-issue sprints) proved **net negative vs. silent proxy (`none`)** and was reverted:
- **15-issue Hermes (`run1_0_15`, `15/15` all arms):** silent `none` (`$0.1033`, `149` turns, `31.1k` out, `1` wave, `0` page-ins) beat both `inject` (`$0.1206`, **`+16.7%`**, `41.5k` out `+33.4%`) and `agents` (`$0.1284`, **`+24.3%`**, `49.9k` out `+60.4%`, `3` waves, **`1` `ws_evicted` page-in** — the only page-in observed across all Hermes runs).
- **Why it lost:** Asking the model to emit summary anchors/markers inflated output tokens by `+33%–60%` at matched turn counts (`150` vs `149`), and output tokens cost `10×–50×` cached input.

---

## 3. Claude Code Benchmarks (Anthropic `sonnet`, `20:1` API / `40:1` CLI `ttl: "1h"`)

Claude Code routes through ToolRecall's forward proxy (`ANTHROPIC_BASE_URL`) using `claude-sonnet-5-5` with `ttl: "1h"` prompt caching. Empirical Claude CLI accounting bills `1h` cache writes at **`~40:1`** vs cache reads (`~$4.00/M` `cw1h` vs `~$0.10/M` `cr`, `~$10/M` output); standard Sonnet 4.x list API rates are **`20:1`** (`1h`: `$6.00/M` vs `$0.30/M`) and **`12.5:1`** (`5m`: `$3.75/M` vs `$0.30/M`).

### 3.1 Evolution Across `n=1` 40-Issue SWE-bench & 4-Task DeepSWE Runs (2026-11-28–29)

| Run & Configuration | Arm | Pass | CLI USD | 5m API Est | 1h API Est | Prompt Tok | Cache Read % | `cw` (`1h`) Tok | Peak PT | Turns | WS Waves (`Items`, `Est Tok`) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **40-Issue v1** (unpinned breakpoint, `25k/10k/10k`) | `baseline` | `36/40` | `$3.0272` | `$6.8016` | — | `17.70M` | `99.07%` | `164.2k` | `173,658` | `186` | `0` |
| | `ws_v1` | `36/40` | `$4.4759` (`+47.9%`) | `$8.1973` (`+20.5%`) | — | `17.74M` (`+0.2%`) | `97.23%` | `490.4k` | **`140,443`** (`-19.1%`) | `219` | `4` (`109`, `41,082`) |
| **40-Issue v2** (pinned breakpoint + `evict_tool_inputs`, `30k/10k/15k`) | `baseline` | `35/40` | `$3.3099` | `$7.4540` | `$7.8557` | `19.45M` | `99.08%` | `178.5k` | `187,973` | `191` | `0` |
| | `ws_v2` | `36/40` | `$3.4588` (`+4.5%`) | **`$6.8872`** (`-7.6%`) | **`$7.5366`** (`-4.1%`) | **`15.31M`** (`-21.3%`) | `98.19%` | `288.6k` | **`131,367`** (`-30.1%`) | `207` | `3` (`139`, `50,011`) |
| **DeepSWE v1.1** (`4` tasks, shipped `60k/20k/25k` `1h`) | `baseline` | `2/4` | `$1.6998` | `$2.8423` | `$3.1621` | `4.23M` | `96.63%` | — | `151,583` | `50` | `0` |
| | `working_set` | `2/4` | `$1.9211` (`+13.0%`) | `$3.0658` (`+7.9%`) | `$3.4898` (`+10.4%`) | **`3.32M`** (`-21.4%`) | `94.95%` | — | **`118,343`** (`-21.9%`) | `58` | `1` (`37`, `43,815`) |

- **v1 → v2 engineering proof:** In v1, lacking a pinned mid-history `cache_control` breakpoint caused Anthropic `cache_read` to fall all the way back to `11,014` tokens (static system+tools) on all 4 waves (`311.1k` wave `cw`). Relocating Claude Code's redundant `messages[-2]` slot to the frozen prior-wave boundary in v2 produced exact Wave-to-Wave hits (`cr = 56,878` on Wave 2, `88,223` on Wave 3), cutting wave `cw` by **`-68.3%`** (`311.1k → 98.7k`). Even so, at `40:1` CLI pricing, `1h` cache-write tax kept CLI cost slightly positive (`+4.5%`).
- **10-issue Claude `inject` prompt A/B (reverted, 2026-11-29):** `8/10` both arms, `0` waves (evictable peaked `14,189 < 15k`), `+4.1%` CLI (`$0.7127` vs `$0.6849`), `+15.1%` longer assistant text (`526.4` vs `457.3` chars).

### 3.2 `n=3` × 3-Tier Working Set Matrix (`i5`, `i20`, `i40` — `18` Quota-Gated Runs, 2026-12-01–02)

Interleaved `AB / BA / AB` (`--shuffle-seed 1`), both arms using `continuous_compact` + forward proxy: **Arm A** (WS OFF) vs **Arm B** (WS ON: `30k/10k/15k`, `ttl: "1h"`, `pin_anthropic_breakpoint=true`, and **`evict_tool_inputs=true`** on the benchmark branch vs shipped `false` default). Zero `ws_evicted` page-ins across all `18` runs.

| Tier (`n=3`/arm) | Arm | Pass (Mean) | CLI USD | 5m API USD | 1h API USD | Prompt Tok | Cache Read % | `cw` (`1h`) Tok | Out Tok | Peak PT | Calls | Waves | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **`i5`** (`5` issues) | `A` (no WS) | `5.00/5` | `$0.310` | `$0.530` | `$0.610` | `0.84M` | `95.3%` | `35.6k` | `9.9k` | `43.0k` | `30.3` | `0.0` | `3.3m` |
| | `B` (WS `30k`) | `5.00/5` | `$0.321` (`+3.6%`) | `$0.568` (`+7.2%`) | `$0.644` (`+5.6%`) | `0.94M` (`+11.8%`) | `96.1%` | `33.7k` (`-5.3%`) | `10.9k` (`+10.2%`) | `44.8k` (`+4.2%`) | `32.7` | `0.0` | `3.6m` |
| **`i20`** (`20` issues) | `A` (no WS) | `17.67/20` | `$1.407` | `$3.058` | `$3.302` | `6.78M` | `98.2%` | `108.4k` | `41.4k` | `115.8k` | `126.3` | `0.0` | `27.3m` |
| | `B` (WS `30k`) | `18.00/20` | `$1.778` (**`+26.3%`**) | `$3.250` (`+6.3%`) | `$3.690` (**`+11.7%`**) | `6.31M` (`-6.9%`) | `96.7%` | `195.5k` (**`+80.3%`**) | `43.5k` (`+5.1%`) | **`92.1k`** (**`-20.5%`**) | `129.0` | `1.7` | `21.7m` |
| **`i40`** (`40` issues) | `A` (no WS) | **`35.00/40`** | `$3.228` | `$7.562` | `$7.951` | `19.38M` | `99.0%` | `172.9k` | `73.3k` | `179.3k` | `230.7` | `0.0` | `27.0m` |
| | `B` (WS `30k`) | **`32.67/40`** (**`-2.33`**) | `$3.212` (**`-0.5%`**) | `$6.997` (**`-7.5%`**) | `$7.502` (**`-5.7%`**) | `16.76M` (`-13.5%`) | `98.5%` | `224.3k` (`+29.8%`) | `76.0k` (`+3.6%`) | **`149.9k`** (**`-16.4%`**) | `237.7` | `1.3` | `30.2m` |

- **Key conclusions:**
  1. Confirms **`working_set_anthropic = false` (default OFF)**: at `i20`, `1h` cache writes jumped `+80.3%`, pushing CLI cost **`+26.3%`** (`+11.7%` 1h API). Even at `i40`, CLI cost only broke even (`-0.5%`; `-5.7%` 1h / `-7.5%` 5m API).
  2. **Consistent `i40` pass drop (`32, 32, 34` vs `35, 34, 36`):** Every `i40` WS run scored lower than every baseline run. Unlike shipped `main` (`evict_tool_inputs = false`), this benchmark branch ran with `evict_tool_inputs = true`, stripping prior assistant edit/bash inputs on long horizons.

---

## 4. Google ADK Benchmarks (via LiteLLM / OpenRouter, `n=6` Clean/Arm, 2026-12-01–03)

Real Google ADK `LlmAgent` solving the same 4 continuous DeepSWE v1.1 tasks through LiteLLM and an isolated forward proxy (`deepseek/deepseek-v4.1-flash-1017`, `60` calls & `1500s` cap per task, shipped `60k/20k/25k` default plus `ws_small` `30k/10k/15k` in Batch 1). Before fixing ADK's `{"result": "<text>"}` tool-response wrapper, ADK got `0` evictions.

### 4.1 Operational Confounders Disclosed
1. **OpenRouter mid-run price changes:** OpenRouter changed rates between Nov 30 (`3.6:1` uncached:cached), Dec 1 (`20:1`), and silently switched upstream providers mid-run during Batch 2 (`~$0.001/M` vs `~$0.010/M` cached). All dollar figures below are **repriced from exact `proxy_usage.csv` tokens**.
2. **Machine load in Batch 2 (`9–10` on 2 vCPUs):** Initial `rep0` and `rep2` baselines ran under heavy concurrent disk/benchmark load (`rep2` hit `1500s` timeout) and were rerun at low load (`< 1.0`); `rep1` baseline ran under load (`0/4` pass, missing `1–5` tests per task).

### 4.2 Batch 1, Batch 2 Clean, and Pooled 6 vs. 6

| Batch (`n` clean/arm) | Arm | Pass | Prompt Tok | Uncached In | Output Tok | Peak Ctx | LLM Wait (`s/call`) | Tool Time | Solve Wall | Dec 1 OR (`20:1`) | Gemini 4 Hyd (`20:1` proj.) | Nov 30 OR (`3.6:1`) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Batch 1** (`n=3`, Dec 1) | `baseline` | `3, 3, 3` | `50.32M` | `399k` | `227.0k` | `391k` | `37.8m` (`9.83s`) | `11.9m` | `50.4m` | `$0.1033` | `$6.05` | `$0.6271` |
| | `working_set` (`60k`) | `2, 4, 4` | `31.57M` (`-37.3%`) | `555k` (`+39%`) | `178.7k` (`-21.3%`) | `229k` (`-41.5%`) | `27.8m` (`7.15s`) | `5.3m` | `34.6m` | **`-24.6%`** *(in `-27.3%`)* | **`-25.6%`** | **`-33.1%`** *(in `-35.7%`)* |
| | `ws_small` (`30k`) | `2, 3, 3` | `28.4M` (`-43.6%`) | `595k` (`+49%`) | `167k` (`-26.4%`) | `205k` (`-47.6%`) | — | — | `32.8m` | **`-29.2%`** | **`-30.0%`** | **`-38.9%`** |
| **Batch 2 clean** (`n=3`, Dec 2–3) | `baseline` | `3, 0, 3` | `42.76M` | `334k` | `186.8k` | `336k` | `32.3m` (`8.44s`) | `14.0m` | `48.3m` | `$0.0865` | `$5.08` | `$0.5297` |
| | `working_set` (`60k`) | `3, 3, 3` | `32.07M` (`-25.0%`) | `581k` (`+74%`) | `189.2k` (`+1.3%`) | `240k` (`-28.6%`) | `29.9m` (`7.88s`) | `5.0m` | `35.8m` | **`-6.4%`** *(in `-12.2%`)* | **`-8.5%`** | **`-18.7%`** *(in `-23.0%`)* |
| **Pooled 6 vs 6** (`n=6` clean) | `baseline` | `15/24` | `46.54M` | `367k` | `206.9k` | `364k` | `35.1m` (`9.13s`) | `13.0m` | `49.3m` | `$0.0949` | `$5.56` | `$0.5784` |
| | `working_set` (`60k`) | `19/24` | **`31.82M`** (`-31.6%`) | `568k` (`+55%`) | `184.0k` (`-11.1%`, NS) | **`235k`** (`-35.5%`) | `28.8m` (`7.51s`) | `5.1m` | `35.2m` | **`-16.3%`** *(in `-20.4%`)* | **`-17.8%`** | **`-26.5%`** *(in `-29.9%`)* |

- **What did NOT replicate (do not claim):** Batch 1's `-21.3%` output drop and `-31.4%` solve-wall speedup did **not** replicate in Batch 2 (`+1.3%` output, `p = 0.90`; pooled `-11.1%`, `p = 0.125` NS; per-call LLM wait `8.44s → 7.88s`, with the wall gap sitting in tool execution `14.0m` vs `5.0m`). Controlled 54-call replays and full `trace.jsonl` inspection refuted both long-context verbosity and whole-file rewrite hypotheses.
- **What DID replicate:** Prompt tokens (`-31.6%` pooled) and peak context (`-35.5%` pooled) dropped reliably with **`0` page-ins**. Under `20:1` pricing with flat output (`~45%` of spend), `+74%` uncached cache-rebuild input in Batch 2 compressed `-25.0%` prompt reduction to `-12.2%` input-only and **`-6.4%`** total, vs **`-18.7%`** (`-26.5%` pooled) at `3.6:1`.

---

## 5. Antigravity (`agy` BYOK) Native Gemini Benchmarks (Dec 3–4, 2026)

All live runs routed `agy` v1.5.23 (`"modelProvider": "gemini"`, `"toolFormatterType": "TOOL_FORMATTER_TYPE_NONE"`) through ToolRecall's isolated forward proxy (`GOOGLE_GEMINI_BASE_URL`, native `contents`/`parts` Working Set) with API replay caching disabled (`TOOLRECALL_NO_AUTOSTART=1`) and isolated per-run `HOME` directories. Every live run achieved **1:1 exact token reconciliation** between `proxy_usage.csv` and `agy_stdout.json` (`0` HTTP `400` / `Struct` / `thoughtSignature` errors across all runs).

> **Pricing note:** `gemini-4-hydrogen` runs below are repriced at `gemini-2.5-flash` reference rates (`$0.30/M` uncached input, `$0.03/M` cached input, `$2.50/M` output+thinking — `10:1` cache discount) so input-only vs output+thinking deltas remain transparent; actual Hydrogen USD scales proportionally with Hydrogen's billing rates.

### 5.1 `$0` Offline Preflight Replays (3 Real Untruncated Antigravity Sessions)

Replayed via `bench/eval_agy_working_set.py` using real untruncated `transcript_full.jsonl` tool bodies (`cache_ratio = 0.05`). All 6/6 runs passed **`Struct` & `thoughtSignature` invariants** and **sticky rerun byte-determinism**:

| Session | Turns | Profile (`trig/tgt/batch`) | Waves | Bodies Evicted | Resident Tokens (Sum) | Peak Turn Tokens |
|---|---:|---|---:|---:|---:|---:|
| `bf139217` | `131` | `60k/20k/25k` | `3` | `52` | `26,936,362 → 15,211,798` (`-43.5%`) | `290,621 → 188,641` (`-35.1%`) |
| `bf139217` | `131` | `30k/10k/15k` | `4` | `59` | `26,936,362 → 13,351,254` (`-50.4%`) | `290,621 → 171,220` (`-41.1%`) |
| `1407ffed` | `90` | `60k/20k/25k` | `3` | `67` | `15,533,412 → 7,428,657` (`-52.2%`) | `242,374 → 131,219` (`-45.9%`) |
| `1407ffed` | `90` | `30k/10k/15k` | `4` | `63` | `15,533,412 → 7,784,403` (`-49.9%`) | `242,374 → 138,582` (`-42.8%`) |
| `2ae1a75d` | `219` | `60k/20k/25k` | `3` | `79` | `66,299,114 → 45,011,977` (`-32.1%`) | `463,235 → 357,433` (`-22.8%`) |
| `2ae1a75d` | `219` | `30k/10k/15k` | `4` | `65` | `66,299,114 → 46,726,060` (`-29.5%`) | `463,235 → 368,287` (`-20.5%`) |

*(Caveat: Offline replays measure theoretical resident-token reduction only; they do not capture live agent re-reads or extra turns.)*

### 5.2 Live `agy` BYOK Runs Summary (`baseline` vs `working_set`)

| Run / Workload | Model & Profile | Pass (Guard) | Reqs (`base → ws`) | Peak Prompt (`base → ws`) | Prompt Tokens (`base → ws`) | Baseline Cache Hit | Waves (`meas / est`, cal) | Repeat Reads (`total`) | Input-Only USD (`$0.30/$0.03` ref) | Total USD (`+$2.50` out/think) | Key Takeaway |
|---|---|---|---:|---:|---:|---:|---|---:|---:|---:|---|
| **1. `n=1` Smoke** (`django__django-16595`) | `gemini-2.5-flash`, `6k/2k/2k`, `protect_last=2` | `1/1` vs `1/1` | `30 → 54` | `36,866 → 31,716` (`-14.0%`) | `738k → 1.20M` (`+62.1%`) | `71.4%` | `9` (`13,981 / 22,451`, `0.62×`) | `2 (9) → 15 (26)` | `$0.0792 → $0.0844` (`+6.7%`) | `$0.1018 → $0.1180` (`+15.9%`) | Wire integration passed (`0` HTTP `400`s); `6k` smoke threshold + path-only supersession caused partial-slice re-read churn (fixed in `2a1de18`). |
| **2. Pilot 1** (`n=2`: `16816`, `15738`) | `gemini-2.5-flash` (Free Tier), `60k/20k/25k` | `0/2` vs `0/2` (timeouts) | `94 → 102` | `66,119 → 69,275` (`+4.8%`) | `2.96M → 3.66M` (`+23.5%`) | `72.9%` | **`0`** (`contents` max `37,383 < 60k`) | `1 (20) → 5 (22)` | `$0.3056 → $0.4175` (`+36.6%`) | `$0.4370 → $0.6200` (`+41.9%`) | **Variance control:** `0` waves fired, yet pure run-to-run + `429`/`503` variance caused `+36.6%` input / `+41.9%` total delta. |
| **3. Pilot 2** (`n=2`: `16595`, `16400`) | `gemini-4-hydrogen` (paid), `30k/10k/15k`, `protect_last=6` | `1/2` vs `2/2` | `96 → 122` | `166,161 → 88,622` (`-46.7%`) | `8.52M → 6.62M` (`-22.3%`) | **`95.8%`** | `8` (`136,784 / 145,047`, `0.94×`) | `2 (50) → 46 (89)` | `$0.3528 → $0.3844` (`+9.0%`) | `$0.5834 → $0.6169` (`+5.7%`) | `16400` (`166k` peak, `3` waves) saved **`-16.1%` input** (`-36.0%` prompt); `16595` (`5` premature waves at `30k`) added `+94%` input. `0` HTTP errors across `218` reqs. |
| **4. Track A Chain 1** (`5` sequential `migrations` tasks via `agy --resume` in 1 continuous session) | `gemini-4-hydrogen` (paid), `60k/20k/25k`, `protect_last=6` | **`2/5` vs `2/5`** | `141 → 163` | `384,935 → 317,367` (`-17.6%`) | `31.18M → 29.72M` (`-4.7%`) | **`98.2%`** | **`5`** (`151,713 / 151,097`, **`1.004×`**) | `24 (68) → 40 (104)` | `$1.0852 → $1.2906` (**`+18.9%`**) | `$1.5649 → $1.9311` (**`+23.4%`**) | **Decisive live result:** `163/163` `200 OK`, `0.4%`-accurate wave drop, `0` compactions — but `+922,577` uncached tokens (`rebuild_premium`: `$0.0675` meas / `$0.0252` est) + `+22` extra turns beat `-4.7%` prompt savings against `98.2%` implicit caching. |

*(Chain 1 tasks: `django__django-16595`, `16819`, `16820`, `16662`, `15738`. Both arms passed `16595` and `16819`, failed `16820` & `15738` with `f2p=1`, and hit `apply-fail` on `16662`.)*

**Why Gemini (`agy` BYOK) lost money despite accurate eviction (`1.004×` cal):**
When Gemini's implicit prefix cache already achieves **`98.2%` cache hits** (`30.62M / 31.18M` prompt tokens) up to `385k` tokens with `0` native compactions, each evicted token only saves `1/10` (or `1/20`) of an uncached token — while mid-stream eviction both busts the cached prefix tail (`rebuild_premium`) and triggers extra `read_file` page-in turns (`68 → 104` reads, `141 → 163` requests, `+922,577` uncached tokens, `+33.5%` output+thinking tokens).

---

## 6. Local `llama.cpp` (ROCm / Qwen4-35B-A3B) Timing & Policy Study (Dec 6–7, 2026)

Tested locally on Windows/WSL1 with Hermes v0.23.6 and Qwen4-35B-A3B on `llama.cpp` ROCm (`128k` and `192k` context, `95.2%–96.8%` KV prefix cache hit).

### 6.1 Zero-Variance 94-Turn Eviction-Policy Timing Replay (`22k → 135k` tokens, `llama-server`)

Replaying a recorded Phase-2 `baseline` window (`~50k` evictable tokens: `read_file` `32k`, `terminal` `18k`) turn-by-turn against `llama-server` with a measured decode curve (`22 t/s @ 20k → 19 t/s @ 130k`, trigger `40k/15k/20k`):

| Policy | Waves | Wave Prefill | Total Prefill | Decode | Total Wall | Avg Depth |
|---|---:|---:|---:|---:|---:|---:|
| `none` (baseline) | `0` | `0 s` | `450 s` | `2096 s` | **`2546 s`** | `81.5k` |
| `oldest` (current WS) | `1` | `149 s` | `579 s` | `2064 s` | `2643 s` (`+3.8%`) | `72.4k` |
| `newest-first` | `1` | `134 s` | `564 s` | `2064 s` | `2628 s` (`+3.2%`) | `72.2k` |
| `oldest, evict all` | `1` | `143 s` | `572 s` | `2063 s` | `2636 s` (`+3.5%`) | `71.5k` |
| `rolling` (evict leaving tail) | `51` | `657 s` | `820 s` | `2004 s` | `2824 s` (`+10.9%`) | `58.0k` |

- **Local hardware physics:** Decode speed on Qwen4 ROCm is nearly flat with depth (`27.0 t/s @ 7k → 24 t/s @ 77k`), so shrinking context saves only `~30–90s` over 94 turns. Because hybrid checkpoints lag the divergence point, every mid-history WS wave forces a cold re-prefill of `~120–150s` (`146–208s` at `192k`).
- **Compaction-avoidance is the ONLY local payoff:** Hermes's native compaction takes `4–8 min` (`140–500s` summary decode + `~40s` cold re-prefill) at `128k` and `650–750s` at `192k`. In live run **R1** (`128k`, Hermes threshold `0.90`), WS cut compactions `3 → 1` (`2` waves, `~155s` = `2–3%` net mechanical advantage — far below `±35%` trajectory variance). In **R2** (`192k`), `2` waves (`146s`, `208s`) did not prevent compaction (`2` vs `2`) and were pure cost.
- **Methodology lesson:** Do **not** run multi-hour `n=1–3` live local A/Bs to chase a `2–5%` effect against `±35%` trajectory noise; use Layer-1 timing replay as primary proof and Layer-2 live runs strictly as integration/non-inferiority guards.

---

## 7. Real-World Live Traffic Context (B3 — One Box, Mixed Sessions)

To anchor controlled benchmarks against everyday usage, ToolRecall measured 7-day rolling billed traffic on one production box running mixed **Hermes + Claude Code** sessions over OpenRouter/DeepSeek with provider prompt caching active (`2026-11-26` → `12-03`, `5,378` requests):

- **Actual 7-day avoided bill (after fixing `config.toml` self-read plumbing inflation in `0d25f63`):** **`$0.0458 / $3.7075 = 1.2%`** (Dec 2) to **`$0.0746 / $4.4890 = 1.6%`** (Dec 3).
- **Why live savings are `1–2%` vs `16–27%` in marathon benchmarks:** On the measured day (Dec 1), **`97.6%`** of all input tokens (`302.9M / 310.3M`) were already provider `cache_read`, and only **`3.7%`** of repeat-read tokens converted to stubs.

---

## 8. When Working Set Should Be Used (Opt-In Policy)

Based on the measured evidence across all four harnesses and local `llama.cpp`, **Working Set is opt-in (default OFF) for high-cache frontier providers (`working_set_anthropic = false`, `working_set_gemini = false`)** and **not recommended on KV-cached `llama.cpp` unless compaction-aware**, while remaining ON by default for OpenAI/OpenRouter/DeepSeek/uncached endpoints:

1. **Uncached / low-discount API endpoints (`1:1`–`5:1`, e.g., OpenRouter Qwen3 `1:1`, GLM `5:1`, DeepSeek `3.6:1–10:1`)** where `rebuild_premium` is small or `$0`.
2. **Long unattended endurance & multi-module coding agents hitting `128k–200k+` ceilings or price cliffs** (Commit0 4-repo builds, DeepSeek `128k` compaction avoidance `-80%`, `GPT-6-Luna` `>272k` `2×` price tier avoidance).
3. **Heavy read-once ephemeral tool outputs** (`kubectl logs`, large test/build dumps, DOM snapshots, SQL results) where evicted payloads are rarely re-read.
4. **Strict TPM rate-limited tiers** where shrinking active prompt size reduces `HTTP 429` stalls even when cached tokens are cheap in dollars.

**Where NOT to use Working Set:**
- **High-cache frontier APIs below compaction walls** (`agy` BYOK `gemini-4-hydrogen` at `95.8%–98.2%` implicit cache; Claude Code `ttl: "1h"` `20:1–40:1`).
- **Local `llama.cpp` with KV prefix caching** where decode speed is flat with context and waves trigger `120–150s` cold re-prefills without guaranteeing compaction avoidance.
- **Episodic memory / needle-in-haystack recall (`LongMemEval`)** where arbitrary past sessions must remain immediately recallable without `53%` page-in churn.
- **Interactive CLIs/IDEs on short sessions (`< 60k`):** ToolRecall's primary value there is **MCP multiplexing (`--multiplexer-only`), lifecycle hooks (WAF/drift), and `$0` CI/eval replay**.

---

## 9. Explicit Scope & Non-Claims

- **No claim of cost reduction on Gemini or Anthropic `1h` cache:** Measured live runs show `+9.0%` to `+18.9%` input-only cost on `gemini-4-hydrogen` (`95.8%–98.2%` baseline cache hit) and `+8%` to `+26.3%` on Claude Code (`i20` / `60k` DeepSWE). Both are opt-in OFF by default (`working_set_gemini = false`, `working_set_anthropic = false`).
- **No claim of wall-time speedup on KV-cached local `llama.cpp`:** Zero-variance 94-turn timing replay on Qwen4-35B-A3B ROCm showed `+3.2%` to `+10.9%` slower total time when waves do not prevent a native compaction (`+2–3%` mechanical advantage only when avoiding `4–8 min` compactions).
- **No claim of ADK output-token (`-21%`) or wall-time (`-31%`) speedup:** Neither replicated in Batch 2 (`+1.3%` output, `8.44s → 7.88s` LLM wait); Hermes `n=3` also showed flat output (`+3.5%`) and wall time (`-0.5% ± 35.2%`).
- **No claim of pass-rate improvement:** All pass counts (`59/60`, `19/24`, `32.7/40`, `2/5`) are exact-count non-inferiority guards; `evict_tool_inputs = true` caused stub imitation on Hermes DeepSWE and a `-2.33` pass drop on Claude `i40`, and remains OFF by default.
- **No claim on short `< 60k` tasks:** At `60k/20k/25k`, short tasks emit `0` waves by design.
- **No cross-harness extrapolation:** `agy` BYOK results apply strictly to `agy` (`modelProvider: "gemini"`, `TOOL_FORMATTER_TYPE_NONE`); interactive Google-account Antigravity IDE/CLI cannot be proxied.
