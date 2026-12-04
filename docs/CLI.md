# CLI Reference — `toolrecall/cli/`

The CLI entry point (`toolrecall`) dispatches commands via `toolrecall/cli/__init__.py` (`main()`).
The `cmd_*` functions live in the `toolrecall/cli/` package — `setup.py`, `daemon.py`,
`stats.py`, `docs.py`, `shim.py`, `doctor.py` — plus `replay_cli.py` and `turso_cli.py`.  
Each subcommand is a standalone function — the dispatch table maps `sys.argv[1]` to the function.

## Architecture

```
toolrecall <command> [subcommand] [options]
```

The dispatcher in `cli/__init__.py` maps the first argument to a `cmd_*` function:

| Call | Function | File |
|------|----------|------|
| `toolrecall setup` | `cmd_setup()` | `toolrecall/cli/setup.py` |
| `toolrecall restart` | `cmd_restart()` | `toolrecall/cli/daemon.py` |
| `toolrecall stop` | `cmd_stop()` | `toolrecall/cli/daemon.py` |
| `toolrecall init` | `cmd_init()` | `toolrecall/cli/setup.py` |
| `toolrecall status` | `cmd_status()` | `toolrecall/cli/stats.py` |
| `toolrecall stats` | `cmd_stats()` | `toolrecall/cli/stats.py` |
| `toolrecall trend` | `cmd_trend()` | `toolrecall/cli/stats.py` |
| `toolrecall fit` | `cmd_fit()` | `toolrecall/cli/fit.py` |
| `toolrecall invalidate` | `cmd_invalidate()` | `toolrecall/cli/stats.py` |
| `toolrecall reset-stats` | `cmd_reset_stats()` | `toolrecall/cli/stats.py` |
| `toolrecall dedup-stats` | `cmd_dedup_stats()` | `toolrecall/cli/stats.py` |
| `toolrecall index` | `cmd_index()` | `toolrecall/cli/docs.py` |
| `toolrecall index-compact` | `cmd_index_compact()` | `toolrecall/cli/docs.py` |
| `toolrecall index-memory` | `cmd_index_memory()` | `toolrecall/cli/docs.py` |
| `toolrecall index-dir` | `cmd_index_dir()` | `toolrecall/cli/docs.py` |
| `toolrecall config-set` | `cmd_config_set()` | `toolrecall/cli/daemon.py` |
| `toolrecall daemon` | `cmd_daemon()` | `toolrecall/cli/daemon.py` |
| `toolrecall serve` | `cmd_serve()` | `toolrecall/cli/daemon.py` |
| `toolrecall debug` | `cmd_debug()` | `toolrecall/cli/daemon.py` |
| `toolrecall mcp` | `cmd_mcp()` → dispatches subcommands | `toolrecall/cli/daemon.py` |
| `toolrecall mcp list` | `cmd_mcp_list()` | `toolrecall/cli/daemon.py` |
| `toolrecall shim` | `cmd_shim()` | `toolrecall/cli/shim.py` |
| `toolrecall nginx` | `cmd_nginx()` | `toolrecall/cli/daemon.py` |
| `toolrecall replay` | `cmd_replay()` → dispatches subcommands | `toolrecall/replay_cli.py` |
| `toolrecall turso` | `cmd_turso()` → dispatches subcommands | `toolrecall/turso_cli.py` |
| `toolrecall agent` | `cmd_agent()` → dispatches subcommands | `toolrecall/cli/stats.py` |
| `toolrecall context` | `cmd_context()` → dispatches subcommands | `toolrecall/cli/stats.py` |
| `toolrecall logs` | `cmd_logs()` | `toolrecall/cli/daemon.py` |
| `toolrecall update` | `cmd_update()` | `toolrecall/cli/doctor.py` |
| `toolrecall top` | `cmd_top()` → `toolrecall/extras/tui_top.py` | `toolrecall/cli/daemon.py` |
| `toolrecall proxy` | `cmd_proxy()` → dispatches subcommands | `toolrecall/cli/daemon.py` |
| `toolrecall healthcheck` | `cmd_healthcheck()` | `toolrecall/cli/daemon.py` |
| `toolrecall hook` | `cmd_hook()` → Claude Code or Antigravity adapter | `toolrecall/cli/doctor.py` |
| `toolrecall audit` | `cmd_audit()` → Claude Code or Antigravity transcript auditor | `toolrecall/cli/doctor.py` |
| `toolrecall doctor` | `cmd_doctor()` → `_diagnose_claude_code()` / `_diagnose_antigravity()` | `toolrecall/cli/doctor.py` |
| `toolrecall index-antigravity` | `cmd_index_antigravity()` → `docs.index_antigravity()` | `toolrecall/cli/docs.py` |
| `toolrecall keytrace` | `cmd_keytrace()` → `toolrecall/keytrace.py` | `toolrecall/cli/doctor.py` |
| `toolrecall index-claude` | `cmd_index_claude()` → `docs.index_claude_code()` | `toolrecall/cli/docs.py` |
| `toolrecall index-remote` | `cmd_index_remote()` → `toolrecall/docs_sources.py` | `toolrecall/cli/docs.py` |
| `toolrecall docs-rejects` | `cmd_docs_rejects()` → `toolrecall/docs_sources.py` | `toolrecall/cli/docs.py` |
| `toolrecall tool-usage` | `cmd_tool_usage()` | `toolrecall/cli/stats.py` |
| `toolrecall failures` | `cmd_failures()` → dispatches subcommands | `toolrecall/cli/stats.py` |

Each function imports its dependencies lazily — running `toolrecall status` does not load `daemon.py` or the `proxy/` package.

Most commands accept `--help` / `-h` for per-command usage and options
(`toolrecall trend --help`, `toolrecall mcp --help`, `toolrecall update --help`,
`toolrecall shim` with unknown flags, ...). `toolrecall --help` lists all commands.

## Subcommands

### `toolrecall init`

