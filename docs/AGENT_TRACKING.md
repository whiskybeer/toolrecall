# Agent Tracking — Per-Agent Cache Statistics

ToolRecall can optionally track cache hits, misses, and token savings **per agent identity**. This gives you visibility into which agent frameworks benefit most from caching, across machines when Turso sync is enabled.

## How it works

Agent identity is **stats-only metadata** — it is NOT part of cache keys. This means:

- All agents share one cache (agent A warms the cache for agent B)
- Deterministic replay works regardless of which agent_id was recorded
- Existing cache entries with NULL agent_id continue to work unchanged
- Backward compatible — no migration needed

## Setting up

Set the `TOOLRECALL_AGENT_ID` environment variable before starting your agent:

```bash
export TOOLRECALL_AGENT_ID=hermes
# or
export TOOLRECALL_AGENT_ID=claude-code
# or
export TOOLRECALL_AGENT_ID=antigravity
# or any custom identifier
export TOOLRECALL_AGENT_ID=my-dev-machine
```

Or pass it explicitly per call in code:

```python
from toolrecall.client import cached_read
result = cached_read("file.py", agent_id="my-script")
```

Or pass via forward proxy header:

```bash
curl -H "X-ToolRecall-Agent: claude-code" http://127.0.0.1:8569/v1/chat/completions ...
```

## What the identity activates

`TOOLRECALL_AGENT_ID` is not only attribution — it is the **activation
contract** for the context savings. A process that declares an identity is
treated as an agent session, which turns on:

- `agent_tool` tagging of shim-served reads (the CONTEXT tier counts them), and
- the Lever-1 unchanged-file stub (second read of an unchanged file returns a
  one-line note instead of the full content).

Harness identity is therefore **never required in core**. Any adapter,
framework or hand-rolled loop sets the variable and gets the same behaviour.
The MCP bridge resolves the same value from `clientInfo` for per-agent
attribution, but it does not inject it into the agent's environment — the agent
owns its own identity.

> **Fallback only:** `toolrecall/shim.py` still auto-detects a fixed list of
> harness env prefixes (`HERMES_*`, `CLAUDECODE`, `CURSOR_TRACE_ID`, …). That
> list is convenience for zero-config setups, not the gate: a harness missing
> from it is covered by the contract. Do not add a vendor to core to "support"
> it — set `TOOLRECALL_AGENT_ID` instead.

Transports also **arm** the context flow: the daemon arms itself on the first
request that carries an `agent_id` (every MCP client sends one, and any caller
can), so the flow reports `armed=true` without the agent calling
`context_set_checkpoint` every turn. That per-turn call is still supported and
banks clean files; it is no longer the only way to arm. `context_arm` remains
available as an explicit command.

Setup:

```bash
export TOOLRECALL_AGENT_ID=my-harness        # any slug
# or, for attribution-free opt-in:
export TOOLRECALL_AGENT_SESSION=1
```

## Recommended agent_id values

| Agent framework | Recommended TOOLRECALL_AGENT_ID |
|----------------|-------------------------------|
| Hermes Agent | `hermes` |
| Claude Code | `claude-code` |
| Antigravity | `antigravity` |
| Codex CLI | `codex` |
| Aider | `aider` |
| Cursor | `cursor` |
| Generic shell | `shell` |

## Viewing stats

### Per-agent breakdown

```bash
toolrecall stats --by-agent
```

Shows all agents with their hits, misses, and token savings by category.

### Single agent

```bash
toolrecall stats --agent-id hermes
```

### Agent management

```bash
toolrecall agent ls              # List all known agents
toolrecall agent show hermes     # Detailed per-category stats
toolrecall agent prune hermes    # Delete an agent's stats (keeps cache entries)
```

### JSON output (monitoring / dashboards)

`agent ls` and `agent show` accept `--json` for machine-readable output on stdout.
Counters are integers; `updated_at` is a Unix timestamp (float, seconds).

`toolrecall agent ls --json` — array of per-agent totals, sorted by `agent_id`;
`[]` when no stats are recorded:

```json
[
  {
    "agent_id": "hermes",
    "hits": 42,
    "misses": 7,
    "tokens_saved": 18350,
    "tokens_read_from_disk": 2210,
    "context_tokens_saved": 9100,
    "categories": 3,
    "updated_at": 1793876543.21
  }
]
```

`categories` is the number of cache categories the agent has rows for;
`updated_at` is the latest update across them.

`toolrecall agent show hermes --json` — one object with per-category rows and totals:

```json
{
  "agent_id": "hermes",
  "categories": [
    {
      "category": "file_cache",
      "hits": 40,
      "misses": 5,
      "tokens_saved": 18000,
      "tokens_read_from_disk": 2000,
      "context_tokens_saved": 9100,
      "updated_at": 1793876543.21
    }
  ],
  "totals": {
    "hits": 40,
    "misses": 5,
    "tokens_saved": 18000,
    "tokens_read_from_disk": 2000,
    "context_tokens_saved": 9100
  }
}
```

