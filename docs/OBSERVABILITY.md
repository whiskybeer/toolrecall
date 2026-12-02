# Observability

How to see what ToolRecall is doing on your machine: hit rates, what was kept
off the wire, which agent used what, and why a replay missed. Every command
below is read-only unless stated otherwise. Full flags:
[CLI Reference](CLI.md).

| Question | Command |
|---|---|
| Is the daemon healthy? | `toolrecall healthcheck` (exit 0 running, 1 down, 2 error; `--json`) |
| What did it do for me? | `toolrecall status` (`--details` for hit rates), `toolrecall stats` (JSON) |
| Is it getting better or worse, and where does it miss? | `toolrecall trend` |
| What did it save today, live? | `toolrecall top` |
| Which agent used the cache? | `toolrecall agent ls`, `toolrecall agent show <id>`, `toolrecall stats --by-agent` |
| Which ToolRecall tools do agents actually call? | `toolrecall tool-usage` |
| What did dedup remove, per tool? | `toolrecall dedup-stats [--by-agent]` |
| Why did a proxy request miss the replay cache? | `toolrecall keytrace <dir>` |
| Which failures recur across agents? | `toolrecall failures search/stats` |
| What happened, in order? | `toolrecall logs [--tail N] [--level X]` |

## Health

`toolrecall healthcheck` reports daemon process count, PID liveness, lock files,
the socket, shim state (`active` / `inactive` / `unknown`) and the cache hit
rate. It is built for cron watchdogs: exit `0` running, `1` down, `2` error;
`--clean-stale` removes a dead daemon's PID and lock files. A shim probe that
times out is reported as `unknown`, never `inactive`.

## Hit rates — `status` and `stats`

`toolrecall status` answers "what did ToolRecall do for me in the last 24h?"
as one short block per *active* agent (Claude Code, Hermes, Antigravity, Codex, …;
idle ones are omitted) and provider: requests and provider-reported cost, tokens removed from prompts
(measured by the provider), the deepest prompt with and without ToolRecall, what
that removal is worth, and tool reads served from cache. Claude (subscription) is
valued at API list prices; a pay-per-token lane such as Hermes on OpenRouter shows
"Saved, net" at the rates the provider actually billed, fitted per model from its own
rows, minus the cache rebuild after each clean-up. A clean-up is valued only for the
later requests of its own session; one without a session id is counted in the tokens
but not in the money. It shows measured
numbers only, and says "not measurable" or "no cost reported" where a provider
gives nothing to measure. `toolrecall status --week` / `--month` / `--total` widen the window (`--period` also
works, and `p` cycles it in `top`). `toolrecall status --details` adds the
per-cache and per-agent counters. `toolrecall stats` returns everything as
JSON, including `context_flow`, `shim_timeouts`, `prefix_busts`,
`non_replayable` and the chars/4 estimates the summary leaves out. Across
`status`, `top`, `lane_savings`, and `trend`, savings are broken out per
mechanism (Working Set eviction, proxy inline dedup, agent-provenance read
stubs, and API cache replays) using unified `provenance.classify()` exclusions
(`/.claude/`, `/.codex/`, `/.cursor/`, `/.gemini/`, `/tr-arms/`) and
`access_log.source` filtering (excluding `shim` rows from agent-context reporting).
To avoid conflating local disk/subprocess I/O with model prompt savings, `toolrecall status`
labels read hit-ratios `(local I/O)`, `toolrecall agent` / `stats --by-agent` label
`io_tokens_saved` vs `agent_read_est`, `toolrecall dedup-stats` labels `LLM tok (est.)`, and
`toolrecall stats` JSON exposes per-category `savings_scope` and a top-level `metric_tiers` legend.

Counters are cumulative since install. `toolrecall reset-stats` starts a new
window; the old counts move into banked lifetime totals instead of being
deleted, so `stats` keeps its `lifetime_*` values and `trend` still reaches
back past the reset.

**`tokens_saved` is not a billing number.** It counts content served from a
cache. Whether that saved money depends on whether the content would otherwise
have been sent to a model — see [Results](RESULTS.md).

## Trend — `toolrecall trend`

> Lifetime hit rate is one number; your workload is a curve. `toolrecall trend`
> shows the daily hit rate and *which path classes* miss, so you can tell
> "cache is broken" from "this directory is never cacheable".

> **TL;DR:** Lifetime hit rate is one number; your workload is a curve. `toolrecall trend` shows the daily hit rate and — crucially — *which path classes* are missing, so you can tell "cache is broken" from "this directory is never cacheable" and fix either honestly.

`toolrecall stats` shows cumulative counters since install. They average over every regime your workload has been through, so a 62% day and an 82% day become an invisible 71%. The trend view answers the question that actually matters: **how good is ToolRecall for my use case, right now, and where is it losing reads?**

```console
$ toolrecall trend
  ToolRecall Hit-Rate Trend (daily, from access_log)
  =====================================================
  coverage: 2026-09-07 05:32 → 2026-09-08 12:36 (50000/50000 window entries)

  date        reads   hits  misses  hit%
  ------------------------------------------
  2026-09-07   30399   18744   11655   61.7
  2026-09-08   19599   14143    5456   72.2

  Worst hit-rate classes (min 100 reads in window):
  path_class                                             reads    share   hit%
  ------------------------------------------------------------------------
  /home/u/.hermes/webui                              14315   28.6%   27.9
  /home/u/.hermes/cron                                9163   18.3%   34.9
  /home/u/docs                                        2211    4.4%   91.7
```

### Reading the output

