# Pre-Registration: Provider-Pinned Significance Benchmark (Working Set Isolated)

- **Status:** Prepared — awaiting provider slug & spend-cap confirmation before launch.
- **Model (pinned):** `deepseek/deepseek-v4.1-flash-1214` via OpenRouter
- **Upstream provider lock:** `--provider DeepInfra` (`deepinfra/fp8`, single fixed endpoint: `$0.098/Mtok` prompt, `$0.00294/Mtok` cache read, `$0.294/Mtok` completion, 1M context; sets `"provider": {"order": ["DeepInfra"], "allow_fallbacks": false}` on every request; enforced by `bench/verify_benchmark_bundle.py`). *Note: `DeepSeek` returned HTTP 404 under this account's OpenRouter routing policy during the probe; `DeepInfra` passed HTTP 200 with no spot/flex pricing tiers.*
- **Telemetry recorded per turn:** `provider`, `system_fingerprint`, `prompt_tokens`, `fresh_tokens`, `cache_read_tokens`, `cache_write_tokens`, `completion_tokens`, `cost_usd`, `cache_status`, `replayed`.
- **Mode:** Working Set isolated (`--no-dedup` on both arms; strict back-to-back `AB/BA` alternation).
- **Trigger tokens:** resolved dynamically from active `WorkingSetPolicy` (`60,000` for OpenRouter).
- **Horizon:** `--max-turns 120`, `--timeout-s 1200`.
- **Target sample size:** `n = 20` paired wave-active runs (primary table: all tasks ITT; secondary table: `eviction_waves >= 2`).
- **Pre-launch smoke check (required):** run `n = 2` (`~$0.10`), verify identical `provider` across all rows and matched `$/Mtok` before launching the full run.
- **Preflight command (actual editable build, no `--dry-run`):**
  ```bash
  PYTHONPATH="$PWD" TMPDIR=/tmp /home/hermes/toolrecall/.venv/bin/python \
    bench/ab_fork_checkpoint.py --preflight-only
  ```
- **Launch command (replace `<PROVIDER>` and `<CAP>`):**
  ```bash
  PYTHONPATH="$PWD" TMPDIR=/tmp TOOLRECALL_SHIM_TAG_SOURCE=never \
    /home/hermes/toolrecall/.venv/bin/python bench/ab_fork_checkpoint.py \
    --live --confirm-spend --provider <PROVIDER> --max-spend-usd <CAP> \
    --tasks 20 --max-turns 120 --timeout-s 1200 \
    --model deepseek/deepseek-v4.1-flash-1214 \
    --out-dir bench/results/2026-12-19-fork-ws-sig \
  && PYTHONPATH="$PWD" /home/hermes/toolrecall/.venv/bin/python \
    bench/verify_benchmark_bundle.py bench/results/2026-12-19-fork-ws-sig
  ```
- **Go/No-Go / Stopping rules:**
  - Halt immediately if `verify_benchmark_bundle.py` flags any `provider` mismatch or secret leak.
  - Primary significance criterion: two-sided Wilcoxon signed-rank `p < 0.05` on paired `prompt_tokens` and `cost_usd` (with `provider` locked).
  - Safety canaries: `stub_imitation_count == 0`, `reopen_rate < 10%`, `cache_bust_tokens == 0`.
