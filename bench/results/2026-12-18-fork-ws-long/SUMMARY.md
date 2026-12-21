# Paired A/B Benchmark Summary

- **Tasks (`n_tasks`):** 10 (mutually solved: 1)
- **Solve rate:** Arm A `10.0%` (timeouts=2) vs Arm B `10.0%` (timeouts=1)
- **Total spend:** Arm A `$0.9577` vs Arm B `$1.4119`
- **Cost per solved task:** Arm A `$0.9577` vs Arm B `$1.4119`

## Behavioral Canaries (Arm B)

- `reopen_rate`: 0.00% (0/273)
- `stub_imitation_count`: 0
- `cache_bust_tokens`: 0

## Paired Deltas (All Tasks, B - A)

| Metric | Median Δ | IQR (Q25..Q75) | Rel Median | 95% Boot CI (Rel) | Wilcoxon p |
|---|---:|---:|---:|---:|---:|
| `cost_usd` | +0.0060 | [-0.0077, +0.0851] | +8.7% | [-21.8%, +71.5%] | 0.2754 |
| `prompt_tokens` | -1269441.5000 | [-7578002.5000, +2564736.2500] | -15.5% | [-42.2%, +35.6%] | 0.625 |
| `fresh` | +56104.5000 | [+13784.0000, +263454.7500] | +27.6% | [-3.8%, +156.4%] | 0.06445 |
| `cache_read` | -1289152.0000 | [-7680576.0000, +2347232.0000] | -16.2% | [-43.2%, +36.0%] | 0.625 |
| `cache_write` | +56104.5000 | [+13784.0000, +263454.7500] | +27.6% | [-3.8%, +156.4%] | 0.06445 |
| `completion` | -2203.5000 | [-18959.0000, +21965.0000] | -2.8% | [-26.3%, +41.3%] | 0.9219 |
| `peak_prompt` | -22751.0000 | [-53753.7500, +6934.7500] | -12.5% | [-23.3%, +12.2%] | 0.375 |
| `turns` | +9.5000 | [+0.0000, +20.0000] | +10.5% | [-7.3%, +37.2%] | 0.1562 |
