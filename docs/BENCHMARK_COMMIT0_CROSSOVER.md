# Commit0 Long-Horizon Continuous-Session Crossover Benchmark (`tinydb` + `simpy`)

**Runner:** `bench/ab_commit0_crossover.py`  
**Branch:** `bench/commit0-crossover`  
**Run Date (UTC):** 2026-11-26  
**Benchmark:** Official Commit0 (`commit-0/tinydb` @ `ed761a72`, `200` official tests + `commit-0/simpy` @ `25496719`, `139` official tests excluding `test_benchmark.py` / `test_version.py`; total `339` tests), run continuously across 12 sequential module milestones (`--max-turns 50` per milestone, `480s` milestone timeout). Native agent auto-compaction was left **ON** in both arms.

---

## 1. Headline Results (Live Measured)

> **Honest result:** Neither agent showed a cost crossover on `tinydb` + `simpy` (`68–122` turns was not long enough to trigger native auto-compaction on either baseline, so baseline cache-read stayed `97.7%–98.6%`). ToolRecall did lift both agents to **`339/339` (`100.0%`)** pass rate and cut Claude Code's wall time by **`29.4%`**, at `+6.1%–+19.0%` higher cost on Claude and `+65.0%` higher cost on Hermes (`122` vs `100` turns).

| Agent | Arm | Total Pass | `tinydb` | `simpy` | Cost (`$`) | JSONL Est (`$`) | Prompt Tok | Cache Read % | Turns | Native Compactions | Compacted | Dedup Tok | Solve Wall |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Claude Code** (`sonnet`) | `baseline` | `336/339` (`99.1%`) | `200/200` | `136/139` | `$1.0517` *(1)* | `$2.1853` | `3,822,653` | `97.7%` | `69` | `0` | `0` | `0` | `953.9s` (`1` timeout) |
| **Claude Code** (`sonnet`) | `toolrecall` | **`339/339` (`100.0%`)** | `200/200` | **`139/139`** | `$1.2519` | `$2.3188` | `4,546,657` | `97.8%` | `68` | `0` | `4` | `0` | **`673.1s`** (`0` timeouts) |
| **Hermes** (`deepseek-v4.1-flash`) | `baseline` | `335/339` (`98.8%`) | `200/200` | `135/139` | **`$0.1230`** | — | `8,812,295` | `98.6%` | `100` | `0` | `0` | `0` | `1304.8s` |
| **Hermes** (`deepseek-v4.1-flash`) | `toolrecall` | **`339/339` (`100.0%`)** | `200/200` | **`139/139`** | `$0.2030` | — | `15,859,077` | `98.7%` | `122` | `0` | `0` | `0` | `1307.7s` |

*(1) Claude `baseline` milestone 8 (`simpy_2_core_util`) timed out at `480.2s`, omitting CLI stdout `total_cost_usd` for that invocation; `JSONL Est ($)` sums unscaled Sonnet list-rate estimates across all session JSONL turns (`+6.1%` delta: `$2.3188` vs `$2.1853`).*

---

## 2. Bucketed Crossover Tables

### Claude Code (`sonnet`, CLI-scaled cumulative `$`)
- **Sustained cost crossover (`toolrecall < baseline`):** None observed (`69` baseline turns, `max_pt = 103,740`; `68` ToolRecall turns, `max_pt = 109,920`).

| Turn Bucket | Baseline Cum `$` | ToolRecall Cum `$` | Delta (`$`) | Savings % | Base Cache % | TR Cache % |
|---|---:|---:|---:|---:|---:|---:|
| `1-50` | `$0.6937` | `$0.8389` | `+$0.1451` | `-20.9%` | `97.4%` | `97.2%` |
| `51-100` | `$1.0517` | `$1.2519` | `+$0.2002` | `-19.0%` | `98.6%` | `98.7%` |

### Hermes (`deepseek/deepseek-v4.1-flash-1017`, OpenRouter billed via proxy)
- **Sustained cost crossover (`toolrecall < baseline`):** None observed (`100` baseline chat turns, `max_pt = 168,724`; `122` ToolRecall chat turns, `max_pt = 227,618`).

