# Preregistration: Fork-from-Checkpoint Working Set Pilot (`2026-12-18-fork-ws-pilot`)

- **Date:** 2026-12-18
- **Model (pinned):** `deepseek/deepseek-v4.1-flash-1214` (OpenRouter, `temperature=0`, `top_p=1`)
- **Dataset:** Pure-Python tasks from `~/bench-data/deep-swe` (`n = 8` paired tasks, alternating `AB / BA` order)
- **Mechanism:** ToolRecall Working Set isolated (`X-ToolRecall-No-Cache: 1` and `X-ToolRecall-No-Dedup: 1` on both arms; `X-ToolRecall-No-Working-Set: 1` on Arm A only; active policy `trigger_tokens` resolved dynamically)
- **Spend cap:** `--max-spend-usd 3.00`
- **Stopping & Go/No-Go rules for full `n = 20–24` run:**
  - `stub_imitation_count == 0`
  - `reopen_rate < 10%`
  - `0` cross-arm/verifier contamination errors (`verify_benchmark_bundle.py` exits `0`)
  - No early-abort/timeout regression on Arm B vs Arm A
