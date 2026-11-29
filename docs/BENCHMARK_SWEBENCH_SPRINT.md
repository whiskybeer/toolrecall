# Multi-Agent 4-Arm SWE-bench Lite Sprint Benchmark (`hermes`, `antigravity`, `claude`)

**Runner:** `bench/ab_swebench_sprint.py`
**Branch:** `bench/factorial-all-levers`

---

## 1. The Four Arms

All 4 arms solve the exact same N real Django SWE-bench Lite issues (default 5: `django__django-15738`, `15996`, `16595`, `16820`, `17087`), each checked out at its own `base_commit` under `<arm_dir>/repos/<instance_id>/` and graded independently by `grade_dj.py`:

1. **`continuous_baseline`** — 1 continuous session across all 5 issues (`--continue` on Hermes, `--conversation` on Antigravity, `--resume` on Claude Code), unmodified agent.
2. **`separate_5_sessions`** — 5 fresh sessions (1 issue per session), unmodified agent (manual `/clear` baseline).
3. **`continuous_compact`** — 1 continuous session + **zero-MCP Recall Compaction**:
   - **Hermes:** `toolrecall-spill` + `[spill] compact = true, file_dir = "<tr_data>/compact_out"` (no `mcp_servers.toolrecall` schema bloat; slices read via native `read_file`).
   - **Antigravity:** `.agents/hooks.json` with `TOOLRECALL_AGY_COMPACT=1` & `TOOLRECALL_AGY_COMPACT_FILES=1`.
   - **Claude Code:** `--settings claude_settings.json` with `TOOLRECALL_CC_COMPACT=1` & `TOOLRECALL_CC_COMPACT_FILES=1`.
4. **`continuous_isolation`** — `continuous_compact` + explicit per-issue subagent delegation (`delegate_task` on Hermes, `invoke_subagent` on Antigravity, `Agent` on Claude Code).

---

## 2. Metrics Reported