An unknown agent returns the same shape with `"categories": []` and all-zero
`totals`, so consumers never need a separate "not found" branch. Both commands
exit 0 either way.

## Cross-host aggregation with Turso

When Turso Cloud sync is enabled, `agent_cache_stats` is a regular table in the synced database. You can query across all machines:

```sql
-- Which agent saves the most tokens across all hosts?
SELECT agent_id, SUM(tokens_saved) AS total_saved
FROM agent_cache_stats
GROUP BY agent_id
ORDER BY total_saved DESC;

-- Hit rate per agent per category
SELECT agent_id, category,
       CAST(hits AS REAL) / NULLIF(hits + misses, 0) AS hit_rate
FROM agent_cache_stats
ORDER BY hit_rate DESC;
```

## Schema

```sql
CREATE TABLE IF NOT EXISTS agent_cache_stats (
    agent_id TEXT NOT NULL,
    category TEXT NOT NULL,
    hits INTEGER DEFAULT 0,
    misses INTEGER DEFAULT 0,
    tokens_read_from_disk INTEGER DEFAULT 0,
    tokens_saved INTEGER DEFAULT 0,
    context_tokens_saved INTEGER DEFAULT 0,
    updated_at REAL DEFAULT 0,
    PRIMARY KEY (agent_id, category)
);
```

The `access_log` table also has an `agent_id TEXT` column (nullable) for per-operation traces.

## Request-dedup attribution (`dedup_by_tool`)

The per-tool dedup ledger is keyed `(tool, agent_id)`, not `tool` alone. The
question it answers is "which agent's stubbed block was that?", and on a machine
where two agents share one daemon a single-key table cannot answer it — the
Hermes stub and the Antigravity stub of the same tool would land in one row.

Identity resolution for the proxy path is, in order:

1. `X-ToolRecall-Agent` request header
2. `TOOLRECALL_AGENT_ID` in the proxy's environment
3. `''` — recorded as **unattributed**, never guessed

The MCP bridge resolves `TOOLRECALL_AGENT_ID` (falling back to the `clientInfo`
handshake name) and stamps `agent_id` on every daemon command, so bridge-served
reads and stubs are attributed without any extra setup. The shim stub counter
does the same for shim-origin stubs.

View it with:

```bash
toolrecall dedup-stats --by-agent        # per-agent totals, tools beneath each
toolrecall dedup-stats --agent-id hermes # one agent
toolrecall dedup-stats                   # merged; says so when N agents contributed
```

An `agent_id` of `''` in the ledger is not a bug: it is the honest bucket for
legacy rows (written before the key existed) and for callers that declared no
identity. The upgrade rebuilds the table in place and keeps those rows there
rather than crediting them to whoever happened to be running at migration time.

**To attribute Hermes' own LLM traffic**, the proxy must receive the header —
Hermes' provider entry needs it, because that traffic never passes through the
MCP bridge. In this build the header goes on the model client, not on a
`providers.<name>` entry:

```bash
hermes config set model.default_headers.X-ToolRecall-Agent hermes
```

which writes:

```yaml
model:
  default_headers:
    X-ToolRecall-Agent: hermes
```

`AIAgent._apply_user_default_headers()` merges it into the OpenAI client kwargs
(`model.default_headers` → user wins over SDK defaults), and the proxy resolves
it per request. Headers do not participate in the provider's prompt-prefix
cache, so the change costs nothing at billing. It takes effect for **new agent
sessions** — an already-running session keeps the client it was built with, so
no gateway restart is required to adopt it, only a new session.

### Harness-side compactors (Antigravity / Claude Code / OpenCode)

A compactor that replaces a command's output with a summary reports its saving
through the same `dedup_tokens` command, and **must send `agent_id`**. A path
prefix alone (`antigravity:compact:git`) is documentation, not attribution: the
row lands in the `''` bucket and merges with every other agent compacting the
same command. `toolrecall/compact.py` now sends `agent_id=<slug>` with
`path=<slug>:compact:<label>`, so agy-compacted savings appear as
`antigravity` in `dedup-stats --by-agent` rather than as unattributed.

Any other compactor has the same two-line obligation:

```python
{"cmd": "dedup_tokens", "tokens": n, "agent_id": "my-harness",
 "path": "my-harness:compact:git"}
```

## Principles

| Principle | How agent tracking respects it |
|-----------|-------------------------------|
| **Local** | Agent stats stay in the local DB until sync is explicitly triple-opted-in |
| **Secure** | Agent_id doesn't bypass security — all path/terminal checks apply regardless |
| **Agnostic** | Agent_id is a free-form string, set via env var, works with any framework |
| **0-deps** | Pure SQLite schema additions — zero new Python dependencies |
| **Deterministic** | Agent_id is excluded from ALL cache keys — same input = same key |
| **Replayable** | Replay operates on cache keys, not agent_id — unaffected |
| **Zero-trust** | Agent_id is caller-provided metadata, not authenticated — not a security boundary |
| **Fail-closed** | Unreachable daemon → no stats recording. Cache ops fail closed as before |
| **Transparent** | Agent_id is set explicitly via env var or IPC param, never auto-harvested |