- **File:** `cli/setup.py : cmd_init()`
- **Purpose:** Interactive first-time setup. Creates `~/.config/toolrecall/toolrecall.toml` and `~/.config/toolrecall/.env` (mode 600).
- **Security:** Shows a default-deny path banner, asks the user which directories the agent may read.
- **Idempotent:** Does not overwrite existing config files.

### `toolrecall status`

- **File:** `cli/stats.py : cmd_status()`
- **Purpose:** Plain-language answer to "what did ToolRecall do for me in the
  last 24h?". Same lines as the `top` saved view — both come from
  `toolrecall/telemetry/summary.py : summary_lines()`.
- **Output:** daemon health (with the start command when it is down), then one
  block **per agent** (Claude Code, Hermes, Antigravity, Codex, …, whatever
  talks to ToolRecall), built by `telemetry/agent_activity.py : collect()`:
  - for each provider the agent used: requests, sessions, the provider-reported
    cost ("no cost reported" when the provider reports none — a subscription and
    an API key look the same here), and replays answered from the API cache;
  - tokens removed from its prompts, measured as the drop in the provider's own
    prompt count either side of a clean-up (Anthropic and OpenAI-format
    providers, incl. OpenRouter; "not measurable for this provider" otherwise),
    the deepest prompt with and without ToolRecall, and that removal at API list
    prices where a price is known;
  - tool reads (file/terminal/MCP/skill) answered from cache, **since the last
    stats reset** — also for agents with no proxy traffic.

  **Only active agents are listed** — those with proxy requests, or tool reads
  whose counters changed, in the last 24h. Idle agents drop out by themselves and
  return when they work again; nothing to configure. Cumulative read counters are
  shown only for agents that read recently.

  Agents are grouped by product: `antigravity:swarm_worker` → `antigravity`,
  `hermes-agent` → `hermes`; traffic with no agent id is `unattributed`.
  **Measured numbers only** — nothing from the chars/4 estimator; those stay in
  `toolrecall stats` (JSON).
- **Flags:**
  - `--period day|week|month|total` (default `day`): the window. `day` is the
    last 24h, `week` 7 days, `month` 30 days, `total` every record still in the
    usage log (the heading then says "since <date of the first record>").
    Shortcuts `--day --week --month --total`; aliases `weekly`, `monthly`, `all`.
    "Active" is judged inside the chosen window, so a week lists every agent that
    worked at any point that week.
  - `--details` adds per-cache and per-agent hit/miss counters, the access-log
    window and recent accesses (repeats collapsed).
  - Tool-read counters are cumulative since the last stats reset and cannot be
    windowed, so they are labelled `[since stats reset]` in every period.

### `toolrecall stats`

- **File:** `cli/stats.py : cmd_stats()`
- **Purpose:** Full counters as JSON (the raw data behind `status`, including estimates).
- **Flags:**
  - `--by-agent`: Print human-readable per-agent breakdown from `agent_cache_stats`.
  - `--agent-id <id>`: Filter per-agent breakdown to a specific agent identity.
- **Extra top-level keys:** `context_flow` (armed/checkpoint/banked state),
  `shim_timeouts` (`{"total", "last_24h", "last"}`) — shim reads served from disk because
  the daemon missed the short read-path budget (counted client-side in
  `~/.toolrecall/shim_timeouts.jsonl`), `prefix_busts` (`{"total_bust_tokens",
  "window_bust_tokens", "bust_events"}`), and `non_replayable` (`{"total_rows",
  "llm_passthrough_rows", "replayable_rows", "billed_prompt_tokens",
  "cached_at_discount_tokens"}`).

### `toolrecall agent`

- **File:** `cli/stats.py : cmd_agent()`
- **Purpose:** Manage per-agent cache statistics (see `docs/AGENT_TRACKING.md`).
- **Subcommands:**
  - `toolrecall agent ls [--json]`: List all known agents with hit/miss and token counts.
    `--json` prints a JSON array (one object per agent; `[]` when nothing is recorded).
  - `toolrecall agent show <id> [--json]`: Detailed breakdown per category for an agent.
    `--json` prints one object `{agent_id, categories, totals}`; an unknown agent yields
    empty `categories` and zero `totals`.
  - `toolrecall agent prune <id>`: Delete stats rows for an agent (preserves cached content).

### `toolrecall trend`

- **File:** `cli/stats.py : cmd_trend()`, aggregation in `toolrecall/trend.py`
- **Purpose:** Daily hit-rate trend + worst miss-heavy path classes, computed at query time from the `access_log` rolling window (`[cache] access_log_keep`, default 50k rows) plus the durable `access_log_banked` rollup (day/category/path counts that the prune and `reset-stats` move aside instead of deleting). Lets users verify how well the cache serves *their* workload over time and identify never-cacheable classes (rewritten-on-every-access files) that cap the headline rate. See README section "Verifying Your Hit Rate".
- **Flags:** `--days N` (default 7), `--json` (machine-readable: `{"trend", "miss_classes", "coverage"}`).
- **No daemon:** opens the cache DB read-only (WAL-safe); works even when the daemon is down. Not in `_DAEMON_REQUIRED`.
- **Stateless:** no background aggregation and no cache — `access_log` (live window) plus `access_log_banked` (durable rollup) are both read directly at query time.

### `toolrecall fit`

