# ToolRecall Documentation

Start with [Installation](INSTALL.md), then the page for the feature you want.
Every published number, with its scope, is in [Results](RESULTS.md).

## Getting started

- [Installation](INSTALL.md) — install, connect agents, the Python shim, platforms, uninstall
- [How It Works](HOW_IT_WORKS.md) — the cache layers and one request, end to end
- [Agent Compatibility](AGENT_COMPATIBILITY.md) — what ToolRecall does for each agent, and what it doesn't
- [Troubleshooting](TROUBLESHOOTING.md) — common problems and fixes

## Saving tokens

- [Forward Proxy](FORWARD_PROXY.md) — cache and replay LLM API calls; providers, routing, usage log
- [Working Set Eviction](WORKING_SET.md) — trim old tool output from long sessions (proxy)
- [Input Dedup](DEDUP.md) — remove repeated blocks before billing (proxy or LiteLLM)
- [Context Tracker](CONTEXT_TRACKER.md) — tell stateless agents which file content they can drop
- [Context Stale](CONTEXT_STALE.md) — detect file content that changed after the agent read it
- [Recall Tier](RECALL_TIER.md) — evict non-reproducible output, restore on demand
- [Spill Output](SPILL_OUTPUT.md) — store oversized tool output out of context at write time
- [Output Compaction & Subagent Isolation](COMPACTION_AND_ISOLATION.md) — Claude Code / Antigravity hooks
- [Canonicalization](CANONICALIZATION.md) — make near-identical requests replay
- [Cost Savings](COST_SAVINGS.md) — why the savings stack on top of provider prompt caching

## Caching, tools and replay

- [MCP Multiplexer](MCP_MULTIPLEXER.md) — one shared pool of MCP servers; gateway mode
- [MCP Cache Policy](MCP_CACHE_POLICY.md) — when a cached MCP result may be served
- [Replay Mode](REPLAY_MODE.md) — record and replay agent sessions; fork tree
- [Tree Search](TREE_SEARCH.md) — searching over agent executions (GEPA)
- [Knowledge DB](KNOWLEDGE_DB.md) — FTS5 search over skills, memories and docs (`docs_search`)
- [Remote Doc Sources](REMOTE_SOURCES.md) — opt-in web documentation for the knowledge DB
- [Failure Ledger](FAILURE_LEDGER.md) — recurring tool failures and their fixes, across agents
- [Normalizer](NORMALIZER.md) — cache-key normalisation
- [Resilience](RESILIENCE.md) — request coalescing, retry, circuit breaker

## Security and operations

- [Security](../SECURITY.md) — policy gate, trust boundaries, threat models
- [Egress Guard](EGRESS_GUARD.md) — stop credentials leaving in prompts or MCP calls
- [Shared Network Daemon](NETWORK_DAEMON.md) — one cache for a team over TCP + TLS
- [Observability](OBSERVABILITY.md) — health, hit rates, trend, dashboard, attribution
- [Agent Tracking](AGENT_TRACKING.md) — per-agent statistics and Turso aggregation
- [Docker](DOCKER.md) — containerised deployment
- [libSQL Backend](LIBSQL_COMPARISON.md) — storage backends and Turso sync

## Agent and framework integrations

- [Claude Code](CLAUDE_CODE_INTEGRATIONS.md) · [Antigravity](antigravity.md) ·
  [Hermes transparent cache](HERMES_TRANSPARENT_CACHE.md) ·
  [AGENTS.md for agents](AGENTS.md)
- [Google ADK](google-adk.md) · [LangChain](langchain.md) ·
  [LangGraph](langgraph-adapter.md) · [Langfuse](langfuse-adapter.md) ·
  [herdr](herdr.md) · [Odysseus](odysseus.md)
- All adapters, including LiteLLM, GEPA, OpenEvolve and Warp:
  [`toolrecall/adapters/README.md`](../toolrecall/adapters/README.md)
- Ready-made MCP configs: [`configs/`](../configs/README.md) ·
  Go client `tr`: [`go-client/`](../go-client/README.md)

## Reference

- [CLI Reference](CLI.md) — every command
- [Configuration Reference](CONFIG_REFERENCE.md) — every config key and environment variable
- [Architecture](ARCHITECTURE.md) — components, data flow, module map
- [Testing Guide](TESTING.md) — test philosophy and layout
- [Appendix](APPENDIX.md) — comparisons, OSI view, ROI, audit notes

## Results and benchmarks

- [Results](RESULTS.md) — every headline number with its scope
- [Claims & Reporting Rules](claims.md) — three-field reporting standard, live-box `1.2–1.6 %` baseline, and withdrawn claims
- [Benchmarks](BENCHMARK.md) — all benchmark write-ups
- [LiteLLM Dedup Benchmark](../bench/litellm_dedup/README.md) · [Bench infrastructure](../bench/README.md)

## Internals (performance notes)

- [Access-log prune](PERF_ACCESS_LOG_PRUNE.md) — hot-path DB work moved off the read path
- [Cache write path](PERF_CACHE_WRITE_PATH.md) — expired-row reclaim and checkpoint off the commit path
