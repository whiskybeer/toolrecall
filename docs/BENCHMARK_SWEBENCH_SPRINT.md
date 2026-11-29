# Multi-Agent 4-Arm SWE-bench Lite Sprint Benchmark (`hermes`, `antigravity`, `claude`)

**Runner:** `bench/ab_swebench_sprint.py` (and `bench/ab_deepswe.py` for DeepSWE v1.1)
**Delta convention:** Negative percentages (`-X%`) always mean **lower** cost, tokens, or wall time than baseline; positive percentages (`+X%`) mean **higher**.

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

### 20-Issue Sprint (`15738`–`17087`, `181`–`364` turns depending on agent/arm)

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

### Key Conclusions & Recommendations
- **Keep `[recall]` and `[spill]` opt-in (`enabled = false` by default):**
  - On **Antigravity**, compaction (`+12.4%` wtok) and isolation (`+16.1%` wtok, `20` subagents) added token overhead with zero pass-rate gain (`17/20` flat).
  - On **Hermes**, `toolrecall-spill` compaction caused extra `read_file` turns (`337` vs `198`), doubling output tokens and driving cost from `$0.2233` to `$0.5780` (`18/20`, `1` timeout). Fresh sessions were cheapest (`$0.1651`, `20/20`) while `continuous_isolation` was fastest (`2054.1s`, `20/20`, `$0.3203`).
  - On **Claude Code (`sonnet`)**, long 20-issue continuous runs improved with compaction (`17/20`, `$1.6931`) and isolation (`18/20`, `0` timeouts, `$1.9551`).
- See [COMPACTION_AND_ISOLATION.md](COMPACTION_AND_ISOLATION.md) for the ON/OFF decision guide and targeted opt-in use cases.

---

## 5. 40-Issue Continuous SWE-bench Lite Crossover Results

Run on 2026-11-26 (`bench/commit0-crossover`) across all `40` verified Django instances in `~/bench-data/swe-dj/inst/` (`continuous_baseline` vs `continuous_compact` with native agent auto-compaction ON). For Hermes (`deepseek/deepseek-v4.1-flash-1017`), the spill threshold was raised from `4 KB` to `16 KB` (`--hermes-spill-max-bytes 16384`) alongside `--hermes-dedup`.

### Summary Table

| Agent | Arm | Pass | Cost (`$`) | vs Baseline | Prompt Tok | vs Baseline | Turns | Max PT | Native Comp | Compacted | Dedup Tok | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Claude** (`sonnet`) | `continuous_baseline` | **34/40** | `$3.6493` *(1)* | `0.0%` | `18,989,769` | `0.0%` | `205` | `198,465` | `0` | `0` | `0` | `2328.6s` |
| | `continuous_compact` | 33/40 | **`$3.1270`** *(1)* | **`-14.3%`** | `18,206,312` | `-4.1%` | `189` | `176,526` | `0` | `4` | `0` | `2634.9s` |
| **Hermes** (`deepseek-v4.1-flash`) | `continuous_baseline` | **40/40** | `$0.8593` | `0.0%` | `79,655,904` | `0.0%` | `402` | `349,582` | `0` | `0` | `0` | `4100.2s` |
| | `continuous_compact` (`16KB`) | **40/40** | **`$0.7650`** | **`-11.0%`** | `68,950,646` | `-13.4%` | `378` | `348,359` | `0` | `2` | `0` | `4210.1s` |

*(1) Claude JSONL API-equivalent list-rate estimates: `$8.2814` baseline vs `$7.0204` (`-15.2%`) ToolRecall (`cache_read_ratio`: `99.11%` vs `99.08%`).*

### Crossover Curves (Turn Buckets)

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

### Honest Conclusions from the 40-Issue Run
1. **Raising Hermes's spill threshold (`4 KB → 16 KB`) reversed the regression:** On 20 issues at `4 KB`, `36` spills forced extra `read_file` turns (`337` vs `198`, `$0.5780` vs `$0.2233`, `18/20`). At `16 KB` across 40 issues, only `2` giant payloads spilled, Hermes took **fewer** turns (`378` vs `402`), held **`40/40` (`100%`)**, and cut billed cost by **`-11.0%`** (`$0.7650` vs `$0.8593`, **`-13.4%` prompt tokens**), crossing over at **Turn `82`**.
2. **Claude Code stayed cheaper after Turn 107:** Compaction cut cumulative billed cost by **`-14.3%`** (`$3.1270` vs `$3.6493`, `189` vs `205` turns, `max_pt` `176.5k` vs `198.5k`), with `33/40` passed vs `34/40` baseline.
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
| `run1_ab_0_20` (AB, `1..20`) | `continuous_baseline` | 20/20 | `$0.2472` | `0.0%` | `21,434,798` | `0.0%` | `171,366` | `99.24%` | `220` | `57,282` | `0` | `0` (`0`, `0`) | `1683.3s` |
| | `continuous_compact` | 20/20 | **`$0.1488`** | **`-39.8%`** | `11,769,141` | **`-45.1%`** | **`114,075`** | `97.71%` | `167` | `48,146` | `2` | `3` (`138`, `98,188`) | `1310.2s` |
| `run2_ba_20_40` (BA, `21..40`) | `continuous_baseline` | 20/20 | `$0.1762` | `0.0%` | `14,912,598` | `0.0%` | `159,067` | `98.97%` | `179` | `46,081` | `0` | `0` (`0`, `0`) | `1215.8s` |
| | `continuous_compact` | 19/20 | `$0.2401` | `+36.3%` | `19,592,730` | `+31.4%` | **`136,339`** | `98.66%` | `238` | `74,736` | `1` | `2` (`112`, `55,531`) | `1704.4s` |
| `run3_ab_seed42` (AB, `seed=42`) | `continuous_baseline` | 20/20 | `$0.2589` | `0.0%` | `22,738,278` | `0.0%` | `190,384` | `99.18%` | `224` | `53,428` | `0` | `0` (`0`, `0`) | `1189.7s` |
| | `continuous_compact` | 20/20 | **`$0.1358`** | **`-47.6%`** | `11,168,845` | **`-50.9%`** | **`96,683`** | `98.49%` | `186` | `39,422` | `1` | `1` (`76`, `30,702`) | `958.9s` |