- **File:** `cli/fit.py : cmd_fit()`
- **Purpose:** workload-fit audit — answers *"would ToolRecall pay off on THIS traffic?"* from a copy of real traffic instead of from a published percentage. Reads only `proxy_usage.csv` (billed truth) and the access ledger (`access_log`); it never re-prices a request.
- **Tokens:** repeat-read pool (same path within `--window-seconds`, default 300), how many of those tokens were already kept off the wire as stubs, and how many repeats stayed unconverted — with repeat density, distinct files and average repeated-read size.
- **Savings:** two dollar figures at **list price**: *realized* (tokens already stubbed) and *potential* (if every unconverted repeat converted), plus the conversion rate and the declines split by rail (`first_send`, `floor`, `stale:ttl`, `armor`, …). `first_send` is the first read of a file and is never counted as a loss.
- **Provider cache is an overlay, not the verdict:** a separate line shows what the same potential is worth under the deployment's actual prefix-cache share. It is a property of the provider and the plan, not of the workload, so it never decides whether the traffic is a fit. The verdict compares the list-price potential against the list-price cost of that traffic, which is the same basis the benchmark arms use — that makes a fit share and a benchmark number comparable.
- **Flags:** `--proxy-log PATH`, `--cache-db PATH`, `--days N` (default 7), `--window-seconds N` (default 300), `--json`.
- **No daemon:** opens the CSV and the cache DB read-only (WAL-safe); not in `_DAEMON_REQUIRED`.
- **Not a claim:** the output describes one deployment's traffic. Do not quote it as ToolRecall's savings; use it to qualify whether a deployment is a fit at all.

### `toolrecall invalidate`

- **File:** `cli/stats.py : cmd_invalidate()`
- **Purpose:** Clear agent caches (file, terminal, MCP, script) — api_cache (billed LLM responses) is deliberately kept; pass scope="api" to include it. Uses daemon if running, else direct SQLite.

### `toolrecall reset-stats`

- **File:** `cli/stats.py : cmd_reset_stats()`
- **Purpose:** Reset the statistics *window* (hit/miss/token counters and the
  `access_log` trend window). Both are **moved into banked lifetime totals**
  (`cache_stats_banked`, `access_log_banked`) instead of being deleted, so
  `toolrecall stats` keeps its `lifetime_*` values and `toolrecall trend` still
  reaches back past the reset. Cache entries are never touched. Useful for benchmarking.

### `toolrecall dedup-stats`

- **File:** `cli/stats.py : cmd_dedup_stats()`, ledger in `toolrecall/dedup_stats.py`
- **Purpose:** Prints a per-tool breakdown of request-body deduplication savings.
  While the proxy usage log records aggregate `dedup_tokens` per request,
  `dedup-stats` attributes stubbed duplicates to the specific tool that produced
  them (e.g. `skills_list`, `read_file`, `git_status`) via the OpenAI `tool_call_id`
  or `name` field.
- **Flags:**
  - `--by-agent` — split the ledger by calling agent. The table is keyed
    `(tool, agent_id)`, so two agents stubbing the same tool stay separate
    (one daemon can serve several agents at once). Identity precedence is
    `X-ToolRecall-Agent` header → `TOOLRECALL_AGENT_ID` → unattributed.
  - `--agent-id <id>` — only that agent's rows (same output shape as `--by-agent`).
  - `--by-agent` and `--agent-id` are additive: without them the view is
    aggregated across agents, which reconciles with the CSV, and it prints a
    `merged across N agents` line when more than one agent contributed so a
    merged number is never mistaken for an attributable one.
- **Output:** Columns for `tool`, `stubs` (duplicate blocks stubbed), `tokens saved`
  (estimated as `chars // 4` matching `proxy_usage.csv`), `share` percentage,
  `requests` affected, and timestamp of the `last` stub event. The per-agent view
  adds an `agent` column and lists each agent's tools beneath it;
  `(unattributed)` is the `agent_id = ''` bucket (legacy rows and callers that
  declared no identity), never a guess at who was running.
- **Fail-safe:** Reads from the lazy `dedup_by_tool` table. If no duplicate blocks
  have been stubbed yet, explains that dedup only stubs identical blocks (≥800 chars)
  and notes that an empty table is not proof of breakage. A legacy single-key
  table is upgraded in place on first use, with old rows kept as `''`.

### `toolrecall index`

- **File:** `cli/docs.py : cmd_index()`
- **Purpose:** Build/update the FTS5 knowledge database from configured `scan_dirs`.
- **Options:** `--memory` also indexes agent memory stores (MEMORY.md, USER.md);
  `--antigravity` / `--claude` also run `index-antigravity` / `index-claude`;
  `--all` indexes every detected agent; `--no-artifacts` skips Antigravity
  conversation artifacts.

### `toolrecall index-memory`

- **File:** `cli/docs.py : cmd_index_memory()`
- **Purpose:** Index agent persistent memory stores into the knowledge DB separately.
- **Options:** `--source label` sets a custom source label (default: `agent-memory`).

### `toolrecall index-dir`

- **File:** `cli/docs.py : cmd_index_dir()`
- **Purpose:** Index a specific directory (e.g., an Obsidian vault) into the FTS5 knowledge DB for full-text search (`docs_search()`). This is **not** file-cache pre-warming — the daemon's file/terminal cache warms naturally as files are read during normal use.
- **Options:** `--source label` overrides the auto-detected source label (default: basename of the directory).

### `toolrecall index-compact`

- **File:** `cli/docs.py : cmd_index_compact()` → `docs.compact_knowledge_db()`
- **Purpose:** Rebuild the FTS5 index and `VACUUM` the knowledge DB to reclaim
  bloat. Prints the FTS size against the content size before compacting and the
  bytes reclaimed after.
- **Automatic variant:** the index also compacts itself when the FTS index
  exceeds both `[docs].compact_ratio` × content and `[docs].compact_min_fts_mb`
  (see [Configuration Reference](CONFIG_REFERENCE.md)).

### `toolrecall index-remote`

- **File:** `cli/docs.py : cmd_index_remote()` → `docs_sources.sync_all()`
- **Purpose:** Sync opt-in remote documentation sources (`[[sources.remote]]`)
  into the knowledge DB. Nothing is fetched unless a source is configured;
  local content (skills, memories, scanned dirs) is untouched. With no source
  configured it prints a sample `[[sources.remote]]` block.
- **Options:** `--source NAME` (one source), `--force` (ignore
  `ETag`/`Last-Modified` and refetch).
- **Output:** pages indexed / flagged / skipped per run, plus fetch errors.
- **Full reference:** [Remote Sources](REMOTE_SOURCES.md)

