# Unified Factorial Benchmark Protocol: All ToolRecall Context Levers Together

**Branch:** `bench/factorial-all-levers`
**Runner:** `bench/ab_factorial_all.py`
**Live spend status:** **Not run** (`--replay-db` and `--dry-run` verified at `$0`; `--live` requires `--confirm-spend` and explicit user authorization).

---

## 1. Arms Compared Side-by-Side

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

## 2. Hermetic Isolation Guarantees (Zero Cross-Talk or Prod Contamination)

Every run allocates isolated per-run paths and validates them before launching any subprocess:
- Dedicated foreground ToolRecall daemon + forward proxy on an ephemeral localhost port (`!= 8569`) and short `/tmp/tr_fac_*/tr.sock` UDS path.
- Isolated `HOME=<run_dir>/tr_home` for the daemon so `proxy_usage.csv`, `cache.db`, `knowledge.db`, and logs stay strictly in `<run_dir>/tr_home/.toolrecall/`.
- Isolated `HERMES_HOME` / `AGENT_HOME` (`state.db`, `AGENTS.md`, `config.yaml` with `model.base_url: http://127.0.0.1:<ephemeral_port>/v1`, staged plugins).
- Explicit hermetic overrides for forward-proxy Working Set: `TOOLRECALL_FORWARD_WORKING_SET`, `TOOLRECALL_WORKING_SET_CONFIG`, `TOOLRECALL_WORKING_SET_DECISIONS`, `TOOLRECALL_WORKING_SET_STATE`, and `TOOLRECALL_TRANSPORT` point strictly inside the per-run dir — never `~/.toolrecall/working_set_state.json` or `/run/user/<uid>/toolrecall.sock`.
- Cyclic arm order rotation per run index + alternating API keys (`TOOLRECALL_AB_KEY_A` / `TOOLRECALL_AB_KEY_B`) and hard cumulative cap (`--max-spend-usd <= 5.0`).

---

## 3. Usage Commands

### A. Offline Read-Only Counterfactual Replay ($0)
```bash
.venv/bin/python bench/ab_factorial_all.py \
  --replay-db --days 14 --state-db ~/.hermes/state.db \
  --out-dir /tmp/tr-factorial-replay
```

### B. Hermetic Fixture + Plugin Dry Run ($0)
```bash
.venv/bin/python bench/ab_factorial_all.py \
  --runs 2 --dry-run --out-dir /tmp/tr-factorial-dryrun
```

### C. SWE-bench Lite Dry Run & Live Pilot (4 Core Arms)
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

## 4. Reporting Rules
- Never publish `--replay-db` counterfactuals or `--dry-run` synthetic rows as billed live savings.
- Track total cost (`Σ cost_usd`) including both parent and child subagents on `isolation`/`combined`/`all_stacked`.
- Never count `cache_read_tokens` as ToolRecall savings.
