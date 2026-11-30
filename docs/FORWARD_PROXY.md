# Forward Proxy — Cache LLM API Responses

The forward proxy intercepts HTTP requests to LLM providers, caching responses so repeat requests cost zero tokens. On cache hit the provider never receives the request.

**What it saves.** Request caching needs a byte-identical request, so replay hits come from **repeat runs of the same task on unchanged code** (CI, evals), not interactive chat. For **long single or continuous coding sessions**, **Working Set Eviction** is **default ON for OpenAI/OpenRouter** (`60k` trigger) and **default OFF (opt-in) for Anthropic/Claude** (`[forward_proxy] working_set_anthropic = true`, `30k` `5m` / `60k` `ttl: "1h"`). *(Convention across all tables: negative `%` = lower cost/tokens than baseline; positive `%` = higher.)*

| Workload | Mechanism | Impact |
|----------|-----------|--------|
| Claude Code, identical rerun (5 SWE-bench Lite tasks, Sonnet) | Response replay (`claude-code` profile) | **$0** on rerun (**−45% / −72%** cumulative after 2 / 4 runs) |
| First run / short interactive chat (< 30k–60k tokens) | — | none (~0%; Working Set stays inactive below trigger) |
| Hermes / OpenRouter (`deepseek-v4.1-flash-1017`), 4-task DeepSWE continuous | Proxy Working Set (default ON) | **−44.5%** billed cost (`$0.3858` vs `$0.6946`), **−50.4%** prompt tokens, **−50.8%** peak context (`210.9k` vs `428.8k`), **−30.8%** wall time (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts) |
| Hermes / OpenRouter (`deepseek-v4.1-flash`), 8-issue SWE-bench | Proxy Working Set (default ON) | **−42.6%** per-turn cost after eviction (`82.8k → 42.7k` tokens), **1-turn** cache-rewrite payback |
| Claude Code, long 40-issue session (`sonnet`, measured at `30k`) | Proxy Working Set (opt-in) | Headroom, not cost (n=1 per arm): **−30.1%** peak context, **−21.3%** prompt tokens, `36/40` vs `35/40` pass; **−7.6%** (5m) / **−4.1%** (1h) at API list rates but **`+4.5%`** CLI `cost_usd`. At the `60k` `ttl: "1h"` default on 4 DeepSWE tasks: **`+7.9%`** / **`+10.4%`** API, **`+13.0%`** CLI |