### `toolrecall docs-rejects`

- **File:** `cli/docs.py : cmd_docs_rejects()` → `docs_sources.rejection_stats()`
- **Purpose:** Show which remote pages `index-remote` skipped or flagged most
  often, and why.
- **Options:** `--source NAME`, `--top N` (default 20).

### `toolrecall config-set`

- **File:** `cli/daemon.py : cmd_config_set()`
- **Purpose:** Set a config value in `~/.config/toolrecall/toolrecall.toml`.
- **Usage:** `toolrecall config-set <section.key> <value>`
- **Parsing:** Auto-detects booleans, integers, floats, lists (`[...]`), and strings.
- **Note:** Uses the built-in TOML serializer — no external dependencies needed.

### `toolrecall daemon`

- **File:** `cli/daemon.py : cmd_daemon()`
- **Purpose:** Start the cache daemon (background or foreground).
- **Also starts:** MCP bridge (stdin/stdout) and forward proxy (`:8569`).
- **Subcommands:**
  - `toolrecall daemon` — start in background (detached)
  - `toolrecall daemon --foreground` — start in terminal (for debugging)
  - `toolrecall daemon --stop` — stop the running daemon
  - `toolrecall daemon --status` — check daemon status and PID

### `toolrecall serve`

- **File:** `cli/daemon.py : cmd_serve()`
- **Purpose:** Start standalone forward proxy (caches LLM API responses).
- **Also started automatically** with `toolrecall daemon`. Use standalone for custom ports.
- **Options:** `--port PORT` (default: 8569, or `TOOLRECALL_FORWARD_PORT` env var).

### `toolrecall debug`

- **File:** `cli/daemon.py : cmd_debug()`
- **Purpose:** Start minimal debug/demo server on `:8574` (`--port PORT` to change).
  Ports in use by default: 8568 Windows IPC, 8569 forward proxy, 8570 network
  daemon, 8571 Warp edge, 8574 debug server (the Warp bench rig
  in `bench/` uses 8572/8573).
- **Endpoints:**
  - `GET /read?path=X` — cached file read demo
  - `GET /term?cmd=X` — cached terminal demo
  - `GET /stats` — cache statistics
  - `GET /health` — daemon status

### `toolrecall mcp`

- **File:** `cli/daemon.py : cmd_mcp()`
- **Purpose:** MCP Bridge entry point. Dispatches subcommands.
- **Subcommands:**
  - `toolrecall mcp` — start the MCP Bridge (stdio → daemon). Connect any MCP agent by adding `toolrecall mcp` to its MCP config.
  - `toolrecall mcp list` — list all registered MCP servers with their source (builtin/external), command, and args. Also warns if `uvx` is not installed.

### `toolrecall logs`

- **File:** `cli/daemon.py : cmd_logs()`
- **Purpose:** Tail and filter the rotating ToolRecall log
  (`~/.toolrecall/logs/toolrecall.log`; payload-free, redacted).
- **Options:** `--tail N` / `-n N` (default 50), `--level DEBUG|INFO|WARNING|ERROR`
  (minimum level), `--file PATH` (log file override).
- **Path and retention:** `[log] file` / `max_days` (default 7), overridden by
  `TOOLRECALL_LOG_FILE` / `TOOLRECALL_LOG_MAX_DAYS`. `--file` wins over both.

### `toolrecall shim`

- **File:** `cli/shim.py : cmd_shim()`
- **Purpose:** Install/uninstall/inspect the OS-level cache shim (agent-agnostic).
- **What it does:** Installs `tr_shim.pth` into a target venv's site-packages so
  every Python process there auto-imports `toolrecall.shim`. **Opt-in, default
  off** — interactive-install prompts `[y/N]` (default N); use `--yes`/`-y` to
  skip. The "active" confirmation is only printed after a neutral-cwd
  `import toolrecall.shim` probe passes.
- **Agent type → mechanism:**
  - Python agents in their own venv (Hermes, Codex, OpenCode, Cline) → shim.
  - Non-Python agents (Claude Code, Cursor, Windsurf) → MCP bridge (`toolrecall mcp`).
  - See `docs/HERMES_TRANSPARENT_CACHE.md`.
- **Usage:**
  - `toolrecall shim --install` — install into the current Python env (opt-in)
  - `toolrecall shim --install --venv <path>` — install into a specific venv
    (accepts a venv root or its `bin/python`; probe-verified)
  - `toolrecall shim --install --all` — discover every venv and install (opt-in;
    venvs are identified by their root `pyvenv.cfg`, so two environments that
    share one base interpreter are each probed and installed; discovery covers
    live processes and known agent roots, and skips disposable cache/archive
    environments)
  - `toolrecall shim --uninstall [--venv <path>|--all]` — remove the shim
  - `toolrecall shim --status [--venv <path>|--all]` — per-venv: package present,
    `.pth` present, `probe: pass` (verified) or `probe: FAIL`, the
    venv-vs-install version pair, and `shim modules: in sync` / `DRIFT`.
    The install side is the version of the **code the CLI imports**
    (`toolrecall.__version__`); when the distribution metadata disagrees (pipx or
    uv install plus a repo overlay) it is shown as `; metadata X`, so a stale
    dist-info can never masquerade as the running code.
  - **Drift** = that venv's shim modules differ in *content* from the running
    install, so it still runs older shim logic even when the version strings
    agree. `probe: pass` cannot see it — a stale module still imports fine.
    The fingerprint is hashed from disk (`io.FileIO`), so a warm cache cannot
    affect the verdict. A venv with no copy at all prints
    `not installed (nothing to converge)` rather than DRIFT.
    `toolrecall shim --install --venv <path>` converges the venv (from the
    index, or by overlaying the live source tree when this install is a
    checkout). See `docs/TROUBLESHOOTING.md` §19.
  - Unknown flags → usage + non-zero exit (no silent swallow)
