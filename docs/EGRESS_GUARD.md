# Egress Guard

Stops credentials from leaving the machine inside an LLM request or an MCP
tool call: an agent that has read a `.env` file or a shell history can paste a
live API key into its next prompt. Off by default. Code:
`toolrecall/egress.py`.

## What is scanned

- **Forward proxy:** the body of every outbound `POST`, after dedup and prefix
  stabilisation, before it is forwarded.
- **MCP multiplexer:** the arguments of every multiplexed tool call
  (`mcp_call` and gateway tools), before the downstream server sees them.

File reads served to the agent are not scanned; the sensitive-file blocklist
already keeps `.env`, `~/.ssh` and similar files out ([SECURITY.md](../SECURITY.md)).

## Rules

High-precision patterns anchored on provider prefixes, so commit SHAs, UUIDs
and ordinary code do not match:

| Rule | Matches |
|---|---|
| `anthropic_api_key` | `sk-ant-api03-…`, `sk-ant-admin01-…` |
| `openai_api_key` | `sk-proj-…`, `sk-svcacct-…`, `sk-None-…` |
| `openrouter_api_key` | `sk-or-v1-<hex>` |
| `github_token` | `ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_` tokens, `github_pat_…` |
| `aws_access_key` | `AKIA…` / `ASIA…` access key IDs |
| `private_key_pem` | `-----BEGIN … PRIVATE KEY-----` |
| `slack_token` | `xoxb-`, `xoxa-`, `xoxp-`, `xoxr-`, `xoxs-` tokens |

Legacy `sk-…` keys without a prefix and generic passwords are deliberately not
matched: the false-positive rate on source code would be too high.

## Modes

```toml
[security]
egress_mode = "warn"                  # off | warn | redact | block
egress_allow_rules = ["aws_access_key"]   # rules to skip
```

| Mode | Proxy request | MCP call |
|---|---|---|
| `off` (default) | not scanned | not scanned |
| `warn` | forwarded unchanged, event recorded | runs unchanged, event recorded |
| `redact` | each match replaced by `[TOOLRECALL_REDACTED:<rule>]`, then forwarded | arguments redacted, then the call runs |
| `block` | refused with HTTP `400` and the matching rule names | refused with a security error |

Env overrides: `TOOLRECALL_EGRESS_MODE`, `TOOLRECALL_EGRESS_ALLOW_RULES`
(comma-separated). An unknown mode counts as `off`.

## What is recorded

Every match is counted under the `egress_guard` category in
`toolrecall stats` (a block counts as a "hit"); MCP events carry the
`server/tool`, proxy events the rule names. The category is kept out of the
cache hit rate. The matched secret itself is never logged or stored.

## Limits

- Regex, not a classifier: an encoded, split or unknown-format secret passes.
- `redact` changes the request, so it also changes its cache key; a redacted
  request never replays an unredacted one.
- It covers traffic that goes through ToolRecall. An agent calling a provider
  directly bypasses it.
