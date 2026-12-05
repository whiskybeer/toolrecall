# Variance-Controlled Evaluation Methodology for ToolRecall Working Set

> **Purpose:** Explains why naive end-to-end A/B testing breaks down on agentic LLM workloads with `±40–68%` trajectory variance, and defines ToolRecall's **3-Layer Variance-Controlled Protocol** using **Commit0 (4-Repo)** and **LongMemEval (Tool-Backed)** — plus verified `$0` dry-run and counterfactual replay measurements.
>
> **Sign convention:** negative `%` = fewer tokens, lower cost, or smaller context; positive `%` = more tokens, higher cost, or larger context.

---

## 1. Why Naive End-to-End `n=3` A/B Testing Breaks Down

Two controlled observations on this repository demonstrate why running `n=3` uncoupled live agent sessions (`baseline` vs `working_set`) is underpowered for measuring small-to-moderate (`10%–25%`) Working Set cost effects:

1. **Observed `0`-wave tool-choice variance (`-66.6%` prompt / `-68.6%` billed):**
   In the 18-ticket SRE Log-Triage batch (`ab_sre_log_triage.py`, `openai/gpt-6-luna`, `n=3`), **Working Set fired `0` eviction waves** on all 6 `working_set` runs (`resident_tokens` peaked at `50,607 < 60,000`). Yet `gpt-6-luna` stochastically used `read_file` on full `52 KB` logs in `rep1` & `rep3` `baseline` (`389.2k` & `390.6k` peak prompt) and `grep` slices in `rep2` `baseline` and all 3 `working_set` runs (`66.8k–81.7k` peak). Even with **zero bytes modified by ToolRecall**, the `baseline` vs `working_set` aggregate read `-66.59%` prompt tokens and `-68.56%` billed cost.
2. **Observed paired SWE-bench variance (`±46.3%` SD):**
   On Hermes `n=3` paired 20-issue SWE-bench sprints (`deepseek-v4.1-flash-1017`, `docs/BENCHMARK.md` §6), pooled spend fell `-23.1%`, while paired delta was `-17.0% ± 46.3%` (`-47.6%` to `+36.3%`) because Run 2 added `+59` stochastic turns and `+62%` output tokens *before Wave 1 ever fired*.
3. **Statistical power math:**
   Under a standard two-sample/paired variance of `SD ≈ 45%` and two-sided `α = 0.05`, `80%` power to detect a real `15%` cost difference requires:
   $$n \approx \left(\frac{(1.96 + 0.84) \cdot 45}{15}\right)^2 \approx 71\text{–}90\text{ runs per arm}$$
   Running `n=3` uncoupled sessions cannot statistically separate a `-15%` provider-cache effect from `±45%` trajectory noise.

---

## 2. The 3-Layer Variance-Controlled Protocol

To eliminate noise without spending `70+` full sessions per provider, we decompose Working Set evaluation into three orthogonal layers:

