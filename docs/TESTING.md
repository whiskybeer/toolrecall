# Testing Guide — Test Philosophy, Organization, and Coverage

## Test Runner

### Quick start (Makefile)

```bash
make setup          # one-time: install dev deps
make test           # full suite
make test-unit      # the release gate selection (locked, tmpfs scratch)
make test-unit-full # same selection, full Hypothesis budgets (nightly/release)
make test-fast      # unit tests only (skip e2e)
make test-file FILE=tests/test_mcp_fetch.py
make test-kw KW=registry
```

The suite targets self-limit to one run per machine and keep their scratch on
tmpfs — see [Making the gate faster](#making-the-gate-faster) for the measured
reasons and the overrides.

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

## Making the gate faster

The suite is ~2900 tests in **one single-threaded pytest process**. On this
development VM (2 vCPU, live daemon and parallel agent sessions sharing it) the
gate selection once took **23:24** while three suites ran at the same time, and
only ~364 s of CPU had been burned at the 20-minute mark. The run is mostly
*waiting*, so more vCPU does not make a single run faster — a serial pytest
cannot use a second core at all. Four measured levers do, and all of them are
wired into the Makefile:

| Lever | What it does | Measured on a 264-test slice |
|---|---|---|
| one gate at a time (`tests/gate_lock.py`, taken from `tests/conftest.py`) | machine-wide `flock`; a second gate queues and prints who holds it | 106 s at load ~7 vs 34–41 s at load ~5 |
| tmpfs scratch (`scripts/test-scratch-dir.sh`) | per-test DBs, sockets and file trees on `/dev/shm` instead of the network-backed cloud disk | 40.7 s → 34.1 s median; the 36–55 s spread collapses to 34–39 s |
| `--basetemp=<tmpfs>/trpt` | short base path for the run | deep `/tmp/pytest-of-*/popen-gw0` paths exceed the 108-byte `AF_UNIX` limit as soon as `-n` is used |
| Hypothesis budget | gate runs at 0.25× the authored `max_examples` | `test_keys.py` + `test_properties.py`, interleaved A/B, 2 rounds: median 206 s → 89 s (per-round ratios 2.0× and 2.5×) |

Gate targets (`test`, `test-unit`, `test-unit-fast`, `test-fast`, `test-e2e`)
take the tmpfs scratch dir and the short basetemp. Ad-hoc targets (`test-file`,
`test-kw`) keep pytest's own basetemp and set `TOOLRECALL_NO_GATE_LOCK=1`: a
single file must not queue behind a 20-minute gate, and must never share the
gate's basetemp — pytest wipes its basetemp at session start.

### One gate at a time

The lock lives in `tests/conftest.py`, not in the Makefile, so it covers **every**
pytest run on the machine: `make test-unit`, a hand-run `pytest tests/`, another
checkout, an agent session. A second gate waits and says so:

```
gate-lock: ANOTHER GATE IS RUNNING — waiting for it to finish
  holder: pid 3350177 in /home/hermes/toolrecall, running 56s
  command: .venv/bin/python -m pytest tests/ -q ... -k "not e2e and not adk"
  lock: /tmp/toolrecall-gate.lock
  waiting: 0s of 7200s (TOOLRECALL_GATE_LOCK_WAIT to change, TOOLRECALL_NO_GATE_LOCK=1 to skip)
```

When the holder finishes, the queued run announces `previous gate finished after
Ns — starting` and proceeds. Ask any time:

```bash
make gate-status     # gate: idle ... | gate: RUNNING + holder pid/checkout/age/command
```

It is an `flock`, not a PID file: `kill -9` or a crash releases the lock in the
kernel, so the machine never wedges on a stale lock (verified: freed within
0.00 s of `SIGKILL`, next gate acquired immediately). The holder's pid, checkout,
age and command live in the lock file purely as metadata for the warning and for
`gate-status`.

Overrides:

```bash
TEST_TMPDIR=/tmp make test-unit                       # scratch back on disk
HYPOTHESIS_SCALE=1 make test-unit                     # full Hypothesis budgets
make test-unit-full                                   # same, as a named target
TOOLRECALL_GATE_LOCK=/tmp/other.lock make test-unit   # different lock file
TOOLRECALL_GATE_LOCK_WAIT=900 make test-unit          # give up after 15 min
TOOLRECALL_GATE_LOCK_WAIT=0 pytest tests/             # never queue, fail fast
TOOLRECALL_NO_GATE_LOCK=1 pytest tests/test_foo.py    # ad-hoc: skip the lock
```

`make test-unit-full` runs the gate selection with the authored example counts —
use it nightly or before a release. The gate echoes its scratch dir, its example
multiplier and its lock file, so a quarter budget is never silent. Lower
budgets still catch regressions, but a property failure that only appears at full
`max_examples` is a real signal: reproduce it with `HYPOTHESIS_SCALE=1` before
concluding a red gate is flaky.

One more timing rule, learned the hard way: never compare a run that *failed*
against one that passed. Hypothesis spends its budget shrinking a counterexample,
so a red run looks far slower than the same run green (193 s red vs 80 s green on
the same two files). Interleave the arms and compare medians of green runs.

**Nested runs inherit the lock.** The holder exports
`TOOLRECALL_GATE_LOCK_HELD=<pid>` and opens the lock fd `O_CLOEXEC`, so a pytest
started from inside a locked gate (a test spawning one, a nested harness) skips
the check instead of deadlocking against its own parent. Do not set that variable
by hand — it is how a gate tells its own children apart from a stranger's gate.

**tmpfs scratch interacts with the shim exclude list.** `/dev/shm` sits under
`/dev/`, one of the shim's default `exclude_prefixes`, so a test that derives a
"workspace" path from `tempfile` tests the skip list instead of the workspace
rule. Keep fixtures that model a workspace TMPDIR-independent
(`tests/test_shim_exclude_agent_home.py` does exactly that); anything that only
needs a scratch *directory* is fine on tmpfs.

**Scratch selection is never the production root.** `scripts/test-scratch-dir.sh`
picks `/dev/shm` when it has >= 1 GB free (one gate run peaks at ~600 MB and
leaves its basetemp behind), otherwise `/tmp`, and only then `TMPDIR` — because
agent sessions set `TMPDIR=~/.hermes/cache/scratch`, and the bench harnesses
refuse a `TOOLRECALL_DATA_DIR` under `~/.hermes` (`Refusing non-hermetic
TOOLRECALL_DATA_DIR`), which turns 9 failures into 19. The gate echoes the
chosen dir on its first line; check it first when the failure list looks
unrelated to your change.

**`-n` (xdist) is not enabled — and measured, it does not help here.**
`pytest-xdist` is a dev dependency and `XDIST_FLAGS` exists, so it looks like a
free win. It is not:

| Selection | serial | `-n 2` | verdict |
|---|---|---|---|
| heavy subset, 207 tests (4× `test_ab_*`, bridge, canon, session_view, shim) | median **110 s** (113 / 110 / 71) | median **150 s** (142 / 157) | **+36 % slower** |
| unit-only, 262 tests (bridge, canon, toml, session_view, shim, adapters) | 37.8 s | 34.7 s | 8 % faster |

Two reasons the heavy half loses: the box has 2 vCPU shared with a live daemon
and other agent sessions, and the benchmark tests are **subprocess-heavy** —
each spawns python/hermes/claude children, so a second worker competes with
grandchildren instead of filling idle cores. xdist also pays worker startup and
a second collection pass per arm.

Parallel runs are also **not correct yet**, independently of speed. In one round
`-n 2` produced four failures that pass in every serial arm, and another round
took 24 min instead of ~2.5:

```
test_ab_deepswe.py::test_load_task_and_local_grader_base_vs_solution
test_ab_factorial_all.py::test_factorial_dry_run_all_6_arms_and_live_safety_gates
test_ab_isolation_spill.py::test_dry_run_both_tracks_creates_artifacts_and_arm_configs
test_ab_isolation_spill.py::test_fixtures_fail_untouched_and_pass_when_solved
```

Cause is the blocked isolation work: `tests/conftest.py` pins shared scratch
paths (`$TMPDIR/toolrecall-hermetic-no-daemon.sock`,
`$TMPDIR/toolrecall-hermetic-import.db`, `-import-knowledge.db`, and a fixed
`/tmp/toolrecall-epoch-probe.txt`) with no `PYTEST_XDIST_WORKER` suffix, so two
workers share one socket and one sqlite file. (The earlier suspicion that tests
vanish under `-n` was wrong: junit-XML comparison of serial vs `-n 2` shows the
same 262 cases with identical outcomes.)

If someone revives parallelism: worker-isolate those paths first, restrict `-n`
to unit-only selections, and expect it to pay only on a box with idle cores.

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