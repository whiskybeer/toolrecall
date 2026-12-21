# Input Dedup

Removes repeated content blocks from LLM requests before they are billed.
One algorithm (`toolrecall/dedup.py`), two places to run it: the built-in
[forward proxy](FORWARD_PROXY.md) or a LiteLLM gateway hook
(`toolrecall/adapters/litellm.py`). Off by default.

> **TL;DR:** AI agents re-read the same files over and over, and every read pastes that file into the message they send to the model. This hook removes the repeated copies before they're billed — cutting input tokens with cost measured, not estimated.

**Why this matters, in plain English.** When an agent works on a task it re-reads the same files many times, and each read sends that file's contents to the model again. On a long session the same file can be sent five, ten, twenty times — and normal billing charges you for *every* copy. The hook keeps the **first** copy (so the model still has the information, and the provider's own caching stays intact) and turns every later repeat into a short note like *"same content as before — see message 4."* You pay for each block once, not once per read. How much you save depends on your agent: one that re-reads the same files a lot saves the most.

| Metric (80 req/arm, SWE-bench Lite × 8 turns) | WITH dedup | WITHOUT dedup | Saved |
|---|---|---|---|
| **Total prompt tokens** | 282,688 | 417,256 | **134,568 (−32.3%)** |
| **Billed cost (OpenRouter)** | $0.0134 | $0.0191 | **$0.0057 (−30.0%)** |

**Prefix caching preserved.** Effective per-token rate is near-identical between arms (Δ $0.0015/M) — the keep-first design stubs only *later* duplicates, so each block's first occurrence is byte-identical to the non-dedup arm. The honest shape of the method: it saves on *re-reads* (savings appear from turn 4, growing to **−49.9%** by turn 8), not first reads.

**Honesty (stated explicitly):** token savings are **billing-verified**; **task-quality is not**. A SWE-bench pass@1 A/B was attempted but inconclusive (the baseline model scored 0 on the chosen tasks even in isolation), so the defensible claim is: *"the hook removes wasted input tokens; its effect on task success is unverified."* Savings are also workload-dependent — an agent that rewrites whole files each turn saves less.

**Scope — what this hook is not.** Savings here exist only on content the agent *re-sends*. This hook is not the delta/eviction layer that produces the endurance numbers above: a harness that keeps state internally and never re-sends tool output has nothing to stub, and should expect **0%** — the same reason it does nothing on Claude Code. Measure your own duplicate ratio before assuming a saving.

**Zero-trust customer triage:** `bench/litellm_dedup/measure_duplicates.py` measures *your own* duplicate ratio from a JSONL export of your request bodies, entirely inside your perimeter, no network, no API key — so you know what you'd save before any pilot. It reports volume stubbable, deliberately *not* billed-$, because real savings depend on prefix-cache economics.

**Two ways to run it** — same algorithm (`toolrecall.dedup`), same knobs (`TOOLRECALL_DEDUP_MIN_CHARS`/`_PROTECT_LAST`/`_MEDIA`), same `X-ToolRecall-No-Dedup` opt-out semantics:

| | Built-in proxy dedup | LiteLLM gateway hook |
|---|---|---|
| Where | ToolRecall's own forward proxy (`:8569`) — the one your `base_url` already points at | A separate [LiteLLM Proxy](https://docs.litellm.ai/docs/proxy/quick_start) in front of the provider |
| Enable | `[forward_proxy] dedup = true` (or env `TOOLRECALL_FORWARD_DEDUP=1`), restart daemon | `litellm_settings: callbacks: toolrecall.adapters.litellm.handler` in LiteLLM's `proxy_config.yaml` |
| Streaming requests | ✅ rewritten before the stream relay | ⚠️ LiteLLM bypasses `async_pre_call_hook` on some paths (see adapter docstring) |
| Extra process | none | LiteLLM Proxy |
| Attribution stats | `toolrecall dedup-stats` | — |

The built-in path was verified end-to-end against live OpenRouter billing through `:8569`: a two-turn conversation re-pasting a ~1,141-token tool result billed 1,245 prompt tokens on turn 2 with dedup vs 2,217+ without — turn 2's *billed cost* stayed ≈ turn 1's because the keep-first prefix remains byte-identical to provider prompt caching.

## Proxy behaviour in detail

Agents re-paste the same tool results / file reads into every turn's request. With
`dedup = true`, the proxy rewrites `/v1/chat/completions` and `/v1/messages` POST bodies before
forwarding: duplicate large text blocks (≥ `TOOLRECALL_DEDUP_MIN_CHARS`, default
800) are replaced with a short stub pointing at the first occurrence. The first
copy is kept byte-exact, so provider-side prompt caching is unaffected; the
provider just never bills for the copies after the first.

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
  outputs are being stubbed and the breakdown of saved tokens per tool (Anthropic
  `tool_use` / `tool_result` blocks are attributed to their matching tool name via
  `tool_use_id`, not bucketed under `user`, and `api_cache` HIT replays do not
  double-count `dedup_stats`). See
  [CLI Reference](CLI.md#toolrecall-dedup-stats).

## Knobs

| Setting | Default | Effect |
|---|---|---|
| `[forward_proxy] dedup` / `TOOLRECALL_FORWARD_DEDUP` | `false` | Enable in the forward proxy |
| `TOOLRECALL_DEDUP_MIN_CHARS` | `800` | Smallest block that can be stubbed |
| `TOOLRECALL_DEDUP_PROTECT_LAST` | `2` | Trailing messages never stubbed (`0` for the `claude-code` / `antigravity` profiles or with `TOOLRECALL_DEDUP_NORMALIZE`) |
| `TOOLRECALL_DEDUP_MEDIA` | off | `1` also dedups media blocks |
| `X-ToolRecall-No-Dedup: 1` | — | Per-request opt-out (benchmark baselines use it) |

Full methodology and raw data: [LiteLLM Dedup Benchmark](../bench/litellm_dedup/README.md).
