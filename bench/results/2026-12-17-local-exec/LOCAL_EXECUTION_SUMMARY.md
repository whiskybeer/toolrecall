# $0 Local Execution Layer Benchmark Summary

> **Scope Note:** Strictly $0 local execution metrics (wall-clock latency, subprocess/HTTP avoidance, `/proc` RSS & FD pooling). Zero LLM-token or billing claims.

## Benchmark A — Slow-Tool Multi-Agent Fan-Out

| Workers (K) | Reps | Wall A (s) | Wall B (s) | p50 A / B (ms) | p95 A / B (ms) | Live Calls A -> B | Hit Rate B |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 3 | 5.694 | 0.492 | 5657.4 / 488.8 | 5930.8 / 506.4 | 3 -> 3 | 0.0% |
| 4 | 3 | 7.188 | 0.654 | 223.2 / 6.4 | 7972.6 / 689.2 | 12 -> 3 | 75.0% |
| 8 | 3 | 5.340 | 0.562 | 181.0 / 8.2 | 5387.4 / 498.5 | 24 -> 3 | 87.5% |

## Benchmark B — MCP Multiplexer Process & Memory Pooling

| Sessions (N) | Procs (Unpooled -> Pooled) | VmRSS MB (Unpooled -> Pooled) | FDs (Unpooled -> Pooled) | Attach ms (A -> B) |
|---:|---:|---:|---:|---:|
| 1 | 2 -> 2 | 40.5 -> 56.6 | 10 -> 24 | 705.2 -> 719.8 |
| 4 | 8 -> 2 | 162.4 -> 59.4 | 40 -> 26 | 2752.2 -> 1806.4 |
| 8 | 16 -> 2 | 325.2 -> 56.2 | 80 -> 25 | 6034.3 -> 1276.6 |
| 12 | 24 -> 2 | 488.1 -> 56.2 | 120 -> 25 | 10214.4 -> 1348.7 |