- **⚠️  Important when using `pipx` or `uv tool install`:** The shim is installed into the **current Python environment** only. If toolrecall is installed via `pipx` or `uv tool install`, that's an isolated environment — the shim won't activate in your agent's runtime. Use `--venv <path>` to target the right venv, `--all` to sweep every venv, or run `toolrecall setup`.
- **Healthcheck indicator:** `toolrecall stats`/healthcheck shows
  `shim=active|inactive|unknown` (derived from `shim --status --all`; `active`
  requires a venv with **both** `applied: yes` and `probe: pass`, **and** no
  bare venv matching `[shim].required_venvs`). `shim=active` with
  nonzero `file_cache` = caching working; `mcp_cache=0` alongside is expected
  (shim bypasses the MCP bridge). `shim=inactive` → install with `--venv`/`--all`.
  `shim=inactive (required_venv_bare)` names an interpreter you declared as
  required — install into it, then re-run. Without a `required_venvs` list the
  verdict stays aggregate ("a shim works somewhere"), so the one-line report is
  annotated `bare=N` and the notes list the unshimmed interpreters: on a
  multi-interpreter host the agent's own runtime can be bare while the report
  is green.
  `shim=unknown` (reason `probe_timeout`/`probe_error`) means the probe did not
  finish — not evidence that the shim is missing; re-run the status command
  before reinstalling. See `docs/TROUBLESHOOTING.md` §16.

### ⚠️ Machine-wide installs (`--all`)

`toolrecall shim --install --all` is a **mutating, machine-wide** operation. For
every discovered venv it:

1. installs/upgrades the `toolrecall` package into that venv, and
2. writes `site-packages/tr_shim.pth`, which patches `builtins.open` for **every
   future Python process** started from that environment.

Impact to expect:

- **Benchmark / measurement contamination.** A venv swept by `--all` stops being
  a clean "naive" arm: its reads hit ToolRecall's cache. Do not run `--all` on a
  machine that holds evaluation venvs.
- **Stale-content reads** for code that reads changing files during a run.
- The change persists until `toolrecall shim --uninstall --venv <path>` (or
  `--uninstall --all`).

Because of that, `--all` prints the full target list and an impact block, then
requires one explicit confirmation. With non-interactive stdin it **refuses**
(exit 2) unless `--yes` is passed; it never silently skips venv by venv.

Safer options:

- `toolrecall shim --install --venv <path>` — one known environment.
- `toolrecall shim --reconcile [--yes]` — only the venvs declared in
  `[shim].required_venvs` (dry run by default; exit 1 while anything is
  unhealthy). This is the command an update hook should call: idempotent,
  scoped, and it never touches benchmark venvs that are not declared.

### `toolrecall nginx`

- **File:** `cli/daemon.py : cmd_nginx()`
- **Purpose:** Generate an nginx reverse-proxy config for the forward proxy,
  written to `~/.toolrecall/nginx-<site_name>.conf`.
- **Uses:** `[nginx]` `site_name`, `domain`, `ssl`, `ssl_cert`, `ssl_key`
  ([Configuration Reference](CONFIG_REFERENCE.md)); upstream port from
  `TOOLRECALL_FORWARD_PORT` (default 8569). Values that could inject nginx
  directives are refused (exit 1).
- **Exposure:** the forward proxy spends your provider keys. Restrict access
  (the template carries a commented `auth_basic` block) before exposing it.

### `toolrecall setup`

- **File:** `cli/setup.py : cmd_setup()`
- **Purpose:** One-shot installation: creates config, systemd user service,
  OS-level `.pth` shim, and starts the daemon. Detects installed agents
  (Hermes, OpenCode, Antigravity, Claude Code, Cline, Cursor) and wires up the MCP
  bridge automatically (using multiplexer-only profiles for Claude Code and Cursor).
- **Idempotent:** Safe to re-run — skips existing configs.
- **Auto-start:** After setup, every `toolrecall` command auto-starts the
  daemon if it isn't running.

### `toolrecall restart`

- **File:** `cli/daemon.py : cmd_restart()`
- **Purpose:** Health check + clean daemon restart. Verifies config integrity
  before restarting the systemd service.

### `toolrecall stop`

- **File:** `cli/daemon.py : cmd_stop()`
- **Purpose:** Stop the daemon and **revert the forward-proxy base-URL wiring** agents
  were pointed at, so they call their providers directly again.
- **Note:** The forward proxy (`:8569`) is owned by the daemon process and stops with
  it — stopping the daemon automatically takes the proxy down.
- **Revert scope:** Strips only the exact `localhost`/`127.0.0.1:8569` override lines from
  `~/.bashrc`, `~/.profile`, and `~/.hermes/config.yaml` (each touched file is backed up
  with a timestamped sibling). Real-host overrides and unrelated lines are left intact.
- **Restart with:** `toolrecall daemon`

### `toolrecall replay`

- **File:** `replay_cli.py : cmd_replay()` → dispatches subcommands
- **Purpose:** Record/replay mode for deterministic CI testing.
- **Subcommands:**
  - `toolrecall replay record <scenario>` — start recording
  - `toolrecall replay replay <scenario>` — start replaying
  - `toolrecall replay stop` — stop recording/replaying
  - `toolrecall replay status` — show current mode
  - `toolrecall replay list` — list recorded scenarios
  - `toolrecall replay show <scenario>` — show recorded calls
  - `toolrecall replay export <scenario>` — export as JSON
  - `toolrecall replay import <file.json>` — import from JSON
  - `toolrecall replay delete <scenario>` — delete scenario
  - `toolrecall replay forget <run_id | trace_dir>` — evict cached responses created during a run (CI failure recovery)
  - `toolrecall replay tree [<tree_id>]` — list fork trees, or show one tree's nodes
  - `toolrecall replay tree new <name>` — create a fork tree (prints tree_id + root node)
  - `toolrecall replay fork <tree> <node> <name>` — fork a branch from a node
  - `toolrecall replay at <tree> <node>` — show the call chain a node inherits (root first)