| Turn Bucket | Baseline Cum `$` | ToolRecall Cum `$` | Delta (`$`) | Savings % | Base Cache % | TR Cache % | TR Dedup Tok |
|---|---:|---:|---:|---:|---:|---:|---:|
| `1-50` | `$0.0377` | `$0.0569` | `+$0.0192` | `-50.8%` | `97.2%` | `97.0%` | `0` |
| `51-100` | `$0.1230` | `$0.1494` | `+$0.0264` | `-21.4%` | `99.1%` | `99.1%` | `0` |
| `101-150` | `$0.1230` | `$0.2030` | `+$0.0800` | `-65.1%` | — | `99.3%` | `0` |

---

## 3. Why No Cost Crossover Occurred Here

1. **Session length stayed below native compaction thresholds:** Completing both `tinydb` (`~83 KB`) and `simpy` (`~122 KB`) took only `68–69` turns on Claude (`max_pt ~104–110k`) and `100–122` chat turns on Hermes (`max_pt ~169–228k`). Neither baseline hit native auto-compaction (`0` resets), so neither baseline experienced a prefix-cache bust.
2. **Greenfield sequential writing rarely repeats identical `>= 800`-char blocks:** Inspecting Hermes `state.db` messages across both arms with `dedup_messages(..., min_chars=800, protect_last=0)` (both raw and normalized) yielded **`0` duplicate blocks** — because files change after each milestone's edits rather than being re-read unchanged.
3. **High-threshold (`32 KB`) spill stayed quiet on Hermes:** The largest Hermes tool outputs were `20,154` bytes (baseline) and `23,350` bytes (ToolRecall), so `0` outputs exceeded `32,768` bytes (`compacted=0`), whereas extra exploration turns (`122` vs `100`) increased ToolRecall's spend from `$0.1230` to `$0.2030`.
4. **Where ToolRecall helped cleanly:** On Claude Code, `TOOLRECALL_CC_COMPACT=1` (`8 KB` Bash threshold, file outline compaction `OFF`) compacted `4` noisy `pytest` outputs, eliminated baseline's `480s` `simpy_2_core_util` stall (`673.1s` vs `953.9s`, `-29.4%` wall time), and raised correctness to **`339/339` (`100.0%`)**. Both agents hit **`100.0%`** with ToolRecall (`339/339` vs `336/339` Claude / `335/339` Hermes).

---

## Benchmark Shape Summary

Measured footprint of the Commit0 `tinydb` + `simpy` continuous-session workload:

- **Turns:** `68–69` (Claude Code), `100–122` chat turns (Hermes)
- **Peak prompt tokens:** `104k–110k` (Claude Code), `169k–228k` (Hermes)
- **Native baseline compactions:** `0` (both agents stayed under auto-compaction ceilings)
- **Prefix cache-read ratio:** `97.7%–98.7%`
- **Tool payload & repetition profile:** Largest Hermes tool output was `23.4 KB` (`0` payloads `> 32 KB`, `0` spills); identical `>= 800`-char repeated blocks across full `state.db` logs were `0` (raw and normalized); Claude compacted `4` Bash payloads (`51 KB` total)
- **Takeaway on benchmark shape:** Workloads below native compaction ceilings with non-repeating sequential writes do not exercise ToolRecall's cost-reduction levers; `>200k` / `250–400+` turn continuous sessions (or workloads with repeated unchanged file reads) are required to test cost crossover.

---

## 4. To Force a True `>200k` Compaction Crossover Test Next

If you want to directly test the **prefix-cache reset crossover** hypothesis, run a workload where the unmodified baseline actually crosses its context ceiling and triggers native auto-compaction:
- Expand Commit0 from 2 small repos (`tinydb` + `simpy`, ~`70–120` turns) to **4–5 Commit0 libraries** in one continuous session (`networkx`, `python-prompt-toolkit`, `parsel`, `tinydb`, `simpy` — `~250–450+` turns) and enable forward-proxy Working Set eviction (`[forward_proxy] working_set = true` / `--working-set`), **or**
- Run the repo's hot-file repeated-read matrix ([bench/crossover/README.md](../bench/crossover/README.md)).
