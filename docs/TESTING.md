# Testing Guide — Test Philosophy, Organization, and Coverage

## Test Runner

### Quick start (Makefile)

```bash
make setup          # one-time: install dev deps
make test           # full suite
make test-fast      # unit tests only (skip e2e)
make test-file FILE=tests/test_mcp_fetch.py
make test-kw KW=registry
```

Requires `make` (standard on all Linux/macOS, [Windows via Chocolatey](https://community.chocolatey.org/packages/make) or WSL).

The Makefile auto-detects `uv` for speed and falls back to `pip` — zero environment setup.

### Manual (without Makefile)

```bash
# From project root:
pip install -e ".[dev,libsql]"
# Then:
python -m pytest tests/ -v
python -m pytest tests/test_mcp_fetch.py -v
python -m pytest tests/ -k "registry"
```

**Tests that call a real, billed LLM are opt-in.** Anything marked `adk_llm` or
`live_llm` (the full ADK agent run, the LangChain Gemini cache tests) is skipped
unless `TOOLRECALL_RUN_LIVE_LLM=1` is set — a marker alone neither selects nor
skips a test, so before this gate `make test-e2e` attempted a Gemini call whenever
credentials resolved. Every other e2e test starts its own hermetic daemon (temp
socket and DB via `tests/e2e_helpers.E2EDaemon`) and never touches the live one.

```bash
TOOLRECALL_RUN_LIVE_LLM=1 python -m pytest tests/test_e2e_adk_adapter.py -m adk_llm
```

**Requirements:** Python 3.11+, `pytest` (included via `.[dev]`).

**Skips are missing extras, not dead tests.** `make setup` / `make sync` install
`dev` and `libsql`. A few suites need packages ToolRecall deliberately does not
depend on and skip cleanly without them: `google-adk` (ADK adapter),
`langchain` (LangChain e2e), and the `google-antigravity` SDK. Never delete a
skipped test to quiet the count — install the package, or run the suite in an
interpreter that has it. Without the `libsql` extra, 24 backend tests skip
(`tests/test_libsql_local.py`, `tests/test_libsql_sync.py`).

**Current count:** it changes every release — `pytest --collect-only -q | tail -1` gives the live number. The `make validate` gate (`make test-unit`) excludes the e2e and ADK selections; those run with `make test-e2e`, and billed-LLM tests only with `TOOLRECALL_RUN_LIVE_LLM=1`.

## Test File Organization

Each test file covers a distinct module or feature:

### Core Cache Layer

| File | Module Under Test | What It Tests |
|------|------------------|---------------|
| `tests/test_cache_safety.py`, `tests/test_cache_expiry_accounting.py`, `tests/test_db_recovery.py` | `toolrecall/cache.py`, `toolrecall/_db.py` | Cache safety guards, expiry accounting, and DB self-recovery (damaged file → readable rows kept, shared connection reset). There is no single `test_cache.py`: cache behaviour is spread over `test_*cache*.py`, `test_write_cache.py` and `test_file_ttls.py` |
| `tests/test_write_cache.py` | `toolrecall/cache.py` (write/patch) | `cached_write` (skip identical content, large file bypass, byte-exact compare so a CRLF file is not mistaken for unchanged), `cached_patch` (apply, skip applied, skip not-found, write-then-patch integration, deletion patches apply, pre-existing new text does not suppress a patch, CRLF endings preserved, non-UTF-8 refused rather than corrupted), relative paths rejected by the cache layer |

### Daemon & IPC

| File | Module Under Test | What It Tests |
|------|------------------|---------------|
| `tests/test_shim.py` | `toolrecall/shim.py` | Re-entrancy guard, open() routing, Option B invariant (subprocess NOT patched), apply/remove round-trip |
| `tests/test_daemon_pid_guard.py` | `toolrecall/daemon.py` | PID file fallback: stop on stale PID, status without PID file |
| `tests/test_healthcheck_stale_pid.py` | `toolrecall/healthcheck.py` | `--clean-stale`: dead/zombie/reused PID removal, flock-verified lock sweep, instance-lock gate (keeps a live daemon's PID file), idempotency |
| `tests/test_transport.py` | `toolrecall/transport.py` | UDS socket lifecycle, TCP fallback, framed message protocol, large messages, pings, daemon-unavailable handling |

### Client & Proxy

| File | Module Under Test | What It Tests |
|------|------------------|---------------|
| `tests/test_client.py` | `toolrecall/client.py` | Daemon IPC (ping, send, receive), fallback to direct SQLite, error handling, `_abs_path` resolves caller-relative paths before they reach the daemon |
| `tests/test_proxy_*.py`, `tests/test_forward_extra_hosts.py` | `toolrecall/proxy/` | Forward proxy: body-hash caching and usage logging, canonicalization profiles, dedup, SSRF/host allowlist, resilience (retry, per-host circuit breaker), stream usage parsing, bind retries |

### MCP Layer

| File | Module Under Test | What It Tests |
|------|------------------|---------------|
| `tests/test_mcp_registry.py` | `toolrecall/mcp_registry.py` | Server resolution (`resolve_server`, case-insensitive, unknown server), builtin vs external detection, `list_registered_servers()`, `has_uvx()`, `is_known()`, `is_builtin()` |
| `tests/test_mcp_config_resolve.py` | `toolrecall/config/mcp.py` (auto-resolution) | `mcp_multiplex_servers_config` property with registry resolution, explicit `servers_config` override, unknown server skip, partial override, env var overrides |
| `tests/test_mcp_fetch.py` | `toolrecall/mcp_fetch.py` | Module imports, TOOLS list, URL validation (valid/invalid schemes, localhost), handler dispatch, `MAX_CONTENT_BYTES` defaults, env var override, negative value handling, registry integration (fetch is builtin) |
| `tests/test_mcp_bridge.py` | `toolrecall/mcp_bridge.py` | MCP JSON-RPC ↔ UDS protocol adapter: initialize, tools/list, tools/call, error handling, response formatting |
| `tests/test_mcp_session_io.py`, `tests/test_mcp_session_leak_guard.py` | `toolrecall/daemon.py` (`MCPClientSession`) | Real child processes: stderr drain, response matched by id, buffered lines, `notifications/initialized`, process-group reaping and GC leak guard |
| `tests/test_mcp_bridge_compaction_epoch.py` | `toolrecall/mcp_bridge.py` (`_sync_epoch`) | Compaction-epoch consumer contract: first epoch recorded (no reset), same epoch no reset, changed epoch resets stub state, missing epoch / non-dict body ignored, `compaction_epoch` stripped before the agent, and stub → epoch change → full content re-served |

### Security

| File | Module Under Test | What It Tests |
|------|------------------|---------------|
| `tests/test_cognitive_scan.py` | `toolrecall/daemon.py` (`SecurityGate`) | 70 injection patterns (override instructions, jailbreak tags, exfiltration URLs), 50 legitimate patterns (code, configs, logs) — 86% detection rate |
| `tests/test_ast_security.py` | `toolrecall/daemon.py` (`SecurityGate`) | AST injection detection: `exec()`, `eval()`, `__import__()`, `compile()`, dynamic imports, function redefinition — plus false-positive suppression for safe patterns |

### Knowledge Base & Docs

| File | Module Under Test | What It Tests |
|------|------------------|---------------|
| `tests/test_docs_*.py`, `tests/test_mcp_docs.py` | `toolrecall/docs.py`, `toolrecall/mcp_docs.py` | FTS5 index: freshness/TTL refresh, self-heal rebuild, compaction, remote sources, `docs_search()` / `docs_get_page()` |

### Context Tracker

| File | Module Under Test | What It Tests |
|------|------------------|---------------|
| `tests/test_context_tracker.py` | `toolrecall/context_tracker.py` | Checkpoint lifecycle, dirty/clean tracking, mark_dirty on write/patch, reset, get_stats, concurrent access |

## Test Philosophy

1. **No external dependencies.** Tests should run without network, without API keys, without a running daemon. All daemon tests use a temporary UDS socket.
2. **Deterministic.** No random data, no time-dependent assertions, no flaky tests. If a test fails, it's a real bug.
3. **Isolated.** Each test creates its own temporary files/databases. No test should depend on another test's side effects.
4. **Coverage over perfection.** A simple test that exercises the happy path is worth more than a perfect test that catches every edge case.
5. **Integration at module boundaries.** Pure unit tests for logic (registry resolution). Integration tests for daemon IPC (start a real daemon, call it).

## Key Source Files

| Test File | Tests Module | Lines |
|-----------|-------------|-------|
| `test_mcp_fetch.py` | `toolrecall/mcp_fetch.py` | 120 |
| `test_mcp_registry.py` | `toolrecall/mcp_registry.py` | 162 |
| `test_mcp_config_resolve.py` | `toolrecall/config/mcp.py` | 200 |
| `test_daemon_pid_guard.py` | `toolrecall/daemon.py` | 80 |

## See Also

- [CLI Reference](CLI.md) — how to run tests via CLI commands
- [Configuration Reference](CONFIG_REFERENCE.md) — test configs use the same `toolrecall/config/` loader
- [MCP Multiplexer](MCP_MULTIPLEXER.md) — `mcp_registry.py` tests reference the registry module