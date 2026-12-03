# Forward Proxy — Cache LLM API Responses

The forward proxy intercepts HTTP requests to LLM providers, caching responses so repeat requests cost zero tokens. On cache hit the provider never receives the request.

**What it saves.** Request caching needs a byte-identical request, so replay hits come from **repeat runs of the same task on unchanged code** (CI, evals), not interactive chat. For **long single or continuous coding sessions**, **Working Set Eviction** is **default ON for OpenAI/OpenRouter** (`60k` trigger) and **default OFF (opt-in) for Anthropic/Claude** (`[forward_proxy] working_set_anthropic = true`, `30k` `5m` / `60k` `ttl: "1h"`). *(Convention across all tables: negative `%` = lower cost/tokens than baseline; positive `%` = higher.)*

| Workload | Mechanism | Impact |
|----------|-----------|--------|
| Claude Code, identical rerun (5 SWE-bench Lite tasks, Sonnet) | Response replay (`claude-code` profile) | **$0** on rerun (**−45% / −72%** cumulative after 2 / 4 runs) |
| First run / short interactive chat (< 30k–60k tokens) | — | none (~0%; Working Set stays inactive below trigger) |
| Hermes / OpenRouter (`deepseek-v4.1-flash-1017`), 4-task DeepSWE continuous | Proxy Working Set (default ON) | **−44.5%** billed cost (`$0.3858` vs `$0.6946`), **−50.4%** prompt tokens, **−50.8%** peak context (`210.9k` vs `428.8k`), **−30.8%** wall time (n=1 per arm; the baseline hit `3` task timeouts vs `0` and passed `3/4` vs `2/4`, so part of the cost gap comes from the timeouts) |
| Hermes / OpenRouter (`deepseek-v4.1-flash`), 8-issue SWE-bench | Proxy Working Set (default ON) | **−42.6%** per-turn cost after eviction (`82.8k → 42.7k` tokens), **1-turn** cache-rewrite payback |
| Claude Code, long sessions (`sonnet`, measured at `30k` & `60k`) | Proxy Working Set (opt-in) | Headroom, not cost: **−30.1%** peak context, **−21.3%** prompt tokens (`40` issues, n=1; `−7.6%` 5m / `−4.1%` 1h API, **`+4.5%`** CLI); in an `n=3` 3-tier matrix (`evict_tool_inputs=true`), `i20` cut peak `−20.5%` at **`+26.3%`** CLI (`+11.7%` 1h API), `i40` cut peak `−16.4%` at **`−0.5%`** CLI (`−5.7%` 1h API, pass `32.7` vs `35.0/40`). At `60k` `1h` on 4 DeepSWE tasks (n=1): `+7.9%` / `+10.4%` API, `+13.0%` CLI |