- **Crossover turns:** Turn `117` (Run 1), Turn `127` temporary crossover before Turn 151+ stochastic expansion (Run 2), Turn `27` (Run 3).
- **Reliability audit:** `0` timeouts, `0` HTTP 400 / `tool_call_id` / schema stderr errors across all 6 arm logs, and **`0` `ws_evicted` page-ins** across all 3 ToolRecall runs (`1` `compact_out` spill page-in in Run 1; `0` in Runs 2 & 3). Sticky state matched evicted messages 1:1 (`138`, `112`, `76` keys).

### `n=3` Summary (Mean ± Sample SD `[ddof=1]`, Range, and Pooled 60-Issue Totals)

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

### Honest Takeaways
1. **Peak context drops reliably (`3/3` runs, `-32.3% ± 17.5%`):** Even in Run 2 where the agent took `+59` more turns, Working Set held Peak PT `22.7k` lower than baseline (`136.3k` vs `159.1k`).
2. **Offline counterfactual replay predicts turn-matched runs accurately:** In Run 1 (`-39.8%` USD / `-45.1%` PT) and Run 3 (`-47.6%` USD / `-50.9%` PT), live reductions matched the `-36% to -51%` Tier 1 replay forecast, with zero re-read loops (`0` `ws_evicted` page-ins) and `97.7%–98.7%` cache read ratio.
3. **LLM trajectory variance dominates `n=1` cost on DeepSeek Flash (`SD ≈ ±46pp`):** In Run 2 (`run2_ba_20_40`), ToolRecall suffered `+62%` more output tokens (`74,736` vs `46,081`) and `238` vs `179` turns; forensically, issues `3/20` (`django__django-16631`, the sole `f2p=1` miss at `cum_turns=40`) and `7/20` had already added `+12` turns *before* Wave 1 ever fired (mid-issue `8/20`), and `16816`/`16820` (`33`/`24` vs `11`/`9` baseline turns) showed zero `ws_evicted` or `compact_out` re-reads. Pooling all 60 issues gives **`-23.1%` USD** (`$0.5247` vs `$0.6823`), **`-28.0%` prompt tokens**, **`-32.3%` mean peak PT**, **`59/60` vs `60/60` passed**, and **`-2.8%` faster wall time** at `$1.2070` total spend.

---

## 7. 40-Issue Continuous SWE-bench Benchmark — Claude Code (`sonnet`) + Proxy Tier 1 Working Set

