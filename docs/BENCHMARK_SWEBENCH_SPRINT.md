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