- **Pass rate:** `passed_issues / total_issues` via official `~/bench-data/swe-dj/grade_dj.py` (`f2p=0 p2p=0`).
- **Token & cost comparison vs BOTH references:** `% vs continuous_baseline` AND `% vs separate_5_sessions`.
- **Wall-clock breakdown:** `bootstrap_s` (measured once before solving so isolated Hermes venv bootstrap doesn't skew `separate_5_sessions`), `solve_wall_s`, `total_wall_s`, and `per_issue_wall_s` (to observe context-latency growth across issues 1→5).

---

## 3. Commands

```bash
# Dry-run across all 3 agents (real checkouts + official hidden tests, $0 LLM spend)
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents hermes,antigravity,claude --issues 2 --dry-run --out-dir /tmp/tr-sprint-dryrun

# Live run (example: one agent at a time or all 3 under explicit spend cap)
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents antigravity --issues 5 --live --confirm-spend --out-dir /tmp/tr-sprint-agy-live
```

---

## 4. Measured Results & Conclusions (5-Issue vs 20-Issue)

Run on 2026-11-23 across **Claude Code (`sonnet`)**, **Antigravity (`gemini-4-hydrogen-medium`)**, and **Hermes (`deepseek/deepseek-v4.1-flash-1017`)**.

### 5-Issue Sprint (`django__django-15738, 15996, 16595, 16820, 17087`)

| Agent | Arm | Pass | Cost / Weighted | vs Cont Base | Prompt Tok | Solve Wall | Compacted / Subagents |
|---|---|---:|---:|---:|---:|---:|---:|
| **Claude** | `continuous_baseline` | 3/5 | `$0.5422` | `+0.0%` | `1,815,486` | `426.0s` | `0` / `0` |
| | `separate_5_sessions` | 3/5 | `$0.7681` | `-41.7%` | `1,898,257` | `561.0s` | `0` / `0` |
| | `continuous_compact` | 4/5 | `$0.6391` | `-17.9%` | `2,050,529` | `531.7s` | `3` / `0` |
| | `continuous_isolation` | 4/5 | `$0.6146` | `-13.3%` | `1,967,655` | `604.8s` | `3` / `0` |
| **Antigravity** | `continuous_baseline` | 3/5 | `944,542 wtok` | `+0.0%` | `4,740,043` | `738.8s` | `0` / `0` |
| | `separate_5_sessions` | 3/5 | `1,212,822 wtok` | `-28.4%` | `4,491,853` | `1038.8s` | `0` / `0` |
| | `continuous_compact` | 3/5 | `1,077,033 wtok` | `-14.0%` | `6,108,511` | `852.1s` | `2` / `0` |
| | `continuous_isolation` | 3/5 | `1,160,911 wtok` | `-22.9%` | `4,850,560` | `749.1s` | `3` / `5` |
| **Hermes** | `continuous_baseline` | 5/5 | `$0.1044` | `+0.0%` | `8,118,869` | `620.4s` | `0` / `0` |
| | `separate_5_sessions` | 5/5 | `$0.0653` | `+37.5%` | `3,896,460` | `903.7s` | `0` / `0` |
| | `continuous_compact` | 4/5 | `$0.0643` | `+38.4%` | `4,751,017` | `362.0s` | `15` / `0` |
| | `continuous_isolation` | 5/5 | `$0.0921` | `+11.8%` | `6,720,286` | `632.4s` | `13` / `0` |

### 20-Issue Sprint (`15738`–`17087`, `181`–`364` turns depending on agent/arm)

| Agent | Arm | Pass | Cost / Weighted | vs Cont Base | Prompt Tok | Turns | Solve Wall | Compacted / Subagents |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **Claude** | `continuous_baseline` | 16/20 | `$1.7359` | `+0.0%` | `8,207,919` | `115` | `2049.0s` | `0` / `0` |
| | `separate_5_sessions` *(20 sess)* | 15/20 | `$1.9762` | `-13.8%` | `3,543,972` | `140` | `2152.2s` | `0` / `0` |
| | `continuous_compact` | 17/20 | `$1.6931` | `+2.5%` | `8,454,459` | `118` | `2343.8s` | `3` / `0` |
| | `continuous_isolation` | 18/20 | `$1.9551` | `-12.6%` | `6,578,259` | `93` | `2211.7s` | `5` / `1` |
| **Antigravity** | `continuous_baseline` | 17/20 | `4,050,246 wtok` | `+0.0%` | `28,907,814` | `181` | `2396.7s` | `0` / `0` |
| | `separate_5_sessions` *(20 sess)* | 17/20 | `3,254,101 wtok` | `+19.7%` | `10,824,760` | `350` | `3677.4s` | `0` / `0` |
| | `continuous_compact` | 17/20 | `4,554,088 wtok` | `-12.4%` | `34,173,703` | `216` | `2851.6s` | `8` / `0` |
| | `continuous_isolation` | 17/20 | `4,700,180 wtok` | `-16.1%` | `27,382,029` | `332` | `2469.2s` | `27` / `20` |
| **Hermes** | `continuous_baseline` | 20/20 | `$0.2233` | `+0.0%` | `19,159,733` | `198` | `2324.8s` | `0` / `0` |
| | `separate_5_sessions` *(20 sess)* | 20/20 | `$0.1651` | `+26.1%` | `9,566,032` | `364` | `3652.7s` | `0` / `0` |
| | `continuous_compact` | 18/20 | `$0.5780` | `-158.8%` | `50,942,381` | `337` | `4296.7s` | `36` / `0` |
| | `continuous_isolation` | 20/20 | `$0.3203` | `-43.4%` | `27,479,348` | `243` | `2054.1s` | `11` / `0` |

### Key Conclusions & Recommendations
- **Keep `[recall]` and `[spill]` opt-in (`enabled = false` by default):**
  - On **Antigravity**, compaction (`-12.4%` wtok) and isolation (`-16.1%` wtok, `20` subagents) added token overhead with zero pass-rate gain (`17/20` flat).
  - On **Hermes**, `toolrecall-spill` compaction caused extra `read_file` turns (`337` vs `198`), doubling output tokens and driving cost from `$0.2233` to `$0.5780` (`18/20`, `1` timeout). Fresh sessions were cheapest (`$0.1651`, `20/20`) while `continuous_isolation` was fastest (`2054.1s`, `20/20`, `$0.3203`).
  - On **Claude Code (`sonnet`)**, long 20-issue continuous runs improved with compaction (`17/20`, `$1.6931`) and isolation (`18/20`, `0` timeouts, `$1.9551`).
- See [COMPACTION_AND_ISOLATION.md](COMPACTION_AND_ISOLATION.md) for the ON/OFF decision guide and targeted opt-in use cases.

---

## 5. 40-Issue Continuous SWE-bench Lite Crossover Results

Run on 2026-11-26 (`bench/commit0-crossover`) across all `40` verified Django instances in `~/bench-data/swe-dj/inst/` (`continuous_baseline` vs `continuous_compact` with native agent auto-compaction ON). For Hermes (`deepseek/deepseek-v4.1-flash-1017`), the spill threshold was raised from `4 KB` to `16 KB` (`--hermes-spill-max-bytes 16384`) alongside `--hermes-dedup`.

### Summary Table

| Agent | Arm | Pass | Cost (`$`) | vs Baseline | Prompt Tok | vs Baseline | Turns | Max PT | Native Comp | Compacted | Dedup Tok | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Claude** (`sonnet`) | `continuous_baseline` | **34/40** | `$3.6493` *(1)* | `+0.0%` | `18,989,769` | `+0.0%` | `205` | `198,465` | `0` | `0` | `0` | `2328.6s` |
| | `continuous_compact` | 33/40 | **`$3.1270`** *(1)* | **`+14.3%`** | `18,206,312` | `+4.1%` | `189` | `176,526` | `0` | `4` | `0` | `2634.9s` |
| **Hermes** (`deepseek-v4.1-flash`) | `continuous_baseline` | **40/40** | `$0.8593` | `+0.0%` | `79,655,904` | `+0.0%` | `402` | `349,582` | `0` | `0` | `0` | `4100.2s` |
| | `continuous_compact` (`16KB`) | **40/40** | **`$0.7650`** | **`+11.0%`** | `68,950,646` | `+13.4%` | `378` | `348,359` | `0` | `2` | `0` | `4210.1s` |

*(1) Claude JSONL API-equivalent list-rate estimates: `$8.2814` baseline vs `$7.0204` (`+15.2%`) ToolRecall (`cache_read_ratio`: `99.11%` vs `99.08%`).*

### Crossover Curves (Turn Buckets)

- **Claude Code (`sonnet`) — Sustained cost crossover: Turn `107`**

| Turn Bucket | Baseline Cum `$` | ToolRecall Cum `$` | Delta (`$`) | Savings % |
|---|---:|---:|---:|---:|
| `1-50` | `$0.4548` | `$0.4404` | `-$0.0144` | `+3.2%` |
| `51-100` | `$1.1731` | `$1.1477` | `-$0.0254` | `+2.2%` |
| `101-150` | `$2.1842` | `$2.1541` | `-$0.0300` | `+1.4%` |
| `151-200` | `$3.4992` | `$3.1270` | `-$0.3722` | `+10.6%` |
| `201+` | `$3.6493` | `$3.1270` | `-$0.5223` | **`+14.3%`** |

- **Hermes (`deepseek/deepseek-v4.1-flash-1017`, `16 KB` threshold) — Sustained cost crossover: Turn `82`**

| Turn Bucket | Baseline Cum `$` | ToolRecall Cum `$` | Delta (`$`) | Savings % |
|---|---:|---:|---:|---:|
| `1-50` | `$0.0290` | `$0.0319` | `+$0.0029` | `-10.0%` |
| `51-100` | `$0.0828` | `$0.0805` | `-$0.0023` | `+2.8%` |
| `101-150` | `$0.1566` | `$0.1509` | `-$0.0056` | `+3.6%` |
| `151-200` | `$0.2526` | `$0.2463` | `-$0.0062` | `+2.5%` |
| `201+` | `$0.8593` | `$0.7650` | `-$0.0943` | **`+11.0%`** |

### Honest Conclusions from the 40-Issue Run
1. **Raising Hermes's spill threshold (`4 KB → 16 KB`) reversed the regression:** On 20 issues at `4 KB`, `36` spills forced extra `read_file` turns (`337` vs `198`, `$0.5780` vs `$0.2233`, `18/20`). At `16 KB` across 40 issues, only `2` giant payloads spilled, Hermes took **fewer** turns (`378` vs `402`), held **`40/40` (`100%`)**, and saved **`+11.0%` billed cost** (`$0.7650` vs `$0.8593`, **`+13.4%` fewer prompt tokens**), crossing over at **Turn `82`**.
2. **Claude Code stayed cheaper after Turn 107:** Compaction cut cumulative billed cost by **`+14.3%`** (`$3.1270` vs `$3.6493`, `189` vs `205` turns, `max_pt` `176.5k` vs `198.5k`), with `33/40` passed vs `34/40` baseline.
3. **Mechanisms observed honestly:** Even at 40 issues (`378–402` Hermes turns / `189–205` Claude turns, peak prompts `198k–350k`), neither baseline triggered a native compaction (`native_comp = 0`), and `dedup_tokens` on Hermes was `0` (distinct Django tickets rarely repeat unchanged `>= 800`-char blocks across issues). The cost gains came from avoiding the `4 KB` re-read penalty while trimming oversized payloads (`2` Hermes spills `> 16 KB`, `4` Claude compactions) so total turns and prompt growth stayed lower.

---

## 6. `n=3` Paired 20-Issue Continuous SWE-bench Benchmark — Hermes Tier 1 Working Set + `16 KB` Spill

Run on 2026-11-27 (`bench/commit0-crossover`) on Hermes (`deepseek/deepseek-v4.1-flash-1017` via OpenRouter, `r ≈ 0.10` cached rate) comparing unmodified `continuous_baseline` against `continuous_compact` with **`16 KB` file-backed spill + Tier 1 `hermes-working-set`** (`trigger=60k`, `target=20k`, `min_batch=25k`, `cache_ratio=0.10`, `protect_last=6`, `expected_turns=20`, `evict_ephemeral=true`, `evict_superseded_files=true`, `min_ephemeral_chars=384`, sticky state enabled).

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

### Per-Run Results

| Run (Order & Slice) | Arm | Pass | Cost (`$`) | USD Δ | Prompt Tok | PT Δ | Peak / End PT | Cache Read % | Turns | Out Tok | Spills | WS Evictions (Msgs, Est Tok) | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `run1_ab_0_20` (AB, `1..20`) | `continuous_baseline` | 20/20 | `$0.2472` | `+0.0%` | `21,434,798` | `+0.0%` | `171,366` | `99.24%` | `220` | `57,282` | `0` | `0` (`0`, `0`) | `1683.3s` |
| | `continuous_compact` | 20/20 | **`$0.1488`** | **`+39.8%`** | `11,769,141` | **`+45.1%`** | **`114,075`** | `97.71%` | `167` | `48,146` | `2` | `3` (`138`, `98,188`) | `1310.2s` |
| `run2_ba_20_40` (BA, `21..40`) | `continuous_baseline` | 20/20 | `$0.1762` | `+0.0%` | `14,912,598` | `+0.0%` | `159,067` | `98.97%` | `179` | `46,081` | `0` | `0` (`0`, `0`) | `1215.8s` |
| | `continuous_compact` | 19/20 | `$0.2401` | `-36.3%` | `19,592,730` | `-31.4%` | **`136,339`** | `98.66%` | `238` | `74,736` | `1` | `2` (`112`, `55,531`) | `1704.4s` |
| `run3_ab_seed42` (AB, `seed=42`) | `continuous_baseline` | 20/20 | `$0.2589` | `+0.0%` | `22,738,278` | `+0.0%` | `190,384` | `99.18%` | `224` | `53,428` | `0` | `0` (`0`, `0`) | `1189.7s` |
| | `continuous_compact` | 20/20 | **`$0.1358`** | **`+47.6%`** | `11,168,845` | **`+50.9%`** | **`96,683`** | `98.49%` | `186` | `39,422` | `1` | `1` (`76`, `30,702`) | `958.9s` |

- **Crossover turns:** Turn `117` (Run 1), Turn `127` temporary crossover before Turn 151+ stochastic expansion (Run 2), Turn `27` (Run 3).
- **Reliability audit:** `0` timeouts, `0` HTTP 400 / `tool_call_id` / schema stderr errors across all 6 arm logs, and **`0` `ws_evicted` page-ins** across all 3 ToolRecall runs (`1` `compact_out` spill page-in in Run 1; `0` in Runs 2 & 3). Sticky state matched evicted messages 1:1 (`138`, `112`, `76` keys).

### `n=3` Summary (Mean ± Sample SD `[ddof=1]`, Range, and Pooled 60-Issue Totals)

| Metric | `continuous_baseline` (Mean ± SD) | `continuous_compact` (Mean ± SD) | Paired Δ Mean ± SD (Range) | Pooled (60 issues/arm) |
|---|---:|---:|---:|---|
| **Pass rate (`/20`)** | `20.00 ± 0.00` | `19.67 ± 0.58` | `-0.33 ± 0.58` (`19..20`) | `60/60` vs `59/60` |
| **Billed USD** | `$0.2274 ± $0.0448` | **`$0.1749 ± $0.0568`** | **`+17.0% ± 46.3%`** (`-36.3% .. +47.6%`) | `$0.6823` vs **`$0.5247`** (**`+23.1%`**) |
| **Prompt tokens** | `19,695,225 ± 4,192,840` | **`14,176,905 ± 4,699,836`** | **`+21.5% ± 45.9%`** (`-31.4% .. +50.9%`) | `59,085,674` vs **`42,530,716`** (**`+28.0%`**) |
| **Peak / End PT** | `173,606 ± 15,778` | **`115,699 ± 19,878`** | **`-32.3% ± 17.5%`** (`-14.3% .. -49.2%`) | Peak cut on **3/3 runs** |
| **Cache read %** | `99.13% ± 0.14%` | `98.29% ± 0.51%` | `-0.84pp` | Healthy (`97.7%–98.7%`) |
| **Turns** | `207.7 ± 24.9` | `197.0 ± 36.8` | — | `623` vs `591` turns |
| **Output tokens** | `52,264 ± 5,691` | `54,101 ± 18,395` | — | `156,791` vs `162,304` |
| **Solve wall (s)** | `1362.9s ± 277.8s` | `1324.5s ± 373.0s` | `+0.5% ± 35.2%` | `4088.8s` vs `3973.5s` (**`+2.8%`** faster) |
| **WS evictions** | `0` | `2.00 ± 1.00` waves (`108.7 ± 31.1` msgs) | `61,474 ± 34,133` est. tok/run | `6` waves, `326` msgs, `184,421` est. tok |

### Honest Takeaways
1. **Peak context drops reliably (`3/3` runs, `-32.3% ± 17.5%`):** Even in Run 2 where the agent took `+59` more turns, Working Set held Peak PT `22.7k` lower than baseline (`136.3k` vs `159.1k`).
2. **Offline counterfactual replay predicts turn-matched runs accurately:** In Run 1 (`+39.8%` USD / `+45.1%` PT) and Run 3 (`+47.6%` USD / `+50.9%` PT), live savings matched the `+36%–51%` Tier 1 replay forecast, with zero re-read loops (`0` `ws_evicted` page-ins) and `97.7%–98.7%` cache read ratio.
3. **LLM trajectory variance dominates `n=1` cost on DeepSeek Flash (`SD ≈ ±46pp`):** In Run 2 (`run2_ba_20_40`), ToolRecall suffered `+62%` more output tokens (`74,736` vs `46,081`) and `238` vs `179` turns; forensically, issues `3/20` (`django__django-16631`, the sole `f2p=1` miss at `cum_turns=40`) and `7/20` had already added `+12` turns *before* Wave 1 ever fired (mid-issue `8/20`), and `16816`/`16820` (`33`/`24` vs `11`/`9` baseline turns) showed zero `ws_evicted` or `compact_out` re-reads. Pooling all 60 issues gives **`+23.1%` USD** (`$0.5247` vs `$0.6823`), **`+28.0%` prompt tokens**, **`-32.3%` mean peak PT**, **`59/60` vs `60/60` passed**, and **`+2.8%` faster wall time** at `$1.2070` total spend.
