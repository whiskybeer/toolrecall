# Working Set Eviction

Part of the [forward proxy](FORWARD_PROXY.md). Implementation:
`toolrecall/working_set.py` (eviction engine, blob archive) and
`toolrecall/proxy/working_set_policy.py` (per-provider trigger/target policy,
sticky per-conversation state, decision log). Numbers and their scope:
[Results](RESULTS.md#working-set-eviction).

> **TL;DR:** Once a long coding session grows past its threshold, ToolRecall swaps out old finished tool outputs and superseded file reads for compact pointers while keeping recent turns, active paths, and prompt caching intact. **Default ON for OpenAI/OpenRouter (Hermes, etc.); default OFF (opt-in) for Anthropic/Claude.** *(Sign convention across all ToolRecall docs & benchmarks: negative `%` = cheaper / fewer tokens; positive `%` = costlier / more tokens.)*

**In plain English:**
- **Short & medium chats stay untouched:** Working Set stays completely inactive below the provider/TTL trigger (`60k` on OpenAI/OpenRouter and Anthropic `ttl: "1h"`, `30k` on Anthropic `5m` TTL).
- **Hermes / OpenRouter (default ON, `60k/20k/25k`):** Because prefix rewrites cost `1.0×` (no cache-write premium), eviction pays back in **~1 turn**. Across 4 continuous DeepSWE tasks (`deepseek-v4.1-flash-1017`), default-ON Working Set cut billed cost **−44.5%** (`\$0.3858` vs `\$0.6946`), prompt tokens **−50.4%** (`28.25M` vs `56.93M`), peak context **−50.8%** (`210.9k` vs `428.8k`), and wall time **−30.8%** (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts); on an 8-issue SWE-bench verification, active prompt size dropped `82.8k → 42.7k` (**−42.6%** per-turn cost on the next turn). Past `assistant` `tool_calls` inputs stay resident by default (`evict_tool_inputs = false` opt-in) so models do not imitate evicted stubs into new tool calls.
- **Claude Code / Anthropic (default OFF — opt-in via `working_set_anthropic = true`):** Uses `30k/10k/15k` for `5m` TTL and **`60k/20k/25k` for `ttl: "1h"`** with 4-slot pinned breakpoints while preserving `thinking` blocks. Why opt-in instead of default ON? Anthropic `1h` cache writes cost `20:1` vs cached reads at API list rates (`~40:1` under Claude CLI quota accounting), so billed cost breaks even or increases unless sessions run very long. Measured: **−30.1%** peak context / **−21.3%** prompt tokens on one 40-issue Sonnet session (n=1 per arm); cost roughly neutral to worse (**−4% to −8%** at API list rates but **+4.5%** in Claude CLI `cost_usd` at the `30k` trigger; **+8% to +13%** on every pricing basis at the shipped `60k` `ttl: "1h"` default, 4 DeepSWE tasks, n=1). Enable it explicitly when a smaller, reversible prompt matters more than cost. Whether this postpones Claude Code's own auto-compaction has not been measured; the benchmarks record peak prompt size, not compaction count.
- **Automatic disk pruning:** Archived blobs in `~/.toolrecall/ws_evicted/` refresh on re-hit and prune past `7` days, `50 MB`, or `2,000` files (decision logs rotate at `2 MB`).
- **Related approaches:** See [Related approaches](#related-approaches) below for how this differs from Anthropic's server-side context editing and Headroom.

Active automatically for OpenAI/OpenRouter whenever traffic uses `:8569` (`OPENAI_BASE_URL=http://localhost:8569/v1`). To opt **in** for Anthropic/Claude or opt **out** globally:

```toml
# ~/.config/toolrecall/toolrecall.toml
[forward_proxy]
working_set = true              # default ON for OpenAI/OpenRouter (set false or X-ToolRecall-No-Working-Set: 1 to disable)
working_set_anthropic = true    # default OFF; set true (or TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC=1) to enable for Claude/Anthropic
```

## Mechanism and defaults

- **Provider-split defaults:**
  - **OpenAI / OpenRouter (`/chat/completions`): Default ON** whenever traffic routes through `:8569` (`working_set = true`; opt out with `working_set = false`, `TOOLRECALL_FORWARD_WORKING_SET=0`, or `X-ToolRecall-No-Working-Set: 1`). Prefix rewrites cost `1.0×` with no cache-write surcharge, paying back in ~1 turn and cutting DeepSWE cost by **−44.5%** (`−50.4%` prompt tokens; 4 tasks (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts)).
  - **Which policy applies:** decided per request. `/messages` is always Anthropic. On `/chat/completions`, a body with Anthropic `cache_control` blocks (e.g. Claude through OpenRouter) is treated as Anthropic too, because it pays the same cache-write premium; everything else uses the OpenAI/OpenRouter policy.
  - **Anthropic / Claude Code (`/messages`): Default OFF (opt-in)** via `[forward_proxy] working_set_anthropic = true`, `TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC=1`, or `"anthropic_enabled": true` in `working_set.json` (while respecting `working_set = false` and `X-ToolRecall-No-Working-Set: 1`). Because `ttl: "1h"` cache writes cost `20:1` vs reads at API list rates (`~40:1` in Claude CLI quota accounting), eviction delivers strong headroom (`−21.4%` to `−30.1%` peak context) while billed cost breaks even or increases on short-to-medium sessions (`+13.0%` CLI / `+7.9%` 5m / `+10.4%` 1h on 4-task DeepSWE; `−7.6%` 5m / `−4.1%` 1h / `+4.5%` CLI 1h on 40 SWE-bench issues).
- **What stays untouched:** The newest tail (`protect_last=6` turns by default), `thinking` / `redacted_thinking` blocks and signatures, active file paths/tool names, any block under `min_ephemeral_chars=384`, and (by default) **assistant `tool_calls` / `tool_use` inputs** (`evict_tool_inputs = false` by default; opt-in via `working_set.json`). Leaving assistant inputs resident prevents models such as DeepSeek from imitating prior `[toolrecall working-set]` input stubs into new tool calls (observed in live DeepSWE telemetry).
- **What counts as a file read:** a tool result from a file-read tool (`read_file`, `Read`, `NotebookRead`, `cached_read`, `read`, `view_file`) whose body arrives as plain text, as JSON with the text under `content` or `text` (plus `path`/`file_path`/`filename`/`name`, or the path taken from the matching tool call's arguments), or as exactly `{"result": "<text>"}`. The last form is how Google ADK (through LiteLLM) wraps a tool that returns a `str`; without it an ADK session never produced an eviction candidate. A file read is evictable only while it is *clean*: no write/edit tool touched that path later in the conversation. Results of tools with other names are not treated as file reads — name the tool `read_file` if you want its output evicted as a file. A `working_set_decisions.jsonl` reason of `no clean file bodies in the request` means none of the tool results matched.
- **Google ADK:** works when ADK talks to the model through LiteLLM (OpenAI format), not on ADK's native Gemini path (`contents`/`functionResponse` requests are passed through untouched). The default stays `60k/20k/25k`. For ADK coding sessions `30k/10k/15k` saved a little more in the 3×3 DeepSWE run (−29.2 % vs −24.6 % billed) at a pass rate that was not measurably different (8/12 vs 10/12); set it per machine in `working_set.json` (`{"trigger_tokens": 30000, "target_tokens": 10000, "min_batch_tokens": 15000}`). It is not the global default because the OpenAI/OpenRouter thresholds also apply to Hermes, where only `60k` has been measured.
- **Auto-selected provider & TTL thresholds:**

| Provider / Cache Tier | Default | Trigger (`resident`) | Target | Min Batch | Cache-Write Ratio | Why |
|---|---|---:|---:|---:|---:|---|
| **OpenAI / OpenRouter** (`/chat/completions`) | **ON** (`working_set = true`) | `60,000` | `20,000` | `25,000` | `1.0×` | No cache-write penalty; waves pay back in ~1 turn (`−44.5%` DeepSWE cost; `−42.6%` per-turn cost from Turn 77 onward). |
| **Anthropic `5m` TTL** (`/messages`) | **OFF** (`working_set_anthropic = false`) | `30,000` | `10,000` | `15,000` | `1.25×` | Opt in for long sessions; `~12–20` post-wave turns recoup the `1.25×` write (`−7.6%` 5m API cost over 40 issues). |
| **Anthropic `ttl: "1h"`** (`/messages`) | **OFF** (`working_set_anthropic = false`) | `60,000` | `20,000` | `25,000` | `2.0×` (API) / `40:1` (CLI) | Wait until `60k` resident (~`115k–130k` real prompt tokens) when opted in so `40+` turns can amortize `1h` cache writes (`−4.1%` 1h API / `+4.5%` CLI over 40 issues at `30k`; `+10.4%` 1h API / `+13.0%` CLI at `60k` on 4 DeepSWE tasks). A reversible context-headroom lever, not a cost saver. |

- **Anthropic 4-slot pinned breakpoints:** When Anthropic Working Set is enabled, repurposes Claude Code's redundant 4th cache-control slot (`messages[-2]`) to pin the prior-wave boundary (`pin_anthropic_breakpoint=true`) and isolates per-conversation pins via `__ws_pin__:` state keys in `TOOLRECALL_WORKING_SET_STATE` so concurrent interactive Claude tabs never overwrite each other.
- **Automatic blob archiving & disk pruning:** Archived verbatim bodies default to `~/.toolrecall/ws_evicted/` (or `$TOOLRECALL_DATA_DIR/ws_evicted`) as owner-only (`0600`) `<16-hex>.txt` files holding the raw tool output, automatically refreshed on re-hit and whenever a live conversation's replayed pointers still name them (at most every 5 min), and pruned (max once every 300s) past **`7` days**, **`50 MB` total**, or **`2,000` files** (oldest first; configurable via `evict_max_age_days`, `evict_max_total_mb`, `evict_max_files` in `working_set.json`; unrelated files, subdirectories, and symlinks are never touched). Sticky evictions are scoped per conversation and replayed only into requests at least as long as the one the wave fired on, so an identical rerun sends byte-identical bodies and keeps replay hits. Sticky state caps non-pin entries at `4,000` (`64` active session pins), and `working_set_decisions.jsonl` rotates at `2 MB` keeping the latest `2,000` lines.
- **Telemetry & overrides:** Optional JSON overrides via `TOOLRECALL_WORKING_SET_CONFIG` (`~/.toolrecall/working_set.json`), per-turn allow/refusal decisions in `TOOLRECALL_WORKING_SET_DECISIONS` (`working_set_decisions.jsonl`).
- **Measured:** **Hermes/OpenRouter:** **−44.5%** billed cost, **−50.4%** prompt tokens on 4 DeepSWE tasks (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts); **−42.6%** per-turn cost after cleanup with **1-turn** payback on 8-issue SWE-bench. **Claude Code (opt-in):** **−30.1%** peak context / **−21.3%** prompt tokens on one 40-issue Sonnet session (n=1 per arm); cost roughly neutral to worse (**−4% to −8%** at API list rates but **+4.5%** in Claude CLI `cost_usd` at the `30k` trigger; **+8% to +13%** on every pricing basis at the shipped `60k` `ttl: "1h"` default, 4 DeepSWE tasks, n=1); `0` re-opens of evicted items ([Benchmarks Part 3](BENCHMARK.md#part-3--swe-bench-lite-sprints-hermes-antigravity-claude-code)).

## Related approaches

The idea of dropping old tool output from a long agent prompt is not new. Two close relatives:

| | What it removes | When | Originals kept? |
|---|---|---|---|
| **Anthropic context editing** (`clear_tool_uses_20250919`, server-side, beta) | Old tool results, optionally tool inputs (`clear_tool_inputs`) | Past a `trigger`, keeping the last `keep` tool uses and clearing at least `clear_at_least` tokens so the cache rewrite is worth it | No |
| **[Headroom](https://github.com/chopratejas/headroom)** (proxy, `ANTHROPIC_BASE_URL`) | Compresses the content of tool outputs (e.g. keeps the relevant items of a long result) | Every request | Yes, retrievable on demand |
| **ToolRecall Working Set** (this proxy) | Whole old tool results and superseded file reads (tool inputs opt-in) | In batches past a provider/TTL trigger | Yes, archived under `ws_evicted/` |

What ToolRecall adds is the cache economics: each wave is gated on estimated payback against the provider's cache-write price (`1.0×` OpenRouter, `1.25×` Anthropic `5m`, `2×` Anthropic `1h`), and on Anthropic it moves Claude Code's redundant cache breakpoint to the eviction boundary so later waves re-read the previous wave's prefix instead of re-writing the whole history (`−68%` wave cache writes in the 40-issue run). It also works for any provider from one local proxy. If you call the Anthropic API directly and control the request, context editing does the same job natively; the proxy is for clients such as Claude Code where you cannot set it.

## Seeing what it did

- `toolrecall status` and `toolrecall top` show, per agent, for the last 24h,
  the tokens removed from its prompts as the provider measured them, and the
  deepest prompt with and without ToolRecall. See
  [Observability](OBSERVABILITY.md).
- Every wave decision (allowed or refused, with the reason) is one line in
  `working_set_decisions.jsonl`.
- Evicted bodies are readable files under `~/.toolrecall/ws_evicted/`; the
  stub left in the prompt names the file.