Sources: `bench/results/CLAUDE_CODE_INTEGRATIONS_REPORT.md` and [Benchmarks Part 3](BENCHMARK.md#part-3--swe-bench-lite-sprints-hermes-antigravity-claude-code). Any commit breaks replay in the default `claude-code` profile (git status and recent SHAs are in Claude Code's first prompt); the `claude-code-nogit` profile replays commits that leave the files the run reads untouched (measured −100%, 44/44 calls). Replays repeat failures (`toolrecall replay forget <run>`). The −31% on the 450-turn bugfix workload in [Benchmark](BENCHMARK.md#part-1--three-arm-context-efficiency-benchmark) comes from the Context Tracker, not from this proxy.

The proxy's savings are **additive to any provider's prefix caching** — it caches at the request level (identical request body → $0) while prefix caching discounts at the billing level (tokens already seen → lower rate). They work at different layers. No model lock-in.

## How It Works

1. **Point any SDK** at the proxy with the upstream **named in the base URL**: `http://127.0.0.1:8569/t/<provider host>/...`
2. Proxy **forwards only to the upstream you named** — it never guesses one from the path or the API key
3. On **cache miss**: forwards to the real API, stores response, returns it
4. On **cache hit**: returns cached response directly — no API call, zero tokens

## Agent-Agnostic Setup (one-time)

Set these env vars so every tool on the machine routes through the proxy:

```bash
# In ~/.profile, ~/.bashrc, or /etc/environment
export OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1
export ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com
```

Any agent (Hermes, OpenCode, curl) that reads these env vars will transparently route through the proxy. Aider takes the URL as `--openai-api-base` / `AIDER_OPENAI_API_BASE`.

> **Keep this per-shell — never in Claude's settings files.** Setting
> `env.ANTHROPIC_BASE_URL` in `~/.claude/settings.json` (or a project
> `.claude/settings.json`) makes the override *global*: it applies to every Claude
> Code invocation and disables features that require the official endpoint.
> `claude remote-control` exits immediately with *"Remote Control is only available
> when using Claude via api.anthropic.com"*. Use the `export` above; for Remote
> Control pass a scoped overlay to the verb instead
> (`toolrecall hook claude rc-settings --out ~/.config/toolrecall/claude-rc.settings.json`,
> then `claude remote-control --settings <file> …` — the flag must come **after**
> the verb). `toolrecall doctor claude` flags a settings-file override.

For **Hermes Agent** specifically:

```bash
toolrecall proxy attach   # keeps your provider: base_url -> http://127.0.0.1:8569/t/<provider host>/...
```

## Naming the upstream (no guessing)

The proxy forwards a request only to an upstream the client named explicitly:

| How | Example | For |
|---|---|---|
| Base URL prefix `/t/<host[:port]>` | `ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com` | any agent: it only needs a base-URL setting |
| | `OPENAI_BASE_URL=http://127.0.0.1:8569/t/openrouter.ai/api/v1` | OpenRouter (its real `/api/v1` path) |
| | `OPENAI_BASE_URL=http://127.0.0.1:8569/t/127.0.0.1:8080/v1` | a local llama.cpp / vLLM / Ollama server (add it to `extra_hosts`) |
| `X-Target-Host` header | `X-Target-Host: api.openai.com` | clients that can send custom headers |

The `/t/<host>` prefix is stripped before forwarding (`/t/api.openai.com/v1/chat/completions` → `api.openai.com/v1/chat/completions`). A named upstream is final: neither the path nor the API-key prefix can redirect it. The host must still be on the allowlist below.

**Without a named upstream the request is refused locally** with `HTTP 400` and no connection is opened. Local servers speak the same OpenAI-compatible paths (`/v1/chat/completions`) as the cloud providers, so guessing the provider from the path sent local-model traffic and the local API key to `api.openai.com`. The old guess (path → host, `sk-or-` / `sk-ant-` / `xai-` key prefix → host, OpenRouter `/v1` → `/api/v1` rewrite) remains only as an explicit opt-in: `[forward_proxy] implicit_routing = true` or `TOOLRECALL_FORWARD_IMPLICIT_ROUTING=1`.

`toolrecall proxy attach` writes the `/t/<host>` form into the Hermes config from its current `base_url` (or from the documented endpoint of its `provider:`), so the provider you configured stays the one you reach.

## Usage

### OpenAI-compatible SDKs
```bash
export OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1
```

### Anthropic SDK
```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com
```

### Claude Code (headless repeat runs)
Claude Code streams every request; streaming requests are cached only under a
canonicalization profile. Without it you get relay and usage logging, but 0 hits.
```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com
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
export OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1  # or provider-specific base URL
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

| Provider | Host | Base URL (`http://127.0.0.1:8569` + …) | Status |
|----------|------|---|--------|
| OpenAI | `api.openai.com` | `/t/api.openai.com/v1` | ✅ |
| Anthropic | `api.anthropic.com` | `/t/api.anthropic.com` | ✅ |
| Google Gemini | `generativelanguage.googleapis.com` | `/t/generativelanguage.googleapis.com` | ✅ |
| DeepSeek | `api.deepseek.com` | `/t/api.deepseek.com/v1` | ✅ |
| xAI | `api.x.ai` | `/t/api.x.ai/v1` | ✅ |
| Mistral | `api.mistral.ai` | `/t/api.mistral.ai/v1` | ✅ |
| Groq | `api.groq.com` | `/t/api.groq.com/openai/v1` | ✅ |
| Together | `api.together.xyz` | `/t/api.together.xyz/v1` | ✅ |
| OpenRouter | `openrouter.ai` | `/t/openrouter.ai/api/v1` | ✅ |

Named upstreams not in this list are refused with `HTTP 403 Forbidden` (SSRF guard) unless added to `[forward_proxy].extra_hosts` (or `TOOLRECALL_FORWARD_EXTRA_HOSTS`).

### Content-Length Fix

Proxy responses now include `Content-Length`. Previously, `resp.read()` consumed the upstream body (handling chunked transfer encoding), but the response was sent without `Content-Length` and with `Connection: keep-alive`. HTTP/1.0 clients (Python `http.client`, some SDKs) hung indefinitely waiting for the body boundary. Now every non-streaming response includes `Content-Length`.

Note: Streaming responses (SSE) are relayed chunk-by-chunk and do not get `Content-Length`. They are cached only under a canonicalization profile (`X-ToolRecall-Canonicalize`): the completed stream is stored verbatim and replayed as SSE.

## Cache Key

Cache key = `SHA256(method + host + path + SHA256(body) + "\x00auth:" + auth_scope)`

`auth_scope` is a mandatory one-way `SHA256` digest computed from normalized caller credentials — auth headers (`Authorization`, `x-api-key`, `api-key`, `x-goog-api-key`, `Cookie`) and sensitive query params (`key`, `api_key`, `apikey`, `token`, `access_token`, `auth`, `secret`) — or `"anonymous"` when none are supplied (direct 4-arg callers to `api_request_hash()` without `auth_scope` stay byte-identical). Different credentials never share `api_cache` entries (no opt-out). Within the same credential scope, the same request body and endpoint produce the same key; a different request misses and forwards upstream.

- **Mutating, stateful & Gemini streaming requests:** `PUT`, `DELETE`, `PATCH`, stateful endpoints (`/batches`, `/files`, `/uploads`, `/assistants`, `/threads`, `/runs`, `/fine_tuning`, `/operations`, `/jobs`, `/moderations`, `/realtime`), and Gemini SSE streaming (`:streamGenerateContent` or `?alt=sse`) always bypass `api_cache` and stream teeing, while still enforcing SSRF host allowlisting and (for `POST`/`PUT`/`PATCH`) Egress Guard scanning.
- **Unknown canonicalization profiles:** An unrecognized `X-ToolRecall-Canonicalize` value falls back to the raw body and clears `canonical_profile` so streaming requests are not tee'd under an invalid profile.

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

With `[forward_proxy] dedup = true` the proxy replaces repeated large text
blocks in `/chat/completions` and `/messages` bodies with a short stub pointing
at the first copy, which stays byte-exact for prompt caching. Off by default;
`X-ToolRecall-No-Dedup: 1` opts a request out. Details, knobs and measured
savings: [Input Dedup](DEDUP.md).

## Working Set Eviction

Once a long session's resident context passes a provider/TTL trigger, the
proxy swaps old completed tool outputs and superseded file reads for pointers
to archived copies. **Default ON for OpenAI/OpenRouter, opt-in for
Anthropic/Claude** (`working_set_anthropic = true`). Opt out per request with
`X-ToolRecall-No-Working-Set: 1`. Thresholds, what is never evicted, blob
archive and pruning, measured results: [Working Set Eviction](WORKING_SET.md).

### Related approaches

Anthropic context editing and Headroom are compared in
[Working Set Eviction — Related approaches](WORKING_SET.md#related-approaches).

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
  it; clients that declare nothing leave the column empty and are counted as `unattributed`. The body's
  top-level `session_id` is read too. A Working Set clean-up is tagged with the same session as its
  request, so the next response can measure it exactly.

Attribution is telemetry only: it never enters a cache key, canonical body or dedup decision. Rows
written before v5 read back as empty attribution (no migration).

`prompt_tokens` is what the provider billed as prompt: OpenAI-compatible usage already includes the
cached prefix, while Anthropic's `input_tokens` excludes it — there the column is
`input + cache_read + cache_creation`. Mixing the two conventions understates a Claude Code turn by
the whole cache-write size.

Allowed working-set waves in `working_set_decisions.jsonl` carry `provider`, `agent`, `model` and
`session` too, which is what makes the live lane possible: `toolrecall status` and `toolrecall top`
summarise the 24h traffic per agent and provider (`agent_activity.collect`, which calls
`usage.anthropic_lane(measured_only=True, agent=…, hosts=…, provider=…)`, so a wave the
provider never measured counts 0 there) — `sent` (billed prompt
tokens, replays excluded), `kept off wire` (wave `saved_tokens` for `provider=anthropic`),
`share_pct = evicted / (sent + evicted)`, plus `replays`/`replay_tokens` for requests answered from
`api_cache` without touching the provider. Across `status`, `top`, `lane_savings`, and `trend`,
Working Set eviction, proxy inline dedup, agent-provenance read stubs, and API cache replays are
reported as separate mechanisms. `HIT` rows record `cost_usd = 0.0` and `cache_discount_usd = 0.0`
and skip `dedup_stats` so replays never double-count; sensitive query parameters (`?key=`, `?token=`,
etc.) are redacted to `REDACTED` in `proxy_usage.csv`, `api_cache` metadata, and proxy logs while
forwarding the raw path upstream. Treat Working Set on Anthropic as context headroom, not a dollar
saving: 1h cache writes cost 20:1 against reads.

## Outbound Egress Credential Guard (opt-in)

Configured via `[security] egress_mode` (`off | warn | redact | block`, default `off`, env `TOOLRECALL_EGRESS_MODE`) and `[security] egress_allow_rules` (`TOOLRECALL_EGRESS_ALLOW_RULES`). Scans outbound `POST`, `PUT`, and `PATCH` proxy payloads and multiplexed MCP arguments against anchored credential patterns (API keys, GitHub PATs, AWS access keys, PEM private keys, Slack tokens) without storing matched secrets. In `block` mode, proxy requests return HTTP `400` and MCP calls return a security error; all findings record an `egress_guard` event.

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
- `api_cache` keys include a mandatory one-way SHA-256 credential digest (`_auth_scope`), so separate API keys/cookies never share cache entries and plaintext credentials are never persisted
- Sensitive query parameters (`?key=`, `?token=`, etc.) are scrubbed to `REDACTED` in proxy logs, `proxy_usage.csv`, and `api_cache` metadata (only the upstream forward receives the raw query)
- Cache database (`~/.toolrecall/cache.db`) is chmod 600