- **Daily table** — hit% per day. A falling or flat-lined rate is a signal; a rising one after a config change confirms the change worked.
- **Worst classes** — path classes (directory level) with the lowest hit rates, ≥100 reads each. The two numbers to weigh together:
  - **share%** — how much of your traffic this class is. A 5% class missing 90% of its reads costs little; a 28% class missing 72% caps your whole rate.
  - **hit%** — persistently low usually means the class is *rewritten on every access* (session transcripts, logs, generated files). Those reads can never hit by construction.

### Acting on it

If a high-share class is rewritten every access, pin it to never-cache so it exits the miss accounting instead of polluting it:

```toml
# ~/.config/toolrecall/toolrecall.toml
[cache]
file_ttls = { "~/.hermes/webui/sessions/*" = 0 }
```

`ttl = 0` = serve-through: every read is honest (fresh from disk), and the class stops counting as misses — your headline hit rate reflects only what the cache *can* do. If instead the class has stable files and still misses (low hit% on low-churn content), that is a real cache bug — please [open an issue](https://github.com/whiskybeer/toolrecall/issues).

### Notes

- **Data source / retention:** computed at query time from the `access_log` rolling window (`access_log_keep`, default 50k rows) plus `access_log_banked`, the per-day/per-path rollup that dropped rows are moved into rather than deleted. Non-`CONTEXT` paths (`provenance.classify()`) and `source="shim"` rows are excluded when computing agent-context read and stub metrics. Nothing scheduled, no extra state. Days older than the live window are still counted from the rollup; only days older than that are out of reach — and the `coverage` block says so.
- **Read-only, daemon-free:** the CLI opens the cache DB read-only (WAL-safe); it neither needs nor touches the running daemon.
- **`--json`** for scripting/observers: `{"trend": [...], "miss_classes": [...], "coverage": {...}}`.
- **`--days N`** limits the daily table to the most recent N days (default 7).

## Live dashboard — `toolrecall top`

A curses TUI (stdlib only). Views, switched with `1`–`5` or `Tab`:

1. **saved** — the same 24h summary as `toolrecall status`, then files that
   changed on disk since the agent read them.
2. **log** — the access log, scrollable.
3. **trend** — the same daily hit rate and worst path classes as
   `toolrecall trend`.
4. **stats** — per-cache hits, misses and tokens served (I/O, not money).
5. **help** — keys, and the difference between I/O, context and money metrics.

It is read-only apart from two safe actions: refresh a stale file and set a
context checkpoint. `toolrecall top --once` prints one plain-text frame (for
scripts and non-TTY shells).

## Per-agent attribution

Set `TOOLRECALL_AGENT_ID` per agent (or send `X-ToolRecall-Agent` through the
proxy). Then:

```bash
toolrecall agent ls                 # hits, misses, tokens per agent
toolrecall agent show claude-code   # per-category breakdown (--json)
toolrecall stats --by-agent
```

The forward proxy's usage log (`~/.toolrecall/proxy_usage.csv`) also records
agent, model and session per request. Schema and Turso aggregation:
[Agent Tracking](AGENT_TRACKING.md).

## Replay misses — `toolrecall keytrace`

Start the proxy with `TOOLRECALL_KEY_TRACE_DIR=<dir>`, run the workload twice,
then `toolrecall keytrace <dir>`. For every MISS it prints the first request
field that differs from the closest earlier request — usually a timestamp, a
git SHA or a reordered tool list. Fix with a
[canonicalization profile](CANONICALIZATION.md).

## Failure ledger — `toolrecall failures`

Tool failures are normalised into signatures (paths, numbers and hashes
stripped) and stored per agent (`[cache].failure_ledger`, default on).
`failures search <query>` finds a recurring error and its recorded resolution;
`failures resolve <hash> --resolution <text>` records one. Details:
[Failure Ledger](FAILURE_LEDGER.md).

## Tool usage — `toolrecall tool-usage`

Calls, errors and last call per agent-facing ToolRecall tool (`docs_search`,
`docs_get_page`, the MCP surface, `cache_status`). File and shim reads are not
counted. An empty table means none of these tools ran — not that agents ignore
ToolRecall.

## Logs — `toolrecall logs`

One rotating, payload-free, redacted log (`~/.toolrecall/logs/toolrecall.log`,
7 days). `[log] file` / `level` / `max_days` or the `TOOLRECALL_LOG_*`
variables change it ([Configuration](CONFIG_REFERENCE.md)).

## Local operational metrics

All operational metrics are stored locally (SQLite + `proxy_usage.csv` +
in-daemon memory) with zero external dependencies and fail-soft readers:

- **Proxy latency, TTFT, overhead & upstream errors**: request `duration_ms`
  (miss and cache-replay percentiles), streaming time-to-first-token (`ttft_ms`),
  proxy `overhead_ms`, HTTP `>= 400` status counts, and upstream `retries` from
  `proxy_usage.csv`.
- **Security gate & egress events**: counts by rule, action, agent, and recent
  sanitized targets from the `security_events` table.
- **MCP multiplexer health**: per-server and aggregate call counts, warm reuses vs
  cold starts, restarts, errors/timeouts, and avg/max latencies from
  `mcp_server_metrics`.
- **Cache internals**: live daemon in-memory LRU footprint/evictions/RAM hits,
  SWR classification (`fresh` / `serve_stale` / `expired`), and SQLite lock
  acquisitions/contention (`cache_internals` over UDS).

Where they appear:

| Surface | What it shows |
|---|---|
| `toolrecall status` | Response time, upstream errors, security gate summary, and MCP health line when non-zero |
| `toolrecall status --details` | Full `proxy latency & errors`, `security & egress`, `mcp multiplexer` table, and `cache internals` |
| `toolrecall stats` | Machine-readable JSON keys `proxy_metrics`, `security_events`, `mcp_health`, and `cache_internals` |
| `toolrecall top` / `--once` | View 1 (`saved`) shows security gate summary; View 4 (`stats`) and `--once` show all operational sections |