- **Full reference:** [Replay Mode](REPLAY_MODE.md)

### `toolrecall turso`

- **File:** `turso_cli.py : cmd_turso()`
- **Purpose:** Turso Cloud sync management.
- **Subcommands:**
  - `toolrecall turso init` — create Turso database + generate token
  - `toolrecall turso enable` — enable background sync
  - `toolrecall turso disable` — disable background sync
  - `toolrecall turso status` — show sync status
- **Full reference:** [libSQL Backend](LIBSQL_COMPARISON.md)

### `toolrecall update`

- **File:** `cli/doctor.py : cmd_update()` → `toolrecall/extras/updater.py`
- **Purpose:** Check the pinned package index (default PyPI) for a newer
  release and apply the upgrade.
- **Options:** `--check` / `-c` (report only, do not apply), `--status` / `-s`
  (show updater state — last check/apply, failures — with no network access).
- **Background check:** a check also runs at CLI entry (interval-gated). By
  default a newer release is only announced, never installed silently; see
  [Auto-Update](CONFIG_REFERENCE.md#auto-update-update) for `auto_apply` and
  `index_url`.

### `toolrecall healthcheck`

- **File:** `cli/daemon.py : cmd_healthcheck()` → `toolrecall/healthcheck.py`
- **Purpose:** One-shot daemon/cache health status for operators and cron
  watchdogs. Reuses ToolRecall's **own** transport/pid/lock paths — no
  hardcoded per-machine config.
- **What it reports:** daemon process count, `daemon.pid` liveness (live,
  non-zombie PID), `daemon-*.lck` lock-file count, UDS socket presence, shim
  state (`active`/`inactive`/`unknown`; `--json` also carries `shim_reason` and
  `shim_probe_s`), and cache hit-rate.
- **Shim probe budget:** 60 s (`TOOLRECALL_SHIM_PROBE_TIMEOUT_S`), because one
  probe spawns an interpreter per venv and measured 3.2–17.1 s on this host. A
  probe that does not finish is reported as `unknown`, never `inactive`: a
  timeout is absence of evidence, and mapping it to `inactive` made the daily
  report tell operators to reinstall a working shim.
- **Shim probe retry:** `TOOLRECALL_SHIM_PROBE_TOTAL_S` (default 75 s) bounds the
  whole verdict, retry included. A probe that produced *nothing* — killed (rc
  `-9`, empty stdout) or crashed (non-zero rc, no parseable venv block) — is
  retried once, because those are cheap and are exactly the load-spike failures
  that made the 2026-11-27 cron report `shim=inactive` for a host whose probe
  passed 5/5 venvs minutes later. Timeouts are not retried: they are the
  expensive failure, and retrying them would double the wait a caller must
  allow. Such failures now report `unknown` with `shim_reason` `probe_empty` /
  `probe_crashed`, so the verdict is never confused with a missing shim.
- **Flags:**
  - `--json` — one JSON object: `{"health": {...}, "warnings": [...]}`, plus
    `"cleanup": {...}` when `--clean-stale` is given.
  - `--clean-stale` — remove a *provably* dead `daemon.pid` and orphaned
    `daemon-*.lck` files before reporting. A PID file is kept while a daemon
    holds the instance lock (running or starting); a lock file is removed only
    when its `flock` can be taken, so a live holder is never touched. See
    [Troubleshooting §13](TROUBLESHOOTING.md) for the crash recovery recipe.
- **Side effects:** none. Helper subprocesses run with
  `TOOLRECALL_NO_AUTOSTART=1`, so a healthcheck never starts the daemon it is
  diagnosing (it used to, which rewrote `daemon.pid` mid-check).
- **Exit codes:**
  - `0` — daemon process present (warnings such as a stale pid or a noisy log
    may still be printed on the `note:` line)
  - `1` — daemon down (no `toolrecall daemon` process)
  - `2` — hard error or unknown flag
- **Cron usage:** `TOOLRECALL_BIN=... toolrecall healthcheck` (cron shells don't
  inherit `~/.local/bin` PATH). The Hermes watchdog wraps this command and adds
  category-level zero-hits interpretation; the core signal lives here.

### `toolrecall context`

- **File:** `cli/stats.py : cmd_context()` → dispatches subcommands
- **Purpose:** Query context tracker state without an MCP agent.
- **Subcommands:**
  - `toolrecall context status` — show checkpoint, dirty/clean/stale counts
  - `toolrecall context stale` — list files that were read then overwritten
    (content in context is provably wrong)
  - Options for `stale`: `--format json|table`, `--quiet` (pipeable paths)
  - Exit codes: 0 = nothing stale, 1 = stale files found, 2 = daemon error
  - `toolrecall context compacted` — record a transcript compaction boundary (bumps epoch and captures metadata manifest)
  - `toolrecall context manifest [--json]` — show metadata-only file manifest captured at the last compaction
  - `toolrecall context cost [--json]` — show wire-verified context cost ranking per tracked file
- **Full reference:** [Context Stale](CONTEXT_STALE.md), [Context Tracker](CONTEXT_TRACKER.md)

### `toolrecall failures`

- **File:** `cli/stats.py : cmd_failures()`, ledger in [FAILURE_LEDGER.md](FAILURE_LEDGER.md)
- **Purpose:** Inspect and annotate normalized cross-agent failure signatures in SQLite (`[cache].failure_ledger`, default `true`).
- **Subcommands:**
  - `toolrecall failures search <query> [--tool X] [--limit N] [--json]`
  - `toolrecall failures stats [--json]`
  - `toolrecall failures resolve <signature_hash> --resolution <text>`

### `toolrecall tool-usage`

- **File:** `cli/stats.py : cmd_tool_usage()` → `cache.tool_usage_counts()`
- **Purpose:** Show which agent-facing ToolRecall tools are actually called,
  and how often: calls, errors and last call per tool.
- **Counted:** knowledge-base tools (`docs_search`, `docs_get_page`, …), the
  MCP surface and `cache_status`. File and shim reads are not counted (a
  different question with far higher volume).
- **Reading it:** an empty table means none of the counted tools ran since the
  counter was added. It does not prove that agents don't use ToolRecall.

### `toolrecall hook`

- **File:** `cli/doctor.py : cmd_hook()` → `adapters/claude_code.py` or `adapters/antigravity_hooks.py`
- **Subcommands:**
  - `toolrecall hook claude [print-config|ci-env]` — Claude Code lifecycle hooks (`settings.json`).
  - `toolrecall hook antigravity [print-config|pre-tool|post-tool|pre-invocation|session-start]` — Antigravity lifecycle hooks (`.agents/hooks.json`):
    - `print-config`: outputs `.agents/hooks.json` configuration block.
    - `pre-tool`: WAF security gate blocking access to sensitive secrets (`.env`, `id_rsa`) and destructive shell commands (`rm -rf /`, `mkfs`).
    - `post-tool`: records tool file writes/reads and detects disk drift after command execution.
    - `pre-invocation`: injects context staleness warnings before next agent turn.
    - `session-start`: resets turn tracking and ephemeral session state.

### `toolrecall audit`

- **File:** `cli/doctor.py : cmd_audit()` → `adapters/claude_code_audit.py` or `adapters/antigravity_audit.py`
- **Usage:**
  - `toolrecall audit claude-code [--days N] [--projects DIR] [--json]` — Token distribution and fixed prompt cost report for Claude Code.
  - `toolrecall audit antigravity [--days N] [--all] [--json]` — Antigravity transcript token auditor. Scans `transcript.jsonl` files across brain directories, reporting turn counts, token distribution (input, cache read, output), heavily executed tools, redundant file reads, and subagent spawns.

### `toolrecall doctor`

- **File:** `cli/doctor.py : cmd_doctor()` → `_diagnose_claude_code()`, `_diagnose_antigravity()`
- **Purpose:** environment and agent compatibility diagnostics.
- **Usage:** `toolrecall doctor [claude|antigravity|all] [--headless|--interactive]`
- **Checks for Antigravity:**
  - Reachability of Antigravity binary (`agy`).
  - MCP registration (`mcp_config.json`) verifying `--multiplexer-only` flag is present (preventing 2.4× cost trap).
  - Lifecycle hooks configuration in `.agents/hooks.json`.
  - FTS5 skills database index status.
  - Daemon socket health.

### `toolrecall security-audit`

- **File:** `cli/security_audit.py : cmd_security_audit()` → `security_audit.py : collect()`
- **Purpose:** read-only posture report scoring this installation against a nine-item agent-risk checklist (prompt injection, excessive permissions, runaway loops, data leakage, tool exploitation, side channels, goal misalignment, cascading failures, weak auditing). Full crosswalk: [SECURITY_AUDIT.md](SECURITY_AUDIT.md).
- **Usage:** `toolrecall security-audit [--json] [--strict] [--db PATH]`
- **Does not:** write anything, invalidate anything, or touch the daemon socket — the database is opened `mode=ro`.
- **Verdicts:** `OK`, `WARN`, `CRITICAL`, `SCOPE-OUT` (risk not addressed by this layer), `NOT-IMPLEMENTED` (known gap with a tracked fix). Severity follows exposure: broad `allowed_paths` + `allow_terminal` behind the local socket is `WARN`; the same gate with `[network] enabled = true` is `CRITICAL`.
- **Exit codes:** `0` no `CRITICAL`; `1` at least one `CRITICAL`; `2` `--strict` and at least one `WARN` (for cron/CI).
- **Per-check evidence:** every verdict prints the config value or row count it is based on, so a finding can be reproduced or disputed. A token is reported as `set` / `none`, never echoed.

### `toolrecall index-antigravity`

- **File:** `cli/docs.py : cmd_index_antigravity()` → `docs.index_antigravity()`
- **Purpose:** Automatically scans and indexes all Antigravity built-in skills, workspace skills (`.agents/skills`), plugin skills (`~/.gemini/config/plugins/**/skills`), and conversation markdown artifacts into the SQLite FTS5 database. Triggered automatically by `toolrecall setup` when Antigravity is detected.
- **Options:** `--no-artifacts` (skip conversation artifacts), `--source <label>` (custom source label). Enables sub-millisecond keyword retrieval through the bridge's `docs_search` tool.

### `toolrecall index-claude`

- **File:** `cli/docs.py : cmd_index_claude()` → `docs.index_claude_code()`
- **Purpose:** Automatically scans and indexes Claude Code user commands (`~/.claude/commands`), skills (`~/.claude/skills`), project instructions (`CLAUDE.md`), and memory into the SQLite FTS5 database. Triggered automatically by `toolrecall setup` when Claude Code is detected.
- **Options:** `--json`. Enables sub-millisecond keyword retrieval through the bridge's `docs_search` tool.

### `toolrecall keytrace`

- **File:** `cli/doctor.py : cmd_keytrace()` → `keytrace.py : main()`
- **Purpose:** explain forward-proxy replay misses. Start the proxy with
  `TOOLRECALL_KEY_TRACE_DIR=<dir>`, run the workload, then `toolrecall keytrace <dir>
  [--json]`: each MISS shows the first field that differs from the closest earlier
  request (or "first request" / "new step" / "identical body seen before").

### `toolrecall proxy`

- **File:** `cli/daemon.py : cmd_proxy()` → `_attach_hermes_to_proxy()` / `_detach_hermes_from_proxy()`
- **Purpose:** Point Hermes' LLM traffic at the ToolRecall forward proxy —
  the billed-savings path (`api_cache` replay + provider usage capture,
  i.e. the MONEY metric tier).
- **Subcommands:**
  - `toolrecall proxy attach` — point `~/.hermes/config.yaml`
    `llm.base_url` → `http://127.0.0.1:8569/v1` (port via
    `TOOLRECALL_FORWARD_PORT`). Updates the line in place, or **inserts** it
    as the section's first key when the LLM section carries none (using that
    section's own child indentation). Creates `config.yaml.toolrecall-bak` on
    first attach. Idempotent (no-op when already proxied).
  - `toolrecall proxy detach` — restore the backup, removing the proxy
    override.
- **Safety gates:**
  - Health check: refuses to attach unless the proxy answers on its port
    (any HTTP response — including upstream 401 — proves it's alive;
    connection errors refuse). Never points an agent at a dead proxy.
  - A config with no `model:`/`llm:` section is refused rather than guessed
    at: attach names the manual `OPENAI_BASE_URL` route instead of writing a
    section shape it cannot verify.
  - Opt-in: `setup` asks interactively (or with `--yes`); non-interactive
    runs without `--yes` skip it. Attaching changes the agent's LLM
    failure mode — must never be silent.
  - Reversible: `detach` restores the pre-attach config byte-exact.
- **Setup integration:** `toolrecall setup` runs this as step 5 when
  Hermes is detected (same gates).
- Note: after attach, restart Hermes to route traffic through the proxy.

### `toolrecall top`

- **File:** `cli/daemon.py : cmd_top()` → `toolrecall/extras/tui_top.py`
- **Purpose:** Interactive TUI dashboard (stdlib `curses`, zero deps).
  Read-only by design: the only write actions are the safe ones (refresh
  a stale file, set a context checkpoint). No invalidate/reset keys.
- **Views** (`1`–`5` or `Tab` to cycle, `q` quit, lone `ESC` quits):
  - `1` **saved** — the same 24h summary as `toolrecall status`
    (`telemetry/summary.py`, measured numbers only), then the context
    tracker: files changed on disk since the agent read them (`Enter`
    refreshes one) and blocked reads.
  - `2` **log** — scrollable access-log tail (`↑`/`↓`, `PgUp`/`PgDn`)
  - `3` **trend** — daily file_cache hit-rate from `access_log` (7-day view
    with bar visual) + worst hit-rate path classes (the plateau diagnostic,
    from `toolrecall/trend.py`; daemon-independent, reads the db directly)
  - `4` **stats** — per-cache IO hits/misses/hit-rate/token accounting
    (latency tier: content reaches the LLM either way — not money)
  - `5` **help** — keybindings + what each summary line means
- **Wrong-user guard:** if the current user has no cache data but another
  user's `~/.toolrecall/cache.db` exists on the box (daemon runs as that
  user), the stats view says so and prints the `sudo -u` escape instead of
  a bare empty table — daemon state is per-user.
