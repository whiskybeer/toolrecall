# ToolRecall — Deterministic Execution Layer for Agent Tools

**🌐 [toolrecall.dev](https://toolrecall.dev) — documentation, benchmarks, downloads**

AI agents re-send the same file contents every turn, start their own copy of
every MCP server, hit live APIs on every test run, and can read `~/.ssh` if
they decide to. ToolRecall is one local daemon that sits between your agents
and your machine: it caches and replays tool calls and LLM requests, trims
context that no longer needs to be sent, pools MCP servers, and enforces a
filesystem and terminal policy.

Python 3.11+, standard library only, no runtime dependencies.

```bash
pipx install toolrecall && toolrecall setup
```

## Is it for you?

What it does depends on how your agent manages its context:

| Your agent | What ToolRecall does | Typical result |
|---|---|---|
| **Runs its own message loop** — Hermes, Google ADK (via LiteLLM), LangChain / LangGraph, Aider, custom Python loops | Working Set eviction, Context Tracker, input dedup, file and terminal cache | −31 % billed on a 450-turn bugfix workload; −44.5 % on 4 long DeepSWE tasks (n=1) |
| **Keeps its own state** — Claude Code, Cursor, Codex CLI, OpenCode, Cline, Antigravity — used interactively | Shared MCP server pool, security gate, hooks and auditors; opt-in context headroom on marathon sessions | ~0 % tokens on short sessions — the value is not token savings |
| **Runs the same task again** — CI, evals, headless `claude -p` | Forward proxy replays identical LLM calls | identical rerun $0; −72 % cumulative after 4 runs |

Not sure? Run `toolrecall doctor claude`. Every number, with its workload and
sample size: [Results](https://github.com/whiskybeer/toolrecall/blob/main/docs/RESULTS.md). Per-agent details:
[Agent Compatibility](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_COMPATIBILITY.md).

## Quickstart

`toolrecall setup` writes a default-deny config, installs an autostart
service, starts the daemon and registers the MCP server with the agents it
finds. Then pick one or more access paths:

**1. Forward proxy — any agent that calls an LLM API.** Point it at the proxy:

```bash
export OPENAI_BASE_URL=http://localhost:8569/v1
export ANTHROPIC_BASE_URL=http://localhost:8569      # Anthropic-compatible agents
```

Identical requests replay from the cache and are not billed. Long
OpenAI/OpenRouter sessions get Working Set eviction automatically.
→ [Forward Proxy](https://github.com/whiskybeer/toolrecall/blob/main/docs/FORWARD_PROXY.md)

**2. MCP bridge — any MCP-capable agent.** `setup` registers it; by hand:

```json
{ "mcpServers": { "toolrecall": { "command": "toolrecall", "args": ["mcp"] } } }
```

→ [MCP Multiplexer](https://github.com/whiskybeer/toolrecall/blob/main/docs/MCP_MULTIPLEXER.md)

**3. Python shim — Python agents with their own venv.** Caches file reads
transparently, opt-in:

```bash
toolrecall shim --install --venv ~/path/to/agent/venv
```

→ [Installation](https://github.com/whiskybeer/toolrecall/blob/main/docs/INSTALL.md#the-python-shim)

Then allow the paths your agents may read:

```toml
# ~/.config/toolrecall/toolrecall.toml
[mcp]
allowed_paths = ["~/projects"]   # default-deny: an empty list reads nothing
```

## Features

| Feature | What it does | Default | Docs |
|---|---|---|---|
| **Forward proxy & replay** | Caches LLM responses by request; an identical request is answered without calling the provider | on (`:8569`) | [Forward Proxy](https://github.com/whiskybeer/toolrecall/blob/main/docs/FORWARD_PROXY.md) |
| **Working Set eviction** | Replaces old finished tool output in long sessions with pointers to archived copies | on for OpenAI/OpenRouter, opt-in for Anthropic | [Working Set](https://github.com/whiskybeer/toolrecall/blob/main/docs/WORKING_SET.md) |
| **Input dedup** | Sends repeated blocks once; later copies become a short reference | opt-in | [Input Dedup](https://github.com/whiskybeer/toolrecall/blob/main/docs/DEDUP.md) |
| **Context Tracker** | Tells stateless agents which files they only read and can drop from context | MCP tools | [Context Tracker](https://github.com/whiskybeer/toolrecall/blob/main/docs/CONTEXT_TRACKER.md) |
| **Recall tier & spill** | Moves large or one-shot output out of context, restorable on demand | opt-in | [Recall](https://github.com/whiskybeer/toolrecall/blob/main/docs/RECALL_TIER.md) · [Spill](https://github.com/whiskybeer/toolrecall/blob/main/docs/SPILL_OUTPUT.md) |
| **File, terminal & MCP cache** | Serves repeated reads, allowlisted commands and MCP results from cache | on | [How It Works](https://github.com/whiskybeer/toolrecall/blob/main/docs/HOW_IT_WORKS.md) |
| **MCP multiplexer** | One shared pool of MCP servers for all agents and sessions | configure servers | [MCP Multiplexer](https://github.com/whiskybeer/toolrecall/blob/main/docs/MCP_MULTIPLEXER.md) |
| **Security gate** | Path allowlist, terminal policy, sensitive-file blocklist, injection checks | on, default-deny | [Security](https://github.com/whiskybeer/toolrecall/blob/main/SECURITY.md) |
| **Egress guard** | Blocks or redacts API keys and private keys in outgoing prompts and MCP calls | opt-in | [Egress Guard](https://github.com/whiskybeer/toolrecall/blob/main/docs/EGRESS_GUARD.md) |
| **Replay mode & fork tree** | Records sessions and replays them deterministically in CI; branches share a prefix | CLI | [Replay Mode](https://github.com/whiskybeer/toolrecall/blob/main/docs/REPLAY_MODE.md) |
| **Shared cache & attribution** | One cache for all local agents, statistics per agent | on | [Agent Tracking](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_TRACKING.md) |
| **Network daemon** | One warm cache for a team over TCP with HMAC auth and TLS | opt-in | [Network Daemon](https://github.com/whiskybeer/toolrecall/blob/main/docs/NETWORK_DAEMON.md) |
| **Knowledge DB** | Full-text search over skills, memories and docs (`docs_search`) | on | [Knowledge DB](https://github.com/whiskybeer/toolrecall/blob/main/docs/KNOWLEDGE_DB.md) |
| **Failure ledger** | Records recurring tool failures and their fixes across agents | on | [Failure Ledger](https://github.com/whiskybeer/toolrecall/blob/main/docs/FAILURE_LEDGER.md) |
| **Agent hooks** | Claude Code and Antigravity hooks: output compaction, auditors, WAF | opt-in | [Claude Code](https://github.com/whiskybeer/toolrecall/blob/main/docs/CLAUDE_CODE_INTEGRATIONS.md) · [Compaction](https://github.com/whiskybeer/toolrecall/blob/main/docs/COMPACTION_AND_ISOLATION.md) |
| **Framework adapters** | ADK, LangChain, LangGraph, Langfuse, LiteLLM, GEPA, OpenEvolve, herdr, Odysseus, Warp | import | [Adapters](https://github.com/whiskybeer/toolrecall/blob/main/toolrecall/adapters/README.md) |
| **Observability** | Health check, hit rates, daily trend, live dashboard, replay-miss tracing | CLI | [Observability](https://github.com/whiskybeer/toolrecall/blob/main/docs/OBSERVABILITY.md) |

## Results at a glance

Negative = cheaper. "Billed" = from the provider's own usage data. Full
scope and caveats for each line: [Results](https://github.com/whiskybeer/toolrecall/blob/main/docs/RESULTS.md).

| Workload | Result |
|---|---|
| Claude Code headless reruns, 5 SWE-bench Lite tasks | identical rerun **$0**; **−45 % / −72 %** cumulative after 2 / 4 runs |
| Hermes + Working Set, 4 DeepSWE tasks (n=1, baseline had timeouts) | **−44.5 %** billed, **−50.4 %** prompt tokens |
| Google ADK + Working Set, 4 DeepSWE tasks (n=3 per arm) | **−24.6 %** billed, **−37 %** prompt tokens, same pass rate |
| Hermes + Context Tracker, scripted 450-turn bugfix | **−31 %** billed, **−46 %** prompt tokens |
| Input dedup, 8-turn SWE-bench Lite script | **−32.3 %** prompt tokens, **−30 %** billed |
| Claude Code + Working Set (opt-in), 40 issues (n=1) | **−30.1 %** peak context, but **+4.5 %** CLI cost |
| Interactive Claude Code, Cursor, Codex — short sessions | **~0 %** tokens |

All write-ups: [Benchmarks](https://github.com/whiskybeer/toolrecall/blob/main/docs/BENCHMARK.md).

## How it works

```mermaid
flowchart LR
    subgraph Agents
        A1["Claude Code"]
        A2["Cursor"]
        A3["Hermes"]
    end
    subgraph Daemon["ToolRecall daemon"]
        MP["MCP bridge + multiplexer"]
        CA["Cache (LRU + SQLite)"]
        SG["Security gate"]
        FP["Forward proxy :8569"]
    end
    LLM["LLM provider"]
    FS["Files, commands, MCP servers"]

    A1 --> MP
    A2 --> MP
    A3 --> MP
    A1 --> FP
    A3 --> FP
    MP --> SG --> CA
    CA <--> FS
    FP --> CA
    FP <--> LLM
```

One daemon, several ways in — forward proxy, MCP bridge, Python shim, Python
client, Go client `tr` — sharing one cache and one security gate.
[How It Works](https://github.com/whiskybeer/toolrecall/blob/main/docs/HOW_IT_WORKS.md) · [Architecture](https://github.com/whiskybeer/toolrecall/blob/main/docs/ARCHITECTURE.md)

## Everyday commands

```
toolrecall setup        One-time: config, autostart service, daemon, agent integration
toolrecall status       What it did for you in the last 24h (--details: hit rates)
toolrecall trend        Daily hit rate and the path classes that miss
toolrecall top          Live dashboard
toolrecall doctor       Diagnose an agent's integration (claude, antigravity, …)
toolrecall mcp          Start the MCP bridge (what agents launch)
toolrecall shim         Install, check or remove the Python shim
toolrecall replay       Record and replay sessions; fork tree
toolrecall healthcheck  Exit 0 running, 1 down, 2 error — for cron
toolrecall restart      Health-checked restart
toolrecall stop         Stop the daemon and undo proxy wiring
```

All commands: [CLI Reference](https://github.com/whiskybeer/toolrecall/blob/main/docs/CLI.md). Commands that need the daemon
start it when it isn't running.

## Configuration

`~/.config/toolrecall/toolrecall.toml`; every key also has a `TOOLRECALL_*`
environment variable, which wins. The settings most people change:

```toml
[mcp]
allowed_paths = ["~/projects"]     # what agents may read (default-deny)
allow_terminal = false             # let the daemon run allowlisted commands

[mcp_multiplex]
servers = ["time", "sequential-thinking"]   # MCP servers to pool

[forward_proxy]
working_set_anthropic = false      # opt in to Working Set for Claude
dedup = false                      # opt in to input dedup
```

Every key and variable: [Configuration Reference](https://github.com/whiskybeer/toolrecall/blob/main/docs/CONFIG_REFERENCE.md).

## Platforms

Linux (tested in CI) and macOS use a Unix socket; Windows uses TCP on
`localhost:8568` (experimental). Docker: [Docker](https://github.com/whiskybeer/toolrecall/blob/main/docs/DOCKER.md).

## Documentation

- [Documentation index](https://github.com/whiskybeer/toolrecall/blob/main/docs/README.md) — every page, grouped
- [Installation](https://github.com/whiskybeer/toolrecall/blob/main/docs/INSTALL.md) · [Agent Compatibility](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_COMPATIBILITY.md) · [Troubleshooting](https://github.com/whiskybeer/toolrecall/blob/main/docs/TROUBLESHOOTING.md)
- [Results](https://github.com/whiskybeer/toolrecall/blob/main/docs/RESULTS.md) · [Benchmarks](https://github.com/whiskybeer/toolrecall/blob/main/docs/BENCHMARK.md)
- [CLI](https://github.com/whiskybeer/toolrecall/blob/main/docs/CLI.md) · [Configuration](https://github.com/whiskybeer/toolrecall/blob/main/docs/CONFIG_REFERENCE.md) · [Architecture](https://github.com/whiskybeer/toolrecall/blob/main/docs/ARCHITECTURE.md) · [Security](https://github.com/whiskybeer/toolrecall/blob/main/SECURITY.md)
- [Changelog](https://github.com/whiskybeer/toolrecall/blob/main/CHANGELOG.md)

## Contributing

```bash
git clone https://github.com/whiskybeer/toolrecall.git
cd toolrecall
make setup      # dev dependencies
make validate   # lint, types, zero-deps check, unit tests
```

See the [Testing Guide](https://github.com/whiskybeer/toolrecall/blob/main/docs/TESTING.md).

## Uninstall

`toolrecall stop`, remove any shims (`toolrecall shim --uninstall --all`),
then `pipx uninstall toolrecall`. Full steps, including which data
directories to delete: [Installation](https://github.com/whiskybeer/toolrecall/blob/main/docs/INSTALL.md#uninstall).
