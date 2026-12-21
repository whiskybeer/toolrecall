# Paired A/B Benchmark Summary

- **Tasks (`n_tasks`):** 18 (mutually solved: 1)
- **Solve rate:** Arm A `5.6%` (timeouts=2) vs Arm B `5.6%` (timeouts=4)
- **Total spend:** Arm A `$1.0044` vs Arm B `$0.9298`
- **Cost per solved task:** Arm A `$1.0044` vs Arm B `$0.9298`

## Behavioral Canaries (Arm B)

- `reopen_rate`: 0.00% (0/0)
- `stub_imitation_count`: 0
- `cache_bust_tokens`: 0

## Paired Deltas (All Tasks, B - A)

| Metric | Median Δ | IQR (Q25..Q75) | Rel Median | 95% Boot CI (Rel) | Wilcoxon p |
|---|---:|---:|---:|---:|---:|
| `cost_usd` | -0.0001 | [-0.0077, +0.0030] | -1.0% | [-12.4%, +9.1%] | 0.3692 |
| `prompt_tokens` | -232711.0000 | [-1010098.0000, +74229.7500] | -3.6% | [-23.8%, +1.3%] | 0.07368 |
| `fresh` | +4494.5000 | [-3491.2500, +24906.5000] | +7.2% | [-8.1%, +29.6%] | 0.08143 |
| `cache_read` | -244544.0000 | [-1002944.0000, +75136.0000] | -3.9% | [-24.9%, +1.3%] | 0.07368 |
| `cache_write` | +4494.5000 | [-3491.2500, +24906.5000] | +7.2% | [-8.1%, +29.6%] | 0.08143 |
| `completion` | -3148.5000 | [-7424.2500, +8545.7500] | -5.3% | [-18.0%, +14.7%] | 0.4423 |
| `peak_prompt` | -9156.0000 | [-29304.2500, +4567.5000] | -5.8% | [-18.7%, +2.4%] | 0.03849 |
| `turns` | +0.0000 | [+0.0000, +0.0000] | +0.0% | [+0.0%, +0.0%] | 0.625 |
