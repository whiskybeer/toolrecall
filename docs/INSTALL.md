# Installation

ToolRecall is one Python package (3.11+, standard library only) that runs one
local daemon. This page covers installing it, wiring agents to it, and
removing it again.

## Install and set up

```bash
pipx install toolrecall && toolrecall setup
# or
uv tool install toolrecall && toolrecall setup
```

`toolrecall setup` does, in order:

1. Writes `~/.config/toolrecall/toolrecall.toml` with default-deny security
   (no readable paths, no terminal) unless the file already exists.
2. Installs an autostart service: a systemd user unit
   (`toolrecall-daemon.service`) on Linux, a LaunchAgent under
   `~/Library/LaunchAgents` on macOS. Windows has none; the daemon is started
   on demand.
3. Starts the daemon and verifies it answers.
4. Registers the MCP server with the agents it detects (Claude Code, Cursor,
   Cline, OpenCode, Antigravity) and offers the `.pth` shim for a detected
   Hermes venv.
5. If Hermes is installed, offers to route its LLM traffic through the forward
   proxy (`--yes` accepts; undo with `toolrecall proxy detach`).

**PATH:** `pipx` installs the command into `~/.local/bin/`, `uv tool install`
into `~/.local/share/uv/tools/` with a link in `~/.local/bin/`. If
`toolrecall` is not found, add that directory to `PATH`.

**Auto-start:** commands that need the daemon start it when it is not running:
`status`, `stats`, `invalidate`, `reset-stats`, `serve`, `debug`, `mcp`,
`restart`, `context` and all `index*` commands. `TOOLRECALL_NO_AUTOSTART=1`
turns this off. Without a service manager the fallback is `os.fork()` (Linux,
macOS, Docker), then a detached process (Windows).

**Optional storage backends:**

```bash
pip install 'toolrecall[libsql]'        # libSQL local backend
pip install 'toolrecall[libsql-sync]'   # libSQL + Turso Cloud sync
```

See [libSQL](LIBSQL_COMPARISON.md) and `toolrecall turso`.

## Connect your agents

Pick the access path by what your agent is:

| Agent | Path | Setup |
|---|---|---|
| Anything that calls an OpenAI- or Anthropic-compatible API | **Forward proxy** | `OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1` or `ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com` — [Forward Proxy](FORWARD_PROXY.md) |
| MCP-capable agent (Claude Code, Cursor, Cline, Codex CLI, OpenCode, Windsurf) | **MCP bridge** | `toolrecall setup` registers it; manual config below — [Agent Configs](../configs/README.md) |
| Python agent with its own venv (Hermes, Google ADK, LangChain, Aider, custom loops) | **`.pth` shim** — transparent `open()` cache | `toolrecall shim --install --venv <path>` (opt-in) |
| Python code you write | **Python client** | `from toolrecall.client import cached_read` |
| Shell scripts, CI, other languages | **Go client `tr`** | `tr read file.py`, `tr term "hostname"` — [Go Client](../go-client/README.md) |
| A framework | **Adapter** | [ADK](google-adk.md), [LangChain](langchain.md), [LangGraph](langgraph-adapter.md), [more](../toolrecall/adapters/README.md) |
| A quick manual test | **HTTP demo server** | `toolrecall debug` on `:8574` (`/read?path=`, `/term?cmd=`, `/stats`, `/health`) — not for production |

Manual MCP registration:

```json
{
  "mcpServers": {
    "toolrecall": { "command": "toolrecall", "args": ["mcp"] }
  }
}
```

Several agents on one machine share one cache. Give each an identity so the
statistics can tell them apart: `export TOOLRECALL_AGENT_ID=hermes` (see
[Agent Tracking](AGENT_TRACKING.md)).

## The Python shim

The shim is a `tr_shim.pth` file in a venv's `site-packages`. It patches
`open()` in read mode for every Python process of that interpreter, so file
reads are served from the daemon's cache. Subprocesses run natively; writes
pass through.

- **It goes into the venv you name, not the one ToolRecall is installed in.**
  After `pipx install`, plain `toolrecall shim --install` targets the pipx
  venv, which your agent never uses. Name the agent's venv:

  ```bash
  toolrecall shim --install --venv ~/.hermes/hermes-agent/venv
  ```

  The `toolrecall` package must be importable in that venv too.
- **Opt-in:** the commands ask before enabling; `--yes` skips the prompt.
- **Declared runtimes:** list venvs in `[shim].required_venvs` and run
  `toolrecall shim --reconcile --yes`. This survives agent updates that
  recreate the venv.
- **Check it:** `toolrecall shim --status [--all]` prints `probe: pass` only if
  the shim imports from a neutral working directory, and `DRIFT` when the
  venv's shim modules differ from this install.
- **`--install --all` is machine-wide.** It installs into every discovered
  venv, including benchmark venvs whose "no cache" arm then starts hitting the
  cache. It refuses to run non-interactively without `--yes`. Prefer `--venv`
  or `--reconcile`.
- **Remove:** `toolrecall shim --uninstall --venv <path>`.
- **Blast radius:** every Python process in a shimmed venv gets the patched
  `open()`. Don't install it on multi-tenant machines. See
  [SECURITY.md](../SECURITY.md).

## Platforms

| Platform | Transport | Status |
|---|---|---|
| Linux | Unix domain socket | tested in CI |
| macOS | Unix domain socket | should work (POSIX) |
| Windows | TCP `localhost:8568` | experimental |
| Docker | — | [Docker](DOCKER.md) |

Ports used by default: 8568 Windows IPC, 8569 forward proxy, 8570
[network daemon](NETWORK_DAEMON.md), 8571 Warp edge, 8574 debug server (the `bench/` Warp rig uses 8572/8573).

## Update

`toolrecall update --check` reports a newer release; `toolrecall update`
installs it. By default a new release is announced, never installed silently
([Auto-Update](CONFIG_REFERENCE.md#auto-update-update)).

## Uninstall

```bash
toolrecall stop                          # stop the daemon, revert proxy wiring
toolrecall shim --uninstall --all        # remove .pth shims you installed
systemctl --user disable toolrecall-daemon   # Linux
pipx uninstall toolrecall                # or: uv tool uninstall toolrecall
```

Then remove the data and configuration if you no longer want them. This
deletes the cache, statistics and archived Working Set blobs:

```bash
rm -rf ~/.toolrecall ~/.config/toolrecall
```
