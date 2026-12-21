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

ToolRecall has **two separate layers** — don't conflate them:

- **LLM token & cost layer (Forward Proxy `:8569` + read stubs):** Cuts what reaches the model via Working Set eviction, input dedup, read stubs/diffs, and API response replay.
- **Local execution layer (Daemon + Shim + MCP Multiplexer):** Speeds up slow/rate-limited tools, pools MCP servers across agents, and enables deterministic fork-tree replay (`toolrecall replay`). **Local caching alone does not cut LLM tokens.**

| Your agent | Best fit | Typical payoff |
|---|---|---|
| **Own message loop** — Hermes, ADK, LangChain, Aider, custom Python | **LLM layer** | −24.6 % ADK DeepSWE (`n=3`); −31 % scripted 450-turn bugfix; ~neutral (`+3.6 %`) on `DeepInfra`-pinned `n=20` |
| **Stateful IDE / CLI** — Claude Code, Cursor, Codex, OpenCode, Cline | **Local layer** | Shared MCP pool, slow-tool cache, policy gate (~0 % tokens on short sessions) |
| **Repeated runs** — CI, evals, fan-out, headless `claude -p` | **Both** | Identical LLM rerun **$0** (−72 % over 4 runs); skips slow tool/MCP re-runs |

Not sure? Run `toolrecall doctor claude` or `toolrecall fit`. Details: [Results](https://github.com/whiskybeer/toolrecall/blob/main/docs/RESULTS.md) · [Agent Compatibility](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_COMPATIBILITY.md).

## Quickstart

`toolrecall setup` writes a default-deny config, installs an autostart
service, starts the daemon and registers the MCP server with the agents it
finds. Then pick one or more access paths:

**1. Forward proxy — any agent that calls an LLM API.** Point it at the proxy:

```bash
export OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1
export ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com      # Anthropic-compatible agents
```

Identical requests replay from the cache and are not billed. Long
OpenAI/OpenRouter sessions get Working Set eviction automatically.
→ [Forward Proxy](https://github.com/whiskybeer/toolrecall/blob/main/docs/FORWARD_PROXY.md)

**2. MCP bridge — any MCP-capable agent.** `setup` registers it; by hand:

```json
{ "mcpServers": { "toolrecall": { "command": "toolrecall", "args": ["mcp"] } } }
```

→ [MCP Multiplexer](https://github.com/whiskybeer/toolrecall/blob/main/docs/MCP_MULTIPLEXER.md)

**3. Python shim — Python agents with their own venv.** Caches repeated reads locally (I/O) and, for agent-tool reads, can emit unchanged-file stubs to keep repeat reads out of the model prompt (opt-in):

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

| Area | What it does | Default | Docs |
|---|---|---|---|
| **Proxy & replay** | *LLM layer:* Caches LLM responses per credential scope (`$0` identical reruns) | on (`:8569`) | [Forward Proxy](https://github.com/whiskybeer/toolrecall/blob/main/docs/FORWARD_PROXY.md) |
| **Context trimming** | *LLM layer:* Working Set eviction, input dedup, Context Tracker, recall/spill | WS on (OpenAI/OR) | [Working Set](https://github.com/whiskybeer/toolrecall/blob/main/docs/WORKING_SET.md) · [Dedup](https://github.com/whiskybeer/toolrecall/blob/main/docs/DEDUP.md) |
| **Tool & MCP cache** | *Local layer:* Caches file reads, allowlisted commands, and MCP results (not LLM tokens) | on | [How It Works](https://github.com/whiskybeer/toolrecall/blob/main/docs/HOW_IT_WORKS.md) |
| **MCP multiplexer** | *Local layer:* One shared MCP server pool across agents and sessions | configure | [MCP Multiplexer](https://github.com/whiskybeer/toolrecall/blob/main/docs/MCP_MULTIPLEXER.md) |
| **Replay & fork tree** | *Local layer:* Records and deterministically replays tool calls in CI/evals | CLI | [Replay Mode](https://github.com/whiskybeer/toolrecall/blob/main/docs/REPLAY_MODE.md) |
| **Security & egress** | Path allowlist, terminal policy, injection checks, secret redaction | on, default-deny | [Security](https://github.com/whiskybeer/toolrecall/blob/main/SECURITY.md) · [Egress](https://github.com/whiskybeer/toolrecall/blob/main/docs/EGRESS_GUARD.md) |
| **Shared state** | Cross-agent cache, attribution, network daemon (HMAC/TLS), knowledge DB, failure ledger | on (net opt-in) | [Agent Tracking](https://github.com/whiskybeer/toolrecall/blob/main/docs/AGENT_TRACKING.md) · [Network](https://github.com/whiskybeer/toolrecall/blob/main/docs/NETWORK_DAEMON.md) |
| **Integrations & telemetry** | Hooks, framework adapters, healthcheck, `status`, `trend`, `fit`, `top` | opt-in / CLI | [Adapters](https://github.com/whiskybeer/toolrecall/blob/main/toolrecall/adapters/README.md) · [Observability](https://github.com/whiskybeer/toolrecall/blob/main/docs/OBSERVABILITY.md) |

## Results at a glance

**LLM prompt & billing impact only** (local I/O hits are reported separately in CLI/JSON). Negative = cheaper. Full CIs, caveats, and raw methodology: [Results](https://github.com/whiskybeer/toolrecall/blob/main/docs/RESULTS.md) · [Benchmarks](https://github.com/whiskybeer/toolrecall/blob/main/docs/BENCHMARK.md).

| Workload | Result |
|---|---|
| Headless Claude Code reruns (5 SWE-bench Lite tasks) | **$0** rerun; **−45 % / −72 %** after 2 / 4 runs |
| Hermes + Working Set (`DeepInfra`-pinned, `n=20`, `--no-dedup`) | **+3.6 %** median billed (n.s.), **−6.1 %** peak prompt |
| Google ADK + Working Set (4 DeepSWE tasks, `n=3`) | **−24.6 %** billed, **−37 %** prompt tokens |
| Hermes + Context Tracker (scripted 450-turn bugfix) | **−31 %** billed, **−46 %** prompt tokens |
| Input dedup (8-turn SWE-bench Lite script) | **−30 %** billed, **−32.3 %** prompt tokens |
| Claude Code + Working Set (opt-in, 40 issues, `n=1`) | **−30.1 %** peak context, **+4.5 %** CLI cost |
| Interactive Claude Code / Cursor / Codex (short sessions) | **~0 %** LLM tokens |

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
toolrecall fit          Does ToolRecall pay off on your live proxy traffic?
toolrecall trend        Daily hit rate and the path classes that miss
toolrecall top          Live dashboard
toolrecall doctor       Diagnose an agent's integration (claude, antigravity, …)
toolrecall security-audit  Read-only posture check against a 9-risk agent checklist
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
