# Configuration Reference — `config.toml`, the `toolrecall/config/` Loader, and Environment Variables

ToolRecall uses a single configuration file (`config.toml`) loaded by the `toolrecall/config/` package.  
All settings have defaults — you only need to override what you want to change.

## File: `toolrecall/config.toml`

The package-default config shipped with ToolRecall. Located at `toolrecall/config.toml` in the package directory. Users can override it via `~/.config/toolrecall/toolrecall.toml` or `toolrecall init`.

### Sections

| Section | Purpose | Key Options |
|---------|---------|-------------|
| `[paths]` | Data file locations | `cache_db`, `knowledge_db`, `skill_dirs` |
| `[storage]` | Backend engine (`sqlite`, `libsql` or `libsql-sync`) + Turso sync | `backend`, `libsql_db`, `sync_enabled`, `sync_url`, `sync_token`, `sync_interval`, `turso_api_base`; `db_path` (path the periodic integrity check runs against; defaults to `[paths].cache_db`) |
| `[cache]` | Cache TTLs, sizes and hashing | TTLs: `file_ttl` (`-1` = until mtime changes), `terminal_default_ttl` (default `300`), `stale_while_revalidate`, `adaptive_ttl`, `adaptive_factor`, `adaptive_max_ttl`, `fuzzy_ttl_match`, `fuzzy_threshold`. Sizes: `max_file_mb` (largest cached file, default `5`), `max_memory_mb` (daemon in-memory LRU, default `20`), `api_cache_max_body_mb` (largest forward-proxy response stored, default `2`; a larger body is skipped whole, never truncated), `vacuum_min_free_mb` (GC only runs `VACUUM` when at least this much — default `32` — and ≥ 20 % of the file is free). Reads: `incremental_reads`, `incremental_paths`, `incremental_min_bytes`, `delta_reads`, `delta_min_saving_ratio`. Other: `hash_algorithm`, `log_shell_fallback`, `failure_ledger`, `access_log_keep`, `access_log_prune_interval`, `access_log_money_keep_days`. `skill_ttl` (`skill_view` cache: `-1` = until a skill file changes or is added/removed, `0` = never cache, `N` = also expire after N s) |
| `[cache.terminal_ttls]` | Per-command TTL overrides | Any command as key, TTL in seconds as value |
| `[cache.file_ttls]` | Per-path TTL overrides (files, folders, file types) | Glob or exact path as key, TTL in seconds as value |
| `[norm]` | Semantic key normalization | `enabled`, `sort_lists`, `strip_strings`, `canonical_commands` |
| `[resilience]` | Coalescing / retry / circuit breaker (all opt-in) | `coalescing`, `coalescing_window`, `retry`, `retry_max_attempts`, `retry_backoff_base`, `circuit_breaker`, `cb_failure_threshold`, `cb_window`, `cb_open_seconds` |
| `[nginx]` | `toolrecall nginx` reverse-proxy template | `site_name` (location prefix + output file `~/.toolrecall/nginx-<site_name>.conf`, default `toolrecall`), `domain` (`server_name`, default `localhost`), `ssl` (HTTPS server + HTTP→HTTPS redirect, default `false`), `ssl_cert` / `ssl_key` (default: Let's Encrypt paths for the first domain). `github` is accepted for old configs and ignored |
| `[security]` | MCP security gates, symlink policy, egress guard | `tool_access_control`, `dangerous_tool_keywords`, `cognitive_check_enabled`, `ast_check_enabled`; `allow_symlink_escapes` (default `false` = strict realpath containment; `true` lets a symlink inside an allowed directory point outside it — only for distro/venv layouts that need it); `egress_mode` (`off`\|`warn`\|`redact`\|`block`, default `off`) and `egress_allow_rules` — scan outbound proxy payloads and multiplexed MCP arguments for credentials ([Forward Proxy](FORWARD_PROXY.md)) |
| `[mcp]` | MCP file/terminal access | `allowed_paths`, `allow_terminal`, `allow_invalidate`, `emit_context_hints`, `allowed_terminal_commands`; `require_validator` (default `false`; `true` = an MCP cache row without an ETag is reported as a miss instead of served on a TTL guess — see [MCP Cache Policy](MCP_CACHE_POLICY.md)) |
| `[mcp.clients."<name>"]` | Per-client policy and context hints | See [Per-client context hints](#per-client-context-hints-mcpclients) |
| `[mcp_multiplex]` | MCP Multiplexer settings — optional layer; only enable when multiple agent sessions share the daemon or the agent lacks native MCP config (see [MCP_MULTIPLEXER.md](MCP_MULTIPLEXER.md)) | `enabled`, `gateway`, `gateway_exclude`, `gateway_exclude_tools`, `servers`, `servers_config`, `idle_minutes`, `default_ttl`, `transparent_cache`, `fetch_revalidate`, `scoped_env` (each server gets a minimal environment plus only its `env_passthrough` secrets; default off) |
| `[mcp_multiplex.servers_config]` | Custom server overrides | Any server name with `command`, `args`, `env`, `ttl` |
| `[sources]` | Knowledge DB scanning | `scan_dirs` (default: `<agent_home>/memories` + `<agent_home>/skills` via `AGENT_HOME`/`[paths].agent_home`), `scan_extensions`, `scan_ignore`, `max_file_kb` |
| `[[sources.remote]]` | Opt-in remote doc sources for the knowledge base — array of tables; local-first, nothing is fetched unless configured (see [REMOTE_SOURCES.md](REMOTE_SOURCES.md)) | `name`, `kind` (`llms_full`\|`urls`), `url`, `urls`, `base_url`, `path_strip`, `max_pages`, `max_bytes`, `timeout`, `robots` |
| `[sources.memory]` | Agent memory indexing | `enabled` |
| `[[sources.knowledge]]` | Extra local directories for the knowledge DB — array of tables | `path`, `source` (name; default: directory basename), `extensions` (default `[".md"]`) |
| `[docs]` | Knowledge DB (FTS) index freshness + compaction | `index_ttl` (seconds, default `86400`, `0` = never auto-refresh; env `TOOLRECALL_DOCS_INDEX_TTL`); auto-compact: `compact` (default `true`), `compact_ratio` (default `5.0` — FTS must exceed content × 5), `compact_min_fts_mb` (default `50` — and exceed 50 MB absolute), `compact_vacuum` (default `true`; `false` = rebuild FTS only, file shrinks at the next VACUUM). Env: `TOOLRECALL_DOCS_COMPACT`, `TOOLRECALL_DOCS_COMPACT_RATIO`, `TOOLRECALL_DOCS_COMPACT_MIN_FTS_MB`, `TOOLRECALL_DOCS_COMPACT_VACUUM` |
| `[recall]` | Recall Tier (lossless-recoverable eviction) — [RECALL_TIER.md](RECALL_TIER.md) | `enabled` (opt-in, default `false`), `ttl` (seconds until a recalled block expires, default `0` = never), `summarizer` (Phase 2) |
| `[spill]` | Spill-at-write-time: oversized tool outputs are stored in `recall_cache` and replaced by a head+tail preview with a `recall_get` pointer — [SPILL_OUTPUT.md](SPILL_OUTPUT.md) | `enabled` (default `false`), `max_bytes` (threshold, default `4096`, minimum `512`), `ttl` (default `86400`, `0` = never), `compact` (semantic previews via `toolrecall.compact`, default `false`), `tools` (allowlist replacing the built-in spill tools), `exclude_tools`, `file_dir` (also write each full output as a readable file) |
| `[shim]` | OS-level `.pth` shim | `exclude_prefixes` (paths the shim never caches; default `/proc`, `/sys`, `/dev` + the agent home; `[]` = cache everything), `tag_source` (`auto`\|`always`\|`never` — whether shim hits count toward the context tier), `stub_ttl`, `stub_max_consecutive` (default `5`), `required_venvs` — see [stub TTL](#unchanged-file-stub-ttl-shimstub_ttl) and [shim verification](#shim-verification-shimrequired_venvs) |
| `[tracker]` | Context Tracker — [CONTEXT_TRACKER.md](CONTEXT_TRACKER.md) | `ignore_read_prefixes` (never counted as agent reads; default: agent session-transcript and cache dirs + `~/.toolrecall`), `persist_ttl` (seconds a persisted read-set snapshot stays restorable after a daemon restart, default `21600`; `0` = never restore), `post_compaction_window` (reads after a compaction that count toward the handoff manifest, default `10`) |
| `[network]` | Shared network daemon — one warm cache for a team over TCP (opt-in) | `enabled` (default `false`), `bind` (default `127.0.0.1`; private ranges allowed, public addresses refused unless `allow_public`), `port` (default `8570`), `token` (HMAC pre-shared secret; empty = listener stays off; prefer `TOOLRECALL_NETWORK_TOKEN`), `tls`, `tls_cert`, `tls_key`, `allow_public`. Design: [ARCHITECTURE.md §3.3](ARCHITECTURE.md); threat model: [SECURITY.md](../SECURITY.md) |
| `[network.clients."<token-id>"]` | Per-token policy for remote clients (default-deny: an unlisted token-id gets no paths, no terminal) | `token`, `allowed_paths`, `allow_terminal`, `allowed_terminal_commands` |
| `[log]` | Rotating, payload-free log (`toolrecall logs` reads the same file) | `file` (default `~/.toolrecall/logs/toolrecall.log`), `level` (default `INFO`), `max_days` (default `7`). `TOOLRECALL_LOG_FILE` / `_LEVEL` / `_MAX_DAYS` win |
| `[update]` | Auto-update — see [Auto-Update](#auto-update-update) | `enabled`, `check_interval_hours`, `index_url`, `auto_apply` |
| `[forward_proxy]` | Forward proxy port, working-set eviction, request-body dedup + sampling policy | `port` via `TOOLRECALL_FORWARD_PORT` env; `working_set` (default `true`) = reversible batched eviction of stale reads and tool outputs for OpenAI/OpenRouter (`60k/20k/25k`; `TOOLRECALL_FORWARD_WORKING_SET`, opt out via `false` or `X-ToolRecall-No-Working-Set: 1`; assistant `evict_tool_inputs` is opt-in via `working_set.json`); `working_set_anthropic` (default `false`) = opt-in Working Set for Anthropic `/messages` (`TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC`, uses `30k/10k/15k` 5m / `60k/20k/25k` `1h` + 4-slot pinned breakpoints); `working_set_gemini` (default `false`) = opt-in Working Set for native Gemini REST (`TOOLRECALL_FORWARD_WORKING_SET_GEMINI`, `60k/20k/25k`); `dedup` (default `false`) = stub duplicate large text blocks in POST bodies before billing (`TOOLRECALL_FORWARD_DEDUP`); `bypass_sampled` (default `false`) = bypass cache for explicit `temperature > 0` (`TOOLRECALL_FORWARD_BYPASS_SAMPLED`, headers `X-ToolRecall-Bypass-Sampled` / `X-ToolRecall-Cache-Sampled`). `stabilize_prefix` (default `true`, `TOOLRECALL_STABILIZE_PREFIX`); `canonicalize_default` (profile applied to requests without an `X-ToolRecall-Canonicalize` header, default `""` = header opt-in only — see [Canonicalization](CANONICALIZATION.md)); `extra_hosts` (additional trusted upstream hosts — the SSRF allowlist is default-deny, so a custom OpenAI-compatible gateway such as Azure, LiteLLM, vLLM or Ollama is only forwarded to once listed; also `TOOLRECALL_FORWARD_EXTRA_HOSTS`); `implicit_routing` (default `false`) = without `X-Target-Host` the proxy never guesses a provider from the path or key prefix and answers 400 locally (`TOOLRECALL_FORWARD_IMPLICIT_ROUTING`). `TOOLRECALL_FORWARD_ONLY_HOSTS` restricts forwarding to a comma-separated host allowlist. Only `working_set` (OpenAI/OpenRouter) and `stabilize_prefix` run by default. |

### Config Loading Priority

Files are merged key by key in the order below; a later source overrides an
earlier one, so the list runs from lowest to highest priority:

```
Package default: toolrecall/config.toml   ← base defaults (lowest)
CWD: ./toolrecall.toml
~/.config/toolrecall/toolrecall.toml
/etc/toolrecall/toolrecall.toml
$TOOLRECALL_CONFIG (explicit file)
Environment variables (TOOLRECALL_*)      ← highest
```

A key set in `/etc` therefore overrides the same key in your user file, and
both override a `./toolrecall.toml` in the working directory. A local file can
still add keys that no other source sets. `load_config(path)` with an explicit
path replaces all discovered files.

## Package: `toolrecall/config/`

The Python configuration loader. `Config`, `load_config()` and `save_config()` live in
`config/__init__.py`; `Config` combines per-domain mixins — `storage.py`
(`StorageConfigMixin`: paths, backend, agent home, skill dirs), `network.py`
(`NetworkConfigMixin`), `mcp.py` (`McpConfigMixin`: MCP access + multiplexer) and
`runtime.py` (`RuntimeConfigMixin`). `defaults.py` holds the discovery paths and
`ENV_MAP`; `views.py` provides the narrow per-subsystem views. Responsibilities:

- **Load chain:** Merges user configs on top of package defaults, deepest section wins.
- **Env override:** `TOOLRECALL_*` environment variables override any TOML value (see table below).
- **Path expansion:** `~`, `$HOME`, `$VAR` in paths are expanded to absolute paths.
- **MCP Auto-Resolution:** the `mcp_multiplex_servers_config` property (`config/mcp.py`) resolves server names via the registry (`toolrecall/mcp_registry.py`), falling back to explicit `servers_config` overrides.
- **Agent home resolution:** `agent_home` property checks `AGENT_HOME` → `TOOLRECALL_AGENT_HOME` → config → `~/.hermes`.
- **Skill dirs:** `skill_dirs` resolves from env var → config → `agent_home/skills`.

### Key Properties

| Property | Purpose | Default |
|----------|---------|---------|
| `cache_db` | Path to cache SQLite DB | `~/.toolrecall/cache.db` |
| `knowledge_db` | Path to FTS5 knowledge DB | `~/.toolrecall/knowledge.db` |
| `agent_home` | Agent's home directory | `~/.hermes` |
| `skill_dirs` | Where to search for skills | `agent_home/skills` |
| `storage_backend` | Cache backend engine | `sqlite` — `libsql` for multi-writer/vector search; `libsql-sync` for Turso Cloud sync via pyturso |
| `libsql_db` | libSQL DB path (defaults to `~/.toolrecall/cache-libsql.db` — separate from sqlite3) | `None`; e.g. `~/.toolrecall/cache-libsql.db` |
| `sync_enabled` | Master switch for Turso sync (opt-in, default false) | `False` — Must be explicitly `true` for sync to run |
| `sync_url` | Turso Cloud sync URL | `None`; e.g. `libsql://my-db.turso.io` |
| `sync_token` | Turso Cloud auth token | `None` — Turso API token |
| `sync_interval` | Sync interval in seconds (`0` = disabled) | `60`; e.g. `300` |
| `turso_api_base` | Turso Platform API base URL | `https://api.turso.tech` — Customizable for self-hosted/proxy |
| `file_ttl` | File cache TTL (seconds) | `-1` (infinite) |
| `file_ttls` | Per-path TTL overrides (globs/exact); see [Per-Path File TTLs](#per-path-file-ttls) below | `{}` |
| `terminal_default_ttl` | Default terminal TTL | `300` (5 min) |
| `mcp_allowed_paths` | Default-deny read allowlist: `[]` reads nothing. Packaged base `["~"]` (whole home) when you have no config; `toolrecall init` writes `["/tmp", "~/.toolrecall"]`, and a list in your config replaces the base | `["~"]` |
| `mcp_allow_terminal` | Allow shell execution | `true` |
| `mcp_allow_invalidate` | Allow cache invalidation | `false` |
| `mcp_emit_context_hints` | Append 🧹 drop-clean hints after tool calls | `true` |
| `mcp_client_hint_policy` | Per-client `[mcp.clients]` overrides of `emit_context_hints`, keyed by MCP `clientInfo.name` | `{}` |
| `mcp_multiplex_servers` | Server names to multiplex | `[]` |
| `mcp_multiplex_servers_config` | Resolved server configs | Registry + overrides |
| `network_enabled` | Shared network daemon master switch (A6, opt-in) | `False` |
| `network_bind` | TCP listener bind address | `127.0.0.1` (loopback) |
| `network_allow_public` | Allow binding a PUBLIC (non-local) address; local-only by default | `False` |
| `network_port` | TCP listener port | `8570` |
| `network_token` | Pre-shared HMAC token (empty = listener disabled) | `""` |
| `network_tls` | TLS on the network listener (stdlib `ssl`) | `False` |
| `network_tls_cert` | PEM certificate chain (required if `network_tls`) | `None` |
| `network_tls_key` | PEM private key (required if `network_tls`) | `None` |
| `network_clients` | Token-id → `[mcp.clients]`-shaped policy; unlisted ids = default-deny. Each entry may carry `token` (per-member auth, A6-4) and `private_writes` (member-level cache isolation, A6-7; default: scope-namespaced writes) | `{}` |

## Environment Variables (`TOOLRECALL_*`)

All `TOOLRECALL_*` env vars override their corresponding config.toml key. List values can be comma-separated.

| Env Variable | Config Key | Example |
|-------------|------------|---------|
| `TOOLRECALL_CACHE_DB` | `paths.cache_db` | `TOOLRECALL_CACHE_DB=/tmp/my-cache.db` |
| `TOOLRECALL_KNOWLEDGE_DB` | `paths.knowledge_db` | |
| `TOOLRECALL_SKILL_DIRS` | `paths.skill_dirs` | `TOOLRECALL_SKILL_DIRS=~/.hermes/skills,~/.custom/skills` |
| `TOOLRECALL_FILE_TTL` | `cache.file_ttl` | `TOOLRECALL_FILE_TTL=3600` |
| `TOOLRECALL_TERMINAL_TTL` | `cache.terminal_default_ttl` | |
| `TOOLRECALL_SCAN_DIRS` | `sources.scan_dirs` | |
| `TOOLRECALL_NGINX_DOMAIN` | `nginx.domain` | |
| `TOOLRECALL_MCP_ALLOWED_PATHS` | `mcp.allowed_paths` | `TOOLRECALL_MCP_ALLOWED_PATHS=/home/user/projects` |
| `TOOLRECALL_MCP_ALLOW_TERMINAL` | `mcp.allow_terminal` | `TOOLRECALL_MCP_ALLOW_TERMINAL=true` |
| `TOOLRECALL_MCP_ALLOW_INVALIDATE` | `mcp.allow_invalidate` | |
| `TOOLRECALL_MCP_EMIT_CONTEXT_HINTS` | `mcp.emit_context_hints` | `TOOLRECALL_MCP_EMIT_CONTEXT_HINTS=false` |
| `TOOLRECALL_MCP_MULTIPLEX_ENABLED` | `mcp_multiplex.enabled` | |
| `TOOLRECALL_MCP_MULTIPLEX_SERVERS` | `mcp_multiplex.servers` | `TOOLRECALL_MCP_MULTIPLEX_SERVERS=time,github` |
| `TOOLRECALL_MCP_MULTIPLEX_TRANSPARENT_CACHE` | `mcp_multiplex.transparent_cache` | |
| `TOOLRECALL_MCP_MULTIPLEX_DEFAULT_TTL` | `mcp_multiplex.default_ttl` | |
| `TOOLRECALL_MCP_MULTIPLEX_FETCH_REVALIDATE` | `mcp_multiplex.fetch_revalidate` | |
| `TOOLRECALL_STORAGE_BACKEND` | `storage.backend` | `TOOLRECALL_STORAGE_BACKEND=libsql` or `TOOLRECALL_STORAGE_BACKEND=libsql-sync` |
| `TOOLRECALL_LIBSQL_DB_PATH` | `storage.libsql_db` | `TOOLRECALL_LIBSQL_DB_PATH=~/.toolrecall/cache-libsql.db` |
| `TOOLRECALL_SYNC_ENABLED` | `storage.sync_enabled` | `TOOLRECALL_SYNC_ENABLED=true` |
| `TOOLRECALL_SYNC_URL` | `storage.sync_url` | `TOOLRECALL_SYNC_URL=libsql://my-db.turso.io` |
| `TOOLRECALL_SYNC_TOKEN` | `storage.sync_token` | |
| `TOOLRECALL_SYNC_INTERVAL` | `storage.sync_interval` | `TOOLRECALL_SYNC_INTERVAL=300` |
| `TOOLRECALL_TURSO_API_BASE` | `storage.turso_api_base` | `TOOLRECALL_TURSO_API_BASE=https://turso.internal.example` |
| `TOOLRECALL_HASH_ALGORITHM` | `cache.hash_algorithm` | `TOOLRECALL_HASH_ALGORITHM=sha256` (default; `md5` is **deprecated** and warns; any other value warns and uses sha256) |
| `TOOLRECALL_LOG_SHELL_FALLBACK` | `cache.log_shell_fallback` | |
| `TOOLRECALL_RECALL_ENABLED` | `recall.enabled` | `TOOLRECALL_RECALL_ENABLED=true` |
| `TOOLRECALL_NETWORK_ENABLED` | `network.enabled` | `TOOLRECALL_NETWORK_ENABLED=true` |
| `TOOLRECALL_NETWORK_BIND` | `network.bind` | `TOOLRECALL_NETWORK_BIND=0.0.0.0` (VPN only) |
| `TOOLRECALL_NETWORK_PORT` | `network.port` | `TOOLRECALL_NETWORK_PORT=8570` |
| `TOOLRECALL_NETWORK_TOKEN` | `network.token` | `TOOLRECALL_NETWORK_TOKEN=$(openssl rand -hex 32)` |
| `TOOLRECALL_NETWORK_TLS` | `network.tls` | `TOOLRECALL_NETWORK_TLS=true` |
| `TOOLRECALL_NETWORK_ALLOW_PUBLIC` | `network.allow_public` | (only with deliberate public deploy) |
| `TOOLRECALL_NETWORK_TLS_CERT` | `network.tls_cert` | `TOOLRECALL_NETWORK_TLS_CERT=/etc/tr/cert.pem` |
| `TOOLRECALL_NETWORK_TLS_KEY` | `network.tls_key` | `TOOLRECALL_NETWORK_TLS_KEY=/etc/tr/key.pem` |
| `TOOLRECALL_FORWARD_PORT` | (not in config.toml) | `TOOLRECALL_FORWARD_PORT=9090` |
| `TOOLRECALL_FETCH_MAX_BYTES` | (not in config.toml) | `TOOLRECALL_FETCH_MAX_BYTES=1048576` (1MB) |
| `TOOLRECALL_UDS_PATH` | (not in config.toml) | `TOOLRECALL_UDS_PATH=/tmp/tc.sock` |
| `TOOLRECALL_TRANSPORT` | (not in config.toml) | `TOOLRECALL_TRANSPORT=tcp` (Windows fallback) |
| `TOOLRECALL_SHIM_DISABLE` | (not in config.toml) | `TOOLRECALL_SHIM_DISABLE=1` (disable OS-level shim per-process) |
| `TOOLRECALL_SHIM_STUB` | (not in config.toml) | `TOOLRECALL_SHIM_STUB=0` (kill switch for the shim's unchanged-file stub) |
| `TOOLRECALL_SHIM_STUB_TTL` | `shim.stub_ttl` | `TOOLRECALL_SHIM_STUB_TTL=600` |
| `TOOLRECALL_SHIM_READ_TIMEOUT_MS` | (not in config.toml) | `TOOLRECALL_SHIM_READ_TIMEOUT_MS=500` (shim read-path socket budget; admin calls keep 5 s) |
| `TOOLRECALL_DATA_DIR` | `paths.data_dir` | `TOOLRECALL_DATA_DIR=~/.toolrecall` (ToolRecall's own state dir; excluded from the shim by default) |
| `TOOLRECALL_SHIM_REQUIRED_VENVS` | `shim.required_venvs` | `TOOLRECALL_SHIM_REQUIRED_VENVS=/opt/agent/*` (os.pathsep-separated; venvs that MUST be shimmed) |
| `TOOLRECALL_DEDUP_NORMALIZE` | (not in config.toml) | `TOOLRECALL_DEDUP_NORMALIZE=1` (normalized dedup keys; see FORWARD_PROXY.md) |
| `TOOLRECALL_KEY_TRACE_DIR` | (not in config.toml) | `TOOLRECALL_KEY_TRACE_DIR=/tmp/tr-trace` (proxy replay diagnostics for `toolrecall keytrace`) |
| `TOOLRECALL_CC_HOOK_DIR` | (not in config.toml) | `TOOLRECALL_CC_HOOK_DIR=~/.toolrecall/claude-code` (Claude Code hook session state) |
| `TOOLRECALL_CC_WAF` | (not in config.toml) | `TOOLRECALL_CC_WAF=1` (Claude Code `PreToolUse` WAF gate) |
| `TOOLRECALL_CC_DAEMON_STALE` | (not in config.toml) | `TOOLRECALL_CC_DAEMON_STALE=1` (merge the daemon's cross-agent stale list into hook alerts) |
| `TOOLRECALL_INCREMENTAL_READS` | `cache.incremental_reads` | `TOOLRECALL_INCREMENTAL_READS=true` (append-only tail reads, default `true`) |
| `TOOLRECALL_INCREMENTAL_PATHS` | `cache.incremental_paths` | `TOOLRECALL_INCREMENTAL_PATHS=*.log,*.jsonl` |
| `TOOLRECALL_INCREMENTAL_MIN_BYTES` | `cache.incremental_min_bytes` | `TOOLRECALL_INCREMENTAL_MIN_BYTES=65536` |
| `TOOLRECALL_DELTA_READS` | `cache.delta_reads` | `TOOLRECALL_DELTA_READS=true` (stub-core delta gate, default `true`) |
| `TOOLRECALL_DELTA_MIN_SAVING_RATIO` | `cache.delta_min_saving_ratio` | `TOOLRECALL_DELTA_MIN_SAVING_RATIO=0.5` |
| `TOOLRECALL_FAILURE_LEDGER` | `cache.failure_ledger` | `TOOLRECALL_FAILURE_LEDGER=1` (cross-agent failure ledger, default `true`) |
| `TOOLRECALL_POST_COMPACTION_WINDOW` | `tracker.post_compaction_window` | `TOOLRECALL_POST_COMPACTION_WINDOW=10` |
| `TOOLRECALL_FORWARD_WORKING_SET` | `forward_proxy.working_set` | `TOOLRECALL_FORWARD_WORKING_SET=0` (batched reversible proxy eviction for OpenAI/OpenRouter & native Gemini REST, **default `true`**; opt out via `0`/`false`) |
| `TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC` | `forward_proxy.working_set_anthropic` | `TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC=1` (opt-in Working Set for Anthropic `/messages` / Claude Code, **default `false`**) |
| `TOOLRECALL_WORKING_SET_CACHE_RATIO` | `working_set.json: provider_cache_ratios` / `cache_ratio` | Explicit override of the provider-scoped cache-read price ratio `r` (e.g. `0.03` for `33:1` providers like DeepInfra/DeepSeek). Precedence: env var > `provider_cache_ratios` map > scalar `cache_ratio` > live observed fit (`observed:<provider>:<model>`, 3×3 ridge regression over OpenRouter `usage.cost` once `≥ 8` varied turns fit cleanly) > built-in provider scope (`deepinfra`/`deepseek`: `0.03`, `anthropic_5m`/`anthropic_1h`: `0.10`, `openai`/`google_gemini`/`xai`: `0.25`, `default_openai_compat`: `0.10`). Logged per decision with `cache_ratio_scope`. |
| `TOOLRECALL_WORKING_SET_SWITCHBACK_SALT` | `working_set.json: switchback_salt` | Non-empty salt enables opt-in deterministic 50/50 per-session ON/OFF switchback evaluation (`ws_switchback=on\|off` logged in `working_set_decisions.jsonl`; **default `""` / disabled**). Analyze with `bench/stats_ab.py --switchback`. |
| `TOOLRECALL_STABILIZE_PREFIX` | `forward_proxy.stabilize_prefix` | `TOOLRECALL_STABILIZE_PREFIX=1` (wire prefix stabilization, default `true`) |
| `TOOLRECALL_SPILL_ENABLED` | `spill.enabled` | `TOOLRECALL_SPILL_ENABLED=true` |
| `TOOLRECALL_SPILL_MAX_BYTES` / `TOOLRECALL_SPILL_TTL` / `TOOLRECALL_SPILL_COMPACT` | `spill.max_bytes` / `spill.ttl` / `spill.compact` | |
| `TOOLRECALL_RECALL_TTL` | `recall.ttl` | `TOOLRECALL_RECALL_TTL=86400` |
| `TOOLRECALL_NORM_ENABLED` | `norm.enabled` | |
| `TOOLRECALL_MCP_REQUIRE_VALIDATOR` | `mcp.require_validator` | `TOOLRECALL_MCP_REQUIRE_VALIDATOR=true` |
| `TOOLRECALL_ALLOW_SYMLINK_ESCAPES` | `security.allow_symlink_escapes` | `TOOLRECALL_ALLOW_SYMLINK_ESCAPES=1` |
| `TOOLRECALL_CANONICALIZE_DEFAULT` | `forward_proxy.canonicalize_default` | `TOOLRECALL_CANONICALIZE_DEFAULT=hermes` |
| `TOOLRECALL_SHIM_EXCLUDE_PREFIXES` | `shim.exclude_prefixes` | `TOOLRECALL_SHIM_EXCLUDE_PREFIXES=/proc,/sys,/dev,/tmp/hermes-cwd-` |
| `TOOLRECALL_SPILL_FILE_DIR` | `spill.file_dir` | `TOOLRECALL_SPILL_FILE_DIR=~/.toolrecall/spilled` (directory for file-backed large tool-output spills) |
| `TOOLRECALL_EGRESS_MODE` | `security.egress_mode` | `TOOLRECALL_EGRESS_MODE=block` (`off|warn|redact|block`, default `off`) |
| `TOOLRECALL_EGRESS_ALLOW_RULES` | `security.egress_allow_rules` | `TOOLRECALL_EGRESS_ALLOW_RULES=slack_token` |
| `AGENT_HOME` | `paths.agent_home` (resolution) | `AGENT_HOME=~/.hermes` |
| `TOOLRECALL_AGENT_HOME` | `paths.agent_home` (resolution) | |
| `TOOLRECALL_MAX_FILE_MB` | `cache.max_file_mb` | Largest file the cache will hold, default `5` |
| `TOOLRECALL_NORM_SORT_LISTS` / `TOOLRECALL_NORM_STRIP_STRINGS` | `norm.sort_lists` / `norm.strip_strings` | Cache-key normalization toggles |
| `TOOLRECALL_TRACKER_IGNORE_PREFIXES` / `TOOLRECALL_TRACKER_PERSIST_TTL` | `tracker.ignore_read_prefixes` / `tracker.persist_ttl` | Context-tracker read exclusions / snapshot lifetime |
| `TOOLRECALL_SHIM_TAG_SOURCE` | `shim.tag_source` | |
| `TOOLRECALL_MCP_MULTIPLEX_SCOPED_ENV` | `mcp_multiplex.scoped_env` | `1` gives each MCP server a minimal environment plus only its `env_passthrough` secrets (default off) |
| `TOOLRECALL_MCP_MULTIPLEX_GATEWAY` | `mcp_multiplex.gateway` | |
| `TOOLRECALL_MCP_MULTIPLEX_GATEWAY_EXCLUDE` | `mcp_multiplex.gateway_exclude` | Servers hidden from the gateway tool catalog |
| `TOOLRECALL_MCP_MULTIPLEX_GATEWAY_EXCLUDE_TOOLS` | `mcp_multiplex.gateway_exclude_tools` | Individual tools hidden from the gateway tool catalog |

### Other environment variables

These are read directly by the code and have no `config.toml` key.

| Env Variable | Effect |
|--------------|--------|
| `TOOLRECALL_CONFIG` | Extra config file, consulted after the default locations (cwd, `~/.config/toolrecall`, `/etc`) — lowest priority |
| `TOOLRECALL_LOG_FILE` / `TOOLRECALL_LOG_LEVEL` | Log file path / level. Resolved when logging is set up (daemon, proxy, CLI start) |
| `TOOLRECALL_LOG_MAX_DAYS` | Log retention in days (default `7`); overrides `[log] max_days` |
| `TOOLRECALL_LOG_TAIL_KB` | How much of the log `healthcheck` reads (default `64` KB) |
| `TOOLRECALL_UPDATE_STATE` | Path of the updater state file (default `~/.toolrecall/last_update_check.json`) |
| `TOOLRECALL_AGENT` | Alias for `TOOLRECALL_AGENT_ID`, used when that is unset (per-agent stats attribution) |
| `TOOLRECALL_NONINTERACTIVE` | Skip confirmation prompts, like `--yes` (any value, even empty, counts as set) |
| `TOOLRECALL_PORT` | IPC port on Windows, where the daemon listens on `127.0.0.1` (default `8568`) |
| `TOOLRECALL_NETWORK_TLS_INSECURE` | Client side of the shared network daemon: **disable server certificate verification** (loopback testing only; prints a warning) |
| `TOOLRECALL_NO_AUTOSTART` | `1` stops CLI commands from auto-starting the daemon (the test suite sets it) |
| `TOOLRECALL_BIN` | `toolrecall` executable that `healthcheck` invokes (for cron, which lacks `~/.local/bin` on `PATH`) |
| `TOOLRECALL_SHIM_PROBE_TIMEOUT_S` / `TOOLRECALL_SHIM_PROBE_TOTAL_S` | `healthcheck` shim probe: per-venv timeout (default `60` s) / total budget including retry (default `75` s) |
| `TOOLRECALL_AGENT_SESSION` | Truthy = this process runs inside an agent session, without per-agent attribution (the boolean form of `TOOLRECALL_AGENT_ID`; see [Agent Tracking](AGENT_TRACKING.md)) |
| `TOOLRECALL_RUN_ID` | Run/session id for forward-proxy accounting when the request carries no `X-ToolRecall-Run-Id` header |
| `TOOLRECALL_NETWORK_TLS_CA` | Client side of the shared network daemon: CA bundle used to verify the server certificate |
| `TOOLRECALL_FORWARD_TIMEOUT` / `TOOLRECALL_FORWARD_STREAM_TIMEOUT` | Upstream timeout in seconds for buffered (default `30`) / streaming (default `300`) proxy requests |
| `TOOLRECALL_FORWARD_EXTRA_HOSTS` | Comma-separated extra trusted upstream hosts; merged with `[forward_proxy].extra_hosts` |
| `TOOLRECALL_FORWARD_IMPLICIT_ROUTING` | `1` = guess the upstream from the path / API-key prefix when a request has no `X-Target-Host` (legacy SDK redirect). Default off: such requests get a local 400 and nothing is forwarded. Same as `[forward_proxy].implicit_routing` |
| `TOOLRECALL_IGNORE_GIT_CONTEXT` | `1` normalizes agent-injected git status and user e-mail during canonicalization, so identical runs replay across commits (header: `X-ToolRecall-Ignore-Git-Context: 1`) |
| `TOOLRECALL_DEDUP_MIN_CHARS` / `TOOLRECALL_DEDUP_PROTECT_LAST` / `TOOLRECALL_DEDUP_MEDIA` | Forward-proxy dedup: minimum block size (default `800` chars), trailing messages never stubbed (default `2`; `0` for the `claude-code`/`antigravity` profiles or with `TOOLRECALL_DEDUP_NORMALIZE`), `1` also dedups media blocks |
| `TOOLRECALL_API_TTL` | TTL in seconds stored with forward-proxy API cache rows (default `300`) |
| `TOOLRECALL_FORWARD_BIND_ATTEMPTS` / `TOOLRECALL_FORWARD_BIND_DELAY` | Forward-proxy bind retries (default `10` attempts, `1.5` s apart) |
| `TOOLRECALL_WORKING_SET_CONFIG` | Optional JSON overrides file for forward-proxy Working Set thresholds (default `~/.toolrecall/working_set.json`, or under `TOOLRECALL_DATA_DIR`) |
| `TOOLRECALL_WORKING_SET_DECISIONS` | Working Set per-turn allow/refusal audit JSONL (default `~/.toolrecall/working_set_decisions.jsonl`, or under `TOOLRECALL_DATA_DIR`) |
| `TOOLRECALL_WORKING_SET_STATE` | Sticky Working Set evicted keys and per-conversation Anthropic pin state JSON (default `~/.toolrecall/working_set_state.json`, or under `TOOLRECALL_DATA_DIR`) |
| `TOOLRECALL_PROXY_USAGE_CSV` | Path of the proxy usage CSV that `trend` reads |
| `TOOLRECALL_PROXY_TARGET` | Agent config file that `toolrecall proxy attach` edits (otherwise `$AGENT_HOME/config.yaml`, then `~/.hermes/config.yaml`) |
| `TOOLRECALL_BRIDGE_STUB` | `0` turns off unchanged-file stubs in the MCP bridge (default on) |
| `TOOLRECALL_SHIM_LOCAL` | `0` turns off the shim's in-process local cache (default on) |
| `TOOLRECALL_SHIM_MARKER` | Path of the shim's persistent disable marker (default `~/.toolrecall/shim.disabled`) |
| `TOOLRECALL_FETCH_CA_BUNDLE` | CA bundle for the bundled `fetch` MCP server |
| `TOOLRECALL_AGY_HOOK_DIR` | Antigravity hook state directory (default `~/.toolrecall/antigravity`) |
| `TOOLRECALL_AGY_WAF` | `0` turns off the Antigravity `PreToolUse` WAF (default on) |
| `TOOLRECALL_AGY_DAEMON_STALE` | `1` also merges the daemon's stale-file tracker into Antigravity staleness alerts |
| `TOOLRECALL_DEDUP_DISABLED` | `1` kill switch for the LiteLLM dedup hook |
| `TOOLRECALL_DEDUP_CHUNKS` | `1` enables chunk-level deduplication in the forward-proxy dedup policy (`0`/unset = off) |
| `TOOLRECALL_COMPACT_THRESHOLD` / `TOOLRECALL_COMPACT_TARGET` / `TOOLRECALL_COMPACT_FILE_THRESHOLD` | Shared fallback byte/char thresholds for tool-output compaction, compaction target size, and large-file outline compaction |
| `TOOLRECALL_AGY_COMPACT_RUNNER` / `TOOLRECALL_AGY_COMPACT_THRESHOLD` / `TOOLRECALL_AGY_COMPACT_TARGET` / `TOOLRECALL_AGY_FILE_THRESHOLD` | Antigravity hook compaction runner override and Antigravity-specific compaction/file-outline thresholds |
| `TOOLRECALL_CC_COMPACT` / `TOOLRECALL_CC_COMPACT_FILES` | `1` enables Claude Code hook compaction of Bash output / large-file `Read` outlines (`..._FILES` defaults to the value of `TOOLRECALL_CC_COMPACT`) |
| `TOOLRECALL_AGY_COMPACT` / `TOOLRECALL_AGY_COMPACT_FILES` | Same for the Antigravity hooks (`run_command` output / large-file outlines) |
| `TOOLRECALL_CC_COMPACT_RUNNER` / `TOOLRECALL_CC_COMPACT_THRESHOLD` / `TOOLRECALL_CC_COMPACT_TARGET` / `TOOLRECALL_CC_FILE_THRESHOLD` | Claude Code hook compaction runner override and Claude Code-specific compaction/file-outline thresholds |
| `TOOLRECALL_OPENCODE_DIR` / `TOOLRECALL_OPENCODE_COMPACT_THRESHOLD` / `TOOLRECALL_OPENCODE_COMPACT_TARGET` / `TOOLRECALL_OPENCODE_FILE_THRESHOLD` | OpenCode hook state directory and OpenCode-specific compaction/file-outline thresholds |
| `TOOLRECALL_OPENEVOLVE_MEMO` | Opt-in switch for the OpenEvolve memoization wrapper (otherwise a pass-through) |
| `TOOLRECALL_PROXY_HOST` / `TOOLRECALL_PROXY_PORT` / `TOOLRECALL_SSE_KEEPALIVE` | Warp edge adapter: upstream proxy address (default `127.0.0.1:8569`) and SSE keep-alive interval in seconds (default `15`) |
| `TOOLRECALL_EDGE_TOKEN` | Warp edge adapter: shared secret for ingress auth when no token is passed explicitly — set it whenever the edge is reachable beyond loopback |
| `TOOLRECALL_EDGE_CANONICALIZE` | Warp edge adapter: canonicalization profile for forwarded requests (`auto` = `warp`) |
| `TOOLRECALL_EDGE_CAPTURE_DIR` | Warp edge live-test capture: per-request method, path, sha256, length and body. Bodies contain prompts — never web-serve this directory |
| `TOOLRECALL_HERMETIC` | `1` keeps `trend` off the production usage CSV; set by the test suite |

## Per-client context hints (`[mcp.clients]`)

Mixed-agent daemons (e.g. Warp hosting Claude Code alongside Hermes) can
silence context-hint emission for specific clients by MCP `clientInfo.name`
while keeping the global default for everyone else:

```toml
[mcp]
emit_context_hints = true        # global default (stateless agents: Hermes, OpenCode, Cline)

[mcp.clients."claude-code"]
emit_context_hints = false        # context-managing agent: no hints

[mcp.clients."warp-agent"]
emit_context_hints = false
```

Clients not listed fall back to `[mcp].emit_context_hints`. Additionally,
hints are only emitted **after** a client calls `context_set_checkpoint`
once — the bridge stays passive until an agent demonstrates the checkpoint
pattern, so context-managing agents never see hint text even without config.

## Unchanged-file stub TTL (`[shim].stub_ttl`)

The shim's unchanged-file stub (Lever 1) replaces a byte-identical re-read
with a one-line note — "file unchanged since HH:MM:SS, agent holds it from
the earlier read". `stub_ttl` bounds how old that claim may be:

```toml
[shim]
stub_ttl = 300   # seconds; 0 = stubbing off (cache still serves)
```

**What this TTL is NOT:** a staleness guard. Every shim cache hit is
re-validated against the file's mtime+size before it is served, so a stub
can never reference different bytes than the disk holds. Disk staleness is
already impossible.

**What it IS:** a guard on the *agent-memory* axis. A stub works by
claiming the agent already holds the content from an earlier full read.
Agent harnesses compact old tool results out of the context window; after
compaction the stub references content the agent no longer has, which
strands it for a recovery turn. The TTL bounds that risk: after `stub_ttl`
seconds since the last full send, full content is re-sent instead of a
stub (and the consecutive-streak restarts). The consecutive cap (5 stubs by
default, then a forced full send; configurable via `[shim].stub_max_consecutive`
or `TOOLRECALL_SHIM_STUB_MAX_CONSECUTIVE`) is the second, independent piece of compaction
armor — the TTL covers *lapsed* re-reads, the cap covers hot loops.

In short: **mtime+size proves the disk is current; the TTL bounds how much
ToolRecall trusts the agent's memory.** They are independent validators and
both are required — disabling the TTL re-opens the
read → compaction → re-read stranding case. Tuning: higher = more measured
savings, higher stranding risk after harness compactions; the optimal value
tracks the harness's compaction cadence (start at the 300s default, adjust
from observed behavior). The MCP bridge stub keeps its own shorter TTL (60s)
deliberately — append-only harnesses like Claude Code compact aggressively,
and any tool result there may be referenced.

Kill switch: `TOOLRECALL_SHIM_STUB=0` disables the shim stub per-process at
call time (state never arms; a later re-enable starts fresh).

## Shim verification (`[shim].required_venvs`)

`toolrecall healthcheck` probes every discovered venv. By default the verdict is
aggregate — "a shim works somewhere" — which is not the question that matters on
a host with several interpreters: the interpreter that actually runs the agent
can be bare while another venv is shimmed, and the report stays green
(observed 2026-11-11: 3 venvs, the runtime venv missing the package, healthcheck
`active`).

Declare the venvs that MUST carry the shim and a bare one becomes a failure:

```toml
[shim]
required_venvs = ["~/.hermes/hermes-agent/.hermes-runtime/python/generation-*"]
```

Entries are fnmatch globs matched against the venv root (or
`TOOLRECALL_SHIM_REQUIRED_VENVS`, `os.pathsep`-separated). A matching venv that
is not applied and working makes `shim_state=inactive` with reason
`required_venv_bare`, and both the one-line report and the notes name the
interpreter. Verification only — it never installs anything; use
`toolrecall shim --install --all` for that.

## Per-Path File TTLs

`[cache.file_ttls]` overrides the global `file_ttl` for specific files,
folders, or file types. Keys are fnmatch globs (or exact paths, `~` works)
matched against the absolute path; values are TTL seconds.

```toml
[cache.file_ttls]
"logs/app.log" = 0            # actively appended: churns, don't cache
"**/*.log.[0-9]*" = 86400     # rotated logs: immutable — window only skips stat()
"~/vendor/**" = 3600          # build-touched vendored deps: skip identical re-reads
"package-lock.json" = 86400   # exact file: trust for a day
```

Value semantics:

| Value | Meaning |
|-------|---------|
| `-1` | Always re-validate mtime before serving (default; correct, one `stat()` per read). Already optimal for **immutable files** — rotated logs, archives: the check passes, content comes from cache, zero staleness risk. |
| `0` | Never cache — every read goes to disk; nothing enters memory LRU or SQLite. For files that churn faster than they are read (actively-appended logs). |
| `>0` | **Trust window**: for N seconds after caching, serve the cached copy without checking disk. Pays off when the mtime changes *without* the content changing (build systems rewriting lockfiles, vendored deps, generated files) — it skips the pointless re-read of identical content. |

Precedence per read: exact path → first glob match → `[cache].file_ttl`.

**Correctness trade-off:** the default mtime validation is what makes cached
reads safe — a file edited on disk is re-read immediately. A `>0` trust
window deliberately skips that check: a file edited *inside* the window
serves stale content until the window expires. Only opt in for paths that
change rarely (notes, vendored dependencies, generated reference docs).
Changes require a daemon restart to take effect.

### Access-log window & per-day retention

`access_log` is the per-request record that `toolrecall trend`, the TUI money
view and the savings reports aggregate. Three keys govern it:

| Key | Default | Meaning |
|-----|---------|---------|
| `access_log_keep` | `50000` | Rows kept in the live work window (all categories except the money tier). What the prune drops is **banked** into `access_log_banked` (day/category/path counts) — a move, not a discard — so per-day history outlives the window. |
| `access_log_prune_interval` | `60` | Seconds between prunes. Each prune does at most 2,000 rows of banking+dropping, so a cache read never stalls behind bookkeeping. |
| `access_log_money_keep_days` | `30` | Retention for the wire-verified money tier (`mcp_dedup`, `mcp_delta`, `incremental_reads`, `spill`). These rows are **not** subject to the row cap (`_prune_access_log()` queries/prunes non-money rows directly so large money-tier volumes never stall pruning): they are ~10-200 events/day and are the evidence a savings figure rests on. |

`toolrecall stats` reports the live coverage under `access_log`
(`window_start_ts`, `money_window_start_ts`, `banked_days`). If a day's rows are
older than `window_start_ts`, that day is **unmeasurable** — never 0. Under
sustained extreme read volume the live window can exceed `access_log_keep`
(deliberately: the alternative is stalling reads); the daemon logs
`access_log prune is behind: …` when it does. See
[PERF_ACCESS_LOG_PRUNE.md](PERF_ACCESS_LOG_PRUNE.md) §3.

## Stale-While-Revalidate, Adaptive TTL & Resilience

All of the following are **opt-in**; every default preserves the classic
hard-TTL behavior exactly.

### Stale-While-Revalidate (`[cache].stale_while_revalidate`)

Serve a cache entry up to N seconds past its expiry, flagged `"stale": true`
in the response, then refresh it:

| Layer | Refresh mechanism |
|-------|-------------------|
| `terminal_cache` | Background thread (single-flight per key); refreshed row keeps its hit streak if content is unchanged |
| `mcp_cache` | `cached_mcp()` refetches synchronously via the caller's `fetch_fn`; `cached_mcp_check()` returns `"stale": true` and the caller decides |
| `api_cache` (proxy) | **Serve-stale only — an LLM completion is never auto-replayed** (billing guard); the next fresh pass refreshes the row |

Entries older than the SWR window are ordinary misses.

### Adaptive TTL (`[cache].adaptive_ttl`)

Each fresh cache hit increments the entry's `hit_streak`. On re-store:
`ttl_eff = min(base_ttl * adaptive_factor ** hit_streak, adaptive_max_ttl)`.
The streak resets whenever fresh content differs from the cached content —
stable outputs (e.g. `git branch`) stretch toward the cap, volatile ones
stay at base TTL. SWR serves do not count as hits.

### Fuzzy TTL classification (`[cache].fuzzy_ttl_match`)

A terminal command matching **no** exact/prefix pattern in
`DEFAULT_CACHEABLE`/`[cache.terminal_ttls]` inherits the TTL of the most
similar pattern (difflib ratio ≥ `fuzzy_threshold`, default `0.85`).
Classification only — serving always happens under the command's own hash
key, so cross-key poisoning is impossible.

### Canonical command keys (`[norm].canonical_commands`)

Switches terminal cache-key generation to `canonical_command()`: flag
clusters sort with combined-short-flag decomposition (`ls -al` ≡ `ls -la` ≡
`ls -a -l`), `~` expands, duplicate slashes and trailing slashes collapse,
redundant quotes drop. Enabling it after running with it off invalidates
existing terminal entries once (one re-warm).

### Resilience (`[resilience]`)

| Key | Default | Behavior |
|-----|---------|----------|
| `coalescing` | `false` | Concurrent identical misses share **one** execution (terminal subprocess, MCP fetch, proxy forward). Waiters get the winner's outcome; a waiter blocked longer than `coalescing_window` s executes alone. |
| `retry` | `false` | Proxy `_forward` only: connection errors and HTTP 429/502/503/504 retried up to `retry_max_attempts` with exponential backoff + full jitter (`retry_backoff_base`); `Retry-After` honored (≤5 s). **A response is never retried after its body was consumed** (billing guard); streaming is never retried. |
| `circuit_breaker` | `false` | Per-process breaker around proxy `_forward`: `cb_failure_threshold` 429/5xx within `cb_window` s → OPEN (fast-fail `503` + `Retry-After` + `{"error":{"code":"circuit_open"}}`, no upstream contact); after `cb_open_seconds` one probe is admitted — success closes, failure reopens. |

Env overrides: `TOOLRECALL_STALE_WHILE_REVALIDATE`, `TOOLRECALL_ADAPTIVE_TTL`,
`TOOLRECALL_ADAPTIVE_FACTOR`, `TOOLRECALL_ADAPTIVE_MAX_TTL`,
`TOOLRECALL_FUZZY_TTL_MATCH`, `TOOLRECALL_FUZZY_THRESHOLD`,
`TOOLRECALL_CANONICAL_COMMANDS`, `TOOLRECALL_RESILIENCE_COALESCING`,
`TOOLRECALL_COALESCING_WINDOW`, `TOOLRECALL_RETRY`,
`TOOLRECALL_RETRY_MAX_ATTEMPTS`, `TOOLRECALL_RETRY_BACKOFF_BASE`,
`TOOLRECALL_CIRCUIT_BREAKER`, `TOOLRECALL_CB_FAILURE_THRESHOLD`,
`TOOLRECALL_CB_WINDOW`, `TOOLRECALL_CB_OPEN_SECONDS`.

## Auto-Update (`[update]`)

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Update check at CLI entry and from the daemon's hourly refresher (interval-gated; `TOOLRECALL_UPDATE_CHECK=0` kills every check). |
| `check_interval_hours` | `24` | Minimum hours between PyPI version checks (a failed check still counts as checked). |
| `auto_apply` | `false` | **Announce-only by default.** A newer release is printed at CLI entry and surfaced to your agent as a tool-output hint (`[toolrecall] Update available: X → Y (run: toolrecall update)`) — never installed silently. Install explicitly with `toolrecall update`, or set `auto_apply = true` (`TOOLRECALL_UPDATE_AUTO_APPLY=1`) to restore install-on-detect: a compromised PyPI account then means code execution on your next CLI run. Index pinning (`index_url` / `TOOLRECALL_UPDATE_INDEX_URL`) applies in both modes. |

## See Also

- [MCP Multiplexer](MCP_MULTIPLEXER.md) — server registry, auto-resolution, `servers_config`
- [Security Architecture](../SECURITY.md) — `allowed_paths`, `tool_access_control`, cognitive scan
- [libSQL Backend](LIBSQL_COMPARISON.md) — backend comparison, opt-in cloud sync, security implications
- [Hermes Transparent Cache](HERMES_TRANSPARENT_CACHE.md) — OS-level .pth shim details