- **Actions** (require the daemon): `Enter` on a stale file refreshes it
  (`cache_refresh_file` — invalidate + fresh read, clears staleness);
  `c` sets a new context-tracker checkpoint. A footer toast confirms each.
- **Data source:** daemon UDS when reachable; automatic read-only SQLite
  fallback for stats/log when the daemon is down — works on any machine,
  hosted or not. Context tracker needs the daemon.
- **Usage:** `toolrecall top` (interactive; auto plain-text snapshot when
  stdout is not a tty) · `toolrecall top --once` (single snapshot).
- **Options:** `--interval SECONDS` (default 2.0), `--db PATH` (cache.db
  override), `--once`, `--period day|week|month|total` (or `--week` etc.; the
  same windows as `status`). In the interactive view `p` cycles
  24h → 7 days → 30 days → all history.
- **Responsiveness:** the screen is drawn and keys are read on one thread; a second
  thread loads data, and only for the visible view (summary + context tracker;
  cache counters + billed block; access log; trend, cached 30 s). The daemon is a
  single process shared by every agent and can take ~0.5 s per request, so
  nothing the UI waits on may call it. Week/month/total are computed in the
  background and the last result stays on screen until the new one lands (the
  first time, the view says "Loading …"). A key never waits for data.

## Key Source Files Referenced

