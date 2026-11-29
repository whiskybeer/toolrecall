# Pre-Registered A/B Measurement Plan: Exploration Isolation & Write-Time Spill

**Status:** Pre-registered design + dry-run verified harness (`bench/ab_isolation_spill.py`).
**Live API spend status:** **Not run** (`--live` requires explicit `--confirm-spend` and operator approval).

---

## 1. Why These Two Tracks (and Not Proxy Dedup or File-Only Working Set)

Offline audits over `~/.hermes/state.db` (761 sessions) and `mcp-replay-bench` parquets eliminated the other two candidates before any API spend:

- **File-only Working Set (`working-set-v1.md`)** matched only 4.3% (median) of long Hermes sessions and fired on 0/124 over-target sessions under the cache-aware guard.
- **Forward-proxy request-body dedup (`dedup-cache-aware-v1.md`)** saw only **0.11%–0.51%** duplicate outputs in live Hermes sessions (Hermes already dedups `read_file`/`skill_view` natively).

The two pools that actually dominate live Hermes context bytes (14-day audit, 111 sessions, 12.00 MB live):
1. **Exploration bursts (`>=3` contiguous non-edit calls):** **74.1%** of live bytes, with **0** `delegate_task` calls.
2. **Oversized (`>4 KB`) non-edit tool outputs:** **42.9%** of live bytes.

---

## 2. Track A — Exploration Isolation (`feat/exploration-isolation-skill`)

- **Arm A (Control):** Standard `~/.hermes/AGENTS.md` (no delegation rule).
- **Arm B (Treatment):** Same `AGENTS.md` plus the 6-line `exploration-isolation` rule (`>=5–8` read/search/terminal calls → `delegate_task` with `<=400`-word structured summary return contract).

| Hypothesis | Metric (per session) | Pass threshold | Falsifier (reject if holds) |
|---|---|---|---|
| **H1 (Net cost)** | `Σ cost_usd` (**parent + ALL child subagents combined**) | **≥15% lower** median in Arm B | Drops **<10%** |
| **H2 (Context longevity)** | Turns per compaction / compactions per session | **≥1.5×** turns/compaction (or compactions drop) | No improvement |
| **H3 (Quality parity)** | Blinded rubric pass rate + wall time | Pass rate ≥ Arm A; wall time `<= +25%` | Any pass rate drop or wall time `> +25%` |

- **Early stop:** If Arm B records `0` `delegate_task` calls in the first 2 treatment runs, halt immediately and tune the prompt rule before collecting more runs.

---

## 3. Track B — Write-Time Output Spilling (`feat/spill-output-blobs`)

- **Arm A (Control):** `[spill].enabled = false`.
- **Arm B (Treatment):** `[spill].enabled = true` (`max_bytes = 4096`, `ttl = 86400`) + `toolrecall-spill` Hermes `transform_tool_result` plugin, run single-agent (no `delegate_task`).

| Hypothesis | Metric | Pass threshold | Falsifier (reject if holds) |
|---|---|---|---|
| **H1 (Billed savings)** | `Σ cost_usd` and `Σ prompt_tokens` | **≥10% lower** on long runs | Drops **<10%** |
| **H2 (Zero prefix bust)** | Provider prefix `cache_read / prompt_tokens` | Drops **≤5 percentage points** vs Arm A | Drops **>5 pp** |
| **H3 (Lossless utility)** | `recall_get` page-in rate & rubric pass rate | Page-in `<50%` of spilled blobs; pass rate ≥ Arm A | Page-in `>=50%` or any pass rate drop |

---

## 4. Shared Controls & Experimental Protocol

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

## 5. Do Not Claim

- **Never** publish `--dry-run` synthetic telemetry as measured savings or API proof.
- **Never** omit child subagent costs when reporting Track A (`Σ cost_usd` must include parent + all child runs).
- **Never** present provider prefix-cache reads (`cache_read_tokens`) as ToolRecall savings.
- **Never** generalize percentages beyond the exact tested harness, model, and date.
