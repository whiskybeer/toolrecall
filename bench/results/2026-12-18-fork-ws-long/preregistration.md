# Pre-Registration: Longer-Session Paired Fork-Checkpoint A/B (Working Set Isolated)

- **Date:** 2026-12-18
- **Model (pinned):** `deepseek/deepseek-v4.1-flash-1214` via OpenRouter
- **Mode:** Working Set isolated (`--no-dedup` on both arms; `AB/BA` alternation)
- **Trigger tokens:** resolved dynamically from active `WorkingSetPolicy` (`60,000` for OpenRouter)
- **Target paired tasks (`n`):** 10 (drawn strictly from the 21 preflight-clean Python DeepSWE tasks)
- **Horizon:** `--max-turns 120`, `--timeout-s 1200` (raised from `50` turns / `600s` after the `n=18` run only triggered 6 waves total)
- **Hard spend cap:** `$6.00` (`--max-spend-usd 6.00`)
- **Primary metrics:** Paired median Δ `cost_usd`, `prompt_tokens`, `peak_prompt`, `cache_write`, `turns`, solve rate, plus secondary wave-active breakdown (`eviction_waves > 0`) and early timeout outlier count (`turns <= 2`).
- **Behavioral canaries:** `eviction_waves`, `evicted_messages`, `saved_tokens`, `reopen_rate`, `stub_imitation_count`, `cache_bust_tokens`.
- **Preflight-clean candidate list (in order; `narwhals` excluded due to `hatchling` build failure observed in `task-365`):**
  1. `mobly-grouped-test-barriers`
  2. `gql-incremental-graphql-delivery`
  3. `kombu-single-active-consumer-priority`
  4. `bandit-interprocedural-taint-checks`
  5. `bandit-incremental-cache-control`
  6. `cattrs-partial-structuring-recovery`
  7. `python-statemachine-state-data-scoping`
  8. `skrub-duration-encoding`
  9. `sqlfmt-create-table-ddl-formatting`
  10. `sqlite-utils-safe-import-checkpoints`
  11. `vulture-persistent-analysis-cache`
  12. `adaptix-name-mapping-aliases`
