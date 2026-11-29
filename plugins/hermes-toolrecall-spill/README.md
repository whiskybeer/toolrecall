# `toolrecall-spill` Hermes Plugin

External Hermes plugin that hooks `transform_tool_result` to spill oversized
tool outputs (`terminal`, `read_file`, `session_search`, `search_files`, etc.)
into ToolRecall's `recall_cache` before they enter the prompt.

Living under `~/.hermes/plugins/toolrecall-spill` keeps it outside the
`hermes-agent` git checkout so it survives `hermes update`.

## Opt-In Installation

1. Copy the plugin into `~/.hermes/plugins/toolrecall-spill`:

```bash
mkdir -p ~/.hermes/plugins/toolrecall-spill
cp plugins/hermes-toolrecall-spill/plugin.yaml ~/.hermes/plugins/toolrecall-spill/plugin.yaml
cp plugins/hermes-toolrecall-spill/__init__.py ~/.hermes/plugins/toolrecall-spill/__init__.py
```

2. Enable `toolrecall-spill` in `~/.hermes/config.yaml` (and make sure `toolrecall` MCP exposes `recall_get` without `--multiplexer-only` if you want lossless page-ins):

```yaml
plugins:
  enabled:
    - toolrecall-spill
```

3. Enable `[spill]` in `~/.config/toolrecall/toolrecall.toml`:

```toml
[spill]
enabled = true
max_bytes = 4096
ttl = 86400
```

4. Restart the ToolRecall daemon (so it loads `[spill]`) and start a new Hermes
   session.

## Safety & Fail-Open Guarantees

- If ToolRecall is not running, `[spill].enabled = false`, the payload is below
  `max_bytes`, or an IPC error occurs, the hook returns `None` and Hermes keeps
  the original tool output untouched.
- If `[spill].max_bytes` is configured below 4096 bytes, set
  `TOOLRECALL_SPILL_MIN_BYTES` to match so the plugin forwards payloads smaller
  than 4096 bytes to the daemon.
