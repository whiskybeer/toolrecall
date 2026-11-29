# Spill-at-Write-Time Output Blobs (`[spill]`)

> **Opt-in, default OFF.** Enable with `[spill].enabled = true` or
> `TOOLRECALL_SPILL_ENABLED=true`. Zero runtime dependencies.

## Why Write-Time Spilling Instead of Retroactive Eviction

On providers with prefix caching (DeepSeek, OpenRouter, Anthropic), mutating or
evicting earlier turns retroactively invalidates the cached prefix for every
token after the cut.

Spilling at write time replaces oversized tool results **before** they enter the
conversation transcript:

1. History remains strictly append-only (no prefix-cache invalidation).
2. The model receives a bounded head+tail preview containing a deterministic
   `node_id` plus `recall_get(node_id=..., start_line=..., end_line=...)` /
   `recall_get(node_id=..., query=...)` paging hints.
3. The full body is stored verbatim in `recall_cache` (`recall_get` stays
   lossless and also works when `[spill].enabled = true` without requiring
   `[recall].enabled = true`).

## Configuration (`[spill]`)

| Key | Env override | Default | Description |
|---|---|---|---|
| `enabled` | `TOOLRECALL_SPILL_ENABLED` | `false` | Master switch for `spill_output` |
| `max_bytes` | `TOOLRECALL_SPILL_MAX_BYTES` | `4096` | UTF-8 byte threshold (clamped `>= 512`) |
| `ttl` | `TOOLRECALL_SPILL_TTL` | `86400` | Expiry in seconds (`0` = never expire) |
| `tools` | — | `DEFAULT_SPILL_TOOLS` | Optional allowlist overriding default tools |
| `exclude_tools` | — | `[]` | Extra tools excluded from spilling |

`NEVER_SPILL_TOOLS` (`write_file`, `patch`, `edit_file`, `recall_get`,
`recall_store`, and their `mcp__toolrecall__*` aliases) are never spilled.

## JSON-Aware Handling

When a tool returns a JSON object containing a large string body under
`output`, `stdout`, `content`, `text`, or `result` (for example Hermes
`terminal` or `read_file` JSON results), ToolRecall persists the **unescaped**
field text in `recall_cache`, swaps only that field for the bounded preview,
preserves sibling fields such as `exit_code` or `total_lines`, and stamps
`toolrecall_spill_node_id`.

## Sliced & Query Retrieval (`recall_get`)

- `recall_get(node_id)` — backward-compatible full verbatim retrieval
- `recall_get(node_id, start_line=100, end_line=250)` — 1-based inclusive slice
  capped at 16,000 characters
- `recall_get(node_id, query="ERROR")` — case-insensitive line search returning
  matching lines with ±2 lines of context and `123| line` formatting

## Accounting

Every successful spill records `tokens_not_sent_measured` under `category="spill"`
in `cache_stats` (and `agent_cache_stats` when `agent_id` is provided).

## Honest Scope Note

Offline replay over 758 Hermes sessions showed that a 4 KB threshold catches
large dumps (cutting median ~28% of turn-weighted tokens across all non-edit
tools on un-delegated long sessions, or ~4–7% on `terminal`/ephemeral tools
alone), while **hundreds of smaller 1–3 KB outputs stay below 4 KB**. Pair
`[spill]` with subagent exploration isolation for multi-step investigation
bursts.

## Hermes External Plugin

See [plugins/hermes-toolrecall-spill/README.md](../plugins/hermes-toolrecall-spill/README.md)
for opt-in installation under `~/.hermes/plugins/toolrecall-spill`.