Sources: `bench/results/CLAUDE_CODE_INTEGRATIONS_REPORT.md` and [BENCHMARK_SWEBENCH_SPRINT.md](BENCHMARK_SWEBENCH_SPRINT.md). Any commit breaks replay in the default `claude-code` profile (git status and recent SHAs are in Claude Code's first prompt); the `claude-code-nogit` profile replays commits that leave the files the run reads untouched (measured −100%, 44/44 calls). Replays repeat failures (`toolrecall replay forget <run>`). The −31% on the 450-turn bugfix workload in [Benchmark](BENCHMARK.md) comes from the Context Tracker, not from this proxy.

The proxy's savings are **additive to any provider's prefix caching** — it caches at the request level (identical request body → $0) while prefix caching discounts at the billing level (tokens already seen → lower rate). They work at different layers. No model lock-in.

## How It Works

1. **Point any SDK** to `http://localhost:8569` (set `base_url` or env var)
2. Proxy **routes to the correct upstream** by detecting the API key prefix from the `Authorization` header
3. On **cache miss**: forwards to the real API, stores response, returns it
4. On **cache hit**: returns cached response directly — no API call, zero tokens

## Agent-Agnostic Setup (one-time)

Set these env vars so every tool on the machine routes through the proxy:

```bash
# In ~/.profile, ~/.bashrc, or /etc/environment
export OPENAI_BASE_URL=http://localhost:8569/v1
export ANTHROPIC_BASE_URL=http://localhost:8569
```

Any agent (Hermes, Aider, OpenCode, curl) that reads these env vars will transparently route through the proxy.

For **Hermes Agent** specifically:

```bash
hermes config set model.base_url http://localhost:8569/v1
```

## Intelligent Routing by API Key

Because multiple providers share the same OpenAPI-compatible path (`/v1/chat/completions`), the proxy determines the real upstream from the **Authorization header**:

| API Key Prefix | Routes To |
|----------------|-----------|
| `Bearer sk-or-*` | `openrouter.ai` |
| `Bearer sk-ant-*` | `api.anthropic.com` |
| `Bearer xai-*` | `api.x.ai` |
| `Bearer sk-*` (real OpenAI key) | `api.openai.com` |

This also works for providers that map to OpenAI by default via path-based routing — the proxy overrides based on the actual key.

## Path Rewriting

The proxy automatically rewrites paths for providers that use non-standard API paths:

| Provider | SDK sends | Proxy rewrites to |
|----------|-----------|-------------------|
| OpenRouter | `/v1/chat/completions` | `/api/v1/chat/completions` |
| OpenRouter | `/v1/models` | `/api/v1/models` |

The SDK sends standard OpenAI-compatible paths. The proxy rewrites them before forwarding to the upstream.

## Usage

### OpenAI-compatible SDKs
```bash
export OPENAI_BASE_URL=http://localhost:8569/v1
```

### Anthropic SDK
```bash
export ANTHROPIC_BASE_URL=http://localhost:8569
```

### Claude Code (headless repeat runs)
Claude Code streams every request; streaming requests are cached only under a
canonicalization profile. Without it you get relay and usage logging, but 0 hits.
```bash
export ANTHROPIC_BASE_URL=http://localhost:8569
export ANTHROPIC_CUSTOM_HEADERS="X-ToolRecall-Canonicalize: claude-code"
```
Pin MCP servers (`--strict-mcp-config`) for stable keys; `toolrecall hook claude
ci-env` prints the full snippet. Anthropic streams (ending in `message_stop`, no
`[DONE]`) are stored and replayed verbatim like OpenAI-style streams; streams carrying
an `error` event are never cached. To see why a rerun stopped replaying, set
`TOOLRECALL_KEY_TRACE_DIR` on the proxy and run `toolrecall keytrace <dir>`. Scope and
measured limits: [CLAUDE_CODE_INTEGRATIONS.md](CLAUDE_CODE_INTEGRATIONS.md),
[AGENT_COMPATIBILITY.md](AGENT_COMPATIBILITY.md#claude-code).

**Cross-commit replay (new commit isolation):**
By default, Claude Code embeds `# gitStatus` (recent commit SHAs, branch) and `# userEmail` into turn 1, which causes new commits to fork the cache key even if the task is identical. To enable cross-commit replay:
- Profile suffix: `X-ToolRecall-Canonicalize: claude-code-nogit`
- Or header: `X-ToolRecall-Ignore-Git-Context: 1`
- Or env var: `TOOLRECALL_IGNORE_GIT_CONTEXT=1`

### Antigravity (headless repeat runs)
Antigravity injects volatile metadata (current local time in `<ADDITIONAL_METADATA>`,
conversation IDs, and brain UUIDs) into prompts. To replay headless Antigravity runs:
```bash
export OPENAI_BASE_URL=http://localhost:8569/v1  # or provider-specific base URL
# Pass header or set session default:
export TOOLRECALL_CANONICALIZE_DEFAULT=antigravity
# or header: X-ToolRecall-Canonicalize: antigravity
```

> [!IMPORTANT]
> **Headless and SDK runs only — not interactive Antigravity chat.**
> The interactive Antigravity IDE and CLI chat UI (`agy`) routes model inference directly to Google with no HTTP base-URL override; ToolRecall cannot intercept or cache prompts in interactive Antigravity chat sessions. This canonical profile applies to headless evaluation harnesses, automated pipelines, and custom agents using the `google-antigravity` SDK or Gemini API routed through the proxy.

### Run Scoping & CI Failure Recovery (`replay forget`)
Tag proxy requests with a run ID via header or environment variable:
```bash
export TOOLRECALL_RUN_ID="ci-build-42"
# or header: X-ToolRecall-Run-Id: ci-build-42
```
If the test/job fails, evict all cached responses created during that run so retries execute live:
```bash
toolrecall replay forget "$TOOLRECALL_RUN_ID"
```
Alternatively, pass a key-trace directory: `toolrecall replay forget /tmp/trace`.

For individual fresh requests without evicting, send `X-ToolRecall-No-Cache: 1`.

### Direct HTTP
```bash
# First call: MISS, forwards to upstream, caches response
curl -X POST http://localhost:8569/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-or-..." \
  -d '{"model":"gpt-4","messages":[{"role":"user","content":"hello"}]}'

# Second call with identical body: HIT, returned from cache — zero tokens
curl -X POST http://localhost:8569/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-or-..." \
  -d '{"model":"gpt-4","messages":[{"role":"user","content":"hello"}]}'
```

## Supported Providers

| Provider | Host | Routing Method | Status |
|----------|------|----------------|--------|
| OpenAI | `api.openai.com` | Path + key | ✅ |
| Anthropic | `api.anthropic.com` | Path + key | ✅ |
| Google Gemini | `generativelanguage.googleapis.com` | Path | ✅ |
| DeepSeek | `api.deepseek.com` | Path + key | ✅ |
| xAI | `api.x.ai` | Path + key | ✅ |
| Mistral | `api.mistral.ai` | Path + key | ✅ |
| Groq | `api.groq.com` | Path + key | ✅ |
| Together | `api.together.xyz` | Path + key | ✅ |
| OpenRouter | `openrouter.ai` | Key override + path rewrite | ✅ |

Requests to hosts not in this list are blocked with `HTTP 403 Forbidden` (SSRF guard) unless added to `[forward_proxy].extra_hosts` (or `TOOLRECALL_FORWARD_EXTRA_HOSTS`).

### Content-Length Fix

Proxy responses now include `Content-Length`. Previously, `resp.read()` consumed the upstream body (handling chunked transfer encoding), but the response was sent without `Content-Length` and with `Connection: keep-alive`. HTTP/1.0 clients (Python `http.client`, some SDKs) hung indefinitely waiting for the body boundary. Now every non-streaming response includes `Content-Length`.

Note: Streaming responses (SSE) are relayed chunk-by-chunk and do not get `Content-Length`. They are cached only under a canonicalization profile (`X-ToolRecall-Canonicalize`): the completed stream is stored verbatim and replayed as SSE.

## Cache Key

Cache key = `SHA256(method + host + path + SHA256(body))`

Same request body + same endpoint = same cache key. A different request always produces a different key and hits the provider.

## Token Savings

The forward proxy saves **all** tokens on a cache hit — input + output. Because the request never reaches the provider, no tokens are billed.

Compare with file/terminal caching, which only saves input tokens (the output still enters the LLM context).

## Configuration

| Var | Default | Description |
|-----|---------|-------------|
| `TOOLRECALL_FORWARD_PORT` | `8569` | Proxy listen port |
| `TOOLRECALL_FORWARD_TIMEOUT` | `30` | Upstream request timeout (seconds) |
| `TOOLRECALL_FORWARD_STREAM_TIMEOUT` | `300` | Streaming request timeout |
| `TOOLRECALL_FORWARD_WORKING_SET` (or `[forward_proxy] working_set` in `toolrecall.toml`) | `true` | Reversible batched working-set eviction (default ON for OpenAI/OpenRouter; set `false`/`0` to disable everywhere) — see below |
| `TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC` (or `[forward_proxy] working_set_anthropic` in `toolrecall.toml`) | `false` | Opt-in Working Set eviction for Anthropic `/messages` (`claude` / Claude Code); also controllable via `"anthropic_enabled": true` in `working_set.json` |
| `TOOLRECALL_WORKING_SET_CONFIG` | `~/.toolrecall/working_set.json` (or `$TOOLRECALL_DATA_DIR/working_set.json`) | Optional JSON overrides for Working Set thresholds |
| `TOOLRECALL_WORKING_SET_DECISIONS` | `~/.toolrecall/working_set_decisions.jsonl` | Working Set per-turn allow/refusal audit log |
| `TOOLRECALL_WORKING_SET_STATE` | `~/.toolrecall/working_set_state.json` | Sticky eviction keys and per-conversation Anthropic pin state |
| `TOOLRECALL_FORWARD_DEDUP` (or `[forward_proxy] dedup` in `toolrecall.toml`) | `false` | Request-body dedup — see below |
| `TOOLRECALL_FORWARD_BYPASS_SAMPLED` (or `[forward_proxy] bypass_sampled`) | `false` | Bypass cache for explicit `temperature > 0` |
| `TOOLRECALL_IGNORE_GIT_CONTEXT` | `false` | Normalize agent-injected git status / user email for cross-commit replay |
| `TOOLRECALL_DEDUP_NORMALIZE` | unset | Normalize timings/timestamps/temp paths/addresses before dedup hashing (automatic under the `claude-code` and `antigravity` profiles, which also set keep-first `protect_last=0`) |
| `TOOLRECALL_KEY_TRACE_DIR` | unset | Write canonical bodies + HIT/MISS of canonical-profile streaming requests for `toolrecall keytrace` (holds prompts; local only) |
| N/A | 5 MB | Maximum POST body size |

## Request-Body Dedup (opt-in)

Agents re-paste the same tool results / file reads into every turn's request. With
`dedup = true`, the proxy rewrites `/v1/chat/completions` and `/v1/messages` POST bodies before
forwarding: duplicate large text blocks (≥ `TOOLRECALL_DEDUP_MIN_CHARS`, default
800) are replaced with a short stub pointing at the first occurrence. The first
copy is kept byte-exact, so provider-side prompt caching is unaffected; the
provider just never bills for the copies after the first.

- **Measured:** −32.3% prompt tokens / −30.0% billed cost on SWE-bench Lite × 8
  turns (billing-verified; see the README's [Input Dedup
  Hook](../README.md#input-dedup-hook) section).
- **Off by default.** The proxy forwards bodies byte-exact unless you opt in —
  request rewriting is a trust decision, not a cache lookup.
- **Per-request opt-out:** send `X-ToolRecall-No-Dedup: 1` (benchmark baseline
  arms use this header to measure both arms through the same proxy).
- **Never stubs the last N messages** (`TOOLRECALL_DEDUP_PROTECT_LAST`, default 2)
  — the model always sees the freshest context in full.
- **Fail-open:** any parse/rewrite error forwards the original body untouched.
- Scope: POST bodies ending in `/chat/completions` (OpenAI format) or `/messages` (Anthropic format), any allowlisted host — OpenRouter's `/api/v1/...` included. Bodies that aren't JSON, have no `messages` list, or contain no stubbable duplicate pass through unchanged.
- Each stub event is logged: `DEDUP: stubbed N duplicate block(s), saved ~X chars`.
- **Per-tool attribution:** Run `toolrecall dedup-stats` to view which tools'
  outputs are being stubbed and the breakdown of saved tokens per tool. See
  [CLI Reference](CLI.md#toolrecall-dedup-stats).

## Working Set Eviction

In plain English: once a long coding session grows past its provider/TTL threshold, Working Set swaps out old finished tool outputs and superseded file reads for compact pointers while keeping recent turns intact and respecting prompt-cache economics.

- **Provider-split defaults:**
  - **OpenAI / OpenRouter (`/chat/completions`): Default ON** whenever traffic routes through `:8569` (`working_set = true`; opt out with `working_set = false`, `TOOLRECALL_FORWARD_WORKING_SET=0`, or `X-ToolRecall-No-Working-Set: 1`). Prefix rewrites cost `1.0×` with no cache-write surcharge, paying back in ~1 turn and cutting DeepSWE cost by **−44.5%** (`−50.4%` prompt tokens; 4 tasks (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts)).
  - **Which policy applies:** decided per request. `/messages` is always Anthropic. On `/chat/completions`, a body with Anthropic `cache_control` blocks (e.g. Claude through OpenRouter) is treated as Anthropic too, because it pays the same cache-write premium; everything else uses the OpenAI/OpenRouter policy.
  - **Anthropic / Claude Code (`/messages`): Default OFF (opt-in)** via `[forward_proxy] working_set_anthropic = true`, `TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC=1`, or `"anthropic_enabled": true` in `working_set.json` (while respecting `working_set = false` and `X-ToolRecall-No-Working-Set: 1`). Because `ttl: "1h"` cache writes cost `20:1` vs reads at API list rates (`~40:1` in Claude CLI quota accounting), eviction delivers strong headroom (`−21.4%` to `−30.1%` peak context) while billed cost breaks even or increases on short-to-medium sessions (`+13.0%` CLI / `+7.9%` 5m / `+10.4%` 1h on 4-task DeepSWE; `−7.6%` 5m / `−4.1%` 1h / `+4.5%` CLI 1h on 40 SWE-bench issues).
- **What stays untouched:** The newest tail (`protect_last=6` turns by default), `thinking` / `redacted_thinking` blocks and signatures, active file paths/tool names, any block under `min_ephemeral_chars=384`, and (by default) **assistant `tool_calls` / `tool_use` inputs** (`evict_tool_inputs = false` by default; opt-in via `working_set.json`). Leaving assistant inputs resident prevents models such as DeepSeek from imitating prior `[toolrecall working-set]` input stubs into new tool calls (observed in live DeepSWE telemetry).
- **Auto-selected provider & TTL thresholds:**

| Provider / Cache Tier | Default | Trigger (`resident`) | Target | Min Batch | Cache-Write Ratio | Why |
|---|---|---:|---:|---:|---:|---|
| **OpenAI / OpenRouter** (`/chat/completions`) | **ON** (`working_set = true`) | `60,000` | `20,000` | `25,000` | `1.0×` | No cache-write penalty; waves pay back in ~1 turn (`−44.5%` DeepSWE cost; `−42.6%` per-turn cost from Turn 77 onward). |
| **Anthropic `5m` TTL** (`/messages`) | **OFF** (`working_set_anthropic = false`) | `30,000` | `10,000` | `15,000` | `1.25×` | Opt in for long sessions; `~12–20` post-wave turns recoup the `1.25×` write (`−7.6%` 5m API cost over 40 issues). |
| **Anthropic `ttl: "1h"`** (`/messages`) | **OFF** (`working_set_anthropic = false`) | `60,000` | `20,000` | `25,000` | `2.0×` (API) / `40:1` (CLI) | Wait until `60k` resident (~`115k–130k` real prompt tokens) when opted in so `40+` turns can amortize `1h` cache writes (`−4.1%` 1h API / `+4.5%` CLI over 40 issues at `30k`; `+10.4%` 1h API / `+13.0%` CLI at `60k` on 4 DeepSWE tasks). A reversible context-headroom lever, not a cost saver. |

- **Anthropic 4-slot pinned breakpoints:** When Anthropic Working Set is enabled, repurposes Claude Code's redundant 4th cache-control slot (`messages[-2]`) to pin the prior-wave boundary (`pin_anthropic_breakpoint=true`) and isolates per-conversation pins via `__ws_pin__:` state keys in `TOOLRECALL_WORKING_SET_STATE` so concurrent interactive Claude tabs never overwrite each other.
- **Automatic blob archiving & disk pruning:** Archived verbatim bodies default to `~/.toolrecall/ws_evicted/` (or `$TOOLRECALL_DATA_DIR/ws_evicted`) as owner-only (`0600`) `<16-hex>.txt` files holding the raw tool output, automatically refreshed on re-hit and whenever a live conversation's replayed pointers still name them (at most every 5 min), and pruned (max once every 300s) past **`7` days**, **`50 MB` total**, or **`2,000` files** (oldest first; configurable via `evict_max_age_days`, `evict_max_total_mb`, `evict_max_files` in `working_set.json`; unrelated files, subdirectories, and symlinks are never touched). Sticky evictions are scoped per conversation and replayed only into requests at least as long as the one the wave fired on, so an identical rerun sends byte-identical bodies and keeps replay hits. Sticky state caps non-pin entries at `4,000` (`64` active session pins), and `working_set_decisions.jsonl` rotates at `2 MB` keeping the latest `2,000` lines.
- **Telemetry & overrides:** Optional JSON overrides via `TOOLRECALL_WORKING_SET_CONFIG` (`~/.toolrecall/working_set.json`), per-turn allow/refusal decisions in `TOOLRECALL_WORKING_SET_DECISIONS` (`working_set_decisions.jsonl`).
- **Measured:** **Hermes/OpenRouter:** **−44.5%** billed cost, **−50.4%** prompt tokens on 4 DeepSWE tasks (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts); **−42.6%** per-turn cost after cleanup with **1-turn** payback on 8-issue SWE-bench. **Claude Code (opt-in):** **−30.1%** peak context / **−21.3%** prompt tokens on one 40-issue Sonnet session (n=1 per arm); cost roughly neutral to worse (**−4% to −8%** at API list rates but **+4.5%** in Claude CLI `cost_usd` at the `30k` trigger; **+8% to +13%** on every pricing basis at the shipped `60k` `ttl: "1h"` default, 4 DeepSWE tasks, n=1); `0` re-opens of evicted items ([BENCHMARK_SWEBENCH_SPRINT.md](BENCHMARK_SWEBENCH_SPRINT.md)).

### Related approaches

The idea of dropping old tool output from a long agent prompt is not new. Two close relatives:

| | What it removes | When | Originals kept? |
|---|---|---|---|
| **Anthropic context editing** (`clear_tool_uses_20250919`, server-side, beta) | Old tool results, optionally tool inputs (`clear_tool_inputs`) | Past a `trigger`, keeping the last `keep` tool uses and clearing at least `clear_at_least` tokens so the cache rewrite is worth it | No |
| **[Headroom](https://github.com/chopratejas/headroom)** (proxy, `ANTHROPIC_BASE_URL`) | Compresses the content of tool outputs (e.g. keeps the relevant items of a long result) | Every request | Yes, retrievable on demand |
| **ToolRecall Working Set** (this proxy) | Whole old tool results and superseded file reads (tool inputs opt-in) | In batches past a provider/TTL trigger | Yes, archived under `ws_evicted/` |

What ToolRecall adds is the cache economics: each wave is gated on estimated payback against the provider's cache-write price (`1.0×` OpenRouter, `1.25×` Anthropic `5m`, `2×` Anthropic `1h`), and on Anthropic it moves Claude Code's redundant cache breakpoint to the eviction boundary so later waves re-read the previous wave's prefix instead of re-writing the whole history (`−68%` wave cache writes in the 40-issue run). It also works for any provider from one local proxy. If you call the Anthropic API directly and control the request, context editing does the same job natively; the proxy is for clients such as Claude Code where you cannot set it.

## Stochastic Sampling Policy (opt-in)

By default, ToolRecall caches all byte-identical requests transparently, regardless
of `temperature`. For evaluation loops, self-consistency benchmarks, or best-of-N
sampling where repeated requests with explicit `temperature > 0` require fresh,
independent random draws from the provider:

- **Enable globally:** Set `bypass_sampled = true` in `[forward_proxy]` (or env
  `TOOLRECALL_FORWARD_BYPASS_SAMPLED=1`).
- **Per-request opt-in to bypass:** Send `X-ToolRecall-Bypass-Sampled: 1` header.
- **Per-request opt-in to cache:** When bypass is globally enabled, send
  `X-ToolRecall-Cache-Sampled: 1` to force caching a sampled request (e.g. for exact
  eval replay).
- Requests with greedy temperature (`temperature == 0`) or omitted temperature
  continue to be cached transparently.

## Prompt-Prefix Stability & Wire Stabilization

- **Prefix regression tracking (always-on telemetry):** For multi-turn LLM payloads (`/v1/chat/completions`, `/v1/messages`, Gemini `generateContent`), `proxy_usage.csv` records `prefix_hash` and `cache_bust_tokens` when a previously stable conversation prefix diverges mid-session. Summarize recent busts with `toolrecall stats` (`prefix_busts`).
- **Wire prefix stabilization (`stabilize_prefix = true` default):** Enabled by default via `[forward_proxy] stabilize_prefix = true` (`TOOLRECALL_STABILIZE_PREFIX=0` to disable) or per request via `X-ToolRecall-Stabilize-Prefix: 1|0`. Only historical turns (`messages[:-1]`) have volatile runtime timestamps/paths normalized; the latest turn is always forwarded byte-exact.

## Usage Log & Live Accounting

`~/.toolrecall/proxy_usage.csv` is the billed-prompt record for every proxied request (header v5,
17 columns). Beyond tokens (`prompt_tokens`, `completion_tokens`, `cache_read_tokens`,
`cache_write_tokens`), cost and prefix telemetry, it carries **attribution**:

- `agent_id` — `X-ToolRecall-Agent` header or `TOOLRECALL_AGENT_ID` env.
- `model` — the request body's `model` field.
- `session` — `X-ToolRecall-Run-Id` / `X-ToolRecall-Run`, `TOOLRECALL_RUN_ID`, else the body's
  `metadata.user_id`. Claude Code declares that as semicolon-delimited pseudo-JSON
  (`{"device_id":"…";"account_uuid":"…";"session_id":"…"}`), so the session id is extracted from
  it; clients that declare nothing leave the column empty and are counted as `unattributed`.

Attribution is telemetry only: it never enters a cache key, canonical body or dedup decision. Rows
written before v5 read back as empty attribution (no migration).

`prompt_tokens` is what the provider billed as prompt: OpenAI-compatible usage already includes the
cached prefix, while Anthropic's `input_tokens` excludes it — there the column is
`input + cache_read + cache_creation`. Mixing the two conventions understates a Claude Code turn by
the whole cache-write size.

Allowed working-set waves in `working_set_decisions.jsonl` carry `provider`, `agent`, `model` and
`session` too, which is what makes the live lane possible: `toolrecall status` and `toolrecall top`
render **Anthropic lane (24h)** from one function (`usage.anthropic_lane`) — `sent` (billed prompt
tokens, replays excluded), `kept off wire` (wave `saved_tokens` for `provider=anthropic`),
`share_pct = evicted / (sent + evicted)`, plus `replays`/`replay_tokens` for requests answered from
`api_cache` without touching the provider. Treat it as context headroom, not a dollar saving: 1h
cache writes cost 20:1 against reads.

## Outbound Egress Credential Guard (opt-in)

Configured via `[security] egress_mode` (`off | warn | redact | block`, default `off`, env `TOOLRECALL_EGRESS_MODE`) and `[security] egress_allow_rules` (`TOOLRECALL_EGRESS_ALLOW_RULES`). Scans outbound POST proxy payloads and multiplexed MCP arguments against anchored credential patterns (API keys, GitHub PATs, AWS access keys, PEM private keys, Slack tokens) without storing matched secrets. In `block` mode, proxy requests return HTTP `400` and MCP calls return a security error; all findings record an `egress_guard` event.

## Starting

The proxy starts **automatically** with `toolrecall daemon`. It is part of the daemon process.

To run standalone:
```bash
toolrecall serve                 # default port 8569
toolrecall serve --port 9000     # custom port
```

## Security

- Binds to `127.0.0.1` only — no network exposure
- Never falls back to plaintext HTTP for known API hosts
- Authorization headers are preserved and forwarded to the real API
- Cache database (`~/.toolrecall/cache.db`) is chmod 600