# Preregistration: Fork-from-Checkpoint Working Set Full Benchmark (`2026-12-18-fork-ws-full`)

- **Date:** 2026-12-18
- **Model (pinned):** `deepseek/deepseek-v4.1-flash-1214` (OpenRouter, `temperature=0`, `top_p=1`)
- **Dataset:** Pure-Python tasks from `~/bench-data/deep-swe` (`n = 20` paired tasks, alternating `AB / BA` order, dynamic `trigger_tokens` resolved from active `WorkingSetPolicy`)
- **Mechanism:** ToolRecall Working Set isolated (`X-ToolRecall-No-Cache: 1` and `X-ToolRecall-No-Dedup: 1` on both arms; `X-ToolRecall-No-Working-Set: 1` on Arm A only)
- **Spend cap:** `--max-spend-usd 10.00` (pilot spent `$0.6516`, remaining OpenRouter budget `~$17.35`)
- **Statistical protocol:** Paired bootstrap 95% CI (`B = 10,000`, `seed = 42`), median & IQR, two-sided Wilcoxon signed-rank test, all-tasks & mutually-solved splits, verified by `bench/verify_benchmark_bundle.py`.
