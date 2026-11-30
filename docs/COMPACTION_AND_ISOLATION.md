# Output Compaction & Subagent Isolation (Opt-In)

> **Status: Opt-in, disabled by default.**  
> In `toolrecall.toml`, `[recall].enabled = false`, `[spill].enabled = false`, and `[spill].compact = false` by default, and neither `toolrecall-spill` nor hook-based compaction is activated unless explicitly configured.

This document summarizes when to keep **Output-Spill Compaction** and **Subagent Isolation** **OFF** versus the specific cases where enabling them is beneficial.

---

## 1. Quick Decision Guide (ON / OFF)

```text
Short tasks (< ~50 turns)?
├── YES ──▶ OFF  (adds overhead on short runs)
│
└── NO (Long continuous session, ~100–250+ turns)
    ├── Claude Code (`sonnet`) ──▶ ON   (higher pass rate: 17–18/20 vs 15–16/20; compaction saves cost)
    ├── Hermes (`deepseek`)    ──▶ OFF  (20/20 at $0.17–$0.22 without them; compaction spikes to $0.58)
    └── Antigravity (`hydrogen`)──▶ OFF  (flat 17/20 pass rate; +12%–16% more weighted tokens)
```

| Agent (20-issue SWE-bench Lite) | Output Compaction | Subagent Isolation | Measured Evidence |
|---|---|---|---|
| **Claude Code** (`sonnet`) | **ON** | **ON** *(for max solve rate)* | Baseline: `16/20` (`$1.7359`); Separate: `15/20` (`$1.9762`). Compaction: `17/20` (`$1.6931`, `+2.5%` cheaper than cont base). Isolation: `18/20` (`0` timeouts, `$1.9551`). |
| **Hermes** (`deepseek-v4.1-flash`) | **OFF** | **OFF** *(ON only for speed)* | Baseline: `20/20` (`$0.2233`, `2324.8s`); Separate: `20/20` (`$0.1651`, `3652.7s`). Compaction spiked to `$0.5780` (`18/20`, `337` turns, `36` compactions, `4296.7s`, `1` timeout). Isolation: `20/20`, fastest (`2054.1s`), `$0.3203`. |
| **Antigravity** (`gemini-4-hydrogen-medium`) | **OFF** | **OFF** | All 4 arms hit `17/20`. Compaction (`-12.4%` wtok) and Isolation (`-16.1%` wtok, `20` subagents) added overhead without improving pass rate. Separate sessions used the fewest weighted tokens (`3.25M` vs `4.05M` cont base). |

> **Do not confuse with the Forward Proxy Context Tracker:** On repeated-file-read loops in Hermes/Python agents, ToolRecall's **Forward Proxy Context Tracker + unchanged-file stubs** (on `main`) cut billed cost by **31%** (`$6.30 -> $4.36` over 450 turns) without triggering extra `read_file` turns. The negative Hermes numbers above apply specifically to **output-spill compaction (`toolrecall-spill`)** on multi-issue coding sprints with prefix caching (`99.1%` cache-read rate).

---

## 2. Specific Use Cases Where These Features *Are* Beneficial

Keep them **OFF** as a general token-cost optimizer on prefix-cached coding loops, and enable them only for these targeted cases:

1. **Context-Overflow / Crash Guardrail (high threshold):**
   - Set `[spill] enabled = true` with a high `max_bytes` (e.g., `32768` or `65536` instead of `4096`).
   - Normal 2–15 KB tool outputs stay inline (avoiding extra `read_file` turns), while genuinely massive dumps (build logs, verbose test matrices, huge JSON payloads) are spilled safely before overflowing the context window.
2. **Small-Context or Uncached Models:**
   - Local models (32k–64k context) or providers without strong prefix-cache discounts benefit from keeping per-turn output size bounded, where prefix caching isn't available to make long history cheap.
3. **Claude Code Long-Horizon Reliability (`100+` turns):**
   - On 20-issue `sonnet` sprints, enabling compaction (`17/20`, `$1.6931`) and isolation (`18/20`, `0` timeouts, `$1.9551`) improved solve rate over both `continuous_baseline` (`16/20`) and `separate_5_sessions` (`15/20`).
4. **Post-Run Audit / Inspection (`compact_out`):**
   - Writing large tool outputs to disk (`compact_out` / `recall_cache`) lets humans or post-mortem scripts inspect full command logs via `recall_get` or `read_file`.

---

## 3. Enabling Manually (Opt-In)

In `toolrecall.toml` (all `false` by default):

```toml
[spill]
enabled = true
compact = true
max_bytes = 32768   # recommended high threshold for overflow protection
```

Or via environment variables:

```bash
export TOOLRECALL_SPILL_ENABLED=true
export TOOLRECALL_SPILL_COMPACT=true
export TOOLRECALL_SPILL_MAX_BYTES=32768
```

See also: [SPILL_OUTPUT.md](SPILL_OUTPUT.md) · [BENCHMARK_SWEBENCH_SPRINT.md](BENCHMARK.md#part-3--swe-bench-lite-sprints-hermes-antigravity-claude-code)
