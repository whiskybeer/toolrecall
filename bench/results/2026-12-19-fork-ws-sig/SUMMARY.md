# Paired A/B Benchmark Summary

- **Tasks (`n_tasks`):** 20 (mutually solved: 1)
- **Solve rate:** Arm A `10.0%` (timeouts=11) vs Arm B `5.0%` (timeouts=14)
- **Total spend:** Arm A `$1.1020` vs Arm B `$1.1607`
- **Cost per solved task:** Arm A `$0.5510` vs Arm B `$1.1607`

## Behavioral Canaries (Arm B)

- `reopen_rate`: 0.00% (0/112)
- `stub_imitation_count`: 0
- `cache_bust_tokens`: 0

## Paired Deltas (All Tasks, B - A)

| Metric | Median Δ | IQR (Q25..Q75) | Rel Median | 95% Boot CI (Rel) | Wilcoxon p |
|---|---:|---:|---:|---:|---:|
| `cost_usd` | +0.0025 | [-0.0043, +0.0127] | +3.6% | [-6.7%, +17.7%] | 0.2774 |
| `prompt_tokens` | -6517.0000 | [-1050581.2500, +846461.0000] | -0.0% | [-9.5%, +7.8%] | 0.9854 |
| `fresh` | +1897.0000 | [-8138.0000, +71150.2500] | +7.8% | [-18.4%, +115.6%] | 0.1893 |
| `cache_read` | -104704.0000 | [-1042400.0000, +791648.0000] | -0.7% | [-9.4%, +7.0%] | 0.8983 |
| `cache_write` | +1897.0000 | [-8138.0000, +71150.2500] | +7.8% | [-18.4%, +115.6%] | 0.1893 |
| `completion` | +475.0000 | [-5637.7500, +9040.5000] | +0.6% | [-7.2%, +7.0%] | 0.8695 |
| `peak_prompt` | -9894.5000 | [-17674.0000, +2135.5000] | -6.1% | [-10.9%, +0.7%] | 0.08255 |
| `turns` | +0.0000 | [-6.7500, +10.7500] | +0.0% | [-8.4%, +10.3%] | 0.5723 |
