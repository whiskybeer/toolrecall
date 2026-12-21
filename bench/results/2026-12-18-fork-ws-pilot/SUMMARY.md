# Paired A/B Benchmark Summary

- **Tasks (`n_tasks`):** 6 (mutually solved: 1)
- **Solve rate:** Arm A `33.3%` (timeouts=5) vs Arm B `16.7%` (timeouts=3)
- **Total spend:** Arm A `$0.3098` vs Arm B `$0.2437`
- **Cost per solved task:** Arm A `$0.1549` vs Arm B `$0.2437`

## Behavioral Canaries (Arm B)

- `reopen_rate`: 0.00% (0/0)
- `stub_imitation_count`: 0
- `cache_bust_tokens`: 0

## Paired Deltas (All Tasks, B - A)

| Metric | Median Δ | IQR (Q25..Q75) | Rel Median | 95% Boot CI (Rel) | Wilcoxon p |
|---|---:|---:|---:|---:|---:|
| `cost_usd` | -0.0085 | [-0.0225, -0.0007] | -27.8% | [-74.0%, +22.3%] | 0.1562 |
| `prompt_tokens` | -1023705.0000 | [-1662700.0000, -147056.0000] | -35.0% | [-77.1%, +122.4%] | 0.2188 |
| `fresh` | -85.5000 | [-5937.5000, +48769.2500] | +11.6% | [-73.6%, +101.9%] | 1 |
| `cache_read` | -1052288.0000 | [-1675584.0000, -206272.0000] | -36.1% | [-77.1%, +124.7%] | 0.1562 |
| `cache_write` | -85.5000 | [-5937.5000, +48769.2500] | +11.6% | [-73.6%, +101.9%] | 1 |
| `completion` | -5816.5000 | [-23799.5000, +582.0000] | -10.0% | [-85.9%, +15.8%] | 0.2188 |
| `peak_prompt` | -17881.0000 | [-39147.5000, +2007.7500] | -13.0% | [-42.5%, +11.2%] | 0.3125 |
| `turns` | -3.0000 | [-13.5000, +2.2500] | -20.5% | [-72.2%, +94.9%] | 0.4375 |