| CLI Command | Backend Module |
|------------|----------------|
| `status`, `stats`, `invalidate` | `toolrecall/client.py` (daemon IPC), `toolrecall/cache.py` (direct SQLite) |
| `daemon` | `toolrecall/daemon.py` |
| `serve`, `debug` | `toolrecall/proxy/` (`server.py`, `debug.py`) |
| `mcp` | `toolrecall/mcp_bridge.py` (bridge), `toolrecall/mcp_registry.py` (list) |
| `index`, `index-*` | `toolrecall/docs.py` |
| `index-remote`, `docs-rejects` | `toolrecall/docs_sources.py` |
| `config-set` | `toolrecall/config/` (`save_config`), `toolrecall/toml_serializer.py` |
| `shim` | `toolrecall/shim.py`, `toolrecall/extras/venvs.py` |
| `replay` | `toolrecall/replay.py` |
| `turso` | Direct REST + config writes |
| `context` | `toolrecall/context_tracker.py` |
| `setup`, `init` | `toolrecall/cli/setup.py` |
| `restart`, `stop`, `logs`, `proxy`, `top` | `toolrecall/cli/daemon.py` |
| `doctor`, `hook`, `audit`, `update`, `keytrace` | `toolrecall/cli/doctor.py` → adapters / `keytrace.py` / `extras/updater.py` |
| `tool-usage`, `failures`, `trend`, `agent` | `toolrecall/cli/stats.py` → `telemetry/`, `failures.py`, `trend.py` |

## See Also

- [Configuration Reference](CONFIG_REFERENCE.md) — `config.toml`, the `toolrecall/config/` loader, env vars
- [MCP Multiplexer](MCP_MULTIPLEXER.md) — server registry, `mcp list`, auto-resolution
- [Hermes Transparent Cache](HERMES_TRANSPARENT_CACHE.md) — agent-side integration via the OS-level .pth shim
- [Replay Mode](REPLAY_MODE.md) — record/replay tool calls for deterministic CI
- [Context Stale](CONTEXT_STALE.md) — provably stale file detection
- [libSQL Backend](LIBSQL_COMPARISON.md) — Turso Cloud sync commands