| Layer | Question Answered | Trajectory Variance | Tooling |
|---|---|---|---|
| **Layer 1: Exact Counterfactual Replay (`$0`)** | Given identical tool trajectories, what are exact resident tokens, waves, cache rebuild overhead, and theoretical input-cost delta across pricing ratios (`1:1` to `40:1`)? | **`0%`** (identical turns) | [replay_working_set_db.py](file:///home/hermes/.gemini/antigravity-cli/worktrees/toolrecall/claude_hermes_benchmark_analysis/bench/replay_working_set_db.py), [eval_agy_working_set.py](file:///home/hermes/.gemini/antigravity-cli/worktrees/toolrecall/claude_hermes_benchmark_analysis/bench/eval_agy_working_set.py), [eval_longmemeval_ws.py](file:///home/hermes/.gemini/antigravity-cli/worktrees/toolrecall/claude_hermes_benchmark_analysis/bench/eval_longmemeval_ws.py) (`--replay-only`) |
| **Layer 2: Coupled Forking / Common Random Numbers (`temperature=0`)** | Starting from the exact same pre-Wave-1 state or session haystack, what extra **behavioral tax** does eviction cause (`page_in_rate`, extra turns, output token shift, accuracy Δ via McNemar)? | **Controlled (`5×–10×` lower)** | **Commit0 Checkpoint Forking** (`ab_commit0_crossover.py --save-checkpoint` / `--resume-checkpoint`) + **LongMemEval Coupled Recall** (`eval_longmemeval_ws.py --live`) |
| **Layer 3: End-to-End Endurance (`Commit0 4-Repo`)** | Across an industry-standard long-horizon greenfield build (`22` milestones, `1,827` tests), does Working Set avoid native compaction walls and hold pass-rate parity? | Uncoupled (guarded via pass parity) | [ab_commit0_crossover.py](file:///home/hermes/.gemini/antigravity-cli/worktrees/toolrecall/claude_hermes_benchmark_analysis/bench/ab_commit0_crossover.py) (`--working-set-only`) |

---

## 3. Verified `$0` Staging & Layer 1 Replay Measurements

### 3.1 Commit0 4-Repo Extended Dry-Run Verification (`$0` Spend)

Added two pure-Python Commit0 repositories (`pyjwt` @ `commit0_combined`, `marshmallow` @ `commit0_combined`) alongside `tinydb` and `simpy` in [ab_commit0_crossover.py](file:///home/hermes/.gemini/antigravity-cli/worktrees/toolrecall/claude_hermes_benchmark_analysis/bench/ab_commit0_crossover.py), plus `--working-set-only` (isolated Forward-Proxy Working Set with `[spill]`/`dedup`/`stabilize_prefix` OFF and `evict_tool_inputs = false`), `NO_PROXY=127.0.0.1,localhost`, and Layer 2 checkpoint save/restore (`--stop-after-milestone`, `--save-checkpoint`, `--resume-checkpoint`, `--start-from-milestone`).

Verified via `$0` `--dry-run` on `/tmp/tr-commit0-4repo-dryrun`:

| Commit0 Repo | Starter (`commit0_combined`) | Gold Target Ref | Gold Pytest Result | Milestones Added |
|---|---|---|---:|---:|
| `tinydb` | Fails collection (`0/201`) | `origin/master` | **`201/201` (`100.0%`)** | `6` *(existing)* |
| `simpy` | `82/139` | `origin/master` | **`139/139` (`100.0%`)** | `6` *(existing)* |
| `pyjwt` | Fails collection (`9` errors) | `origin/master` | **`259/259` (`100.0%`, `2` skipped)** | `4` *(new)* |
| `marshmallow` | Fails collection (`ImportError`) | `origin/dev` | **`1228/1228` (`100.0%`, excl. `test_version_attributes.py`)** | `6` *(new)* |
| **Combined 4-Repo** | — | — | **`1827/1827` (`100.0%`)** | **`22` sequential milestones** |

Unit tests in [test_ab_commit0_crossover.py](file:///home/hermes/.gemini/antigravity-cli/worktrees/toolrecall/claude_hermes_benchmark_analysis/tests/test_ab_commit0_crossover.py) (`6 passed`) verify starter/gold grading, `--working-set-only` isolation flags, and checkpoint save/restore round-tripping.

### 3.2 LongMemEval Tool-Backed Layer 1 Counterfactual Replay (`30` Questions, `$0` Spend)

Because `toolrecall.working_set` only evicts `role="tool"` bodies (never `user`/`assistant` turns), [eval_longmemeval_ws.py](file:///home/hermes/.gemini/antigravity-cli/worktrees/toolrecall/claude_hermes_benchmark_analysis/bench/eval_longmemeval_ws.py) converts each question's multi-session haystack from `longmemeval_s_cleaned.json` into OpenAI `read_file` tool-call trajectories backed by real session files on disk, then streams every turn through ToolRecall's live `working_set_policy._maybe_working_set_body` (`60k/20k/25k`, `protect_last=6`, sticky state, `evict_tool_inputs=false`).

Sampled `30` questions (`5` per `question_type`, `--seed 42`, `/tmp/tr-longmemeval-replay/summary.json`):

| Layer 1 Replay Metric | Measured Value |
|---|---|
| Questions triggering Working Set waves | **`30 / 30` (`100%`)**, **`60` waves** (`2.0` waves/question) |
| Session bodies evicted | **`990`** |
| Ground-truth `answer_session_ids` evicted at recall turn | **`27 / 45` (`60.0%`)** |
| Prompt token sum (`baseline → working_set`) | `96,771,855 → 48,919,509` (**`-49.45%`**) |
| Mean peak prompt tokens (`baseline → working_set`) | `127,757.9 → 59,303.3` (**`-53.57%`**) |

| Pricing Schedule (`Layer 1 Theoretical Input-Only Δ`, assuming `0` extra page-ins / flat output) | Baseline Input (`$`) | Working Set Input (`$`) | Input Δ |
|---|---:|---:|---:|
| **`1:1` Self-hosted / uncached `vLLM`** (`$0.15/$0.15`) | `$14.5158` | `$7.3379` | **`-49.45%`** |
| **`3.6:1` Nov 30 OpenRouter** (`$0.036/$0.010`) | `$1.0674` | `$0.6123` | **`-42.63%`** |
| **`5:1` `z-ai/glm-5.3-flash`** (`$0.15/$0.03`, `1.0×` cw) | `$3.3631` | `$2.0358` | **`-39.47%`** |
| **`10:1` Gemini 2.5 Flash implicit** (`$0.30/$0.03`, `1.0×` cw) | `$3.9380` | `$2.7460` | **`-30.27%`** |
| **`12.5:1` `gpt-6-luna` / Haiku `5m`** (`$0.10/$0.01/$0.125` cw) | `$1.3127` | `$0.9429` | **`-28.17%`** |
| **`20:1` Sonnet `1h` / Dec 1 OR** (`$3.00/$0.30/$6.00` cw) | `$39.3799` | `$30.7711` | **`-21.86%`** |
| **`40:1` Claude Code CLI `1h`** (`$4.00/$0.10`) | `$24.6249` | `$23.3576` | **`-5.15%`** |

**Interpretation before live spend:** Even on an ideal `~128k`-peak read-heavy session with `0` extra turns, a `40:1` cache-write ratio leaves only `-5.15%` theoretical margin (immediately erased by any page-in calls or output variance), whereas `1:1` through `10:1` (`vLLM`, DeepSeek, GLM-5.3-Flash, Gemini) show `-30%` to `-49%` structural input headroom. Running Layer 2 (`--live`) directly measures how often the model actually pages back the `60%` evicted answer sessions and whether recall accuracy holds.

---

## 4. Ready-to-Run Live Commands (For Approval)

### A. LongMemEval Layer 2 Coupled Recall A/B (`30` Stratified Questions)
Measures McNemar recall accuracy, `page_in_rate`, extra turns, `input_only_usd`, and `total_usd` with `temperature=0`:
```bash
set -a; [ -f ~/.hermes/.env ] && . ~/.hermes/.env; set +a
TOOLRECALL_SHIM_DISABLE=1 NO_PROXY=127.0.0.1,localhost \
  /home/hermes/toolrecall/.venv/bin/python bench/eval_longmemeval_ws.py \
  --data /home/hermes/bench-data/longmemeval/longmemeval_s_cleaned.json \
  --limit 30 --seed 42 --model z-ai/glm-5.3-flash \
  --live --confirm-spend --max-spend-usd 2.50 \
  --out-dir /home/hermes/bench-data/longmemeval-live-glm-30
```
*(Estimated spend: `~$0.60–$1.20` on `z-ai/glm-5.3-flash`; similarly `~$0.40–$0.90` on `openai/gpt-6-luna`.)*

### B. Commit0 4-Repo Layer 3 Build + Layer 2 Coupled Checkpoint Fork (`Working Set Only`)
1. Run shared prefix milestones (`1..6`, e.g., `tinydb` before Wave 1) and save checkpoint:
```bash
set -a; [ -f ~/.hermes/.env ] && . ~/.hermes/.env; set +a
/home/hermes/toolrecall/.venv/bin/python bench/ab_commit0_crossover.py \
  --agents hermes --arms baseline --repos tinydb,simpy,pyjwt,marshmallow \
  --working-set-only --hermes-model z-ai/glm-5.3-flash \
  --stop-after-milestone 6 --save-checkpoint /home/hermes/bench-data/commit0-ckpt-m6 \
  --live --confirm-spend --max-spend-usd 1.50 \
  --out-dir /home/hermes/bench-data/commit0-4repo-ckpt-init
```
2. Fork `baseline` vs `toolrecall` (Working Set ON) from the identical `state.db` + `repos/` checkpoint for milestones `7..22`:
```bash
set -a; [ -f ~/.hermes/.env ] && . ~/.hermes/.env; set +a
/home/hermes/toolrecall/.venv/bin/python bench/ab_commit0_crossover.py \
  --agents hermes --arms baseline,toolrecall --repos tinydb,simpy,pyjwt,marshmallow \
  --working-set-only --hermes-model z-ai/glm-5.3-flash \
  --resume-checkpoint /home/hermes/bench-data/commit0-ckpt-m6 --start-from-milestone 7 \
  --live --confirm-spend --max-spend-usd 4.00 \
  --out-dir /home/hermes/bench-data/commit0-4repo-forked
```
*(Estimated total live spend across Commit0 4-repo `tinydb + simpy + pyjwt + marshmallow` on `z-ai/glm-5.3-flash`: `~$1.50–$3.50`.)*

---

## 5. Testing on a Local Model (Windows `qwen4.0` via `llama.cpp` / `Ollama` / `vLLM` / `LM Studio`)

Local `qwen4.0` on Windows is ToolRecall's strongest theoretical regime (`1:1` input or limited KV-cache slots, where smaller prompts directly cut prefill latency and VRAM pressure). ToolRecall's forward proxy automatically speaks **plaintext HTTP** for loopback targets (`127.0.0.1:<port>` or `localhost:<port>`) when allowlisted via `TOOLRECALL_FORWARD_EXTRA_HOSTS`:

### Option A: Reverse SSH Tunnel from Windows GPU to This Linux VM (Easiest — Reuses Existing Bench Suites)
1. **On Windows**, start your OpenAI-compatible `qwen4.0` server on port `8080` (e.g., `llama-server -m qwen4.0.gguf --port 8080 -c 131072`, or Ollama on `11434` / LM Studio on `1234`), then forward it to this VM:
   ```powershell
   ssh -N -R 8080:127.0.0.1:8080 <user>@<linux-vm-host>
   ```
2. **Verify on Linux VM** that `qwen4.0` responds locally:
   ```bash
   curl -s http://127.0.0.1:8080/v1/models
   ```
3. **Run ToolRecall Forward Proxy pointing at `127.0.0.1:8080`** (with `working_set = true`, `evict_tool_inputs = false`):
   ```bash
   export TOOLRECALL_FORWARD_EXTRA_HOSTS="127.0.0.1:8080,localhost:8080"
   ```
   When your client or Hermes sends requests to ToolRecall (`http://127.0.0.1:8569/v1`) with header `X-Target-Host: 127.0.0.1:8080`, ToolRecall forwards over HTTP to your Windows `qwen4.0` server and logs exact prompt tokens, wall latency, and eviction waves in `proxy_usage.csv` (`$0` API spend).
4. **What to measure:**
   - **Token & Wave metrics:** `prompt_tokens`, `max_prompt_tokens`, `ws_eviction_waves`, `ws_page_ins`.
   - **Real local benefit:** **Prefill / wall-clock latency (`solve_wall_s` and per-turn `s/call`)** and **whether `baseline` OOMs / overflows KV cache at `64k–128k` while `working_set` stays flat**.

### Option B: Run Directly on Windows
Install `toolrecall` on Windows, start `toolrecall daemon start` with:
```toml
[forward_proxy]
working_set = true
extra_hosts = ["127.0.0.1:8080", "localhost:8080"]
```
and point your agent/SDK to `OPENAI_BASE_URL=http://127.0.0.1:8569/v1` with `X-Target-Host: 127.0.0.1:8080`. Note: if `llama-server` / `vLLM` uses single-slot KV prefix caching (`--cache-reuse`), watch per-turn `prompt_eval_ms` on Wave turns vs post-wave turns.