Run on 2026-11-28 (`bench/commit0-crossover`, `1a9a866`) using Claude Code (`sonnet` via subscription credentials routed through ToolRecall's opt-in HTTP forward proxy `ANTHROPIC_BASE_URL` for `continuous_compact`) across all `40` verified Django instances in `~/bench-data/swe-dj/inst/`. The `continuous_compact` arm paired Claude's `PreToolUse` compaction hook (`compacted_count=8`) with proxy Tier 1 Working Set eviction (`--claude-working-set`: `trigger=25,000`, `target=10,000`, `min_batch=10,000`, `cache_ratio=0.10`, `protect_last=6`, `expected_turns=20`, `evict_ephemeral=true`, `evict_superseded_files=true`, `min_ephemeral_chars=384`, sticky state enabled).

```bash
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents claude --arms continuous_baseline,continuous_compact --issues 40 \
  --live --confirm-spend --max-spend-usd 0 --cleanup-arm-repos \
  --claude-working-set \
  --swe-dir ~/bench-data/swe-dj --out-dir /tmp/tr-swe40-claude-ws
```

### Summary Comparison (`40` Issues, `claude` / `sonnet`)

| Run / Arm | Pass | CLI Cost (`$`) | API List Est (`$`) | Prompt Tok | Cache Read % | Cache Write Tok | Peak PT | Turns | Out Tok | Hook Comp | WS Evictions (Blocks, Est Tok) | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Baseline (`2026-11-28`)** `continuous_baseline` | **36/40** | `$3.0272` | `$6.8016` | `17,699,845` | `99.07%` | `164,207` | `173,658` | `186` | `61,611` | `0` | `0` (`0`, `0`) | `1607.7s` |
| **WS + Hook (`2026-11-28`)** `continuous_compact` | **36/40** | `$4.4759` (`+47.9%`) | `$8.1973` (`+20.5%`) | `17,736,060` (`+0.2%`) | `97.23%` | `490,379` | **`140,443`** (**`-19.1%`**) | `219` (`+33`) | `78,884` (`+28.0%`) | `8` | `4` (`109`, `41,082`) | `1780.3s` |
| *Ref (Sec 5, `2026-11-26`)* `continuous_compact` *(hook only)* | *33/40* | *`$3.1270`* | *`$7.0204`* | *`18,206,312`* | *`99.08%`* | — | *`176,526`* | *`189`* | *`65,391`* | *`4`* | *`0`* | *`2634.9s`* |

- **Pass parity & reliability:** Both arms passed **`36/40`** (`django__django-16816` & `16820` passed only in ToolRecall; `15738` & `15996` passed only in baseline; `16502` & `16667` failed in both). Zero timeouts (`0/80` runs), `0` `stderr` bytes, `0` HTTP 400/422/proxy errors across all `220` proxied requests in `proxy_usage.csv`, **`0` `ws_evicted` page-ins**, and `109/109` evicted blocks matched 1:1 with `working_set_state.json`.

### Turn Buckets & Wave Telemetry (`continuous_compact` Sustained Crossover: None Observed)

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

### Honest Takeaways & Root Cause of Cost Regression
1. **Peak context fell `-19.1%` without harming pass rate or cache-hit mechanics:** Working Set cut `Max PT` from `173,658` to `140,443`, held `36/40` pass parity, required `0` `ws_evicted` page-ins, and kept `0` HTTP/schema errors across `109` Anthropic `tool_result` block replacements.
2. **Anthropic explicit `cache_control` breakpoints broke the `tail_tokens` cost model on Waves 2–4:** Unlike OpenRouter/DeepSeek's positional KV prefix caching (Section 6, where Waves 2+ retain cached blocks up to `first_cut` with no `1.25×` write tax), Claude Code only places `cache_control: {"type": "ephemeral"}` at `tools + static system` (`11,014` tokens) and the sliding tail — not at mid-history wave boundaries. Consequently, mutating *any* later slice (`msg 128..309`, `313..422`, `433..536`) forced Anthropic `cache_read` all the way back to **`11,014`** on **all 4 waves**, charging **`311,051` `cache_write` tokens at `1.25×` (`$1.17` API list est for `cw` alone; `$1.19` total across those 4 turns)** vs the **`54,800` `tail_tokens`** assumed by `plan_eviction()`! Wave 4 alone paid `116,291` `cw` tokens at Turn `214` with only `5` turns remaining.
3. **Stochastic turn variance compounded the cache-write tax:** Before Wave 1 even fired at Turn `49`, `continuous_compact` had already taken `+10` turns (`48` vs `38`) and `+3,983` output tokens on issues `1..4`, finishing at `219` vs `186` turns (`+33` turns, `+17,273` output tokens). Between Turns `51` and `150`, working-set shrinkage temporarily pushed ToolRecall ahead of baseline in API list-rate spend (`$4.4397` vs `$4.7991`, `-7.5%`), before Wave 3 (`94.8k cw`), Wave 4 (`116.3k cw`), and late turn growth reversed it.
4. **Implication for Anthropic proxy eviction:** On providers using explicit `cache_control` breakpoints and `1.25×` cache-write billing (without rolling mid-history breakpoints injected right before `first_cut`), multi-wave proxy eviction must budget `tail_tokens ≈ resident_after - static_prefix` rather than `resident - prefix_before_cut` — otherwise Waves 2+ repeatedly re-bill the entire conversation prefix!

---

## 8. 40-Issue Continuous SWE-bench Benchmark — Claude Code (`sonnet`) v2: Pinned Breakpoints + `tool_use` Eviction

Run on 2026-11-28 (`bench/commit0-crossover`, `7c8e305`) on Claude Code (`claude-sonnet-5-5` via subscription credentials routed through ToolRecall's forward proxy `ANTHROPIC_BASE_URL`) across all `40` verified Django instances in `~/bench-data/swe-dj/inst/`.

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

### Summary Comparison (`40` Issues, `claude` / `sonnet`)

| Run / Arm | Pass | CLI Cost (`$`) *(1)* | 5m API Est (`$`) | 1h API Est (`$`) *(2)* | Prompt Tok | Cache Read % | `cw` (`1h`) Tok | Peak PT | Turns | Out Tok | WS Evictions (Items, Est Tok) | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Baseline v2 (`7c8e305`)** | 35/40 | **`$3.3099`** | `$7.4540` | `$7.8557` | `19,450,720` | `99.08%` | `178,522` | `187,973` | `191` | `66,790` | `0` (`0`, `0`) | `1616.3s` |
| **WS v2 + Hook (`7c8e305`)** | **36/40** | `$3.4588` (`+4.5%`) | **`$6.8872`** (**`-7.6%`**) | **`$7.5366`** (**`-4.1%`**) | **`15,313,198`** (**`-21.3%`**) | `98.19%` | `288,589` | **`131,367`** (**`-30.1%`**) | `207` (`+16`) | `73,791` (`+10.5%`) | `3` (`139`: `54` `ti:` + `85` `tr`, `50,011`) | `2343.5s` |
| *Ref: WS v1 (Sec 7)* | *36/40* | *`$4.4759`* | *`$8.1973`* | — | *`17,736,060`* | *`97.23%`* | *`490,379`* | *`140,443`* | *`219`* | *`78,884`* | *`4` (`109`, `41,082`)* | *`1780.3s`* |
| *Ref: 3-Baseline Mean (Nov 26–28)* | *35.0/40* | *`$3.3288`* | *`$7.5123`* | *`$7.9112`* | *`18,713,445`* | *`99.08%`* | *`177,248`* | *`186,699`* | *`194.0`* | *`67,374`* | *`0`* | — |

*(1) Claude CLI `modelUsage["claude-sonnet-5-5"]` effective rates solved exactly from all 4 Nov-28 runs: `~$0.10/M` cache read, `~$4.00/M` 1h cache write (`40:1` ratio), `~$10.00/M` output. (2) Standard Sonnet 4.x 1h-TTL list pricing: `$3/M` input, `$6.00/M` 1h cache write (`20:1` ratio), `$0.30/M` cache read, `$15/M` output.*

- **Reliability & pass diff:** ToolRecall v2 passed **`36/40`** vs **`35/40`** baseline (`16229`, `16910` compact-only pass; `15738` base-only pass; `16502`, `16667`, `16816` failed in both). Zero timeouts (`0/40`), `0` `stderr` bytes, `0` `is_error` tickets, `0` unexpected warnings/errors in `toolrecall.log`, **`0` `ws_evicted` page-ins**, and all `139` evicted items (`54` `tool_use` inputs + `85` `tool_result` blocks) matched `working_set_state.json`.

### Pinned Breakpoint & Wave Verification (`proxy_usage.csv` & `working_set_decisions.jsonl`)

| Wave | Proxy Req | Items (`54` `ti:` + `85` `tr` total) | PT Drop (`prev_pt → pt`) | Pin Msg Idx | Actual Anthropic `cr` | Actual Anthropic `cw` (`1h`) | Post-Wave `cr %` |
|---:|---:|---|---:|---:|---:|---:|---|
| `1` | `req 84` | `56` (`18,979` est tok) | `85,637 → 56,880` (`-28,757`) | — | `11,020` *(static sys+tools)* | `45,858` | `req 85`: `56,878` (`98.0%`) |
| `2` | `req 146` | `41` (`15,496` est tok) | `107,379 → 88,227` (`-19,152`) | `175` | **`56,878`** *(exact Wave 1 hit!)* | `31,345` | `req 147`: `88,223` (`99.3%`) |
| `3` | `req 194` | `42` (`15,536` est tok) | `131,367 → 109,677` (`-21,690`) | `303` | **`88,223`** *(exact Wave 2 hit!)* | `21,452` | `req 195`: `109,675` (`99.8%`) |

- Total `cache_write` across the 3 wave turns fell to **`98,655`** tokens vs **`311,051`** across 4 waves in v1 (**`-68.3%`**).

### Turn Buckets (`baseline` vs `compact_v2`)

| Turn Bucket | Base CLI `$` | TR v2 CLI `$` | CLI Δ | Base 1h API `$` | TR v2 1h API `$` | 1h API Δ | Base Cache % | TR Cache % | TR `cw` Tok |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `1-50` | `$0.4717` | `$0.4981` | `+5.6%` | `$1.1754` | `$1.1120` | `-5.4%` | `97.6%` | `97.1%` | `53,443` |
| `51-100` | `$1.1932` | `$1.2875` | `+7.9%` | `$2.8957` | `$2.8817` | `-0.5%` | `99.0%` | `97.4%` | `87,931` |
| `101-150` | `$2.2436` | `$2.2171` | `-1.2%` | `$5.3712` | `$4.8990` | **`-8.8%`** | `99.2%` | `98.3%` | `73,847` |
| `151-200` | `$3.3099` | `$3.3114` | `+0.0%` | `$7.8557` | `$7.2308` | **`-8.0%`** | `99.5%` | `98.8%` | `67,935` |
| `201+` *(7 turns)* | `$3.3099` | `$3.4588` | `+4.5%` | `$7.8557` | `$7.5366` | **`-4.1%`** | — | `99.3%` | `5,433` |

### Honest Takeaways
1. **Both v2 fixes worked as engineered:** Pinned mid-history breakpoints eliminated the `11k` full-history cache cliff (`cr = 56,878` on Wave 2 and `88,223` on Wave 3, cutting total `cw` from `490.4k` in v1 to `288.6k`), and `tool_use` eviction safely removed `54` bulky command/edit inputs alongside `thinking` blocks with `0` API errors, **`-21.3%` prompt tokens** (`15.31M` vs `19.45M`), **`-30.1%` peak context** (`131.4k` vs `188.0k`), and **`36/40`** pass rate.
2. **Why CLI `cost_usd` (`+4.5%`) differed from standard Sonnet 4.x API cost deltas (`-7.6%` 5m / `-4.1%` 1h):**
   - Claude Code CLI bills `claude-sonnet-5-5` with `ttl: "1h"` at an empirical **`40:1` write-to-read ratio** (`$4.00/M` `cw1h` vs `$0.10/M` `cr`, vs `$10.00/M` output). At `40:1`, saving `3.62M` cached reads (`-$0.3610`) was slightly outweighed by `+110.1k` extra 1h cache writes (`+$0.4399` → `+$0.0789` net input) plus `+7,001` extra output tokens across `+16` extra turns (`+$0.0705`) for `+$0.1489` total.
   - Against standard Sonnet 4.x API list rates (`12.5:1` 5m / `20:1` 1h), v2 turned v1's `+20.5%` regression into **`-7.6%`** (5m) and **`-4.1%`** (1h) net dollar savings *even with* `+16` extra turns.
3. **Practical implication for Anthropic `1h`-TTL sessions:** A single wave busting `20k–45k` tail tokens at `40:1` write/read cost needs ~40 post-wave turns per cut just to break even on cached reads alone unless the session is already very large/long (`> 100k–200k` PT, where preventing native auto-compaction or staying under `200k` long-context tiers dominates). That is why Anthropic Working Set now defaults to **OFF (`working_set_anthropic = false`)** — opt in explicitly when you want lossless context headroom on marathon sessions.

---

## 9. 8-Issue Unified Forward-Proxy Verification — Hermes (`deepseek-v4.1-flash`)

Run on 2026-11-28 (`bench/commit0-crossover`, `463a03b`) after deleting the separate `plugins/hermes-working-set/` plugin and unifying both Hermes (`/chat/completions`) and Claude Code (`/messages`) onto ToolRecall's forward-proxy Working Set policy (`[forward_proxy] working_set = true` / `--working-set`). OpenAI/OpenRouter defaults (`trigger=60,000`, `target=20,000`, `min_batch=25,000`, `cache_write_ratio=1.0`, `evict_tool_inputs` now opt-in after §10) and Anthropic defaults (`30,000 / 10,000 / 15,000` `5m`, `60,000 / 20,000 / 25,000` `1h`, `pin_anthropic_breakpoint=true`, now opt-in via `working_set_anthropic = true`) are selected per request wire format.

```bash
# Paired smoke test (463a03b, /tmp/tr-swe8-hermes-proxy-ws)
set -a; [ -f ~/.hermes/.env ] && . ~/.hermes/.env; set +a
.venv/bin/python bench/ab_swebench_sprint.py \
  --agents hermes --arms continuous_baseline,continuous_compact --issues 8 \
  --live --confirm-spend --max-spend-usd 0.50 --cleanup-arm-repos \
  --hermes-spill-max-bytes 16384 --working-set \
  --swe-dir ~/bench-data/swe-dj --out-dir /tmp/tr-swe8-hermes-proxy-ws
```

### Summary Comparison (`8` Issues, `hermes` / `deepseek-v4.1-flash-1017` via OpenRouter)

| Run / Arm | Pass | Cost (`$`) | USD Δ | Prompt Tok | PT Δ | Peak PT | Cache Read % | Turns | Out Tok | WS Evictions (Items, Est Tok) | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Baseline (`463a03b`)** | 8/8 | `$0.0897` | `0.0%` | `7,287,323` | `0.0%` | `120,567` | `98.41%` | `108` | `27,572` | `0` (`0`, `0`) | `1013.6s` |
| **Proxy WS (`463a03b`)** | **8/8** | **`$0.0528`** | **`-41.1%`** | **`4,067,297`** | **`-44.2%`** | **`82,848`** (`-31.3%`) | `97.32%` | `77` | `18,531` | `1` (`68`: `7` `ti:` + `61` `tool`, `38,649`) | `372.6s` |
| *Ref: Earlier 8-issue plugin smoke* | *8/8 vs 8/8* | *`$0.0574` vs `$0.0739`* | *`-22.4%`* | *—* | *`-27.5%`* | *—* | *`97.43%`* | *—* | *—* | *`1` (`64`)* | *—* |

### Wave Verification (`proxy_usage.csv` & `working_set_decisions.jsonl`)

| Turn | Prompt Tok (`pt`) | Cache Read (`cr`) | Cache Read % | `cw` Tok | Turn Cost (`$`) | Note |
|---:|---:|---:|---:|---:|---:|---|
| `t=75` | `82,848` | `82,560` | `99.7%` | `0` | `$0.001014` | Pre-eviction turn |
| `t=76` | **`42,727`** (`-40,121` / `-48.4%`) | `12,672` | `29.7%` | `0` | `$0.001316` | Proxy WS wave: `68` items evicted (`38,649` est tok; `+$0.000302` one-time prefix rewrite) |
| `t=77` | `44,163` | **`42,752`** | **`96.8%`** | `0` | **`$0.000582`** (`-42.6%` vs `t=75`) | Immediate re-cache; paid back rewrite cost on next turn |

- **Telemetry audit (`continuous_compact`):** `working_set_decisions.jsonl` recorded `76` `"source": "proxy"` decisions (`74` pre-trigger below `60,000`, `1` allowed wave with `resident_before=60,107 -> resident_after=23,950`, `tail_tokens=17,287`, `payback_ratio=0.2236`, `cache_write_ratio=1.0`, and `1` post-wave check at `24,978 < 60,000`). `working_set_state.json` contained `68` keys (`7` `ti:` `tool_calls` input keys + `61` `tool` response keys) and **`0` `__ws_pin__:` keys**. All `16` `*.stderr.txt` logs were `0` bytes, `0` `ws_evicted` page-ins occurred, and `toolrecall.log` had `0` unexpected warnings or proxy errors.
- **Honest attribution caveat:** Because OpenAI/OpenRouter defaults start at `trigger_tokens = 60,000`, the compact arm only crossed `60k` on Turn `76` of `77` (issue `8/8`). Most of the aggregate `-41.1%` / `-44.2%` gap on an 8-issue sprint came from turn-count variance on issue 1 (`django__django-15738`: `109` baseline vs `52` compact messages), whereas Turns `75–77` directly prove the unified proxy Working Set cuts active context by nearly half (`82.8k → 42.7k`), preserves tool inputs + outputs cleanly, and pays back its prefix rewrite in `1` turn (`-42.6%` per-turn cost from Turn `77` onward).

---

## 10. DeepSWE v1.1 Paired Continuous Benchmark — Hermes & Claude Code

Run on 2026-11-29 (`bench/commit0-crossover`, `c390e00`) using our Docker-free DeepSWE v1.1 harness (`bench/ab_deepswe.py`) executing the unmodified upstream `tests/grader.py` against 4 oracle-verified pure-Python tasks (`vulture-persistent-analysis-cache`, `cattrs-partial-structuring-recovery`, `tomlkit-toml-table-converters`, `bandit-incremental-cache-control`) with leak hardening active (`-t terminal,file,todo`, disabled web/browser toolsets, `curl`/`wget` shims, proxy egress guard + `NO_PROXY`, neutralized `repo_{idx}` paths, zero `exact_oracle_matches`). Working Set used built-in thresholds with zero custom `working_set.json` overrides (`60k/20k/25k` OpenAI; `60k/20k/25k` Anthropic `ttl: "1h"`).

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

### Summary Comparison (`4` DeepSWE Tasks Continuous)

| Agent (Model / Tier) | Arm | Pass | Cost (`$`) | Cost Δ | 5m API (`$`) | 1h API (`$`) | Prompt Tok | PT Δ | Peak PT | Cache Read % | Turns | WS Waves (Items, Est Tok) | Blobs (`ws_evicted/`) | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|
| **Hermes** (`deepseek-v4.1-flash-1017`, `60k` OpenAI) | `baseline` | **3/4** | `$0.6946` | `0.0%` | `$0.6946` | `$0.6946` | `56,926,870` | `0.0%` | `428,761` | `99.49%` | `226` | `0` (`0`, `0`) | `0` | `2202.4s` (`3` timeouts) |
| **Hermes** (`deepseek-v4.1-flash-1017`, `60k` OpenAI) | `working_set` | `2/4` *(1)* | **`$0.3858`** | **`-44.5%`** | **`$0.3858`** | **`$0.3858`** | **`28,253,759`** | **`-50.4%`** | **`210,860`** (`-50.8%`) | `98.52%` | `215` | `4` (`222`: `75` `ti:` + `147` `tr`, `126,275`) | `194` (`380,500` B) | **`1522.9s`** (**`-30.8%`**, `0` timeouts) |
| **Claude Code** (`sonnet`, `60k` `ttl: "1h"`) | `baseline` | **2/4** | `$1.6998` | `0.0%` | `$2.8423` | `$3.1621` | `4,225,179` | `0.0%` | `151,583` | `96.63%` | `50` | `0` (`0`, `0`) | `0` | `619.4s` (`0` timeouts) |
| **Claude Code** (`sonnet`, `60k` `ttl: "1h"`) | `working_set` | **2/4** | `$1.9211` | `+13.0%` | `$3.0658` (`+7.9%`) | `$3.4898` (`+10.4%`) | **`3,320,646`** | **`-21.4%`** | **`118,343`** (`-21.9%`) | `94.95%` | `58` | `1` (`37`: `15` `ti:` + `22` `tr`, `43,815`) | `37` (`175,313` B, `1` pin, `0` page-ins) | `925.3s` (`0` timeouts) |

*(1) On Hermes `working_set`, task 1 (`vulture`) missed 4 `tests/test_config.py` P2P checks (`291/295`) **before Wave 1 ever fired** (`cattrs` `69/69`, `tomlkit` `60/60`, `bandit` `84/88` F2P / `275/275` P2P).*

### Findings Driving Post-Benchmark Policy Changes
1. **Provider-split defaults (`working_set = true` OpenAI/OpenRouter; `working_set_anthropic = false` opt-in for Anthropic/Claude):** On Hermes/OpenRouter (`1.0×` cache write), Working Set cut total spend by **`-44.5%`**, total prompt tokens by **`-50.4%`**, peak prompt size by **`-50.8%`**, and wall time by **`-30.8%`** while eliminating all 3 task timeouts (`600s` cap). On Claude Code (`ttl: "1h"` `20:1` API / `40:1` CLI write:read), Wave 1 cut real context **`118,343 → 47,855`** (`-70,488` real Anthropic tokens; Task 4 post-wave cache reads fell **`-49.0%`** per turn and CLI cost **`-9.5%`** per turn), but `+8` extra turns and Wave 1's `36,841`-token `1h` rewrite late in the 4-task run left total CLI cost **`+13.0%`** higher — confirming §8's finding that Anthropic Working Set should be **opt-in** for lossless marathon headroom rather than default ON.
2. **Preventing assistant `ti:` stub imitation (`evict_tool_inputs = false` by default):** In Hermes `working_set` logs after Waves 2–3, `deepseek-v4.1-flash-1017` imitated ~50 prior evicted assistant `write_file`/`terminal` stubs in its own history (`[toolrecall working-set] Prior ... input evicted`) and emitted hallucinated stub placeholders as new tool-call arguments on 3 turns (`state.db` IDs `207`, `253`, `305`), before self-correcting into smaller chunks. Moving `evict_tool_inputs` to opt-in (`False` default) eliminates that failure mode while continuing to evict bulky `tool` / `tool_result` outputs cleanly.
3. **Reliability & leak audit:** `0` non-empty stderr files (`0` HTTP 400/5xx or proxy errors), `0` `exact_oracle_matches`, and `0` leaks (`leak_mentions=0` on both `working_set` runs and Claude `baseline`; `1` false-positive substring match on Hermes `baseline` from the Python virtualenv directory name).


---

## 11. Working-Set Model-Cooperation Prompts & Eager Boundary Evaluation *(Evaluated & Reverted — Net Negative vs. Silent Proxy)*

> **Status: Experimental code evaluated and reverted (2026-11-29).**  
> Prompt-guided model cooperation (`inject_prompt`, `AGENTS.md`/`CLAUDE.md` guidance, `<!-- ws:task-done -->` / `<!-- ws:release -->` markers, and eager `task-done` boundary cuts) was tested across Hermes (`10`- and `15`-issue sprints) and Claude Code (`10`-issue sprint). Across follow-up runs it proved **net negative vs. silent proxy working-set (`none`)** due to output-token inflation (`+33%–60%` at matched turn counts) and premature boundary cuts triggering extra waves and a page-in. The code was reverted so Working Set remains purely silent.

### 11a. 10-Issue Hermes Smoke (`none` vs. `inject` vs. `agents`)

Run on 2026-11-28 (`working_set_token_savings`, built on `bench/commit0-crossover` @ `463a03b`) on Hermes (`deepseek/deepseek-v4.1-flash-1017` via OpenRouter) across the first `10` verified Django instances in `~/bench-data/swe-dj/inst/` (`django__django-15738, 15851, 15902, 15996, 16041, 16046, 16139, 16229, 16255, 16379`) with `--hermes-spill-max-bytes 16384 --working-set --cleanup-arm-repos`.

| Arm / Prompt Mode | Pass | Cost (`$`) | USD Δ vs Base | USD Δ vs `none` | Prompt Tok | PT Δ vs Base | Peak PT | Cache Read % | Turns | Out Tok | Mean Asst Chars | WS Waves (`Items`, `Est Tok`) | `file_released` | Markers (`td` / `rel`) | `ws_evicted` Page-ins | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|---:|---:|
| `continuous_baseline` | **10/10** | `$0.0996` | `0.0%` | — | `8,244,664` | `0.0%` | `108,564` | `98.72%` | `125` | `28,787` | `65.3` | `0` (`0`, `0`) | `0` | `0 / 0` | `0` | `748.1s` |
| `ws (none)` | **10/10** | `$0.0908` | `-8.8%` | `0.0%` | `7,005,595` | `-15.0%` | `85,784` | `98.06%` | `125` | `34,437` | `75.0` | `1` (`79`, `39,071`) | `0` | `0 / 0` | `0` | `783.9s` |
| `ws (inject)` | **10/10** | `$0.0924` | `-7.3%` | `+1.8%` | `7,299,263` | `-11.5%` | `85,762` | `98.15%` | `134` | `31,744` | **`58.4`** | `1` (`87`, `34,506`) | **`6`** | **`10 / 0`** | `0` | `664.1s` |
| `ws (agents)` *(1)* | **10/10** | **`$0.0730`** | **`-26.8%`** | **`-19.6%`** | **`5,688,642`** | **`-31.0%`** | `83,297` | `97.86%` | **`106`** | **`25,803`** | `63.7` | `1` (`78`, `35,872`) | `0` | `0 / 0` | `0` | **`466.5s`** |
| *Ref: `ws (none_rep2)` (2)* | *10/10* | *`$0.0821`* | *`-17.5%`* | *`-9.5%`* | *`6,246,897`* | *`-24.2%`* | *`82,163`* | *`97.78%`* | *`115`* | *`32,152`* | *`79.8`* | *`1` (`67`, `40,284`)* | *`0`* | *`0 / 0`* | *`0`* | *`428.7s`* |

*(1) Loaded from `sprint_root/AGENTS.md` (`Turn 1 PT = 13,268` vs `12,396` in `ws (none)`). (2) Initial `agents` run prior to staging `sprint_root/AGENTS.md`: Hermes ignores `HERMES_HOME/AGENTS.md` (`Turn 1 PT = 12,396`, identical to `ws (none)`), making it a valid second `none` replicate under identical inputs.*

### 11b. 10-Issue Claude Code (`sonnet`) A/B (`none` vs. `inject` + Eager Boundary)

Run on 2026-11-29 on Claude Code (`claude` CLI, `sonnet`, `/tmp/tr-swe10-claude-ws-ab/`) across the same `10` Django issues with `--claude-working-set --max-spend-usd 0` and eager `task-done` boundary triggering enabled.

| Arm / Prompt Mode | Pass | CLI Cost (`$`) | 5m API Est (`$`) | 1h API Est (`$`) | Prompt Tok | Peak PT | Cache Read % | `cw` (`1h`) Tok | Turns | Out Tok | Mean Asst Chars | Markers (`td`) | Eager Checks | WS Waves | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `ws (none)` | **8/10** | **`$0.6849`** | **`$1.2324`** | **`$1.3723`** | **`2,364,729`** | **`62,217`** | `97.36%` | `62,215` | **56** | **`20,556`** | **`457.3`** | `0/10` | `0` | `0` | **`432.1s`** |
| `ws (inject)` | **8/10** | `$0.7127` (`+4.1%`) | `$1.3479` (`+9.4%`) | `$1.4779` (`+7.7%`) | `2,786,484` (`+17.8%`) | `66,639` | **`97.92%`** | **`57,807`** | `61` (`+5`) | `20,836` | `526.4` (`+15.1%`) | **`10/10`** | `8` (`max 14,189 < 15k`) | `0` | `793.5s` |

- Zero HTTP 400/OAuth errors, `0` `is_error`, and `0` `stderr` bytes; static Turn-1 `system[1]` injection (`+256` PT on Turn 1: `20,545` vs `20,289`) preserved Anthropic prefix caching (`Turn 2` `cr = 20,543`, overall `97.92%`), and Sonnet emitted `<!-- ws:task-done -->` on `10/10` issues. However, accumulated evictable context peaked at `14,189` tokens (`< 15,000` `min_batch_tokens`), and `inject` took `+5` extra turns with `+15.1%` longer assistant text (`+4.1%` higher CLI `$`).

### 11c. 15-Issue Hermes Follow-Up (`run1_0_15`, Eager Boundary ON, Issues `1..15`)

Run on 2026-11-29 on Hermes (`deepseek/deepseek-v4.1-flash-1017`, `/tmp/tr-swe15-ws-prompt-n3/run1_0_15/`) across `15` Django issues (`django__django-15738..16485`) with eager `task-done` boundary triggering enabled. Slice 2 (`run2_15_30`) was halted early once the regression mechanism was unambiguous.

| Arm / Prompt Mode | Pass | Cost (`$`) | USD Δ vs `none` | Prompt Tok | Peak PT | Cache Read % | Fresh Input | Turns | Out Tok | Mean Asst Chars | WS Waves (`tb`) | Evicted (`Msgs`, `Est Tok`, `file_rel`) | Markers (`td` / `rel`) | `ws_evicted` Page-ins | Solve Wall |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---:|---:|
| `ws (none)` | **15/15** | **`$0.1033`** | `0.0%` | **`8,372,307`** | **`86,033`** | `98.15%` | **`154,835`** | **149** | **`31,098`** | **`60.3`** | `1` (`0`) | `81`, `37,103`, `0` | `0 / 0` | **`0`** | **`750.5s`** |
| `ws (inject)` | **15/15** | `$0.1206` | `+16.7%` | `9,560,549` | `98,975` | **`98.29%`** | `163,173` | `155` | `41,494` (`+33.4%`) | `96.3` (`+60%`) | `1` (`0`) | `76`, `39,493`, `0` | `0 / 0` | `0` | `1108.3s` |
| `ws (agents)` | **15/15** | `$0.1284` | `+24.3%` | `9,752,484` | `106,214` | `97.66%` | `228,388` (`+47.5%`) | `150` | `49,885` (`+60.4%`) | `97.6` (`+62%`) | `3` (`1`) | `137`, `87,019`, **`7`** | **`15 / 0`** | **`1`** | `1104.9s` |

### Why Prompting & Eager Boundary Cuts Lost (and Were Reverted)
1. **Output-token inflation (`+33%–60%`) erased input savings:** Instructing the model to record `file:line` anchors/conclusions and append `<!-- ws:task-done -->` caused it to generate substantially longer replies at essentially matched turn counts (`150` vs `149` turns in `run1_0_15`: `49,885` vs `31,098` output tokens; `41,494` in `inject`). Because output tokens cost ~10×–50× cached input tokens, extra output spend immediately overwhelmed any working-set prompt shrinkage.
2. **Eager task-boundary cuts caused extra waves and our first page-in:** In `run1_0_15 / agents`, the eager `[task-boundary]` wave fired early as designed (`43.9k → 14.7k`, `tail=7.6k`, `7` `file_released`), but early eviction led to `3` total waves (`228.4k` fresh input tokens vs `154.8k` in `none`) and the **first observed `ws_evicted` page-in** (`1` vs `0` across all silent runs). Silent `none` waited and performed `1` clean wave at `60k`.
3. **Engineering takeaways preserved:** Static Turn-1 injection in Anthropic `system[1]` and OpenAI `messages[0]` is mechanically prefix-cache-safe (`97.92%–98.29%` `cr`, `0` API errors), and future Hermes sprint harnesses should note that Hermes reads `AGENTS.md` from `cwd` (`sprint_root`) down from git root rather than `HERMES_HOME/AGENTS.md` (`prompt_builder.py`). Silent proxy Working Set (`none`) remains the clear winner.



