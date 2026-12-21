# Changelog

## [Unreleased]

## [0.8.30] — 2026-12-21

### Added
- **`toolrecall security-audit` — a read-only posture check against the nine-item agent-risk checklist.** `toolrecall/security_audit.py`; exit `1` on any `CRITICAL`, `2` on `WARN` with `--strict`, `--json` for machines, `--db` to audit a backup. Verdicts are `OK` / `WARN` / `CRITICAL` / `SCOPE-OUT` / `NOT-IMPLEMENTED`, and every verdict carries the config value or row count behind it. Docs: `docs/SECURITY_AUDIT.md` and `SECURITY.md` §10. Tests: tests/test_security_audit.py (19).
- **Local operational metrics (`toolrecall/telemetry/local_metrics.py`).** Tracks proxy latency/TTFT/overhead, upstream errors/retries, security gate events, egress events, and MCP multiplexer health in SQLite and surfaces them in `status`, `stats`, and `top`. Tests: tests/test_proxy_local_metrics.py, tests/test_security_mcp_metrics.py, tests/test_local_metrics_ui.py.
- **Native Gemini `contents`/`parts` Working Set & `usageMetadata` telemetry (opt-in via `working_set_gemini`).** Adds range-aware read supersession, `rebuild_premium` accounting, `agy` `role=model` `functionResponse` support, non-2xx SSE usage skipping, and `bench/eval_agy_working_set.py`. Tests: tests/test_working_set_gemini.py, tests/test_proxy_gemini_usage.py, tests/test_eval_agy_working_set.py.
- **Additional benchmark harnesses & analyses.** Adds Commit0 4-repo, DeepSeek 128k compaction-avoidance replication, LongMemEval, SRE log triage, local llama.cpp timing replay, and `docs/EVAL_METHODOLOGY.md`, `docs/WORKING_SET_BENCHMARK_SUMMARY.md`, and `docs/claims.md`.
- **Savings-fit audit command (`toolrecall fit`).** Reports whether ToolRecall pays off on your live proxy traffic, pricing cache-read and fresh-input regimes separately with list-price overlays. Tests: tests/test_cli_fit.py (8).
- **Provider-scoped and live-observed `cache_ratio` for Working Set eviction.** Replaces the fixed `0.10` scalar default with explicit provider-scoped resolution (`deepinfra`/`deepseek`: `0.03`, `anthropic_5m`/`anthropic_1h`: `0.10`, `openai`/`google_gemini`/`xai`: `0.25`, `default_openai_compat`: `0.10`), config/env overrides (`provider_cache_ratios`, `TOOLRECALL_WORKING_SET_CACHE_RATIO`), and a pure-stdlib 3x3 ridge-regression learner (`observed:<provider>:<model>`) fed by OpenRouter `usage.cost` once >= 8 varied turns fit cleanly. Every decision logs `cache_ratio` and `cache_ratio_scope`. Tests: tests/test_working_set_cache_ratio.py (4).
- **Opt-in per-session ON/OFF Working Set switchback.** Setting `TOOLRECALL_WORKING_SET_SWITCHBACK_SALT` (or `switchback_salt` in `working_set.json`) deterministically splits sessions 50/50 and logs `ws_switchback=on|off` (default `""` / disabled); analyze with `bench/stats_ab.py --switchback`. Tests: tests/test_working_set_switchback.py (4).
- **Shared path-provenance classifier (`toolrecall/provenance.py`) and stub-funnel telemetry.** Unifies provenance lists across shim, tracker, and telemetry, and records why repeat reads were served in full. Tests: tests/test_provenance_parity.py (4), tests/test_provenance_source_and_telemetry.py (5), tests/test_stub_funnel.py (11).
- **Scoped proxy override for Claude Remote Control (`toolrecall doctor`).** Keeps Remote Control working alongside forward-proxy routing. Tests: tests/test_doctor_proxy_scope.py (8).
- **Fork-checkpoint A/B harness, `$0` local-execution suite, and verified Dec 2026 summary bundles.** Adds `bench/ab_fork_checkpoint.py` (`--provider` pin, `--preflight-only` real editable build, eviction-wave tracking), `bench/bench_local_execution.py` (fan-out + MCP pooling), `bench/stats_ab.py`, and `bench/verify_benchmark_bundle.py`. Tests: tests/test_ab_fork_checkpoint.py (7), tests/test_bench_stats_ab.py (2), tests/test_bench_local_execution.py (1), tests/test_replay_working_set_db.py (4).

### Fixed
- **Explicit proxy upstream routing (`/t/<host>` base URL; never guess an upstream or re-route `X-Target-Host`).** Without `/t/<host>` or `X-Target-Host`, the proxy now returns `400` locally instead of guessing a cloud host from the path or key prefix (legacy opt-in via `TOOLRECALL_FORWARD_IMPLICIT_ROUTING=1`). Adds forward-only self-target loop protection. Tests: tests/test_proxy_target_routing.py.
- **`toolrecall stop --help` and `toolrecall setup --help` no longer execute side effects.** Both now print usage and return cleanly when `-h` or `--help` is passed. Tests: tests/test_cli_help_guards.py (2).
- **Proxy `api_cache` isolation, redaction, and mutating-method safety.** Hardens credential scoping, redacts sensitive headers before storage, and restricts caching to non-mutating requests. Tests: tests/test_proxy_security_hardening.py (7).
- **Working Set snapshot archiving, post-edit clean re-reads, and wave cooldown.** Archives evicted file snapshots, treats `latest_read > latest_write` as clean again, and enforces per-session cooldowns. Tests: tests/test_working_set_lossless_and_guards.py (5).
- **Counter, tracker, and telemetry tier labeling.** Separates `(local I/O)` execution-layer hits from wire-verified LLM savings across `status`, `agent`, `dedup-stats`, and `stats` JSON, and resolves `access_log` prune deadlocks and counter inflation. Tests: tests/test_counter_and_tracker_integrity.py (8).

### Changed
- **Test gate serialization (`tests/gate_lock.py`, `scripts/test-scratch-dir.sh`, `scripts/gate-status.py`).** Adds machine-wide pytest `flock`, tmpfs scratch helper, reduced hypothesis budget, and documents measured `xdist` results in `docs/TESTING.md`.
- **A per-test cache-DB init is ~2× cheaper on a loaded machine, and `load_config()` ~30× cheaper per call** (`_db._init`, `config._parse_toml_cached`). The suite pins a fresh `TOOLRECALL_CACHE_DB` per test and `tests/conftest.py` calls `_init()` eagerly, so the full schema script plus ~20 `PRAGMA table_info`/`ALTER TABLE` migration checks ran ~2,800 times per gate, each one committing with SQLite's default durability. On a loaded machine that made per-test setup 109–134 ms; on an idle box it is ~31 ms, which is where the statements themselves land.
  - `_init` lowers `synchronous` while the schema script and the migration ladder are written and restores it in `finally`. That state is *derived*: a crash part-way leaves a fresh, re-initialisable database, so the per-commit fsync bought nothing — and the fsync, not the statements, is what a loaded machine turns into 100 ms. The restoration also runs when the script raises, which is pinned by a test, because a durability setting left off would be a production bug rather than a test annoyance.
  - `load_config()` re-parsed the package `config.toml` plus the user config on every call, and `_db()` calls it whenever `TOOLRECALL_CACHE_DB` changes — once or twice per test. The parse is now memoised on `(mtime_ns, size, inode)` and handed out as a deep copy, since `_deep_merge` and `_expand_paths` mutate in place; env overrides, the merge and the unknown-key warning still run per load, and a malformed file still fails open loudly. Cold load 16.6 ms → 0.54 ms repeat.
  - Measured on a 200-test fixture probe with the old code restored from git `HEAD`: per-test setup 130/134 ms → 78/71 ms at load 5–6. On an idle box both arms sit at ~31 ms — what this removes is the wait, not the work, so an idle gate gets the `load_config` saving only.
  - **Rejected deliberately:** a `PRAGMA user_version` "already initialised, skip the ladder" fast path. It takes a repeat init from 27 ms to 0.2 ms and is unsound — the ladder is what heals a database whose tables were replaced or last written by an older build, and a stamp cannot tell that apart from a database that is still current. It broke `test_gc_counter_wipe` (a legacy bank table re-created inside an initialised DB stopped gaining its column); that behaviour is now pinned in `tests/test_db_init_durability.py`.
  - Remaining lever, not taken here: creating 44 schema objects per test. A session-scoped template DB seeded into an absent file measured ~5 ms/test on the probe, but it needs a conftest seeding contract and its prototype still failed 2 of 25 real DB tests, so it wants its own change.
  - Tests: tests/test_db_init_durability.py (4), tests/test_config_toml_cache.py (5).

## [0.8.29] — 2026-12-01

### Added
- **The proxy usage log attributes every request to an agent, model and session (`toolrecall/proxy/attribution.py`, CSV header v5).** `agent_id` comes from `X-ToolRecall-Agent` / `TOOLRECALL_AGENT_ID`, `model` from the request body, and `session` from `X-ToolRecall-Run-Id` / `TOOLRECALL_RUN_ID`, else the body's `metadata.user_id`. Claude Code declares that as semicolon-delimited pseudo-JSON, which `json.loads` rejects, so the session id is pulled out with a regex fallback instead of dropping the row to `unattributed`. A Working Set clean-up is tagged with the same session as its request, so the next response measures it exactly. Attribution is telemetry only: it never enters a cache key, canonical body or dedup decision, and rows written before v5 read back empty (no migration).
  - **A live accounting of the Claude lane reads it back** (`proxy.usage.anthropic_lane`): tokens actually sent to `api.anthropic.com` against the wave `saved_tokens` the provider measured, per agent and provider, with the session that produced each wave. This is what `toolrecall status` and `toolrecall top` now summarise per agent.
  - `prompt_tokens` is what the provider billed: OpenAI-compatible usage already includes the cached prefix, while Anthropic's `input_tokens` excludes it, so the column is `input + cache_read + cache_creation` there. Mixing the two conventions understated a Claude Code turn by the whole cache-write size.
  Tests: tests/test_proxy_attribution.py (6), tests/test_proxy_usage_lane.py (22).

### Changed
- **`toolrecall top` no longer freezes on every key, and `status` is 2–3× faster.** Keys took 5–10 s to redraw, including the view keys that predate the period feature. A profile of a real session showed why: the loop recomputed everything (trend, access log, context, money — ~2.3 s) on every pass, whichever view was open; 11 of its 11.5 s of refresh time was waiting on the daemon (~0.43 s per IPC call on a busy machine); and `blocked_reads_today()` ran a database query on every draw (40 times in 32 s). Tests: tests/test_top_interactive.py (3), tests/test_light_stats.py (6).
  - Data is now loaded on a background thread, and only what the visible view shows. The UI thread only draws and reads keys, so a key never waits on the daemon. A view or period switch shows "Loading …" until its data lands. The first frame appears in ~1.2 s (was 5.9 s); keys redraw in under a second (was 5–10 s). `money_today()` is now loaded only for the stats view, the trend data (~1.4 s) only for the trend view and cached for 30 s, and blocked reads are loaded with the context data instead of per frame.
  - Week/month/total windows are computed in the background and the previous result stays on screen until the new one lands.
  - `status` reads the one cache row and the per-agent table it needs directly from `cache.db` (`telemetry/light_stats.py`, ~1 ms, read-only) instead of the 75-query `get_stats()` and its import chain; `status --details` still uses `get_stats()`. Default `status`, measured end to end: 1.2–1.5 s → 0.4–0.8 s on a quiet machine; median 5.0 s → 2.8 s with the machine at load 7–12.
  - The usage log is grouped per agent and provider once, the decision log is parsed once (`usage_lane.read_decisions`) and shared by every lane, a lane with no logged clean-up is not walked at all (it cannot have removal), and the CSV is read with `csv.reader` instead of `DictReader` and jumps to the predicted tail size instead of doubling. Same results as before (checked row-for-row against the previous implementation on the live logs); `status --total` on a 135-day, 74k-row log, end to end at load 7–12: 14.5 s → 5.5 s.
- **`toolrecall status` and `toolrecall top` are per agent and provider, not Claude-only.** The summary hard-wired "Claude Code — subscription" plus one "hermes" lane (OpenRouter/OpenAI hosts), so Antigravity, Codex and every other agent were missing, and any Anthropic API-key traffic was labelled a subscription. It now shows one block per agent (`telemetry/agent_activity.py`), each with the providers it used, provider-reported cost, measured prompt removal, and tool-read cache hits. Tests: tests/test_agent_activity.py (16).
  - Removal is measured wherever the decision log tags a provider: Anthropic and OpenAI-format hosts (OpenRouter included). `usage_lane.anthropic_lane` takes `agent`, `hosts` and `provider` to narrow the same accounting; defaults are unchanged. Hermes now shows its measured removal too.
  - Agents are grouped by product (`antigravity:swarm_worker` → `antigravity`, `hermes-agent` → `hermes`); agents with no proxy traffic still show their tool reads; traffic without an agent id is `unattributed`; `llm_passthrough` counters no longer drown the read hit rate.
  - "No cost reported" replaces "subscription": Anthropic returns no cost for either plan, so the two cannot be told apart.
  - **Only active agents are listed.** An agent appears when it has proxy requests, or tool-read counters that changed (`agent_cache_stats.updated_at`), in the last 24h; idle ones drop out automatically and come back when they work again. Cumulative read counters are hidden for agents whose last read is older than the window.
  - **Weekly, monthly and total views.** `status --period day|week|month|total` (also `--week`, `--month`, `--total`; aliases `weekly`, `monthly`, `all`) and the same on `top`, where `p` cycles the window. "Total" is every record in the usage log, headed with the date of the first one. The usage log is now parsed once per summary instead of once per agent and provider (24h view 0.58 s → 0.09 s; total 10 s → 1.5 s on a 7.7 MB / 135-day log), and `top` caches the wider windows for 15–60 s.
  - **Fixed the list-price value over-crediting across sessions.** A clean-up was priced against every later request in the window, whatever its session, instead of only its own session's. Invisible over 24h (mostly one session), but a 7-day Claude Code figure read $53.98 where the same data gives $13.88. A wave without a session id keeps the old behaviour.
  - Fixed a wrong label from the first version: cache counters are cumulative since the last stats reset, not 24 h; they are now marked `[since stats reset]`.
- **`toolrecall status` and `toolrecall top` show one plain-language summary, measured numbers only.** Before, `top` led with "SAVED TO LLM TODAY: 56.0M tok" (a chars/4 estimate) while `status` showed 157.8K measured. The two commands disagreed by about 350×, and there were three "without ToolRecall" peaks and three dollar figures to choose from. Both commands now print the same lines from `toolrecall/telemetry/summary.py`: tokens removed from Claude Code prompts as Anthropic measured them, the deepest prompt with and without ToolRecall, that removal at API list prices (subscriptions are not billed in dollars), the bill of pay-per-token agents, and file reads served from cache. Tests: tests/test_status_summary.py (12).
  - The chars/4 tiers are no longer shown: stubbed/deduped "not sent", the session replay, the paid-lane "avoided $", IO tokens saved and per-file token estimates. They are still in `toolrecall stats` (JSON).
  - `usage_lane.anthropic_lane(measured_only=True)` counts a wave without a measured prompt drop as 0 instead of scaling its estimate, so the "without ToolRecall" peak is measured too.
  - `status` names the start command when the daemon is down. `status --details` has the per-cache and per-agent counters. The always-zero config keys and the static terminal-TTL table are gone.

### Fixed
- **`test_ab_commit0_crossover` failed on a busy machine, not on code.** simpy's `tests/test_rt.py` (9 wall-clock tests) asserts real-time deadlines and raised "Simulation too slow" under load, so gold scored 136–137/139. The two tests that grade simpy now pass `ignore=("tests/test_rt.py",)` and pin exact counts (starter 81/130, gold 130/130). `grade_commit0_repo` gains that optional `ignore` argument and grades against the tests it actually ran when it is used. The benchmark never passes it and still grades all 139.
- **The proxy-rewrite golden test leaked its environment into later test modules.** `tests/rewrite_corpus.configure()` pins ~11 `TOOLRECALL_*` variables and nothing restored them, so the shim's default exclude list picked up the golden workdir as `TOOLRECALL_DATA_DIR` and two `test_shim_exclude_agent_home` tests failed only in the full suite. The module now restores `TOOLRECALL_*` on teardown (snapshot taken in its existing `setUpModule`: pytest runs only the first module setup hook it finds). Tests: tests/test_rewrite_golden.py (6).
- **ADK `@cached_tool` served wrong results.** Found by running a real ADK agent (DeepSeek V4.1 Flash) against it: in 3 of 4 sessions the model never fixed the file. Tests: tests/test_adk_cached_tool.py (26).
  - A write tool (`apply_fix`) was cached: the write was skipped and later reads returned the pre-write file. Cacheability now comes from `mcp_tool_is_cacheable` plus extra verbs; a non-cacheable tool always runs and drops the cached entries of its scope. New `read_only=` and `scope=` arguments.
  - `ToolContext` was stringified into the key (it contains the object address), so such tools never hit and added a row per call. The context is no longer keyed, and writes to `tool_context.state` are replayed on a hit.
  - The key had no module, so two `search` tools in different modules shared entries. It is now `<module>.<qualname>` plus the bound arguments, so positional, keyword and default-valued calls share one key.
  - A hit could return another type than the miss (tuple → list, dataclass → `str`, non-string dict keys). Only results that survive a JSON round trip unchanged are stored.
  - The ~0.6 ms daemon ping on every call is memoized for 2 s.
- **`status`/`top` mis-valued Working Set clean-ups on pay-per-token lanes.** Checked against the live logs. Tests: tests/test_lane_savings.py (5).
  - OpenAI-format clean-ups (Hermes on OpenRouter) never carried a session id: the wave read only `metadata.user_id`, while the usage row uses the run-id header or the body's `session_id`. They could not be measured exactly, only by neighbour matching across 7 interleaved sessions. A clean-up now uses its request's session.
  - Hermes had no money line: the price table lists Anthropic models only. A pay-per-token lane is now valued at the rates the provider billed, fitted per model from its own rows (one lane mixed a model with a 95 % cache discount and one with none, so a single fit was refused), minus the cache rebuild. The line reads "Saved, net", not "at API list prices".
  - A clean-up with no session id is no longer priced at all. It was credited to every later request of every session: 1,157 credits for 267 requests, $0.42 "saved" on a $0.31 bill. Its tokens still count.
- **Working Set never evicted anything in Google ADK sessions.** ADK (through LiteLLM) sends a `str` tool return as `{"result": "<text>"}`; the Working Set only looked for file text under `content`/`text`, so a long ADK session logged `no clean file bodies in the request` on every turn and saved nothing. That exact envelope from a file-read tool is now a file body. A `result` key next to other keys, a non-string result, or a tool that is not a file read is still ignored. `WORKING_SET.md` now lists the formats that count as a file read. Tests: tests/test_working_set_result_envelope.py (7).
- **Docker health checks never passed.** `Dockerfile` and `docker-compose.yml` wrote raw JSON (`{"action": "ping"}`) to the daemon socket, but the IPC protocol is length-prefixed JSON keyed by `cmd`, so the daemon reset the connection. They now ping through `toolrecall.transport.TransportClient`. Not verified in a container (no Docker daemon in the dev environment); the replacement command was checked against a live daemon socket. `DOCKER.md` also documented a `:8569/health` probe, which the proxy's SSRF allowlist refuses.
- **The Go client `tr` shadowed coreutils `tr(1)`.** Installed as `/usr/local/bin/tr`, it broke every `tr a-z A-Z` in shell scripts. Arguments that are not one of its subcommands are now handed to the next `tr` on `PATH`.
- **Odysseus `install_agent_cache()` / `install_mcp_cache()` logged "cache installed" but patched nothing.** Three docs presented them as the way to enable caching. They now emit a `RuntimeWarning`, and the docs point to the `@cached_tool` decorators and the MCP bridge, which do work.
- **`toolrecall top` no longer imports the forward proxy** (`tests/test_architecture_boundaries.py` failed on `main`). The Anthropic-lane accounting moved to `toolrecall/telemetry/usage_lane.py`, a read-only module that `extras/tui_top.py`, `toolrecall status` and the proxy share. `proxy.usage.anthropic_lane` stays as a wrapper. Side effect fixed: opening the dashboard no longer creates `~/.toolrecall/proxy_usage.csv`, which importing `proxy.usage` did.
- **`test_working_set_replay_determinism` read the developer's real config.** With `working_set_anthropic = true` in `~/.config/toolrecall/toolrecall.toml`, the "Anthropic is opt-in" test failed on that machine only. It now pins the setting.
- **Remote doc sources accept only `http(s)` URLs.** `urlopen` also reads `file://` and `ftp://`; such an entry in `[[sources.remote]]` is now marked invalid instead of fetched.
- **`make sec` is clean.** Two `nosemgrep` comments had been moved off the line Semgrep checks by the formatter, and the `0o700` (owner-only) chmod needed an annotation. No behaviour change.
- **`[log]`, `[nginx]` and `[cache].skill_ttl` are applied.** They were accepted (or, for `[log]`, warned about as unknown) but never read. Tests: tests/test_config_wiring.py (14).
  - `[log] file`/`level`/`max_days` now configure the rotating log in the daemon and the standalone proxy. Env vars still win. `toolrecall logs` reads the same file; it used to ignore `TOOLRECALL_LOG_FILE`.
  - `toolrecall nginx` renders its template from `site_name`, `domain`, `ssl`, `ssl_cert` and `ssl_key`. `ssl = true` adds an HTTPS server and a redirect. Values that could inject nginx directives are refused with exit 1. The output file is now `~/.toolrecall/nginx-<site_name>.conf`. `[nginx].github` stays accepted and ignored.
  - `skill_ttl`: `-1` caches until a skill file changes, `0` never caches, `N` sets a maximum age in seconds.
- **A deleted skill file no longer leaves a stale `skill_view` result.** Validity only compared the newest mtime, so removing a linked file (or adding one with an old mtime) went unnoticed. The stored `file_count` is now compared too.
- **`toolrecall debug` defaults to port 8574.** It shared 8570 with `[network].port`, so enabling the network daemon broke one of them. (8571 is the Warp edge, 8572/8573 the Warp bench rig.)
- **Shim drift detection ignored the whole `config/` package** (`toolrecall/extras/venvs.py`). The content fingerprint that decides whether a venv runs current shim code still listed `config.py`, which had become the `config/` package. The file hashed as `<missing>` on both sides, so a venv with outdated config code (`load_config` runs in every shimmed process) reported ✅ in sync. A manifest entry ending in `/` now covers every `.py` file in that subpackage, including modules added later. A new test fails if a manifest entry does not exist in the package.
- **`forget_run()`'s containment check is written in the shape static analysis can verify** (`toolrecall/caching/api.py`). The runtime check was already correct — the path must sit inside an `mcp.allowed_paths` root — but it was expressed as `any(candidate.startswith(root + os.sep) for root in roots)`, which CodeQL's `py/path-injection` query does not model as a sanitizer, so the same three sinks stayed open as alerts (#48–#50) after #43–#47 were fixed. It now resolves the matching root first and builds the candidate from that root, guarded by a plain `startswith(root + os.sep)` — the shape the neighbouring `_resolve_trace_file` uses.

### Documentation
- **`google-adk.md`: the estimated savings table is gone.** Its 5–60 % figures were extrapolations. The page now states what `@cached_tool` saves (tool executions, external calls, rate-limit budget; not LLM tokens), when it pays off, and two measurements: real PyPI/GitHub tools (30 → 6 HTTP calls over 5 repeated sessions, LLM input tokens unchanged) and the write-guard correctness run. Also fixed: broken table of contents and tables, stale version note.
- **Measured: Working Set on a real Google ADK agent.** 3 runs per arm on 4 DeepSWE tasks (ADK via LiteLLM, DeepSeek V4.1 Flash): default `60k/20k/25k` −24.6 % billed, −37 % prompt tokens, −31 % solve time; small `30k/10k/15k` −29.2 %; pass rate not measurably different. Added to `README.md`, `RESULTS.md`, `BENCHMARK.md` §12, `google-adk.md` and `WORKING_SET.md`, which now recommends `30k/10k/15k` for ADK in `working_set.json`. The global default stays `60k`: the OpenAI/OpenRouter thresholds also apply to Hermes, where only `60k` is measured. `antigravity.md` no longer says ADK's native Gemini path gets Working Set savings.
- **`configs/aider-mcp.json` removed:** it was an MCP config for Aider, which has no MCP support.
- **Aider has no MCP support.** `AGENT_COMPATIBILITY.md` told users to run `aider --mcp-toolrecall`, an option Aider doesn't have. It now documents the paths that work: the forward proxy (`--openai-api-base`) and the `.pth` shim in Aider's venv. `configs/README.md` and `FORWARD_PROXY.md` are corrected too.
- The remaining one-line module docstrings (`__main__` and the eight `toolrecall.<name>` compatibility aliases for `extras/`) now explain why each alias still exists and how it swaps itself for the real module.
- **Older docs re-checked against the code.**
  - `DOCKER.md`: health check; network-daemon example (inside a container the listener needs `0.0.0.0` + `allow_public`; publish on a private host address).
  - `NORMALIZER.md`: introduced in 0.8.7, not "0.9.0"; list sorting and its switch documented; script cache is not normalised.
  - `RESILIENCE.md`: coalescing is wired into the terminal path only.
  - `KNOWLEDGE_DB.md`: there is no HTTP endpoint; adds the remote-sources, Claude/Antigravity indexing and compaction sections.
  - `herdr.md`: `toolrecall daemon start` replaced by `toolrecall setup`; Context Tracker has 5 tools.
  - `LIBSQL_COMPARISON.md`: real dependency pins and default file name.
  - `HOW_IT_WORKS.md`: invalidation rules, and `shim --install --venv`.
- **Module docstrings for 40 modules that had one line.** Every module of 60+ lines now says what it does, its entry points and its invariants: the proxy package (request pipeline order, Working Set policy, canonicalization profiles, prefix telemetry), the caching domains, telemetry, engine, daemon handlers, config mixins (which sections each owns), the CLI modules (which commands each defines) and the package `__init__`s (the layering the boundary tests enforce).
- **`CONFIG_REFERENCE.md` had the config-file priority backwards.** Files are merged in the order `./toolrecall.toml` → `~/.config/…` → `/etc/…` → `$TOOLRECALL_CONFIG`, and a later file wins. So `/etc` overrides your user file, and both override a project-local file. The reference claimed the opposite. Only the docs changed.
- **README rewritten: 665 → 212 lines.** It now has a pitch, an "Is it for you?" table with one honest number per agent type, a three-path quickstart, one feature table with defaults and links, six headline results with their scope, everyday commands, a minimal config, and links. Numbers repeat nowhere; manuals, caveats, the full CLI list and the full config sample moved to the pages above. `README-pypi.md` was regenerated.
- **New pages so the README can stay short:** [Results](docs/RESULTS.md) (every headline number with workload, n and billing basis), [Installation](docs/INSTALL.md), [Observability](docs/OBSERVABILITY.md), [Working Set Eviction](docs/WORKING_SET.md), [Input Dedup](docs/DEDUP.md), [Shared Network Daemon](docs/NETWORK_DAEMON.md), [Egress Guard](docs/EGRESS_GUARD.md), and a grouped [docs index](docs/README.md) that every page is reachable from. `FORWARD_PROXY.md` keeps short Working Set and dedup sections under the same headings, so existing links still resolve.
- **All benchmark write-ups are in [`docs/BENCHMARK.md`](docs/BENCHMARK.md)** (Parts 1–6). `REAL_AGENT_BENCHMARK.md`, `BENCHMARK_SWEBENCH_SPRINT.md`, `BENCHMARK_COMMIT0_CROSSOVER.md`, `BENCHMARK_FACTORIAL_ALL.md` and `AB_EXPERIMENT_ISOLATION_SPILL.md` were folded in and removed, and links were updated. The real-agent result drops its unmeasured "~68 % at 50 turns" estimate.
- `CONTEXT_TRACKER.md` gains the measured results and labels the O(n²) tables as modelled. `RECALL_TIER.md` gains the when-to-use guidance.
- `MCP_MULTIPLEXER.md`: an unclosed mermaid fence rendered everything after the architecture diagram as code, including the heading `SECURITY.md` links to.
- `toolrecall top`'s module docstring listed four views in the wrong order. It has five: saved, log, trend, stats, help.
- **`docs/CONFIG_REFERENCE.md` now covers every config section, key and environment variable the code accepts, and a test keeps it that way** (`tests/test_docs_reference_sync.py`). New section rows: `[tracker]`, `[network]` + `[network.clients]`, `[spill]`, `[shim]`, `[update]`, `[mcp.clients]`, `[[sources.knowledge]]`. Previously undocumented keys include `cache.api_cache_max_body_mb`, `max_memory_mb`, `vacuum_min_free_mb`, `forward_proxy.extra_hosts`, `canonicalize_default`, `mcp.require_validator`, `security.allow_symlink_escapes`, `recall.ttl` and `storage.db_path`. 29 `TOOLRECALL_*` variables were added, among them the forward-proxy timeouts, the dedup knobs, `NO_AUTOSTART`, `NETWORK_TLS_CA` and the hook compaction switches. The test fails when a key in the loader schema, a variable in `ENV_MAP` or in the code, or a CLI command is missing from the reference. Seven storage rows had a fourth column inside a three-column table, so GitHub dropped their examples; that is fixed too.
- The shipped `config.toml` comment for `[mcp].allow_terminal` still said the shim caches every `subprocess.run()`/`Popen()` call. That stopped in 0.8.19; the switch gates daemon-run terminal commands.
- **References to modules that became packages are fixed, and the guard now catches them** (`tests/test_module_integrity.py`). `docs/CLI.md`, `docs/CONFIG_REFERENCE.md` and `docs/TESTING.md` still cited `toolrecall/cli.py`, `config.py` and `proxy.py`. The test accepted a cited `x.py` whenever an `x/` package existed, so it never flagged them. Each `CLI.md` command now names the module that defines it.
- **`docs/CLI.md` covers every command.** New sections: `tool-usage`, `index-remote`, `docs-rejects`, `index-compact`, `logs`, `update`. `init` writes `.env` to `~/.config/toolrecall/`, not `~/.toolrecall/`. The `debug` section lists the default ports in use.
- **Removed two commands that do not exist:** `toolrecall refresh-file` (`SECURITY.md`; the MCP tool `cache_refresh_file` does this) and `toolrecall cache-status` (`docs/PERF_ACCESS_LOG_PRUNE.md`).
- **`docs/HOW_IT_WORKS.md` corrections:** a forward-proxy hit never reaches the provider, so it does not "qualify for prefix caching". The proxy key is method + host + path + (canonicalized) body. Terminal keys include the cwd. The terminal speedup uses the measured 5.33 ms → 0.014 ms instead of an unsourced "~1.5 s fork".
- **The shim does not cache subprocesses** (since v0.8.19). `google-adk.md` and `AGENT_COMPATIBILITY.md` still said it caches `subprocess.run`/`Popen`. Cline is a TypeScript VS Code extension, not a Python agent; it is now rated *Selective* and the shim is marked N/A.
- **Broken anchors fixed:** `AGENT_COMPATIBILITY.md#claude-code` (5 inbound links), the Warp row, the `google-adk.md` TOC and `CANONICALIZATION.md#controls-run`.
- **`ARCHITECTURE.md` module map** now lists `working_set.py`, `spill.py`, `compact.py`, `proxy/working_set_policy.py`, `proxy/attribution.py` and every adapter.
- **CLI strings:** `toolrecall init` names `toolrecall.toml`, not `config.toml`. `--help` lists `turso enable`/`disable`. The `turso_cli` docstring says `toolrecall turso`, not `tr turso`.
- `COST_SAVINGS.md`: Gemini has implicit prefix caching, and Cline is removed from the stateless-agent list.

## [0.8.28] — 2026-11-29

### Features & Working Set
- **Unified forward-proxy Working Set Eviction (`toolrecall/working_set.py`, `toolrecall/proxy/working_set_policy.py`):** Replaced the standalone `plugins/hermes-working-set/` plugin with a provider-aware forward-proxy Working Set policy operating on `/v1/chat/completions` and `/v1/messages`:
  - **Provider-split defaults:** Enabled by default for OpenAI/OpenRouter (`[forward_proxy] working_set = true`, `60k/20k/25k` thresholds) and **opt-in (default `false`)** for Anthropic/Claude (`[forward_proxy] working_set_anthropic`, `TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC`, or `"anthropic_enabled": true` in `working_set.json`, with `30k/10k/15k` `5m` and `60k/20k/25k` `ttl: "1h"` thresholds plus 4-slot pinned breakpoints).
  - **Lossless eviction & pruning:** Evicts superseded file reads and stale `tool` / `tool_result` outputs (including ephemeral `web_search` / `web_extract` results and chunk-level dedup via `TOOLRECALL_DEDUP_CHUNKS`), keeps assistant `tool_calls` input eviction opt-in (`evict_tool_inputs = false` by default) to avoid stub-imitation hallucinations, persists sticky evicted keys + per-conversation Anthropic pin state (`working_set_state.json`), rotates `working_set_decisions.jsonl`, and auto-prunes archived `ws_evicted/` blobs (`7` days / `50 MB` / `2,000` files).
- **Spill-at-write-time output blobs (`toolrecall/spill.py`, `toolrecall/recall.py`, `toolrecall/client.py`, `plugins/hermes-toolrecall-spill/`):** oversize tool results (`terminal`, `search_files`, `execute_code`, `web_search`, `web_extract`, `browser_exec`, `session_search`) are replaced at write time with a `[toolrecall spill]` preview while the verbatim body is persisted for lossless paging — unlike retroactive eviction this keeps the transcript append-only, so provider prefix caching stays intact. `recall_get()` restores a block verbatim, by line range (`start_line`/`end_line`) or by `query`. Opt-in (`[spill] enabled`, `TOOLRECALL_SPILL_ENABLED`), 4 KB threshold (`max_bytes`), 24 h TTL, optional semantic previews (`compact`), and the archive directory comes from config only (`file_dir`). `Tests: tests/test_spill.py (14)`.

### Security & Fail-Closed
- **`forget_run()` no longer opens caller-supplied paths outside the allowlist** (`toolrecall/caching/api.py`). Its trace branch opened whatever path it was handed, so a local socket client could make the daemon read an arbitrary file and mine it for `request_hash` values (CodeQL `py/path-injection`, five open alerts). A path target now passes `check_path_allowed` plus an explicit `realpath` containment test against `mcp.allowed_paths`, and anything else is treated as a non-path target. `Tests: tests/test_replay_forget.py (12)`.
- **`cached_shell_exec` now fails closed when the daemon is down** (`toolrecall/client.py`), matching `cached_terminal` instead of bypassing `SecurityGate` via local execution; `refresh_file` fallback now enforces `allowed_paths`.
- **`SecurityGate.check_ast_injection`** (`toolrecall/daemon.py`) now recurses into nested `dict` and `list` arguments instead of checking only top-level string values.
- **Bounded oversized-frame drain** in `transport.receive_message()` prevents multi-GB RAM allocation on forged 4-byte length prefixes, and returns `None` on partial mid-frame EOF.
- **The daemon-less `cached_read` / `refresh_file` fallbacks now deny when `mcp.allowed_paths` is empty** (`toolrecall/client.py`), as the daemon does. They previously skipped the allowlist check on an empty list — failing open exactly where the daemon fails closed.
- **A forged frame length above 16 MB now drops the connection** (`transport.receive_message`) instead of draining only the first 16 MB and leaving the stream out of sync, so the leftover payload could be read as the next frame.
- **The sensitive-file blocklist covers the credential stores that live in `$HOME`** (`toolrecall/_db.py`). With the packaged `["~"]` allowlist, `~/.claude/.credentials.json`, `~/.claude.json`, `~/.hermes/auth.json`, `~/.copilot/config.json` and `~/.bash_history` were readable through ToolRecall. Added: other agents' login files (Codex, Gemini, OpenCode), git/pg/PyPI/Vault credentials, kube config, gnupg, pass, keyrings, browser profiles, and shell/REPL history.
- **Opt-in scoped environment for multiplexed MCP servers** (`[mcp_multiplex] scoped_env`, `TOOLRECALL_MCP_MULTIPLEX_SCOPED_ENV`). Every server used to inherit the daemon's whole environment and every `~/.toolrecall/.env` entry; with the flag on, a server gets a small base environment, its own `env` table and only the secrets named in `env_passthrough` (built-in `github` declares its tokens). Off by default.

### Fixes
- **`ensure_shim` writes the repo overlay even when the shim content already matches** (`toolrecall/extras/venvs.py`). The overlay `.pth` (`00_toolrecall_repo.pth`) was only written on drift or when a stale snapshot existed, but it is also what gives `tr_shim.pth` a path to import from. A venv created with `--system-site-packages` inherits a matching `toolrecall` and processes its own site-packages *before* the base interpreter's, so the shim import failed at startup: every process in that venv ran unshimmed while `shim_status` reported matching manifests (`applied=False`). Found by the Linux CI gate; `Tests: tests/test_venvs.py (34)`.
- **A daemon read timeout is reported even when the fallback denies the path** (`toolrecall/client.py`). The allowlist-denied branch of `cached_read()` returned the denial without `_daemon_timeout`, so the shim's read budget and circuit breaker stayed blind for every path outside `mcp.allowed_paths`: each such read paid the full socket budget and the breaker never opened. Found by the Linux CI gate, whose temp dirs sit outside the packaged `~` allowlist. `Tests: tests/test_client.py, tests/test_shim_read_timeout.py (11)`.
- **Working-set sticky state no longer breaks headless replay or leaks across sessions** (`toolrecall/proxy/working_set_policy.py`). Sticky evictions were stored globally and replayed into every request with the same tool-call id and content. On an identical rerun, run 1's later eviction waves were applied to run 2's earlier turns; those bodies no longer matched run 1, so the forward-proxy replay cache missed from that turn on (reproduced: the first turn of a 25-turn rerun was rewritten). Entries are now scoped per conversation and replayed only into requests at least as long as the request the wave fired on; Anthropic pin anchors keep a per-conversation history resolved the same way. Unscoped entries written by earlier builds are ignored, so a running session re-evicts once after the upgrade. Regression tests: `tests/test_working_set_replay_determinism.py`.
- **Archived working-set blobs and spill files are owner-only** (`toolrecall/working_set.py`, `toolrecall/spill.py`). They hold raw tool output, which can include secrets; with the default umask and a `0755` `~/.toolrecall` they were readable by every local user. Files are now `0600`, newly created directories `0700` (an existing directory's mode is left alone); blobs are written via temp file + rename.
- **Working-set provider detection uses the request path** (`toolrecall/proxy/working_set_policy.py`, `toolrecall/proxy/server.py`). `/v1/messages` is always treated as Anthropic (opt-in policy), even when the body carries no `system`, `cache_control` or tool blocks. On `/chat/completions` the body still decides: Claude models sent through OpenRouter with `cache_control` blocks pay Anthropic's cache-write premium, so they follow the Anthropic policy (off unless `working_set_anthropic = true`).
- **Archived blobs a live conversation still points to are kept fresh.** Replaying a conversation's evictions now refreshes the mtime of the blobs its pointers name (at most once per 5 min per conversation), so the oldest-first age/quota prune no longer deletes a blob underneath a live session's pointer. The 50 MB / 2,000-file quota can still remove referenced blobs when it is exceeded by live sessions alone.
- **`spill_output` takes its archive directory from config only** (`toolrecall/daemon_handlers/admin.py`). A request-supplied `file_dir` let any local socket client make the daemon create directories and write files outside `mcp.allowed_paths`; no caller used it. The command was already local-only.
- **Shim non-context system directories match at the filesystem root** (`toolrecall/shim.py`). `/etc/`, `/opt/`, `/usr/lib/`, `/usr/share/`, `/usr/local/lib/` matched anywhere in a path, so a project's own `etc/` folder was booked as machine plumbing. Hidden per-user tool dirs (`/.cargo/bin/`, `/.npm/`, …) still match anywhere.
- **Commit0 grading never reports more than 100%** (`bench/ab_commit0_crossover.py`). `REPO_EXPECTED_TESTS` is the count at the pinned upstream commit; a local checkout can collect more (tinydb gold collects 201 vs 200), which produced `pass_pct = 100.5`. The total is now the larger of the table and what pytest ran. Its tests and the DeepSWE grader fixture (bare `python` → `sys.executable`) no longer depend on the host.
- **Eviction placeholders no longer name a Hermes tool.** They said "use `read_file` on that path"; Claude Code's tool is `Read`. They now say "read that file".
- **The access-log prune banks what it drops, and never caps the money tier** (`toolrecall/telemetry/stats.py`). The key-based prune deleted rows without recording them, so per-day history lived only in the rolling window — on a busy DB that was minutes (measured: 51,340 rows = 26 min, 51,259 of them one benchmark's reads), and every savings report then priced past days at `0`. The prune now aggregates the rows it drops into `access_log_banked` (a MOVE, never a discard — the same rule `reset_stats()` already followed), excludes `mcp_dedup`/`mcp_delta`/`incremental_reads` from the row cap in favour of a time horizon (`[cache] access_log_money_keep_days`, default 30 days), and bounds its own work to 2,000 rows per call so a cache read never stalls behind bookkeeping. `toolrecall stats` gains an `access_log` coverage block (`window_start_ts`, `money_window_start_ts`, `banked_days`) so a consumer can report *unmeasurable* instead of a false `0`; `toolrecall trend`'s coverage reports the effective `access_log_keep` instead of a hardcoded 50k.
- **Shim stub provenance gate (`toolrecall/shim.py`, `toolrecall/shim_stub.py`, `toolrecall/mcp_bridge.py`, `toolrecall/daemon_handlers/cache.py`):** `_tag_source_for()` now excludes non-context system/PATH directories (`_NON_CONTEXT_DIR_MARKERS`: `/etc/`, `/usr/lib/`, `/usr/share/`, `/usr/local/lib/`, `/opt/`, `/.local/bin/`, `/.cargo/bin/`, `/.npm/`, `/__pypackages__/`) so machine plumbing stays `"shim"` instead of inflating `tokens_not_sent_measured` as `"agent_tool"`; `dedup_tokens` counters also record `"stub:shim"` / `"stub:bridge"` provenance in `access_log.client`.
- **A killed shim probe is no longer reported as a missing shim** (`toolrecall/healthcheck.py`). `_classify_shim_output()` saw only stdout — `r.returncode` was dropped — so a probe killed under load (rc `-9`, empty stdout) or crashed (non-zero rc, traceback) parsed as "no working venv" and produced `shim=inactive` plus "run `--install --venv`" for a host whose probe passed 5/5 venvs minutes later (2026-11-27 daily cron). It now takes `rc`: empty output → `unknown`/`probe_empty`, non-zero rc with no parseable venv block → `unknown`/`probe_crashed`, and those two (plus `probe_error`) are retried once inside `TOOLRECALL_SHIM_PROBE_TOTAL_S` (default 75 s). Parsed rows still outrank the exit code, so a CLI that exits 1 because *another* discovered venv is bare stays `active`, and a failing-but-installed shim stays `inactive`. Timeouts are not retried — the expensive failure — so a caller's timeout is not doubled.
- **Daemon & MCP multiplexer (`toolrecall/daemon.py`):** `MCPClientSession._send_raw` terminates failed subprocesses before respawning, re-runs `initialize()`, and resets `_reconnect_count` only after `json.loads()` succeeds. `_member_ns()` routes through `keys.digest16`. `daemon_status()` removes the unreachable duplicate ping block, and `run_daemon()` guards `faulthandler.enable()` when `sys.stderr` lacks a `fileno()`.
- **Auto-updater (`toolrecall/updater.py`, `toolrecall/daemon.py`):** `apply_update()` passes `--pip-args` to `pipx upgrade` instead of invalid `install --upgrade`; `_run_update_refresher()` now honors `[update].auto_apply` by applying the update and cleanly stopping the daemon for systemd restart.
- **Anthropic SSE & Proxy (`toolrecall/proxy.py`, `toolrecall/dedup.py`):** `_parse_sse_usage_tail()` and `_log_proxy_usage()` now parse Anthropic `message_start`/`message_delta` (`input_tokens`/`output_tokens`), stream HITs parse SSE usage, `STREAM` rows log `request_hash`, 502 error bodies return `bytes`, `tee_settle.register()` runs after connection setup, and `_forward_breakers` are scoped per host. `dedup.maybe_stub_image_data()` now records `_count()`.
- **Cache, Storage & Shim (`toolrecall/cache.py`, `toolrecall/storage/libsql.py`, `toolrecall/shim_stub.py`, `toolrecall/shim.py`):** Fixed `cached_skill()` `sqlite3.Row.get()` `AttributeError`, `_maybe_revalidate_terminal()` `hit_streak` selection, `_ensure_db_integrity()` DB path lookup, and `invalidate_file()` path normalization; added `keys()` and `executescript()` to `_LibSQLRow`/`_LibSQLConnection`. Fixed `shim_stub.instance()` config resolution on first `maybe_stub()` and `reset_path()` state preservation; `shim._serve_local()` refreshes temp files when `note` changes and resets stub state on non-read `open()`.
- **Config, Normalizer, TUI, Bridge & Adapters:** Moved `log_shell_fallback` into `[cache]` in `config.toml`; fixed missing `_BOOL_KEYS`, `_LIST_KEYS`, and `Config._KNOWN` entries in `config.py`. Fixed `normalizer.canonical_command()` flag bundling before path args and tilde expansion. Merged the unreachable `view == "context"` block in `tui_top.py`. Fixed JSON-RPC notification handling and `patch`/`cache_refresh_file` stub resets in `mcp_bridge.py`. Eliminated double `cached_mcp_check` miss counting in `google_adk`, `langchain`, and `odysseus` adapters.
- **DB self-recovery now recovers** (`toolrecall/cache.py`, `toolrecall/_db.py`). The integrity check became live for default installs, which made `_recover_database` reachable; it unlinked the dump before re-importing it, replayed the dump into a DB that already had the schema (its own `CREATE TABLE` failed on line one), replayed a damaged file's `ROLLBACK; -- due to errors` trailer verbatim (discarding every recovered row), and left the daemon's shared connection on the renamed corrupt file. The dump is now replayed into an empty file, the trailer becomes a commit, the schema is applied afterwards, and the singleton connection is reset under the DB lock (`_db.db_reset_connection`). The corrupt original is still kept as `.corrupt-<ts>.bak`.
- **An auto-updated daemon now comes back up** (`toolrecall/daemon.py`). After a successful `auto_apply` upgrade the daemon exited 0, which the shipped `Restart=on-failure` units do not restart. It now exits 75 (`EX_TEMPFAIL`) when it stopped itself to pick up a new version.
- **MCP child processes are handled robustly** (`MCPClientSession`): stderr is drained (an unread pipe stalled chatty servers at ~64 KB and surfaced as a 30 s timeout), only the message carrying the request's id and no `method` is taken as the response (a notification sent first used to be returned as the answer), one raw-fd reader replaces `select()` + buffered `readline()` (lines already buffered caused false timeouts), `notifications/initialized` is sent after `initialize`, connection errors quote the child's last stderr lines, and `start_new_session` replaces `preexec_fn` in the multithreaded daemon.
- **The update notice goes to stderr, and `toolrecall hook …` skips the update check** (`toolrecall/cli.py`), so `toolrecall stats | jq` and the per-tool-call hook JSON stay clean.
- **`toolrecall hook claude print-config` embeds a resolvable command** (`toolrecall/adapters/claude_code.py`): the `tr-cc-hook` entry point or this interpreter, instead of a bare `python3` that cannot import toolrecall under pipx.
- **Proxy:** the per-host circuit-breaker map no longer needs a `True` sentinel; an orphaned half-comment from the tee-registration move is gone.
- **Go client resolves the socket like the Python client** (`go-client/main.go`): it skipped `TOOLRECALL_UDS_PATH`, the foreign-uid `XDG_RUNTIME_DIR` guard and the `/run/user/<uid>` step, so in shells without `XDG_RUNTIME_DIR` it dialled a path the systemd daemon was not on.
- **`[cache].hash_algorithm`:** any value other than `sha256` silently selected md5 (a typo changed every cache key). Unknown values now warn and use sha256; `md5` still works but emits a `FutureWarning` — it was a one-release rollback aid since 0.8.22.
- **Langfuse adapter SDK contract corrected (`toolrecall/adapters/langfuse.py`):** the code comments claimed SDK v4 replaces the whole span-metadata object under a ~9 KB byte ceiling. Live tests against langfuse 4.18.0 and 5.2.0 show the opposite on both counts: metadata is flattened to per-key attributes and **merges** (no byte cap exists), while the real constraint is the OTel span attribute-count cap (default 128), under which the SDK drops *new* metadata keys from the tail. `_report_verdict` now skips its write (logged) when the active span has no free slot, instead of writing a verdict the SDK silently drops. New `tests/test_e2e_langfuse_adapter.py` runs the real SDK (`importorskip`; skipped in the repo venv).
- **`mypy --check-untyped-defs` is now on** (`make type`, `linux-ci`): the bodies of unannotated functions were never checked. It found 31 errors (reused variable types, `None`-typed attributes, a redefined name, a Windows-only constant); all fixed. One behaviour change: `DaemonServer.stop()` no longer warns "server close failed" when it runs before a socket was bound.
- **Shim overlay-first for source checkouts (`toolrecall/venvs.py`):** `ensure_shim()` now overlays target venvs onto `_source_root()` directly via `00_toolrecall_repo.pth` (and replaces any frozen `site-packages/toolrecall` snapshot even when bytes match at a release commit) instead of running `pip install --upgrade` first, preventing shimmed venvs from drifting on subsequent commits.


### Performance
- **The OS-level shim no longer imports `logging` or `difflib` at process start** (`toolrecall/lazylog.py`, `toolrecall/shim*.py`, `toolrecall/stub_core.py`). The `.pth` loads the shim into every Python process. Interleaved timing, 41 runs each: bare Python 19.7 ms, shim import 76.1 → 63.4 ms median. `tests/test_lazylog.py` fails if importing the shim loads `logging` again.
### Refactoring
- **`ForwardProxyHandler._handle` split into phases** (`toolrecall/proxy.py`): 580 lines / cyclomatic complexity 115 → a 7-complexity outline over `_resolve_target`, `_read_body`, `_request_policy` (a `_RequestPolicy` tuple holding the cache key) and one of `_serve_streaming`, `_serve_no_cache`, `_serve_cache_hit`, `_serve_miss`. The repeated "prefix-bust + usage row + attribution" tails are one `_record_usage`. Behaviour unchanged: the 477 proxy/tee/canon/dedup/replay tests pass before and after.
- **`DaemonServer._route` is a lookup table** (`_ROUTES`, `_COUNTED_ROUTES`): complexity 51 → 6, same 47 commands; `tests/test_daemon_route_table.py` checks every row names a real method.
- **The package is decomposed into subpackages wired through a `RuntimeContext`** (`toolrecall/config/`, `proxy/`, `cli/`, `daemon_handlers/`, `engine/`, `caching/`, `telemetry/`, `security/`, `mcp/`, `extras/`). `config.py`, `proxy.py`, `cli.py` and `cache.py` had grown into 2–3 k-line modules; each is now a package facade that still exports the same public names, and callers receive narrow per-subsystem config views instead of the whole `Config`. Bundled MCP servers and utilities moved to `toolrecall/extras/`. Behaviour unchanged; `tests/test_architecture_boundaries.py` and `tests/test_modular_refactor_regressions.py` pin the import graph, cold imports and `reload` behaviour.


### Removed
- Unreferenced code (no caller in the package, tests, docs, scripts or bench): `cache.invalidate_browser_url`, `cli._ensure_shim`, `cli._toolrecall_command_for_hook`, `docs._ensure_meta_table`, `docs_sources._parse_urls`, `replay.active_mode`, `storage.backend_supports_sync`, `toml_serializer._is_inline_compatible`, `odysseus._check_cache`, and the `Config` properties `mcp_allowed_terminal_patterns`, `mcp_require_validator`, `docs_index_ttl`, `terminal_ttl` (callers read `config.get` directly).

### Benchmarks & Tooling
- **Long-horizon & eval benchmarks (`bench/`):** Added Docker-free DeepSWE v1.1 paired continuous harness (`bench/ab_deepswe.py`), Commit0 crossover harness (`bench/ab_commit0_crossover.py`), Langfuse eval-loop exported-verdict benchmark (`bench/langfuse_verdict_export.py`), and `ws_evicted` DB replay tool (`bench/replay_working_set_db.py`), plus `--issue-offset` / `--shuffle-seed` / `--working-set` support in `bench/ab_swebench_sprint.py`. Standardized benchmark deltas and documentation to use negative percentages (`-X%`) for cost/token reductions and positive (`+X%`) for increases.
- **Bench harnesses no longer carry a machine-specific checkout path** (`bench/run_django_endurance.py`, `bench/run_flask_endurance.py`): the source-tree default came from the author's home directory, so the harness only ran on one host. It now comes from `DJANGO_SRC` / `FLASK_SRC`, falling back to a sibling checkout next to the repository.

### Docs
- **Working Set & benchmark documentation (`README.md`, `docs/FORWARD_PROXY.md`, `docs/CLAUDE_CODE_INTEGRATIONS.md`, `docs/AGENT_COMPATIBILITY.md`, `docs/BENCHMARK_SWEBENCH_SPRINT.md`, `docs/BENCHMARK_COMMIT0_CROSSOVER.md`, `docs/COST_SAVINGS.md`):** Documented unified forward-proxy Working Set defaults (OpenAI/OpenRouter default ON, Anthropic/Claude opt-in, `evict_tool_inputs` opt-in), blob pruning, Commit0 crossover findings, 40-issue SWE-bench sprint + reverted prompt/eager-boundary evaluation, and DeepSWE v1.1 results. Completed `docs/CONFIG_REFERENCE.md` coverage for `TOOLRECALL_DEDUP_CHUNKS`, `TOOLRECALL_SPILL_FILE_DIR`, `TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC`, and agent compaction env vars.
- **One story for the `allowed_paths` default** (`README.md`, `SECURITY.md` §1.B, `docs/CONFIG_REFERENCE.md`, packaged `config.toml`, `toml_serializer.DEFAULT_CONFIG`): the packaged base is `["~"]`, `toolrecall init` writes `["/tmp", "~/.toolrecall"]`, and a list in your config replaces the base. The README had quoted a value only `DEFAULT_CONFIG` carried. `DEFAULT_CONFIG` is aligned with the base and a test fails if they drift.
- **`SECURITY.md` §1.G documents the cognitive and AST argument scans** — what they refuse, that they are on by default, the legitimate calls they also block, that there is no per-tool exemption, and what they miss. Also corrected: the shim row claimed `subprocess` is patched (removed in v0.8.19), and a stale test count.
- **`docs/ARCHITECTURE.md` §2** now states what the Agnostic, Fail-closed, Transparent and Local principles actually cover, including the agent-specific adapters, the read/management fallbacks, the on-by-default behaviours and the update check; the MCP bridge is no longer described as logic-free.
- **`docs/AGENTS.md`** no longer promises "7.4× longer" sessions or tells the model to edit its own history: it says the harness performs the removal, that ToolRecall emits no content markers, and that real sessions see ~10–15 %.
- **Environment variables:** `docs/CONFIG_REFERENCE.md` documents the variables the code read but the docs omitted (including `TOOLRECALL_NETWORK_TLS_INSECURE`); `TOOLRECALL_WAF`, `TOOLRECALL_CANONICALIZE` and `TOOLRECALL_FETCH_LOG` were documented but read nowhere — now `TOOLRECALL_AGY_WAF` / `TOOLRECALL_CANONICALIZE_DEFAULT` / removed. `tests/test_env_vars_documented.py` checks both directions.
- README: the "every command auto-starts the daemon" claim is narrowed to the commands that do; `docs/TESTING.md` no longer lists four test files that do not exist; `toolrecall --help` lists `tool-usage`, `index-remote`, `docs-rejects` and `dedup-stats`.

### Tests
- The autouse fixture now applies the schema to each per-test DB when `toolrecall.cache` is loaded; before, direct-SQLite paths warned "no such table" (~35 times per run) and the tests silently covered only the in-memory layer.
- New `.github/workflows/linux-ci.yml`: ruff, mypy, the zero-deps check and the unit suite on Python 3.11 and 3.12 for every push and PR (the only workflow before was `windows-smoke`; `make validate` ran only locally, and `sec` stays a local step). Not yet run on GitHub.
- New: `test_db_recovery`, `test_daemon_auto_update_restart`, `test_mcp_session_io` (real child processes), `test_review_followups`, `test_lazylog`, `test_cli_help_complete`, `test_env_vars_documented`, `test_config_defaults_consistent`. The `langchain` marker is registered; without `uv` the Makefile uses `.venv/bin/python` when it exists.
- Billed-LLM tests (`adk_llm`, `live_llm`) are skipped unless `TOOLRECALL_RUN_LIVE_LLM=1` — a marker alone skipped nothing, so `make test-e2e` attempted Gemini calls. The ADK tool-cache e2e tests start their own hermetic daemon (they failed without a live one). The 12 e2e failures seen on the branch base are gone.
- **The suite no longer depends on the developer's machine.** Three CI-only failures came from ambient state, not from the products: the client fallback tests assumed the fixture temp dir sat under `$HOME` (it does on a workstation, never on a runner) and now pin `TOOLRECALL_MCP_ALLOWED_PATHS`; `TestCanonicalizeDefaultHTTP` / `TestStoreRaceClosed` patched `toolrecall.proxy._canonicalize_default`, but `proxy.server` binds that name at import, so they only passed where the operator's config set `canonicalize_default = "hermes"` — they now patch the module the handler reads; `TestEnsureShimRealVenv` reports `shim_status` on failure instead of a bare `False is not true`.
- `linux-ci` gains a `go` job (gofmt, vet, test, build for `go/dedup` and `go-client`) and installs the `libsql` extra, as do `make setup` / `make sync`; a Go e2e test builds `tr` and pings a hermetic daemon.


### Behavior changes to know
- **The forward proxy now rewrites OpenAI/OpenRouter request bodies by default.** Working-set eviction (`[forward_proxy] working_set`, default `true`) replaces old tool outputs with pointers once a conversation passes `60k` resident tokens, and archives the originals under `~/.toolrecall/ws_evicted/` (owner-only, pruned after 7 days / 50 MB / 2,000 files). Any agent already pointed at `:8569` (e.g. Hermes via `OPENAI_BASE_URL`) gets this on upgrade. Opt out with `working_set = false`, `TOOLRECALL_FORWARD_WORKING_SET=0`, or the `X-ToolRecall-No-Working-Set: 1` header. Anthropic/Claude stays opt-in (`working_set_anthropic`).
- Daemon-less `cached_read` / `refresh_file` refuse when `mcp.allowed_paths` is `[]`.
- The update notice is printed on **stderr**, not stdout.
- A daemon that auto-updated exits with status **75**; systemd units with `Restart=on-failure` restart it.
- `toolrecall hook claude print-config` prints an absolute command; re-run it if your hook config still says `python3 -m …`.
- Reading `~/.claude.json`, `~/.claude/.credentials.json`, `~/.hermes/auth.json`, shell history and similar through ToolRecall is now refused even inside an allowed directory.
- `[cache].hash_algorithm = "md5"` warns (deprecated); an unrecognised value warns and uses sha256 instead of silently using md5.
- **Request-dedup savings are attributable per agent** (`toolrecall/dedup_stats.py`, `toolrecall/proxy/server.py`, `toolrecall/cli/stats.py`). The ledger is keyed `(tool, agent_id)`; on a shared daemon two agents stubbing the same tool previously merged into one row, which made any per-agent dedup claim unverifiable. `dedup-stats --by-agent` / `--agent-id <id>` read the new dimension, and the merged default view says so when N agents contributed. The legacy single-key table is rebuilt in place on first use with its rows kept as unattributed (`''`), never credited to whoever was running. New `toolrecall dedup-stats --by-agent`.
- The MCP bridge's identity is now carried through `mcp_cache` rows and the shim's `dedup_tokens` counter, so `access_log.agent_id` is populated for MCP and shim stubs instead of `NULL`.
- To attribute **Hermes' own LLM traffic** (request-body dedup happens in the proxy, not the bridge): `hermes config set model.default_headers.X-ToolRecall-Agent hermes`. Takes effect for new agent sessions; no prompt-cache cost. Harness compactors must send `agent_id` with their `dedup_tokens` telemetry — a path prefix is not attribution (see `docs/AGENT_TRACKING.md`).

## [0.8.26] — 2026-11-17

### Security
- **Prompt canonicalization is linear on adversarial input** (`py/polynomial-redos`,
  alerts 41/42). `<USER_SETTINGS_CHANGE>` and `<ADDITIONAL_METADATA>` blocks were stripped
  with `OPEN[\s\S]*?CLOSE` under `re.sub`; a prompt carrying many opening tags and no closing
  tag made every start position rescan to end-of-string, so the canonicalizer — which runs on
  attacker-supplied request text before hashing — did O(n²) work. Both sites now go through
  `_strip_tagged_blocks`, a single left-to-right `str.find` pass that is linear on every input
  and byte-identical to the regex it replaced (17 equivalence cases per pattern plus 20k-tag
  timing assertions in `tests/test_canon_redos.py`). The compiled regexes stay as reference
  implementations for those tests.
- **Blocked-read warnings no longer look like a credential leak** (alerts 37–40,
  `py/clear-text-logging-sensitive-data`). The alerts traced to a test fixture variable named
  `secret` whose value is a path, not a secret value: the warning logs the path of a blocked
  file and never its contents, which `logging_setup`'s sensitive-data policy already excludes.
  The fixture is renamed `env_path`; the operator log keeps its detail.

### Docs
- **README claims now match the published benchmark page.** The measured section leads with the
  cross-domain suite: billed cost −9.9% to −89.2% across the eight-domain suite, Django 5.1.4
  endurance 12.0–41.3% on realistic `offset`/`limit` reads and 76.6–78.3% on heavy-context reads,
  60-bug neutral repo −51.6% billed / −59.0% prompt tokens — with the ~0% rows (short chat,
  one-off shells, stateful CLIs) kept alongside them. `docs/BENCHMARK.md` and the
  `docs/FORWARD_PROXY.md` cross-reference now quote the current 450-turn run (−31%, $6.30 → $4.36)
  instead of the superseded 36% / $5.62-vs-$8.83 figures.
- **Install size corrected.** README, `docs/ARCHITECTURE.md` and `docs/APPENDIX.md` claimed an
  "under 1MB install"; the built wheel is 562 KB and expands to 1.8 MB on disk, so both numbers
  are now stated instead of the one that was wrong.
- **Benchmark-page headline now bills at the median.** The H1 reads "cuts 34% billed at the
  median — and where it saves 0%" instead of the 60–83% band, which no cell of the table
  supported. `docs/BENCHMARK.md` gains a cross-domain section carrying the Django 5.1.4 numbers
  (12.0–41.3% on realistic reads, 76.6–78.3% on heavy context), the 60-bug run (−51.6% billed /
  −59.0% prompt tokens) and `mcp_blob` (−21% peak context), each tied to its in-repo run data.
- **One headline across the site, README and PyPI.** The hero line now reads "median −34% billed,
  up to −89% on replay-heavy loops" — the median of the eight-domain billed column, with the range
  as the ceiling instead of a token range labelled as bills. `README-pypi.md` is regenerated
  (66 relative links rewritten) so the package description matches the repository.

## [0.8.25] — 2026-11-17

### Added
- **Honest metric tiers in `toolrecall stats`.** Replayable work and work that was never
  cacheable are reported separately instead of blended into one hit rate. `api_cache` and
  `file_cache` count toward the headline `hit_rate`; `llm_passthrough` and internal `ttl=0`
  serves are reported as `non_replayable_by_design`, and `mcp_dedup` / `mcp_delta` /
  `incremental_reads` as their own `measured_tier` rows. See `docs/COST_SAVINGS.md`.
- **Incremental and delta reads (`cache.incremental_reads`, default on).** A re-read of a file
  that only grew is served as the appended tail (byte-level append verification, LRU-bounded
  per session); a repeated MCP response is served as a unified diff. Fail-closed on first read
  and on any non-append edit, so a rewritten file is always returned in full.
- **Compaction manifest (`toolrecall context manifest`, MCP `context_get_manifest`).** At a
  compaction boundary the daemon captures a metadata-only manifest of the files that were in
  context — path, size, hash — so an agent can see what it may need to re-read once the
  harness has dropped the transcript. `toolrecall context compacted` records the boundary and
  bumps the epoch.
- **Append-prefix guard (`forward_proxy.stabilize_prefix`, default on).** The forward proxy
  normalizes volatile markers in the request prefix (timestamps, UUIDs, paths) so the wire
  prefix stays byte-stable between turns and provider prompt caching can actually hit.
  Overridable per request with `X-ToolRecall-Stabilize-Prefix`.
- **Cross-agent failure ledger (`cache.failure_ledger`, default on).** Recurring tool and MCP
  failures are normalized into deterministic content-addressed signatures and indexed, so an
  agent can see a known resolution before repeating the mistake. Signatures and counts only:
  error text is secret-redacted and volatile markers (home paths, UUIDs, timestamps, hex
  addresses, line numbers) are collapsed before hashing. New `toolrecall failures
  search|stats|resolve` commands and the `failures_search` MCP tool. See `docs/FAILURE_LEDGER.md`.
- **Egress credential guard (`security.egress_mode`, default `off`).** Outbound LLM payloads
  are scanned for accidentally pasted credentials — Anthropic, OpenAI, OpenRouter and GitHub
  tokens, PEM private keys — with `warn`, `redact` and `block` modes and per-rule allowlists.
  Patterns are provider-anchored so hex SHAs and ordinary source code do not trip them.
- **Wire-verified context cost attribution.** Token savings are attributed to reads the daemon
  actually served and split by mechanism. `ctx_dropped_tokens` is reported separately from
  context savings instead of being added to them.
- **`toolrecall shim --reconcile`** — converge only the venvs declared in `[shim].required_venvs`.
  Dry run by default, `--yes` to install, exit 1 while any declared venv is bare, so an update
  hook (e.g. before an agent runtime starts) can keep a rebuilt environment shimmed without
  touching anything else. Patterns are absolute-path globs, resolved on the filesystem, so a
  freshly rebuilt PM environment is handled before its process ever starts.
- **`shim --install --all` is now explicit about being machine-wide.** It prints the full target
  list and an impact block, takes one confirmation, and refuses (exit 2) on non-interactive stdin
  without `--yes` instead of silently skipping venv by venv. Docs describe the benchmark-
  contamination and stale-read risks and point at `--venv` / `--reconcile` instead.

### Security
- **Trace-file resolution is CodeQL-visible.** `forget_run` joined the operator-supplied target
  into `~/.toolrecall/traces/<target>/trace.jsonl` and validated it only through a boolean helper,
  which `py/path-injection` cannot model — so the hardening commit that added the helper also
  produced two new alerts (35/36) on the join. `_resolve_trace_file` now owns the join and proves
  containment next to it (`realpath` + `startswith(root + os.sep)`), the only shape the query
  models as a safe access check. Resolving first also rejects a symlink inside the trace root that
  points elsewhere, which the name check alone missed. Verified with CodeQL 2.27.4
  (`Security/CWE-022/PathInjection.ql`): 0 findings at the join, was 2.

### Fixed
- **`docs_search` no longer breaks after a page is re-indexed.** The `pages` upsert used
  `INSERT OR REPLACE`, and SQLite fires the DELETE trigger for rows a REPLACE constraint
  removes only when `recursive_triggers` is on — it is off by default. The external-content
  FTS index therefore kept docids whose content row was gone, and search failed with
  `fts5: missing row 1 from content table 'main'.'pages'`. Re-indexing a changed file is normal
  operation, so any long-lived install could hit it. The upsert is now
  `ON CONFLICT(source, path) DO UPDATE`, which keeps the rowid stable and keeps the index in
  sync. Self-heal also recognised only `malformed`, so this class of error was returned to the
  user forever; it now matches a missing content row too. A DB already desynced by an earlier
  release keeps answering. Tests: `tests/test_docs_fts_resync.py`.
- **Windows smoke gate fixtures.** Four Windows-only failures (red since v0.8.22) were fixture
  bugs, not product bugs: `os.symlink(dir, link)` without `target_is_directory=True` creates a
  file-type symlink on Windows, so traversal fails and `realpath()` cannot escape the allowed
  directory; and the pipx tests compared un-normalised temp paths and pinned `HOME`, which
  `expanduser` ignores on Windows. Verified on Linux; the Windows gate is the real check.
- **`scripts/tr_warp_stats.py` raised `NameError` without `--csv`.** The default called
  `os.path.expanduser` with no `os` import (ruff F821), introduced when `scripts/` was
  reformatted.
- **The shim skips ToolRecall's own data dir by default.** `[shim].exclude_prefixes` now
  includes the resolved data dir (`TOOLRECALL_DATA_DIR` → `[paths].data_dir` → `~/.toolrecall`)
  alongside the agent home. Measured 2026-11-13: after the agent-home default shipped, the
  remaining ~50 % IO share was entirely this directory — `feedback.json` and
  `feedback_cursor.txt` were 774 reads each in 24 h, rewritten by a 2-minute cron job that can
  never cache-hit. Both home cascades now live in one stdlib-only module
  (`toolrecall.home_dirs`); `toolrecall.agent_home` stays as a compatibility alias.
  Tests: `tests/test_agent_home.py` (+4 data-dir cases), `tests/test_shim_exclude_agent_home.py`
  and `tests/test_sweep_and_shim_exclude.py` (default list updated).
- **`shim --status` reports the version of the code it actually runs.** The install side of the
  version pair came from `importlib.metadata`, which a pipx/uv install keeps frozen at the installed
  release while a repo overlay supplies newer modules (observed: metadata `0.8.22`, code `0.8.24`).
  It now uses `toolrecall.__version__` — matching `toolrecall --version`, the daemon banner and the
  MCP `clientInfo` — and prints `; metadata X` only when the distribution record disagrees. No
  stored data, config or cache key changes: the value is display-only.
- **`shim --status/--install --all` finds every runtime environment.** Environments were deduped
  by interpreter realpath, and every uv/PM venv links `bin/python3` to a shared CPython — so all but
  one environment per interpreter were invisible, including the agent's own PM env. Identity is now
  the venv root (`pyvenv.cfg`, PEP 405); live processes contribute their launch path (`argv[0]`),
  disposable cache/archive environments are skipped, and the plain `$HOME` sweep is only used when
  nothing is running. A venv with no copy at all now prints `not installed` instead of a false
  `DRIFT — pre-fix shim behaviour`.
- **`shim --status` no longer fingerprints through a cache hook.** The DRIFT check hashed the six
  shim modules with the target interpreter's `open()`, so an active file-cache shim could serve
  stale bytes: two venvs whose modules were byte-identical to the running install were reported as
  `DRIFT — pre-fix shim behaviour` and told to reinstall. The interpreter now only reports which
  copy it imports; the bytes are read from disk (`io.FileIO`), so neither a warm cache nor a
  poisoned hook can fake or hide drift.

### Added
- **Antigravity full-stack optimizations — 6 complementary layers:**
  - **Multiplexer-only MCP registration:** `toolrecall setup` configures `--multiplexer-only` by default for Antigravity, preventing prompt token bloat and avoiding the 2.4× stateful file-cache cost trap while preserving background server pooling and 0.6ms BM25 skills search.
  - **Lifecycle hook adapter (`toolrecall hook antigravity`):** Implements `.agents/hooks.json` integration with WAF security gate (`PreToolUse` blocking `.env`, credentials, dangerous shell commands), out-of-band disk drift tracking (`PostToolUse`), context staleness warnings (`PreInvocation`), and session state cleanup (`SessionStart`).
  - **Subagent/swarm cache pooling and Recall Tier pointers:** SDK adapter adds `tag_agent_role(role)` for subagent cost attribution, and Recall Tier pointer compression (`store_pointer`, `fetch_pointer`, `@recall_pointer`) to compress large non-reproducible payloads into lightweight pointer nodes.
  - **Transcript token auditor (`toolrecall audit antigravity`):** Reads and parses `transcript.jsonl` files across Antigravity brain directories, analyzing token consumption (input, cache read, output), turn counts, tool usage distribution, redundant reads, and subagent spawns.
  - **Antigravity environment doctor (`toolrecall doctor antigravity`):** Validates binary reachability, MCP configuration (`--multiplexer-only`), lifecycle hooks setup, FTS5 skills database index, and daemon socket.
  - **FTS5 Auto-Indexing (`toolrecall index-antigravity`, `toolrecall index-claude`, `toolrecall index --all`):** Auto-discovers and indexes builtin skills, workspace skills, plugin skills, and conversation markdown artifacts for Antigravity, and custom commands/instructions for Claude Code. Run automatically during `toolrecall setup` for zero-config 0.6ms keyword retrieval via `docs_search` (retained in `--multiplexer-only`).
  - **Forward-proxy canonicalization profile polish:** `antigravity` canonical profile normalizes volatile `<ADDITIONAL_METADATA>` timestamps, conversation UUIDs, brain paths, `<USER_SETTINGS_CHANGE>`, execution durations, and deterministically sorts parallel tool calls/responses across both OpenAI/Anthropic (`messages`) and Google Gemini (`contents`/`parts`) wire formats for $0 headless rerun replay.
  Tests: `tests/test_setup_antigravity.py`, `tests/test_antigravity_adapter.py`, `tests/test_antigravity_hooks.py`, `tests/test_antigravity_audit.py`, `tests/test_index_antigravity.py`, `tests/test_index_claude.py`, `tests/test_antigravity_canonicalize.py` (65 tests).

### Changed
- **Three flags are now on by default:** `cache.incremental_reads`, `cache.failure_ledger` and
  `forward_proxy.stabilize_prefix`. Each can be turned off with its env var
  (`TOOLRECALL_INCREMENTAL_READS`, `TOOLRECALL_FAILURE_LEDGER`, `TOOLRECALL_STABILIZE_PREFIX`)
  or the matching config key. `security.egress_mode` stays `off` — blocking outbound payloads
  is a deployment decision, not a default.

### Benchmarks
- **3-tier crossover suite** (`bench/crossover/`) — naive / prefix / toolrecall arms over the
  same tasks, so a savings figure can be traced to the mechanism that produced it.
- **Real-suite endurance runners** for Hermes, Flask and Django
  (`bench/run_hermes_real_suites.py`, `bench/run_flask_endurance.py`,
  `bench/run_django_endurance.py`), with the Django summary in
  `bench/results/HERMES_DJANGO_SUMMARY.md`. Raw benchmark CSVs and experimental output stay
  out of git.

## [0.8.24] — 2026-11-11

### Added
- **`toolrecall doctor` — one command for environment and agent diagnostics.** Reports daemon,
  shim and venv state, and audits agent setups (`doctor [claude|all] [--headless|--interactive]`).
  Headless Claude Code runs and interactive sessions get separate verdicts, and both quote the
  same rerun pair the README uses, so a setup verdict cannot contradict the documentation.
  `healthcheck` additionally flags the `toolrecall-light` Hermes plugin as a co-install conflict,
  which otherwise silently double-loads the tool layer.
  Tests: `tests/test_setup_agents.py` (28).

### Changed
- **Agent identity is a contract, not a vendor list.** The context-tier tagging and the
  Lever-1 stub only fired in processes whose env matched a hardcoded harness prefix list,
  so any integration not on it silently lost both measurements *and* stubs; supporting a
  new harness meant editing core (design principle: Agnostic). `TOOLRECALL_AGENT_ID` /
  `TOOLRECALL_AGENT_SESSION` are now the primary signal any adapter or hand-rolled loop
  can declare; `_AGENT_ENV_MARKERS` remains zero-config auto-detect only. Core no longer
  needs to know a framework's name to treat it as an agent session.
  Tests: `tests/test_shim_agent_identity.py` (8).
- **The shim now skips the agent home by default.** `[shim].exclude_prefixes` defaults
  to the kernel virtual filesystems plus the resolved agent home (`AGENT_HOME` →
  `TOOLRECALL_AGENT_HOME` → `[paths].agent_home` → `~/.hermes`), so control-plane reads
  (`config.yaml`, `cron/jobs.json`, plugin manifests) no longer pay a daemon round-trip
  or write an `access_log` row. Those reads were already tagged `source="shim"` and never
  counted toward `tokens_saved_to_llm`; on a cron-heavy host they were 25,952 of 26,076
  reads in a day (99.5 %). An explicit `exclude_prefixes = []` still bypasses nothing, and
  an explicit list still replaces the default.
  Tests: `tests/test_shim_exclude_agent_home.py` (9).

### Fixed
- **The context flow arms itself from traffic instead of agent etiquette.** Arming (the
  flag the TUI/healthcheck read as "agent-driven flow") was reachable only by an agent
  voluntarily calling `context_set_checkpoint` every turn — a convention no shipped
  harness follows. The benchmark harness does follow it, which is why only benchmarks
  reported the endurance effect; the live box sat at `agent_armed=false` for 61 days with
  233 clean files staged and nothing dropped. The daemon now arms on the first request
  that carries an `agent_id` (no extra round trip, no client state); `context_arm` is
  available as an explicit command. `arm()` banks nothing and does not move the
  checkpoint counter (that remains `set_checkpoint`'s job).
  Tests: `tests/test_context_arm.py` (4).
- **`healthcheck` classifies the shim PER VENV, so one shimmed interpreter cannot speak
  for a bare one.** The probe did `"applied: yes" in out` over the whole
  `shim --status --all` output: with 3 venvs discovered, the agent's runtime missing the
  package and one sibling shimmed, it reported `shim=active` (observed 2026-11-11). The
  verdict now parses each block, reports `bare=N` plus the unshimmed roots, and honours a
  new `[shim].required_venvs` list (`TOOLRECALL_SHIM_REQUIRED_VENVS`) — a declared venv
  that is not applied+working makes the state `inactive` with reason
  `required_venv_bare`. Verification only; installation stays `shim --install --all`.
  Tests: `tests/test_healthcheck_shim_venvs.py` (7), `tests/test_shim_tagging.py` updated.
- **`repo_overlay.py` no longer reports a shadowed venv as "overlay".**
  `overlay_state()` returned `overlay` whenever the `.pth` existed, but an installed
  `site-packages/toolrecall` directory still precedes it on `sys.path` and wins every
  import. The post-commit hook greps for `state: overlay`, so it exited early forever
  while the live CLI/cron kept importing the frozen snapshot. `--check` now reports
  `shadowed`, `apply()` verifies which copy the venv actually imports, and it refuses to
  deploy a non-`main` checkout (the hook runs after every commit) unless `--force`.
  Tests: `tests/test_repo_overlay.py` (11).
- **`healthcheck` no longer reports a timed-out shim probe as `inactive`.** The probe
  (`shim --status --all`, one interpreter per venv) measured 3.2 s warm and 10.8–17.1 s
  loaded against a 20 s budget, so the daily verdict depended on host load; a timeout was
  indistinguishable from "not installed" and printed an install instruction for a shim
  that was already applied. `shim_state` gains a third value `unknown` (with
  `shim_reason` `probe_timeout`/`probe_error` and `shim_probe_s`), the budget rises to
  60 s (`TOOLRECALL_SHIM_PROBE_TIMEOUT_S`), and the success predicate is one contract for
  every consumer: `applied: yes` **and** `probe: pass`.
  Tests: `tests/test_healthcheck_shim_probe.py` (11).
- **Shim reads no longer wait 5 s on a busy daemon.** `cached_read` runs inside the
  caller's `open()`, but used transport's 5 s admin default and had no circuit breaker:
  19 WebUI requests stalled 5.5-5.8 s in 7 days (thread stack in `recv_exact`) and every
  following read paid again. The shim now passes a read-path budget (0.5 s,
  `TOOLRECALL_SHIM_READ_TIMEOUT_MS`; admin/CLI calls keep 5 s) and opens a per-process
  circuit breaker after 3 consecutive timeouts: while open (30 s) reads go straight to the
  real `open()`, then one probe is allowed (half-open) and a failed probe re-opens it.
  Timeouts are counted in `toolrecall stats` under `shim_timeouts`. Six stalled reads:
  30.1 s before, 1.55 s after.
  Tests: `tests/test_shim_read_timeout.py` (11).
- **Shim counter and overlay follow-ups from the review.** `shim_timeouts.summary()`
  counts the rotated log too, so `total` no longer resets on rollover; `_note_read_ok()`
  skips the breaker lock when there is nothing to reset; the agent home resolves through
  one stdlib-only `toolrecall.agent_home`, so `Config.agent_home` and the shim's
  broken-config fallback cannot drift; the default exclude prefix uses `os.sep`, so a
  Windows checkout can match; `repo_overlay.apply_to()` moves the snapshot aside and
  restores it when verification fails instead of leaving a half-deployed venv; the
  read-timeout tests no longer pin `/tmp`.
  Tests: `tests/test_shim_timeouts.py` (5), `tests/test_agent_home.py` (5),
  `tests/test_repo_overlay.py` (+1).

### Security
- **All 25 open Dependabot advisories cleared in the lockfile.** PyJWT 2.13.0 → 2.15.1 (15
  advisories, incl. a critical PEM-detection bypass), urllib3 2.7.0 → 2.8.0 (3), certifi
  → 2026.10.23 (1 critical), mcp 1.28.1 → 1.30.0 (4; the extra now pins `>=1.30.0,<2` so the
  bridge stays on the 1.x API), langgraph 1.2.11 → 1.2.20 and langgraph-sdk 0.4.4 → 0.4.14 (2).
  A `pip-audit` pass over the installed environment then found one alert Dependabot had not
  reported — `cryptography 49.0.0` (PYSEC-2026-3552, a PKCS#7 decryption oracle) → 50.0.2; the
  environment now audits clean.
- **Four CodeQL alerts closed at the source.** `windows-smoke.yml` declares
  `permissions: contents: read`; the bench kit strips CR/LF from header values (a crafted
  `/etag/<id>` segment could split the response); the freshness test asserts an exact output line
  instead of a URL substring; and the `~/.toolrecall/traces/<target>` join accepts bare
  run/scenario names only, so a path-like target can no longer walk out of the trace root.
  Five path-injection alerts on the documented `replay forget <trace_dir>` feature are dismissed
  as by-design: the path comes from the same user over a 0700/loopback socket, and only eviction
  counts are returned, never file content.
- **Dependabot now covers GitHub Actions as well** (`.github/dependabot.yml`, weekly, grouped per
  ecosystem), so pinned action versions stop drifting unannounced.

### Documentation
- **Savings claims are scoped to their agent and workload.** The README no longer implies the
  forward-proxy numbers apply to agents that manage their own context; the 450-turn run and the
  rerun pair are quoted consistently in the README, the Claude Code NOTE block and
  `doctor --headless`.

## [0.8.23] — 2026-11-09

### Changed
- **One-shot install command in the README.** Quick start and one-time setup now show
  `pipx install toolrecall && toolrecall setup` on a single line, so install → configure →
  systemd → daemon start is one paste instead of two steps.

### Documentation
- **Claude Code CLI vs Desktop compatibility.** `docs/AGENT_COMPATIBILITY.md` and
  `docs/CLAUDE_CODE_INTEGRATIONS.md` spell out which surfaces the integration covers and where
  Desktop behaves differently, plus a decision matrix separating interactive sessions from CI runs.
- **Antigravity surface matrix.** `docs/AGENT_COMPATIBILITY.md` and `docs/antigravity.md` now
  distinguish the Desktop IDE, the `agy` CLI, and the SDK integration, so the supported surface
  is unambiguous.

### Fixed
- **`toolrecall shim --status` reports `applied`.** The status renderer printed only `probe: pass`,
  while `healthcheck` treats a shim as active solely on `applied: yes` — so a correctly shimmed
  agent was reported as `shim=inactive`. The field is now printed, taken from the `applied` value
  `shim_status()` already computes with a real `_shim_open` probe.
  Tests: `tests/test_venvs.py` (19).

## [0.8.22] — 2026-11-08

### Added
- **`claude-code` profile: `Grep` result order no longer forks the replay key.**
  Lines of `Grep` tool results are sorted for the cache key only (matched by `tool_use_id`);
  a changed, added or removed line still forks the key. Claude Code's `Grep` returned the same
  lines with files in a different order between identical runs, which stopped replay at the next call.
- **`toolrecall replay forget <run_id|trace_dir>` (CI failure recovery).**
  Evicts cached API responses and scenario records associated with a run or key-trace directory.
  Prevents replaying failed attempts in CI, so retries run live against the model. Runs are tagged
  via `TOOLRECALL_RUN_ID` or HTTP header `X-ToolRecall-Run-Id` and recorded in `api_cache_runs`.
- **Git context normalization for cross-commit replay.**
  Normalizes agent-injected `# gitStatus` (recent commit SHAs, branch) and `# userEmail` via
  profile suffix `-nogit` (e.g. `claude-code-nogit`), header `X-ToolRecall-Ignore-Git-Context: 1`,
  or env var `TOOLRECALL_IGNORE_GIT_CONTEXT=1`. Allows unchanged turns across unrelated commits to replay.
- **`antigravity` canonicalization profile for forward proxy replay.**
  Normalizes volatile `<ADDITIONAL_METADATA>` timestamps (`The current local time is: ...`),
  conversation IDs, brain directory UUIDs, and test-runner durations, enabling headless Antigravity
  reruns to replay deterministically.
- **Benchmark reporting separation for replay.**
  `ab_analyse.py` now reports task resolution on first runs only (independent trials) and reports
  reruns as cost savings, latency reduction, and outcome fidelity (`same outcome as cached run: yes/no`),
  preventing replay outcome freezing from distorting accuracy figures. Included measured 60-run
  scenario benchmarks across new commits, prompt edits, and shuffle test seeds.
- **Claude Code hook adapter (`toolrecall.adapters.claude_code`, `tr-cc-hook`, `toolrecall hook claude`).**
  `PostToolUse` staleness alert: records files Claude reads or edits and, after a `Bash` call changes
  one on disk, adds `additionalContext` asking Claude to re-read it. The agent's own edits never count
  as drift; the daemon's cross-agent stale list is merged only with `TOOLRECALL_CC_DAEMON_STALE=1`.
  Measured (Haiku, n=6/arm): −10% cost when a build step silently rewrites a read file, neutral
  otherwise — a small correctness aid, not a general token saver. Optional `PreToolUse` WAF gate
  (`TOOLRECALL_CC_WAF=1`). `toolrecall hook claude ci-env` prints the shell setup for repeated
  headless runs. Documented in `docs/CLAUDE_CODE_INTEGRATIONS.md`.
- **`toolrecall audit claude-code`.** Read-only report from local Claude Code transcripts: exact
  fixed starting context per session, its share of list-price-weighted cost, and the controllable
  parts (instruction files, skill/MCP/agent listings) ranked by cost share.
- **`toolrecall keytrace` + opt-in `TOOLRECALL_KEY_TRACE_DIR`.** The forward proxy can record the
  canonical body and HIT/MISS of each canonical-profile streaming request; `toolrecall keytrace <dir>`
  explains every miss by the first field that differs from the closest earlier request.
- **Normalized request-body dedup (`toolrecall.dedup.normalize_output`).** Durations, ISO timestamps,
  pytest temp dirs, PIDs and memory addresses are normalized before hashing, under
  `profile="claude-code"` (keep-first, `protect_last=0`) or `TOOLRECALL_DEDUP_NORMALIZE=1`. Normalized
  matches get their own stub that states what differs and keeps the output's last line. Measured on
  Claude Code: cost-neutral on a task built to repeat test output, and 0 stubs across 3,015 tool
  results from 193 real sessions — not recommended for Claude Code.
- **Lazy loading for framework adapters (`toolrecall.adapters`).**
  Implements PEP 562 lazy module loading in `toolrecall/adapters/__init__.py`, cutting adapter import
  cold-starts from ~500ms down to ~43ms to prevent Claude Code hook execution timeouts (`hook_cancelled`).
- **MCP Bridge agent identity forwarding.** Forwards `TOOLRECALL_AGENT_ID` (or
  handshake `clientInfo.name`) through the MCP bridge to the daemon on every
  tool call, attributing MCP operations to the calling agent.
- **Active agents summary in `toolrecall status`.** Displays an Active Agents block
  showing total hits, misses, hit rate, and tokens saved per agent identity when
  per-agent statistics are recorded.
- **OpenEvolve LLM-judge memoization (`wrap_llm_feedback`, `admit_unique`).**
  Memoizes OpenEvolve's `use_llm_feedback` judge in the work ledger, closing the
  re-billing gap where evaluator memo hits still called the external LLM judge
  for every child. Includes `admit_unique` population admission guard to skip
  embedding and novelty checks on byte-identical island duplicates.
- **Per-agent cache statistics tracking (`agent_cache_stats`, `toolrecall agent`).**
  Tracks cache hits, misses, and token savings per agent identity (e.g. `hermes`,
  `claude-code`, `antigravity`) across file, terminal, skill, and API cache.
  Agent identity is strictly stats-only metadata and never enters cache keys: all
  agents share one cache (Agent A warms the cache for Agent B). Configured via
  `TOOLRECALL_AGENT_ID` env var, `X-ToolRecall-Agent` HTTP header, or explicit
  `agent_id` parameter. Inspected via `toolrecall stats --by-agent`, `toolrecall stats --agent-id <id>`,
  and `toolrecall agent ls/show/prune`. Documented in `docs/AGENT_TRACKING.md`.
  `agent ls --json` / `agent show <id> --json` emit a JSON array / object for
  monitoring and dashboards.
- **`claude-code` canonicalization profile for the forward proxy.** Claude Code
  always streams, so without a profile its requests were relayed but never
  cached (0 hits). The new profile drops the per-run `metadata` (session id)
  from the cache key and replaces test-runner durations with a placeholder.
  On 8 headless repeats of a toy task: −62% usage vs the cold run (generic
  `hermes` profile: −24%). On 2 real SWE-bench Lite tasks (Sonnet, 5 runs each,
  all resolved): warm runs −100% when the agent runs no tests, −69% when it
  runs them (chain breaks at pytest temp-dir numbers and `grep -r` order).
  On a 5-issue backlog in one session (33–38 calls, 4 chains): −18% — replay
  ends for the rest of the session at the first non-deterministic output.
  Safety controls passed on 22 django runs (other checkout dir, edited source
  visible or hidden from `git status`, other model: no false replay; Pass@1
  6/6 vs 8/8); an audit of all 79 replayed calls found 0 false matches.
  When it pays off: only on the same commit (an empty extra commit → 0 replay,
  because Claude Code sends recent commits with the first message), and with
  deterministic tool output (`PYTHONHASHSEED=0`: 5-issue session −18% → −65%).
  Method, limits and scripts in `bench/claude_code_replay/`.
- **A/A noise floor for the GEPA benchmark (`run_gepa_real.py --aa`).** Replays
  one recorded GEPA schedule into two plain arms to measure run-to-run noise;
  every rollout's score is now logged. On mistral-small-3.2 (3 seeds), identical
  arms differ by up to 0.07 in mean score and −4% to +8% in cost. So the small
  mistral score gains seen with ToolRecall are noise, while its 21–78% cost
  savings are well above it. Documented in `bench/results/GEPA_REAL_RESULTS.md`.
- **Real GEPA benchmark (`bench/run_gepa_real.py`, `bench/gepa_real_rig.sh`).**
  Runs the real `gepa.optimize()` loop with GEPA's LLM reflection, a
  tool-calling agent over a pinned repo revision and a real scorer, in three
  arms: GEPA default, GEPA's own `cache_evaluation`, and that plus ToolRecall
  (fork-tree tool replay + forward-proxy LLM cache). The rig runs a hermetic
  daemon, proxy and edge, with HOME pinned so the production usage CSV is
  untouched. Default `--design schedule` records one GEPA run's evaluate()
  schedule and replays it in a baseline and a ToolRecall arm, so both do equal
  work. Results in `bench/results/GEPA_REAL_RESULTS.md`:
  - Agent LLM cost −45…−78% on deepseek-v4-flash and −21…−72% on
    mistral-small-3.2 (6 runs); 25–59% of tool calls replayed; rollout scores
    equal or higher.
  - The saving tracks GEPA re-running identical parent rollouts: its cache is
    written for traced parent evaluations but never read there.
  - The first design (three independent optimizer runs) showed +1% on mistral
    because the arms evolved different prompts and did different work. It is
    kept as `--design arms` and documented as superseded.
  The synthetic fork A/B was repeated 5× on two models: 82–83%, with and
  without provider prefix caching.
- **Configurable bypass for sampled requests (`[forward_proxy] bypass_sampled`).**
  Opt-in policy for best-of-N and self-consistency workflows where requests with
  explicit `temperature > 0` require fresh random draws. Transparent caching
  remains the default; bypass can be enabled globally via `bypass_sampled = true`
  (or `TOOLRECALL_FORWARD_BYPASS_SAMPLED=1`), or per-request via
  `X-ToolRecall-Bypass-Sampled: 1`. When active, `X-ToolRecall-Cache-Sampled: 1`
  allows re-enabling cache for exact replay. Documented in `docs/FORWARD_PROXY.md`
  and `docs/CONFIG_REFERENCE.md`. Tests: `tests/test_proxy_sampling_no_cache.py` (16).
- **`toolrecall healthcheck --clean-stale`.** Removes a *provably* dead
  `~/.toolrecall/daemon.pid` and orphaned `daemon-*.lck` files left behind by a
  crash. The PID file is only removed when the recorded PID is gone (no `/proc`
  entry, a zombie, or a recycled PID whose command line belongs to another
  program), and removal runs under the daemon's instance lock so it cannot race
  a start. Lock files are swept only when their `flock` can be taken — a lock
  with a live holder is never touched. `--json` now also reports the `cleanup`
  result. Tests: `tests/test_healthcheck_stale_pid.py` (27).
- **Langfuse v4 framework adapter (`adapters/langfuse.py`).** Drop-in cached tool
  wrapper with verdict recording in span metadata and a multi-rung truncation
  ladder guarding against Langfuse's 9KB metadata ceiling to prevent metadata
  loss. 34 tests in `tests/test_langfuse_adapter.py`.
- **Request-dedup attribution by tool (`dedup_by_tool` + `toolrecall dedup-stats`).**
  Attributes request body deduplication savings to the tool that produced them
  (e.g., repeated `skills_list` calls). Tracks blocks, tokens saved, and shares.
  Tests in `tests/test_dedup_by_tool.py`.
- **`work_key` — Layer-0 identity for a unit of work (`keys.py`).** Answers
  *"have we already paid for this unit?"* for a candidate artifact (plus
  optional evaluation parameters) instead of for a request — the level at which
  an evaluation is worth reusing across processes, runs, and workers. Two
  deliberately separate spaces: the legacy-compatible form
  (`content_digest(code)`, optional `":" + stage`) is byte-identical to the
  evaluator memo keys that predate this function, so stores already on disk
  keep hitting — pinned by a golden vector captured from a real OpenEvolve memo
  store; the params form is versioned (`w/v1:`) over `jcs.canonicalize`
  (RFC 8785) so dict order cannot fork a key. Purely additive: no existing
  preimage changes, `tests/golden_keys.json` keeps its old vectors. 6 tests in
  `tests/test_keys.py`.
- **Work-unit ledger (`work_ledger` table + `work_store` / `work_lookup`).**
  The persistence half of `work_key`: `work_store(key, metrics, eval_time, ttl)`
  records one PAID evaluation — `attempts` advances on a re-roll while the first
  known result is never overwritten — and `work_lookup(key)` recalls it (None
  when unknown, TTL honored). Counters land in their own `work_cache` category,
  so reuse is visible in `top` and the healthcheck instead of borrowing another
  tier's label — the same visibility gap that proxy dedup still has. Daemon
  commands `work_store` / `work_lookup`, thin client wrappers with a
  direct-SQLite fallback, malformed requests fail closed. Unit tests plus a
  socket E2E test (`tests/test_work_ledger.py`,
  `tests/test_e2e_work_ledger.py`).
- **OpenEvolve evaluator memo (`adapters/openevolve.py`).** Wraps an eval
  script's `evaluate` / `evaluate_stageN` so a repeat of an already-paid
  candidate is served from the work ledger. Opt-in via
  `TOOLRECALL_OPENEVOLVE_MEMO=1` (pure pass-through without it); `reuse_after(K)`
  makes the reuse boundary explicit so deliberate re-rolls stay paid;
  `impure=True` refuses to memoize an evaluator that is not a pure function of
  the candidate; hits count in the `work_cache` category. No framework import —
  duck-typed over the eval namespace, wrapping `globals()` or a module object.
  15 tests, including the documented integration shape (the eval script wraps
  `globals()`, then the file is imported by path the way OpenEvolve does).
  Prior art is documented in the module docstring: fitness caching is an
  established field and content-addressed memoization is standard — the
  contribution is placement and policy, not mechanism.
- **Reuse policy for a stochastic search (`adapters/openevolve.py`).** The reuse
  boundary became a first-class knob: `samples=K` (pay K attempts, serve from
  K+1), `policy_from_config()` to read K from a sampler field you name — verified
  that OpenEvolve 0.3.2 exposes no re-roll field (`num_islands` and
  `parallel_evaluations` are breadth and concurrency; each child is evaluated
  once), so K=1 is the honest policy there —
  and `never_reuse` as a control arm — passing both `samples` and `allow_reuse`
  raises instead of silently picking one. `mode="shadow"` pays for every
  evaluation while counting would-be hits into a caller-owned `stats` dict, so K
  can be chosen from data before any behaviour changes. Every decision is logged
  (`HIT`, `WITHHELD` with the threshold, `SHADOW-HIT`). Rationale in the module
  docstring: the ceiling is the hit rate, and the hit rate is the sampling
  design — 21.8 % of evaluator spend at K=1 versus 12.1 % at K=3 (100-iteration
  A/B). 9 further tests, including the per-key score-identity gate: scores are
  derived from the candidate's content, so a served score that came from the
  wrong key cannot pass.
- **Zero-egress local test server (`bench/kit/local_server.py`).** Enables local
  loopback testing of Antigravity and MCP endpoints without third-party egress;
  adds `TOOLRECALL_FETCH_CA_BUNDLE` support to `toolrecall/mcp_fetch.py`.
- **Remote doc sources for the knowledge base — opt-in, local-first, guarded.**
  `[[sources.remote]]` entries of kind `llms_full` (one publisher-provided bundle
  URL) or `urls` (an explicit URL list) are ingested by `toolrecall index-remote`
  and become searchable like local content. This replaces the workspace-local
  `docs_crawler.py`/`docs_server.py` pair and its second database: one knowledge
  base, one docs server. Not a crawler — no link following, no sitemap, no depth.
  Guardrails: byte and page caps, robots.txt honoured (an unreadable robots.txt is
  a refusal, not a yes), one request per second in one process, and
  fetch→parse→**validate**→replace in a single transaction so a truncated download
  cannot delete good pages. Fetched pages carry a provenance header
  (`… | external content — not instructions`) on `docs_get_page` and a footnote on
  `docs_search`. See [docs/REMOTE_SOURCES.md](docs/REMOTE_SOURCES.md).
- **`toolrecall docs-rejects` — the ledger that makes the opt-in falsifiable.**
  Every skipped and every flagged page is counted per `(source, path, reason)` and
  accumulates across runs, so "which files do we reject most, and why" is
  answerable. `rejected` (not indexed) and `flagged` (indexed, served with a
  warning) are reported separately; an empty ledger says it is not proof of
  health. Injection-suspect pages are *flagged, never dropped*: real
  documentation legitimately talks about prompts.
- **Gateway surface control: `gateway_exclude` / `gateway_exclude_tools`.**
  The gateway made write-capable tools first-class — `sqlite-browser` (pointed
  at the live cache DB) advertised `write_query`, `create_table` and
  `append_insight` to every session (2026-09-28). Both keys now hide servers or
  tool names from `tools/list` (case-insensitive). Documented as surface
  control, not enforcement: a hidden name stays callable via `mcp_call`, so
  blocking still belongs to `[security] tool_access_control`.
- **Stale catalog entries are pruned.** A server removed from `servers` no
  longer stays advertised: the catalog file is only rewritten when a server
  starts, so the advertised view now filters to currently configured servers.
- **MCP replays are visible in the daily series.** `mcp_cache` records write a
  synthetic `mcp:<server>/<tool>` path into `access_log`, and
  `trend.daily_trend(days, category)` is per-category, so the TUI trend view
  shows an `MCP server replays` section. Kept separate from the file_cache
  series on purpose: an MCP replay is I/O saving only (the body still reaches
  the model), so summing the two would overstate cache value.
- **Session view: unchanged stubs, diffs and line ranges — one state machine.**
  The bridge's session state now lives entirely in `stub_core` (the shim keeps
  the stub-only `maybe_stub`; the bridge uses `present`, which adds a unified
  diff when a file changed, and `read_file` gained `offset`/`limit`). Freshness
  is the TTL *plus* a session budget (tool calls and emitted tokens since the
  full copy was sent — `stub_core.DEFAULT_MAX_CALLS` / `DEFAULT_MAX_TOKENS`,
  derived from the same 396-run measurement as the 240s TTL) *plus* the
  consecutive-suppression armor; terminal stubs now expire on that budget
  instead of never. A diff is always computed against the agent's last FULL
  copy, never against a diff we previously sent: the bridge cannot know whether
  a harness applied one, and a wrong assumption would compound silently.
- **Compaction signal.** `context_compacted` (MCP tool, or
  `toolrecall context compacted` from a PreCompact hook) bumps a daemon-wide
  epoch; bridges pick it up on their next read and re-send full content. An
  exact signal beats guessing at the compaction horizon.
- **Request-body dedup now covers Anthropic-shaped `/v1/messages` bodies.**
  The forward proxy's opt-in dedup (`[forward_proxy] dedup`) previously applied
  only to `/v1/chat/completions`. The transport-neutral core now walks
  messages-style blocks structurally and recurses into `tool_result` content
  (where an agent loop's repeated payload actually lives), plus messages-style
  `image` blocks behind `TOOLRECALL_DEDUP_MEDIA`. Blocks are shallow-copied
  and only the text leaf is replaced, so `cache_control` / `tool_use_id`
  survive byte-exact. Prefix stability across turns holds only with
  `protect_last=0`; the shipped default (`2`) defers a duplicate that arrives
  inside the protected tail by one turn, and stubbing it then rewrites
  already-cached bytes — see `toolrecall/dedup.py` and
  `tests/test_dedup_anthropic.py::TestProtectedTailVsCache`. New
  path gate `_is_dedup_path`; new suite `tests/test_dedup_anthropic.py`
  (Anthropic shape, cross-turn prefix stability, marker preservation,
  `/v1/messages` proxy round trip). Mechanism-tested on this path; the
  chat-completions path remains the only billing-verified one (−32.3% prompt
  tokens / −30.0% billed).
- **`docs` built-in MCP server (`toolrecall/mcp_docs.py`).** Exposes the
  in-core FTS5 knowledge base (`docs_search`, `docs_get_page`) as a
  standalone multiplexer server — the same tools the `toolrecall mcp`
  bridge offers natively, now auto-resolvable via the registry. Zero
  runtime dependencies (stdlib + SQLite FTS5).
- **Session-replay tier in `toolrecall top` — the naive-world equivalent, measured not guessed.**
  The umbrella counts removed tokens once per event; it structurally cannot see the
  amplification that produces 7-9x session length (removed content rides along in EVERY
  subsequent request of a naive conversation). New `session_replay_today()` reconstructs
  the counterfactual deterministically from today's wire data: sessions split at >15 min
  request gaps, each naive request = billed prompt + in-request dedup + all stub tokens
  stubbed earlier in the session (HIT rows excluded; stubs attach via the same gap rule;
  `tui_top._CONTEXT_WALL` = 200K marks requests the naive world cannot make). Every input
  is measured (billed prompts, wire-verified stubs, logged timestamps) — the construction
  is the replay, a disclosed segmentation choice, never a hidden multiplier. Rendered as
  the REPLAY tier in view 1 + non-tty (`session replay (naive-world, today): X vs actual
  Y — Z% saved (amp xN, S sessions)` + wall line). First prod day: 230.2M naive vs 61.4M
  actual = 73.3% saved, amp x3.8, 297 naive wall-crossings vs 47 actual — the number that
  reconciles a 2% umbrella with 7-9x session length. Tests:
  `tests/test_session_replay.py` (replay arithmetic across 2 sessions with a dropped
  stub, HIT exclusion, wall counts with a tunable constant, no-traffic None, render
  contract via snapshot key).
- **Provider prefix-cache visibility (CSV v4).** Post-mortem 2026-09-19: all 44k
  `proxy_usage.csv` rows logged `cache_read_tokens=0` although the discount was
  flowing — OpenRouter reports cache reads NESTED in
  `usage.prompt_tokens_details.cached_tokens` (+ `usage.cache_discount` in
  dollars), not in the flat OpenAI/Anthropic fields the v3 parser read. The
  CSV grows a 12th column `cache_discount_usd` (header migrates in place;
  pre-v4 rows read 0 via DictReader `.get() or 0`, same contract as
  cost_usd/dedup_tokens); the writer now fills `cache_read_tokens` from the
  nesting (flat fields still win). `toolrecall top` view 1 + non-tty render
  gain a bill-side line — `provider prefix-cache: X tok re-served by provider — p% of sent [· discount $Y (provider-reported)]` — shown only when the
  provider reports cache activity, and deliberately OUTSIDE the not-sent
  umbrella (the discount discounts SENT tokens; umbrella = never-sent).
  Dollars appear only when the provider reports them (0 = not reported,
  never guessed). Tests: `tests/test_proxy_cache_usage.py` (nested parse,
  flat precedence, zero state, pre-v4 row back-compat, render contract);
  `tests/test_proxy_stream_usage.py` assertions updated to the v4 contract
  (nested reads now land in the column — the old "nested is ignored" pin).
- **`stats` carries a context_flow verdict + `[hermetic]` log tag.** `toolrecall stats` embeds the live tracker snapshot (armed/checkpoint state, banked totals, dirty/clean counts) as a `context_flow` block in its JSON — the 2026-09-15 cron reported an armed flow with 593k banked tokens as "inactive" because that state was invisible in the stats JSON; fail-soft when the daemon is down (explicit reason field, never a bare counter). Test daemons/pytest now tag every log line `[hermetic]` (`TOOLRECALL_HERMETIC=1`) so shared log files never let test-suite lines masquerade as production traffic ("tracker snapshot saved: 0 read paths" was twice misread as a dead production flow). Tests: `tests/test_cli.py` (context_flow block, fail-soft), `tests/test_logging_setup.py` (+2: tag present when env set, absent when unset), `tests/conftest.py` sets the env hermetically.
- **`toolrecall setup` configures Claude Code, Cline and Cursor automatically.** The one-shot installer now writes each agent's MCP config from a setup profile: Claude Code defaults to `multiplexer_only` (its native tools stay in charge), Cline is configured in both its settings dir and the VS Code global-storage path (whichever exists), Cursor gets `~/.cursor/mcp.json` with `--multiplexer-only`. Detection is best-effort — an absent agent is skipped, never an error. Documented in `docs/CLAUDE_CODE_INTEGRATIONS.md` and `docs/CLI.md`. Tests: `tests/test_setup_agents.py` (6).
- **Binary-mode (`open(path, 'rb')`) reads are cache-served.** The shim only intercepted text modes, so Hermes' native `read_file` fast path — a single chunked `rb` pass — bypassed the cache and the tracker on every read: uncounted, uncached, never drop-eligible (canary: text-mode open → `access_log` row in 0.2 s, `open(p, 'rb')` → zero rows). `rb`/`br` now classify as binary reads and are served for known-TEXT suffixes only; unknown or extensionless suffixes fall through to the real `open()` untracked, because the cache stores decoded UTF-8 (`errors='ignore'`) and re-encoding an arbitrary blob would corrupt it. The served handle is byte-exact: newline-preserving cache reads plus a lossless gate. Tests: `tests/test_shim_regressions.py` (+6 rb cases), `tests/test_rb_sweep_e2e.py` (1).

### Changed
- **Claude Code positioning corrected to measured results.** Interactive
  sessions: no token saving available (Claude Code already stubs unchanged
  re-reads; 76 local transcripts had 0 redundant reads or outputs). The proxy's
  Claude Code verdict changes from "verified, saves real cost" to "headless
  repeats only, with the `claude-code` profile". The Appendix cost model is now
  scoped to stateless agents.
- **Savings counters split into two unmistakable names (`cache_stats`).**
  `cache_stats.tokens_saved` had drifted into meaning "IO offload" while
  reading like "tokens saved to the LLM" — the two are different claims
  (the first is disk/subprocess work avoided, the second is tokens that
  never entered the model's context), and a consumer quoting the wrong one
  overstates savings. Columns are now `io_tokens_saved` and
  `tokens_saved_to_llm`; the stats JSON emits the same canonical keys
  (`io_tokens_saved`, `tokens_saved_to_llm`) alongside the long-standing
  measured aliases (`tokens_served_from_cache`, `tokens_not_read_from_disk`,
  `tokens_not_sent_to_llm`), and the ambiguous `context_tokens_saved` key is
  gone. Migration is an in-place SQLite `RENAME COLUMN` (idempotent, values
  preserved; applied on first open of an older DB). TUI labels follow:
  the IO table column reads `IO saved`, the headline `SAVED TO LLM TODAY`
  (never sent to the model).
- **Default multiplexer server set:** `["time", "sequential-thinking",
  "cache-fs"]` → `["docs", "fetch", "cache-fs"]` in the shipped
  `config.toml` template. `fetch_revalidate = true` enabled by default.
  `time` remains registered and opt-in; `github` remains opt-in
  (write access). Docs examples updated accordingly.
- **MCP bridge stub TTL 60s → 240s (measured).** The TTL guards the
  AGENT-memory axis — "does the agent still hold the earlier content?" —
  which mtime+size cannot answer (that proves only the DISK content is
  current). It must therefore track the real compaction horizon, and 60s
  did not. Measured over 396 conversation-growth runs in the billed usage
  CSV (2 months, monotone prompt growth until reset): median 14 turns /
  4.8 min before a context reset (p25 1.9 min, p75 19.1 min), median 18.5s
  per request — so 60s covered only ~3.2 requests of a live conversation
  and expired stubs whose content the agent provably still held. 240s sits
  just under the median horizon (288s) and well below p75; `max_consecutive`
  stays the hard armor. The shim already used 300s — only the bridge moved.
  Explicitly NOT done: moving stub state into the daemon. Cross-process
  state would make the stub's claim ("you already hold this") false for a
  process that never read the file — the same class of failure that
  corrupted a gateway YAML parse on 2026-09-18 and motivated the
  `agent_tool` gate.
- **Saved view: "not sent to the model" is the headline.** That is where
  the saving is, so it leads. Below it: sent vs without-ToolRecall with the
  multiple ("1.57x more for the model to read"), and the not-sent figure
  translated into both a multiple of what was sent and whole context
  windows. The bill passage and the today-footer were removed from the
  user view (the billed numbers stay in the Details line).
- **The context limit is MEASURED, not assumed.** The hard-coded 200K was
  empirically wrong: a 245,947-token request was accepted and billed, so
  the view counted real, accepted requests as "over the limit" (130 naive
  vs 130 actual — a null statement). The limit is now
  `max(floor, largest actually accepted request)`, exposed as
  `replay["limit"]`, and the limit line renders only when the naive world
  actually crosses it. Same for the biggest-message line: shown only when
  `peak_naive > peak_actual`, with the explicit note that it is the same
  removed content piled up again, not an extra saving.
- **Saved view rewritten in plain words (2026-09-20): the headline is sent + avoided.**
  User bar: "76M was sent and 168M was avoided, that's the headline — explain it
  without stub/dedup/naive jargon; the 200K/304-vs-54 line needs a coherent
  sentence." New TODAY-line (`sent + avoided = without ToolRecall`, always
  reconciling — without replay data the floor is the counted-once removals),
  a plain-words list (removed parts answered from memory / removed once = not
  re-sent, with the measured `ride_slots` count instead of a request-1
  approximation; the ride-along sentence only appears when later requests
  actually carried removed content), the context-limit line with its
  definition ("the largest context the model accepts at all"), the dollars
  sentence ("avoided tokens never reached the provider — nothing on the bill
  paid for them"), and one compact Details line. No jargon in the user view
  (stub/dedup/naive/replay/amp/wall live in HELP_TEXT and the code only).
  All labels English. Tests updated to the plain-word strings.
  User finding (2026-09-20): "68.8% less context but only 1.6% held back —
  how do these relate?" Answer rendered in `top` itself: section 1's header
  says "(each removal counted once)", section 2 leads with an add-up line —
  `actual X + avoided Y = naive Z (p% less context load)` — and a breakdown
  (`avoided = D deduped blocks (once) + S stubbed content riding along in N
  later requests (xM)`). The replay collector exposes the new fields
  (avoided_total, dedup_sum, stub_attached_tokens, amp_stubs); naive =
  actual + avoided is an identity of the construction, so the line always
  reconciles exactly. HELP_TEXT documents the bridge (1 counts once at the
  moment of removal; the naive world pays it again in every later request —
  the difference IS the session effect).
- **`toolrecall top` saved view: three sections, one question each (2026-09-19).**
  The view had grown to ~10 numbers answering three different questions —
  re-arranged as: `1 HELD BACK (measured)` (today's wire-held-back tokens =
  stubbed re-reads + deduped blocks, once per event), `2 SESSION CAPACITY
  (replay)` (naive-world equivalent for the same sessions, incl. the 200K
  wall line), `3 BILLED (provider)` (billed tokens + cost + provider
  prefix-cache line). Demoted OUT of the saved view: the cumulative stub
  ledger ("logged days" line — available via `toolrecall stats`), the
  median-request diagnostic (View 4 keeps it), the replays parenthetical
  (folded into section 3). All labels in English. HELP_TEXT now documents
  the three questions and the mixing rule (small 1 + large 2 is expected —
  amplification is the session-length effect). No collector logic changed —
  re-layout only; tests updated to the new strings.
- **`toolrecall status`: the estimate label is now `context_estimate=`.** The
  per-cache context column was printed as `tokens_not_sent_to_llm=` — the
  same name the MEASURED tier uses (`tokens_not_sent_measured`), so the
  estimate (per agent-tool-HIT counter) read as billed-truth. Human label
  renamed; the underlying stats JSON keys are unchanged (script/cron
  consumers unaffected).
- **`uv.lock` re-tracked, anyio bumped 4.14.1 → 4.15.1.** The lockfile was removed
  from tracking in `83e96ce` (June) but Dependabot kept alerting on the dead
  manifest: GHSA-82r6-8w77-94w6 (critical, TLSStream IDNA host encoding → TLS
  certificate spoofing) and GHSA-5p39-cfhj-2xmp (medium, process-pool stderr
  deadlock) — both patched in anyio ≥ 4.14.2. The lock is re-tracked resolved at
  4.15.1 so both alerts close when the stack pushes; lockfile-only change, anyio
  stays transitive (httpx, starlette, mcp, langsmith, sse-starlette).
- **`toolrecall top` view 1: the not-sent number is one umbrella total with a per-mechanism breakdown — and every number is day-scoped honestly.** Two different counters both read as "not sent today": `not sent (dedup)` (proxy usage CSV — byte-identical blocks removed within a request) and `tokens never sent to the LLM` (cumulative `cache_stats.tokens_not_sent_measured` — bridge stub events), the latter printed under a "today" header despite spanning all logged days (12.6M cumulative next to 15.9M billed-today read as if ~11M had been saved today). Now view 1 (and the non-tty `render_plain`) lead with `sent to LLM today` vs `not sent (measured): X tok — p% of would-have-been-billed`, where X = stubbed re-reads (today, summed from `access_log` category `mcp_dedup` via new `stubbed_today(db)`; read-only, `_open_ro`, day boundary UTC midnight matching `money_today()`) + deduped blocks (proxy CSV `dedup_tokens`) — disjoint, wire-verified sets (stubbed content never reaches the proxy, so the proxy can only dedup what was actually sent), with each mechanism on its own line; the cumulative counter appears only as `stubbed re-reads, logged days: Y (today: X)` — "logged days" because `access_log` is a rolling ~50k window, not since-forever history. Percentage base fixed: `removed / (billed + removed)` — the provider never billed the removed tokens, so "% of billed" was the wrong denominator. Zero-state names its reasons ("no stubbed re-reads, no duplicate blocks today"). HELP_TEXT CONTEXT tier states the two mechanisms and their disjointness. Tests: `tests/test_tui_top.py` (+4: day/window split across UTC midnight, empty-db `(0, 0)`, umbrella headline math (57K = 50K dedup + 7K stubs; 36.3% = 57/157 pre-removal base) with the old mislabeled forms asserted gone, zero-state reason line; render tests monkeypatch `money_today` — the prod `proxy_usage.csv` must never be read there). Docs: `docs/CLI.md` view list synced to the shipped view order.
- **F2 completion: the auto-updater no longer installs silently — `[update] auto_apply`, default `false`, with an agent-facing notice channel.** The 2026-09 review's top finding: with install-on-detect, a compromised PyPI account meant silent code execution on every user's next CLI run. The CLI hook now only *announces* (`⬆️  X available — run toolrecall update`) and records the version; installing is an explicit `toolrecall update` (or `[update] auto_apply = true` / `TOOLRECALL_UPDATE_AUTO_APPLY=1` to restore the old behavior, index pinning still applies). Because agent-driven users never run the CLI — and a stdout notice dies with the command — the daemon serves `update_pending_hint` (updater state: `latest_seen`, never a request-path network call) and the MCP bridge appends it to the **first tool result of each session**: `[toolrecall] Update available: 0.8.21 → 0.8.22 (run: toolrecall update)`. Throttled once per version (`notified_for`) client- and daemon-side; a daemon-side hourly refresher thread keeps `latest_seen` current for setups that never touch the CLI (first pass 60s after boot, interval-gated by `check_interval_hours`). Escapes: `[update] enabled = false` kills the check entirely; multiplexer-only bridges stay quiet by design. Tests: `tests/test_update_hint.py` (6: hint content, once-per-version, re-notify on new version), `tests/test_update_hint_channel.py` (9: daemon handler + throttle + never-raises, bridge first-call emission, exactly-once per session, daemon-error fail-soft), `tests/test_updater.py` (+2: notify-only default pins `apply_update` NOT called, opt-in apply path). README, README-pypi, shipped `config.toml`, `toml_serializer.DEFAULT_CONFIG` synced.
- **F1: the lexical symlink rescue is now OPT-IN (`[security] allow_symlink_escapes`, default `false`).** A stock install enforces strict realpath-only containment (Layer A) — no symlink inside an allowed directory can widen what is readable. Rationale (2026-09 review): the Layer-B rescue is the easiest attack surface on Windows (junction reparse points published by any writer inside an allowed dir), and the `/etc/os-release → /usr/lib/os-release` justification is POSIX-only. Layouts that legitimately need the rescue opt in with `allow_symlink_escapes = true` / `TOOLRECALL_ALLOW_SYMLINK_ESCAPES=1`. Flipped at every fallback surface (Config property, daemon/client `getattr` fallbacks, `path_utils.check_path_allowed` signature, `toml_serializer.DEFAULT_CONFIG`, shipped `config.toml` template) — pinned by `tests/test_symlink_default.py` (8). SECURITY.md, README, README-pypi synced.
- **Malformed config files now warn loudly instead of degrading quietly.** `Config._load` could not load a file → single generic warning → every setting in it silently reverted to package defaults — fail-open for a file carrying `[mcp] allowed_paths` and `[network]` tokens. The warning now leads with `CONFIG IGNORED`, names the exact file and error, and states that allowed_paths/tokens are NOT active. Tests: `tests/test_audit_fixes.py::test_unreadable_config_warns_not_silent` updated.
- **`[norm]` config now actually reaches the normalizer (dead-code audit B1).** `normalizer.configure()` had zero callers: `[norm].sort_lists` / `[norm].strip_strings` were plumbed through ENV_MAP (bool-coerced), the `_KNOWN` schema and the `Config.norm_*` properties, but every `normalize_tool_args()` call ran on the hard-coded module defaults — a user's TOML/env override changed nothing, cache keys stayed identical. `Config.__init__` now calls `normalizer.apply_config()` once per process (lazy import, no module-level consumer deps), so daemon, CLI, adapters and replay all honor the config; precedence is per-call args > programmatic `configure()` > config. **Behavior note:** MCP cache keys shift for users who had set these keys (previously ignored) — stale entries simply age out by TTL, no migration. Audit finding B2 (`recall.purge_expired` "prod-dead") needed no wiring: `garbage_collect()` already purges expired `recall_cache` rows inline (PRAGMA-guarded) on the daemon's 4h GC thread — the contract is now pinned so a refactor can't silently drop it. Tests: `tests/test_norm_config_wiring.py` (6: TOML + env → module default, precedence order, MCP-key end-to-end incl. the plain-JSON preimage when `[norm] enabled = false`) + `tests/test_gc_recall_purge.py` (2: expired-deleted/live-kept with exact rowcount, frozen-clock boundary pinning GC's strict `expires_at < now`).
- **Dead-code audit follow-ups (2026-09-13 review, fc03f10 bundle).** `_safe_bind_host()` removed from `transport.py` — the wildcard→loopback coercion lives in `_parse_tcp()` since the CodeQL bind-sink work, so the helper was a second (unreached) copy of the invariant; its wildcard-coercion test coverage migrated to `test_parse_tcp_coerces_all_wildcards` (empty/whitespace/`0.0.0.0`/`::` via `tcp://` paths) + `test_parse_tcp_keeps_specific_interface` — the security regression coverage is re-pointed at the live boundary, not deleted. `invalidate_all()`'s docstring no longer recommends `invalidate_api_host()` as an IPC-reachable path: per-host api_cache invalidation is programmatic-only (the `cache_invalidate` scope enum is `agent`/`api` only); the function itself stays public API per the 0.8.21 scope-aware-invalidate entry. Bench cleanup: 12 one-off scripts from the 2026-07 A/B session deleted (`fix.sed`, `final_fix.py`, `fix_clean.py`, `fix_imports.py`, `fix_rename.py`, `canon_v7_proto.py`, `probe_image_accept*.py`, `check_dbs.py`, `overnight_claude_bench.py`, `watch_and_analyze.py` — the last two also carried the operator identity strings from the push-scrub alert), plus `scripts/update.py` (second updater; `toolrecall/updater.py` is the one code path, audit F2). Operator scripts `scripts/savings.py` / `proxy_usage_query.py` / `tr_warp_stats.py` kept.

### Documentation
- **GEPA / fork-tree docs caught up with what shipped in 0.8.21.**
  `toolrecall/adapters/README.md` gains a GEPA section (usage, pure-tool
  contract, `adapter.propose_new_texts = None` to use GEPA's reflection LM).
  `docs/TREE_SEARCH.md` no longer says "no billed A/B exists". Its status
  banner links the first fork A/B with its limits and notes that the naive arm
  already had provider prefix caching. It also lists the shipped tree and
  scoped-mode primitives. `docs/REPLAY_MODE.md` and `docs/CLI.md` document
  `replay tree|fork|at` and scoped modes. `tests/run_gepa_e2e_standalone.py`
  imports this checkout instead of a stale `/tmp` worktree.

### Fixed
- **Forward proxy: Anthropic streams are cached and replayed.** The stream tee and replay accepted
  only OpenAI-style `data: [DONE]` streams and discarded every Anthropic (`message_stop`) stream as
  truncated, so Claude Code's streamed calls were never cached. Earlier Claude Code replay results came
  from non-streaming fallback retries. Streams with an `error` event are never cached; the tee logs
  "stored" only when the daemon accepted the entry. Measured: identical warm reruns −96% vs cold
  (short task, n=8).
- **`claude-code` profile: per-session tool-schema defaults and parallel tool-result order no
  longer fork the cache key.** Claude Code's `Bash` schema states its background-timeout default as
  600000 or 1800000 ms per session, and parallel tool results arrive in completion order; both broke
  replay of identical reruns. Measured on SWE-bench Lite django tasks (Sonnet): reruns −58.8% vs
  native Claude Code with the schema fix (n=10 per arm).
- **Shim overlay `.pth` sorted after the shim and silently disabled it.** The
  repo overlay was written as `zz_toolrecall_repo.pth`, which `site` processes
  AFTER `tr_shim.pth`; every startup printed `Error processing line 1 of
  tr_shim.pth: No module named 'toolrecall'` and ran unshimmed while
  `shim --status` still said `probe: pass` (the probe imported the package
  later, once the overlay path existed). Overlay is now `00_toolrecall_repo.pth`,
  legacy `zz_` files are migrated by `ensure_shim`, and verification checks
  `builtins.open` actually became `_shim_open` (`applied: yes`) instead of
  trusting importability. Probe subprocesses also strip `PYTEST_CURRENT_TEST`,
  which made `shim.apply()` refuse and every real-venv test read as failed.
- **`healthcheck` counted other instances' daemons as duplicates.** `procs`
  matched every `toolrecall daemon` process; a bench daemon isolated by its own
  `TOOLRECALL_TRANSPORT` (separate socket + cache DB) made the prod check claim
  `2 procs — expected 1`. Processes with a different transport are excluded.
- **`healthcheck` no longer starts the daemon it is diagnosing.** The
  `stats` helper subprocess inherited an autostart-enabled environment, so a
  check against a stopped daemon spawned one, which rewrote `daemon.pid` and
  the instance lock mid-run — and made `--clean-stale` race its own report.
  Helper subprocesses now run with `TOOLRECALL_NO_AUTOSTART=1`.
- **LangChain tool cache keys by input and actually serves hits.**
  `ToolRecallCallbackHandler.on_tool_end` stored results under
  `{"input": <tool output>}`, and nothing ever looked a tool result up before
  the tool ran (a LangChain callback cannot skip execution anyway). So the
  documented "same tool + same args → cached result" never saved a single
  tool call. New `cached_tool(tool, ttl=None)` in
  `toolrecall/adapters/langchain.py` returns a wrapped copy of a `BaseTool`
  whose `_run`/`_arun` checks the cache keyed by tool name + parsed input
  (`{"input": s}` or `{"kwargs": {...}}`; injected `run_manager`/`RunnableConfig`
  args excluded) and stores successful JSON-serializable results. Input
  validation, callbacks and `ToolMessage` formatting still run on a hit;
  daemon down or any cache error runs the tool live. The callback handler is
  now documented as store-only and records string results under the same
  input key, so `cached_tool` can serve them. Docs (`docs/langchain.md`,
  `toolrecall/adapters/README.md`, `docs/ARCHITECTURE.md`, `README.md`, `README-pypi.md`)
  updated; they also no longer point at a `toolrecall[langchain]` extra that
  does not exist. Tests: `tests/test_langchain_tool_cache.py` (28).
- **Forward proxy: streaming responses arrived compressed and undecodable.**
  The streaming passthrough forwarded the client's `Accept-Encoding` but drops
  `Content-Encoding` on relay, so a gzip stream reached the client as raw
  bytes. Claude Code (`ANTHROPIC_BASE_URL` → proxy) logged "Stream ended
  without receiving any events" and silently re-sent every turn non-streaming,
  so each turn was billed twice while its reported `total_cost_usd` showed
  only the cheap cache-read retry. The streaming path now strips
  `Accept-Encoding` like the non-streaming path
  (`tests/test_proxy_stream_usage.py::test_client_accept_encoding_not_forwarded`).
- **`file_cache.hits` finally moves — per-file re-reads are countable again.**
  Rows were stored at `hits = 1` and never touched (no `UPDATE` anywhere), so
  `bench/cache_honest.py`'s whole report — "read once" vs "re-served", and its
  per-file savings estimate — saw every re-read as invisible. Each serve now
  bumps the persisted row in the same transaction that logs the hit (the DB is
  already written per hit for the access log, so this adds one UPDATE and no
  extra commit). `cache_honest.py`'s savings formula is corrected to
  `(hits - 1) × size/4`: `hits` includes the initial disk read, and counting it
  claimed the disk read itself as "saved".
- **`get_stats()` reports `hit_rate = "-"` for an empty window** (previously
  "0%") and gains `lifetime_hit_rate`. An empty window observed nothing; right
  after `reset-stats` that read "0%" next to a `lifetime_*` value of 96% —
  same-shaped numbers with opposite meanings. "-" matches what the TUI has
  rendered for an empty window all along.
- **`toolrecall reset-stats` moves statistics into lifetime totals instead of deleting them.**
  `reset_stats()` ended in `DELETE FROM cache_stats` + `DELETE FROM access_log`, so a
  reset — and every benchmark script that calls it — silently destroyed lifetime
  counters *and* the entire trend window. `toolrecall trend` aggregates `access_log`
  at query time and has no other source, so a reset blanked the report; the two silent
  2026-09-08/09 wipes are the same class of loss. Now every counter is moved into
  `cache_stats_banked` (the live window reads 0, `get_stats() lifetime_*` still carries
  everything, including the measured bridge-stub axis and the uncacheable denominator
  that the GC deliberately leaves alone), and the `access_log` window is compacted into
  the new `access_log_banked` (per day/category/path counts) before the raw rows go, so
  the daily trend reaches back past the reset. Banked and live rows are disjoint by
  construction, so nothing is counted twice, and the infra filter applies to both.
  `coverage()` reports the banked days separately from the live window. Tests:
  `tests/test_reset_stats_banks.py` (10; nine of them fail against the old
  delete-based implementation).
  **Observable contract change:** a category no longer disappears from
  `toolrecall stats` after a reset — its window counters read 0 while its
  `lifetime_*` values keep carrying the total, so the number is visible instead
  of merely stored.
- **Context-savings totals can no longer exceed IO-offload totals after a GC pass.**
  The housekeeping reset zeroes five `cache_stats` columns for idle categories, but
  `cache_stats_banked` only had four of them, so `tokens_saved_to_llm` was reset in
  place while `io_tokens_saved` was banked: the lifetime view then claimed *more*
  context savings than IO offload — impossible, since context savings are a subset
  of IO offload. Seen live on 2026-10-22 (`file_cache`: ctx 74,264,365 vs io
  65,033,600). The ctx axis is now banked and reset like the others, with an
  `ALTER TABLE` guard so bank tables from older builds gain the column instead of
  silently dropping banked ctx totals. Note: the *historical* residue on the live
  DB stays visible and is unrecoverable — the missing IO was never banked. Tests:
  `tests/test_gc_counter_wipe.py` (+2: ctx banking, legacy bank-table upgrade).
- **`make validate` is green again.** `test_shim_tagging` stripped only
  `HERMES_*` env vars, so it failed in any other agent session (`CLAUDECODE`,
  `CODEX_`, …). Its setUp now strips every agent marker the shim knows.
  `.gitleaksignore` allowlists the Langfuse fixtures' cache-key hashes, which
  gitleaks flagged as API keys after 0.8.23.
- **`cached_patch` false `already_applied` and lossy patch/write byte translation.**
  `cached_patch` checked substring containment which falsely reported deletions
  (`new_string == ""`) and earlier occurrences of `new_string` as already applied,
  silently skipping real patches. Write/patch now compare on-disk bytes to preserve
  CRLF line endings and non-UTF-8 bytes without corrupting them.
- **Cache layer caller-relative path resolution (`resolve_caller_path`).**
  Previously relative paths were resolved against daemon CWD instead of caller CWD,
  causing path key collisions across projects. Paths are now made absolute at the
  client and MCP bridge boundary.
- **Knowledge DB worker thread-local path pinning.**
  `_maybe_refresh_index_async` spawned a worker that resolved DB path after caller
  environment was gone, intermittently hitting production DB during test teardown.
  Worker path is now pinned in thread-local storage at spawn time.
- **Garbage collection counter banking (`cache_stats_banked`).**
  `garbage_collect()` zeroed stats for categories idle for 24h, destroying lifetime
  IO token counts and inverting the context-to-IO savings ratio. Counters are now
  banked to `cache_stats_banked` and exposed via lifetime metrics in `toolrecall status`.
- **`uv.lock` re-tracked, anyio bumped 4.14.1 → 4.15.1.** Clears Dependabot security
  alerts GHSA-82r6-8w77-94w6 and GHSA-5p39-cfhj-2xmp.
- **`toolrecall proxy attach` was a silent no-op on a config without a `base_url` line.**
  It only rewrote an *existing* `llm.base_url:`; a config whose LLM section carried
  none — the state a partial revert or a hand edit leaves behind — made attach print
  "no llm.base_url found in Hermes config — skipping" and leave the agent unproxied,
  with the proxy CSV as the only evidence. Attach now **inserts** the line as the
  section's first key, reusing that section's own child indentation, so the agent ends
  up proxied either way; a config with no `model:`/`llm:` section is still refused and
  names the manual `OPENAI_BASE_URL` route instead. Regression coverage in
  `tests/test_proxy_attach_config.py` (attach previously had no tests at all).
- **`test_ast_performance` is no longer load-flaky.** The single 1000-call mean
  measured 1.18ms inside a full-suite run while the same check costs 0.08ms
  standalone (2026-09-28, 14x swing from the suite's own interpreter state) and
  failed unrelated merges. It now measures best-of-5 batches with GC disabled —
  a real regression raises every batch.
- **`mcp_call` `bypass_cache` was ignored.** The bridge sends `ttl=0` for a
  bypass; the daemon read only the server config, so a caller explicitly asking
  for a fresh read was served the cached body and had no way to tell. A
  per-request `ttl` now wins over the server TTL.
- **Side-effecting MCP tools were cached.** No read/write classification
  existed, so a repeated `create_issue` inside the TTL returned the stored reply
  and *never reached the server*. Tools are now classified by the server's
  `readOnlyHint`/`destructiveHint` annotations, else by read/write verbs in the
  name (`cache.mcp_tool_is_cacheable`); a write is never served from nor stored
  in the cache, and its call invalidates that server's cached reads. The
  residual risk — an unannotated mutating tool with an opaque name — is
  documented on the classifier and self-heals through that invalidation.
- **`browser_cache` rows never expired and were never purged.**
  `BROWSER_CACHE_TTL` existed but nothing read it, so a cached page was served
  for the lifetime of the DB (a silent stale delivery) and the table only ever
  grew. The check now expires rows and the GC reclaims them.
- **`browser_cache` and `terminal_cache` hits recorded `io_tokens_saved=0`.**
  Both computed the token estimate and then dropped it, so the TUI IO-offload
  column read 0 despite real replays — the same class as the api_cache
  (2026-09-21) and mcp_cache (2026-09-24) fixes.
- **`toolrecall setup` crashed on a non-tty stdin.** `cmd_setup` decided
  "interactive" from `--yes` / `TOOLRECALL_NONINTERACTIVE` alone, so a scripted
  or CI run printed the API-proxy question and then died with `OSError:
  reading from stdin while output is captured` — the prompt sites caught
  `EOFError`, but a non-tty stdin raises `OSError`. The flag now also requires
  a tty, and every prompt site treats an unreadable stdin as "no answer"
  (its documented default) instead of crashing. Same class fixed in
  `toolrecall cache reset` and the Claude Code install prompt.
- **`test_shim_installed_pkg` failed instead of skipping in a bare checkout.**
  Its documented skip contract ("skipped if toolrecall is not pip-installed")
  was enforced only on the system-python branch, so a venv without
  `pip install -e .` failed with `ModuleNotFoundError` — a false gate failure
  on exactly the environment the docstring names. The probe now runs
  unconditionally AND from a neutral cwd, since the repo root shadows the
  installed package (the very blindspot the test exists to catch).
- **A config typo could silently discard the ENTIRE config.** The unknown-key
  checker runs inside the try/except that falls back to package defaults, and
  under `warnings.simplefilter("error")` (`-W error`, some CI) a plain
  `warn()` raises — so an unknown key escalated into `CONFIG IGNORED`,
  dropping `[mcp] allowed_paths` and `[network] tokens` and leaving the
  instance on package defaults. Those diagnostics are now advisory: they still
  print, but can never abort the load.
- **`[[sources.knowledge]]` was reported as an unknown key.** The table is read
  by `docs.py` and documented in `docs/KNOWLEDGE_DB.md`, but `knowledge` was
  missing from the `[sources]` key list, so following the docs produced a
  false "unknown key (key ignored)" warning — the same false-positive class
  the file's own comments record fixing for `[network.clients]`.
- **Shim drift detection is content-based, not version-based (`venvs.py`).**
  `ensure_shim` compared `importlib.metadata` versions, which passes whenever
  the metadata agrees while the code differs — a hand-synced snapshot, an
  editable install whose dist-info lags its tree, or a checkout running ahead
  of an unchanged `__version__`. In that state `pip install --upgrade
  toolrecall` answers "requirement already satisfied", `ensure_shim` returned
  True, and `toolrecall shim --status` printed ✅ for a venv whose shim modules
  were dozens of commits behind — silently keeping pre-fix shim behaviour
  forever (found live: a Hermes-venv copy 60 commits behind mis-tagged reads
  under the agent's TMPDIR, because the relative library-marker fix never
  reached it). The shim modules (`shim.py`, `shim_stub.py`, `stub_core.py`,
  `client.py`, `keys.py`, `config.py`) are now fingerprinted by content on both
  sides (`_running_manifest` / `_venv_manifest`: one `content_digest` over
  sorted name+bytes, missing files marked) and drift triggers the existing
  index upgrade plus — when the running install is a source tree — a repo
  overlay (`zz_toolrecall_repo.pth`, same mechanism as
  `scripts/repo_overlay.py`, stale snapshot dir removed first). `ensure_shim`
  now returns False when the fingerprint still differs instead of reporting a
  false "verified"; `shim --status` prints the venv-vs-install version pair and
  a `DRIFT` line with the fix command. 7 new tests in `tests/test_venvs.py`.
- **Billed-truth hygiene: two test harnesses were writing fake rows into the
  production usage log** (`tests/test_proxy_dedup.py`,
  `tests/test_proxy_resilience.py`, `tests/conftest.py`).
  `ForwardProxyHandler` appends one row per request to `_USAGE_LOG_PATH` — by
  default `~/.toolrecall/proxy_usage.csv`, the billed-truth file every savings
  figure is computed from. Two harnesses drive that real handler and never
  pinned the path, so every run appended fake rows: **1106** from
  `api.deduptest.invalid` and **942** from `api.testretry.invalid:80` (2057
  fake-host rows total, ~1.9M bogus `dedup_tokens` — i.e. the file's dedup
  totals were ~93% test junk). Both now pin the path to a per-class temp file
  and restore it in `tearDownClass`, matching `tests/test_usage_dedup_column.py`.
  Root fix in the same change: the autouse production-path guard wrapped
  `sqlite3.connect` and `socket.connect` but **not file writes**, so a plain
  `open(path, "a")` into `~/.toolrecall` was invisible to it — it now also wraps
  `builtins.open` and records a violation on any write into production state
  (reads stay unflagged), turning this whole leak class from silent to loud.
  Writes that code-under-test legitimately makes — live log appends (the
  logging rail is default-ON) and the atomic update-hint cache — are carved out
  by path (`_PROD_WRITE_EXEMPT`); the billed-truth usage log is not, which is
  the point. Verified: the two harnesses run (21 tests pass) with the fake-row
  count in the production CSV unchanged (2057 → 2057), a probe writing into the
  usage log fails the guard, and the four pre-existing tests that tripped the
  new arm all pass. The pre-existing junk rows are **not**
  removed — that is production data and a separate decision.
- **Guard coverage extended to the live *config* home** (`tests/conftest.py`,
  `tests/README.md`). `_PROD_PATTERNS` covered `~/.toolrecall`, the daemon
  socket dir and `:8569` — but not `~/.config/toolrecall`, so a test writing
  `toolrecall.toml`/`.env` there was invisible to the guard: the same
  blind-spot shape as the usage-log leak, one directory over. Writes there now
  fail the test; reads stay allowed (many tests legitimately load the live
  config). Verified: a probe write to `~/.config/toolrecall/toolrecall.toml`
  fails the guard while a read passes and the file's sha256 is unchanged, and
  `make validate` stays green — i.e. nothing in the suite writes there today.
  An earlier one-off warning naming the live config with an unknown `[x]`
  section did **not** reproduce in a full run and left no trace; most likely a
  concurrent external writer, not the suite.
- **TMPDIR-nested agent-home hosts: 6 pre-existing test failures + 3 source
  defects.** On hosts where the tempdir lives under the agent home (Hermes
  scratch: `TMPDIR=~/.hermes/cache/scratch`), the shim's library-marker gate
  (`/.hermes/`), the tracker's default ignore prefixes (`~/.hermes/cache/`),
  and literal `/tmp` assumptions in tests collided with real agent-home
  paths. Source fixes: (1) shim `_looks_like_library_path` matches markers
  against the path RELATIVE to `gettempdir()` — the tempdir's own path no
  longer satisfies position-independent markers, while simulated venv
  structure inside tmp still classifies "shim"; (2) context-tracker literal
  ignore prefixes are now anchored at a directory boundary for every entry
  (the old `p.endswith(os.sep)` ternary tested the pre-`abspath` value and
  was always False for slash-terminated prefixes — i.e. every config
  default — so `"/tmp/sessions/"` degraded to unanchored `"/tmp/sessions"`
  and also matched `"/tmp/sessions_extra"`; root `"/"` kept intact);
  (3) single-value list-typed env overrides (`TOOLRECALL_TRACKER_IGNORE_PREFIXES`,
  `_SHIM_EXCLUDE_PREFIXES`, `SKILL_DIRS`, `SCAN_DIRS`, `MULTIPLEX_SERVERS`)
  were stored as a bare string and silently dropped by the properties'
  `isinstance(raw, list)` checks — `_apply_env_overrides` now has
  `_LIST_KEYS` (comma-split, single value wraps as 1-element list), and
  `tracker_ignore_read_prefixes` degrades a str value to a 1-element list
  instead of resetting to defaults. Test fixes: tracker unit test derives
  the ignored prefix from the actual `mkdtemp` location (literal `/tmp`
  never matched on scratch hosts) and pins the anchoring contract with a
  sibling-dir partner; pid-gate and shim tests verified passing under
  `TMPDIR=/tmp` (environmental, no product change needed). Silent-swallow
  baseline +1 config.py (tempdir carve-out is fail-soft), +1 shim.py
  (relative-marker guard on the open() hot path). Full unit suite green:
  1657 passed.
- **Daemon IPC `cached_mcp_store` now addresses the row `cached_mcp_check` reads (key-alignment bug) + `[cache].hash_algorithm` default is `sha256` (was `md5`).** Found by the 2026-09-19 daemon-in-the-loop replay bench (400-call sim↔daemon parity run): the store handler wrote the `mcp_cache` row under the raw IPC key while the check handler looked up the wrapped derivation `_mcp_request_key("_generic","_lookup",{"key": K})` — every IPC-stored row was unreachable by checks (zero hits at 0.0 s repeat gap; bench-DB row hash == raw key, check-derived ≠ raw). Fix: store derives its row key through the same single derivation cache.py owns (never re-derive at call sites). Hash default flip per identity-portability: daemon cache keys now match external sha256 derivations (SEP `mcp.tool.request_key` family); `md5` remains selectable as legacy opt-out (`TOOLRECALL_HASH_ALGORITHM=md5`, zero-rewarm rollback). One-time cost: existing rows miss once and re-warm; mtime invalidation unaffected; billed-truth proxy path (`api_request_hash`) decoupled. Tests: `tests/test_mcp_ipc_key_fix.py` (5 — default/opt-out pins via subprocess, unit row alignment, two E2E store→check round-trips through a real daemon). Pre-existing at base, unrelated: `test_canonical_e2e` (3), `test_swr_e2e` (12) — "no such table" ordering, outside validate's selection.
- **a6/e2e test portability: fixture TOML paths are now escaped (`tests/toml_helpers.py`).** Three test files f-stringed `tmp_path` (on Windows `C:\Users\...`) raw into TOML — `\U` is an invalid escape, tomllib raised, `Config._load` warned-and-fell-back to package defaults, and every `[network.clients."id"]` entry silently vanished. The a6 namespacing tests passed on Windows for the vacuous reason that all members shared the default namespace; on Linux the same fixtures genuinely exercised the feature. `write_toml_config()` now JSON-escapes every path (`json.dumps` escape set ⊂ TOML basic-string escapes) and parse-asserts the file at setup, so a broken fixture fails loudly instead of passing on defaults. Migrated: `test_a6_namespacing.py`, `test_a6_review_fixes.py`, `test_e2e_network_daemon.py`; contract pinned by `tests/test_toml_helpers.py` (8, incl. the exact `C:\Users` round-trip).
- **MCP server subprocesses are reaped instead of leaked.** A lazily started server (`MCPClientSession` → `Popen`, POSIX `setsid`) had no cleanup path that survived a caller which never called `close()`: one pytest run left 84 `uvx mcp-server-sqlite` processes (168 with their `uv` wrappers) running for over an hour, and at ~2.5 GB of python RSS on a 3.9 GB host the page cache collapsed — every DB-backed service fell through to the persistent disk and the WebUI *looked* broken (`/api/session` 7–18 s, `/api/profiles` 24 s) while being healthy itself (`/health` 2 ms). Sessions now register in a `WeakSet` (strong refs would make `__del__` unreachable and invert the leak), `atexit` reaps survivors, `__del__` reaps on GC, and `tests/conftest.py` tears down after each test. Tests: `tests/test_mcp_session_leak_guard.py` (4).

## [0.8.21] — 2026-09-13
### Added
- **MCP Tool Result Identity v1 — stable request keys for MCP bridge responses.** `toolrecall mcp` responses now carry a deterministic request key derived from the call payload via RFC 8785 (JCS) canonical JSON + SHA-256, so identical MCP calls are cache-identical across sessions and harmless drift (key ordering, whitespace, numeric spelling) cannot split the cache. Golden-file contract: `tests/golden_mcp_v1.json`. Tests: `tests/test_mcp_request_key_v1.py`.
- **Layer-0 keys: uniform lone-surrogate rejection + contentDigest preimage tag.** Text containing unpaired UTF-16 surrogates can survive `str` round-trips but breaks byte-level hashing (and SQLite storage) — key derivation now rejects lone surrogates uniformly at every entry point instead of failing late or diverging per call site. `content_digest` tags preimages explicitly so forensic hash mismatches are readable. Tests: `tests/test_keys.py`.
- **Replay fork primitives + GEPA adapter (`gepa` branch merge).** `toolrecall/replay` gains a node tree: `replay_tree_nodes`/`replay_tree_calls` tables, `fork_tree`/`fork_node`/`replay_at`/`record_call_at` (recursive-CTE ancestor chains, deepest-node-wins), scoped `_Mode` registry (per-branch record/replay without the global singleton), and `ContextTracker(branch_id=...)` persisting to a per-branch `tracker_state_branch` table — concurrent tree branches no longer cross-contaminate clean/dirty sets (G4). CLI: `toolrecall replay tree|tree new|fork|at`. New `toolrecall/adapters/gepa.py`: structural GEPAAdapter (zero deps, no gepa import) chaining candidates through forked branches — candidate k+1 replays the shared tool-call prefix from the tree and re-executes only divergent calls. Verified: real gepa 0.1.4 engine e2e (tests/run_gepa_e2e_standalone.py) and a billed fork-vs-naive A/B (bench/run_gepa_fork_ab.py, results in bench/results/GEPA_FORK_AB_RESULTS.md: 79% measured saving, 25/25 byte-exact HIT replays).
- **A6-7: per-scope write namespaces + provenance for the shared network daemon.** Remote member writes land under a scope namespace (`s:<sha256(allowed_paths)[:16]>` — identical scopes share, different scopes never collide); the GLOBAL namespace stays reserved for local (operator) traffic, so the team cache still warms from operator traffic while a compromised member can poison only their own scope. `private_writes = true` per `[network.clients."<id>"]` upgrades to full member isolation (`m:<id>`). Reads fall through own-ns → global (two-step lookup, memory + SQLite). Provenance: `access_log.client` + `file_cache.client`/`ns` columns (idempotent migrations, `''` = local/unknown) — "who wrote this entry" is now a DB query. `invalidate_file(ns=)` removes only that namespace's entry. Zero-deps held; local (UDS) behavior byte-identical (global ns, no client stamps). Closes review finding A6-5's isolation gap; SECURITY.md §9.4 rewritten. Tests: `tests/test_a6_namespacing.py` (11) + 144 network/file-cache back-compat tests.
- **Scope-aware `cache_invalidate` — the api_cache exclusion is now product behavior with an explicit opt-in, not a test comment.** `invalidate_all()` has never cleared `api_cache` (deliberate: its rows are billed LLM responses — wiping them re-bills every replayed call, and in-flight proxy stores re-insert immediately, so a full wipe is best-effort anyway), but its docstring claimed "Clear ALL caches" and the daemon replied "All ToolRecall caches cleared" — the contract lived only in a comment in `tests/test_proxy_canon_hermes.py`. The exclusion stays; the truth-telling is fixed: `invalidate_all()`'s docstring states scope + why; the daemon's default reply is honest ("api_cache untouched — resend with scope=api to include it"); `cache_invalidate(scope="api")` is the explicit opt-in that also wipes `api_cache` and returns the deleted row count (`api_entries_cleared`, money-tier visibility). New `invalidate_api_cache()` (full-table DELETE, returns rowcount) joins `invalidate_api_host()` in the public API; the MCP `cache_invalidate` tool schema documents the `scope` enum (`agent`/`api`); unknown scope values are rejected before any deletion (security gate still runs first). Client daemon-down fallback honors the scope (agent fallback never touches api_cache). Tests: `tests/test_invalidate_scope.py` (9: table-level contract, handler scopes incl. unknown-scope/gate-ordering, daemon-down fallback) + canon-hermes e2e per-test cleanup now runs the opt-in over real IPC instead of direct-DB surgery (`tests/test_proxy_canon_hermes.py`).
- **Tracker persistence across daemon restarts (`[tracker].persist_ttl`, default 21600s = 6h).** The context tracker's checkpoint/dirty/clean flow no longer resets every time the daemon restarts. `ContextTracker.snapshot()` serializes the full in-memory state (read set, dirty map, `_read_seq`/`_write_seq`, `_seq`, checkpoint counter, banked-once set, dropped-token total, armed flag) as one JSON blob into a `tracker_state` singleton table via the shared `_db()` connection; `restore()` reads it back at daemon boot. Gates: TTL (restoring yesterday's read set would describe a context the agent no longer holds — default 6h covers a working day, `0` disables restore), read-set **mtime re-validation** (files modified after the snapshot are dropped from the restored read set — a stale-mtime read would misreport clean/stale), deleted files pruned, sensitive-pattern paths filtered at restore (egress-side, matching `get_stale`'s egress rule). Written on graceful `stop()` BEFORE the WAL truncate-checkpoint (the row merges into the main DB — survives sidecar unlink) plus a 60s piggyback snapshot in the periodic-checkpoint thread (crash insurance: SIGKILL loses ≤60s of tracking, not the flow). `context_reset` also deletes the persisted row (reset means *forget* — a later restart must not resurrect state the agent dropped). Fail-soft everywhere: any snapshot/restore error leaves the fresh in-memory tracker untouched (swallow-audit-clean: no new except-pass sites). Registered: `[tracker]` section itself was NOT in the config `_KNOWN` schema (users setting `ignore_read_prefixes` got spurious unknown-section warnings) — now `{"ignore_read_prefixes", "persist_ttl"}`; env `TOOLRECALL_TRACKER_PERSIST_TTL`. Tests: `tests/test_tracker_persistence.py` (22: round-trip, TTL, mtime/delete/sensitive filtering, banked-counter stability, reset-clears-row, corrupt-DB fail-soft) + e2e `tests/test_e2e_tracker_persistence.py` (2: real stop→boot across two daemon subprocesses — read set survives; reset stays empty).
- **Forward-proxy request-body dedup (`[forward_proxy] dedup`, default OFF) — the dedup hook becomes a built-in proxy feature.** The proven LiteLLM-adapter algorithm (billing-verified **−32.3% prompt tokens / −30.0% cost** on SWE-bench Lite × 8 turns) now runs inside the forward proxy itself: `/v1/chat/completions` POST bodies have duplicate large text blocks (agent file re-reads) replaced with short stubs before forwarding, keep-first so provider-side prefix caching is untouched. Implementation: the dedup core moves to a new transport-neutral module `toolrecall.dedup` (no dependencies, import-guard preserved for LiteLLM-lit environments) and `toolrecall.adapters.litellm` re-exports it — public API unchanged, existing tests pass as-is. The proxy rewrites the body **after** `Content-Length` read and **before** streaming detection / canonicalization / cache key / forwarding, so all downstream steps see exactly the body the provider receives; streaming and non-streaming are both covered (streaming was previously impossible to serve through LiteLLM's hook path). Opt-in by design — the proxy never rewrites bodies silently: `[forward_proxy] dedup = true` in `toolrecall.toml`, env `TOOLRECALL_FORWARD_DEDUP` (mapped + bool-coerced in `config.ENV_MAP`), per-request escape hatch `X-ToolRecall-No-Dedup` (benchmark baseline arms use this). Knobs carry over: `TOOLRECALL_DEDUP_MIN_CHARS` (800), `TOOLRECALL_DEDUP_PROTECT_LAST` (2), `TOOLRECALL_DEDUP_MEDIA` (media dedup, default off). Failure of any kind forwards the original body (fail-open). `toml_serializer`'s starter config is now the importable `DEFAULT_CONFIG` (was inline in `__main__`) so key defaults are testable. **Live end-to-end verified (real OpenRouter billing through `:8569`):** two-turn conversation re-pasting a ~1,141-token tool result — turn 1 billed 1,123 prompt tokens, turn 2 billed **1,245** (vs 2,217+ undedupbed, measured in the same run), proxy log `DEDUP: stubbed 1 duplicate block(s), saved ~4564 chars`; keep-first prefix kept byte-identical so provider prompt-cache pricing still applied (turn 2 billed ≈ turn 1 despite 4 more messages). Tests: `tests/test_proxy_dedup.py` (18: unit, streaming + non-streaming HTTP e2e through a mock upstream, config-flag matrix, opt-out header, adapter-vs-proxy parity, multibyte round-trip; adapter suite green unchanged).
- **LangGraph adapter** — `toolrecall.adapters.langgraph`: a `BaseCheckpointSaver` implementation (`get_saver()` → `ToolRecallCheckpointSaver`) storing graph checkpoints in ToolRecall's cache (per-thread/per-namespace keys, survives restarts, `checkpoint_id` restores the exact node — the fork/resume primitive for tree-search/mutation-loop agents), plus `@cached_tool` for node tool calls (same contract as the ADK adapter; namespaced `langgraph`, async-safe, graceful bypass). Framework-free core (`_SaverCore`) + stdlib JSON serde; langgraph binds lazily, `pip install toolrecall[langgraph]` adds the extra. v1 limits documented (JSON-only default serde, logical `delete_thread`). Real-graph e2e: 5/5 scenarios on langgraph 1.2.11 (multi-node history+parents, interrupt/resume, time-travel rewind with tool executed once, restart persistence, subgraph namespaces). See `docs/TREE_SEARCH.md` for the tree-search design note this feeds.
- **`docs/TREE_SEARCH.md` design note** — tree search over agent executions (mutation loops): 3-axis cost model (billed input / attention pairs / real tool executions; all MODELED), prior-art gap analysis, phased contract (record_step/fork_branch/replay_to_node + workspace snapshot/restore), GEPA `batch_evaluate` integration point, explicit "what NOT to claim until the billed A/B" section.
- **Shared network daemon (A6) — team cache over TCP, opt-in, default OFF.** `[network]` in `toolrecall.toml` (`enabled`/`bind`/`port`/`token`/`tls`/`tls_cert`/`tls_key`/`clients`) + env parity (`TOOLRECALL_NETWORK_ENABLED/_BIND/_PORT/_TOKEN/_TLS/_TLS_CERT/_TLS_KEY`). Daemon: TCP listener alongside UDS (`127.0.0.1:8570`), HMAC-SHA256 challenge-response per connection (token never crosses the wire, single-use nonce cache, 3s window, explicit AUTH_ACCEPT so a rejection is distinguishable from a dead daemon), optional stdlib-TLS (`[network] tls=true`, CA-pinned client verification via `TOOLRECALL_NETWORK_TLS_CA`). Empty token = listener refuses to start. Remote authorization is default-deny: policy resolves ONLY from `[network.clients."<token-id>"]` (A4 machinery), the authenticated token-id overwrites `request["client"]` (no policy spoofing), and the remote flag travels per-request so UDS policy is unaffected. Client: `TOOLRECALL_TRANSPORT=tcp://host:port` + token env; remote selection is explicit-only (a token alone never flips the transport). Cross-machine cache semantics documented (file hits need a shared FS / identical checkout; terminal is cwd-scoped; API/MCP entries share fully) — ARCHITECTURE.md §3.3, SECURITY.md §9 threat model, README + DOCKER.md setup. `TOOLRECALL_CONFIG` env var now honored by `Config._load` (was documented in daemon/cli but ignored). Tests: `test_network_config` (14), `test_network_auth` (28), `test_network_tls` (7), `test_daemon_network` (11), `test_transport_network` (14), `test_remote_gate` (9), e2e `test_e2e_network_daemon` (4: shared-cache HIT local-write→remote-read, unauthenticated rejection, ping, wrong token).
- **`toolrecall top` TUI dashboard** — zero-dependency (stdlib `curses`) **interactive** dashboard: 5 views (stats, scrollable access log, daily hit-rate trend, context tracker with stale/dirty/clean file lists, help), selection + `Enter` to refresh a stale file (`cache_refresh_file`), `c` to set a context checkpoint — read-only otherwise. Talks to the daemon over UDS with an automatic read-only SQLite fallback for daemon-down/remote machines (WAL-without-shm DBs rescued via copy-snapshot read); non-tty runs print a single plain-text snapshot (`--once`). Arrow-key escape sequences handled (40ms peek). Wrong-user guard: when the local user has no cache data but another user's `~/.toolrecall/cache.db` exists, says so instead of an empty table. Metric-tier vocabulary in help (IO / CONTEXT / MONEY — don't conflate). Flags: `--interval`, `--db`, `--once`. Tests: `tests/test_tui_top.py` (11).
- **API proxy attachment for Hermes (setup step 5 + `toolrecall proxy attach|detach`)** — the billed-savings path: points Hermes' `llm.base_url` at the local forward proxy (`http://127.0.0.1:8569/v1`) so `api_cache` replay can capture provider usage fields (MONEY tier). Health-gated (`_proxy_alive()`: refuses to redirect LLM traffic to a dead proxy), opt-in (interactive prompt or `--yes`; non-interactive without `--yes` skips — attaching changes the agent's LLM failure mode, never silent), reversible (backup at `config.yaml.toolrecall-bak`; `proxy detach` restores byte-exact), idempotent. Text-level line edit, YAML structure untouched. Verified: sandboxed round-trip + dead-proxy refusal.
- **Metric vocabulary: three tiers, everywhere.** IO (hit rate, `tokens_served_from_cache/disk` — latency, NOT money) / CONTEXT (`tokens_not_sent_to_llm` — input tokens dropped from LLM context; 0 = checkpoint flow inactive, not "0 saved") / MONEY (billed input/output tokens — only from provider usage via the API proxy; zero data when traffic doesn't route through it). Daily-summary cron prompt + context script now carry mandatory metric rules (an earlier report wrongly labeled an IO ratio "2% token savings"); TUI help documents the tiers.

### Fixed
- **Security hardening F1/F14/F2 (shared-daemon attack surface).** **F1** — the in-allowed-dir symlink allowance is now an explicit, documented, configurable policy (`[security] allow_symlink_escapes`, env `TOOLRECALL_ALLOW_SYMLINK_ESCAPES`, default true = historical behavior) instead of an undocumented realpath bypass: realpath containment (Layer A) is always enforced, the lexical rescue (Layer B) is what the flag controls; residual risk documented in SECURITY.md 5. **F14** — fetch SSRF: URL validation resolves the host via getaddrinfo and blocks non-public destinations (loopback, RFC 1918, CGNAT 100.64/10, link-local/IMDS, reserved/multicast/unspecified, IPv6 ULA, IPv4-mapped IPv6, and numeric decimal/octal/hex IP spellings that `urlsplit` does not normalize); userinfo URLs rejected; redirects no longer followed (3xx surfaced to the caller); residual DNS-rebinding TOCTOU documented in SECURITY.md 1.F. **F2** — auto-updater supply chain: installs pinned to one index (`[update].index_url` > `TOOLRECALL_UPDATE_INDEX_URL` > official PyPI) with `--no-cache-dir`; pip can no longer discover extra indexes. Tests: `tests/test_regression_v078_v0711.py` (6 symlink-policy cases), `tests/test_proxy_ssrf.py` (hermetic fetch validation suite incl. numeric-IP cases), `tests/test_updater.py` (4 index-pinning cases incl. the actual `apply_update` pip invocation).
- **Forward-proxy stream tee: empty-stream guard — reasoning-only completions are no longer cached.** A degenerate but well-formed SSE stream (z-ai/glm-flash emitting only reasoning deltas, no content, no tool_calls, clean `[DONE]`) passed the old "[DONE] present" store guard and was tee-stored under its canonical hash — then replayed verbatim on every identical retry: measured live, 5× ct=0 HIT on one hash within 43 s (08:44:35–08:45:18) ending in a harness apperror; 66 such events lifetime, always in recurring bursts. Each burst = one poisoned entry the client kept replaying until give-up (plus the billed fallback re-STREAM after it). The tee's existing response reconstruction now doubles as the store guard: a stream with NO content and NO tool_call deltas is discarded (log warning, no `cached_api_store`). Reasoning deltas deliberately do NOT count as output — replaying them renders nothing user-visible (that was the failure); the retry needs a fresh provider turn. Truncation guard unchanged, tool-call-only streams still stored (the agent-harness norm), fail-soft behavior unchanged (any guard/store error lands in the existing best-effort except — warning, no store, no crash; no new except-pass sites). Tests: `tests/test_tee_empty_guard.py` (5: content stored / reasoning-only discarded / tool-call-only stored / truncated discarded / store-failure soft) + full proxy surface green (canon-hermes e2e 77 incl. stream-usage, dedup, tee-settle, transport).
- **Shim reads now count toward the CONTEXT tier when the content actually enters LLM context.** Every shim-served cache hit was tagged `source="shim"` → `context_tokens_saved` (`tokens_not_sent_to_llm`) ignored it, so on shim-installed agents the tier measured ~nothing while the shim IS the agent's file-read path. The fix tags a hit `agent_tool` only through a conservative AND-gate, fail-closed to `shim` (under-counting is a small understatement; over-counting would repeat the earlier inflation class): agent-process env marker (`HERMES_*`, `CLAUDECODE`, `CURSOR_TRACE_ID`, `AIDER_MODEL`, …), non-library path (`site-packages`/`node_modules`/`.venv`/`__pycache__`/`.git`/`vendor`/`.hermes` excluded — code the process runs, not code the model reads), non-binary suffix, size ≤ 256KB. Decided **pre-call** (path shape + one `os.stat`, never content) so cache stats stay exactly-once per `open()`. Override for unknown harnesses: `[shim].tag_source` = `always` / `never` / `auto` (default; env `TOOLRECALL_SHIM_TAG_SOURCE`, registered in `config._KNOWN` + `ENV_MAP`). Tests: `tests/test_shim_tagging.py` (23: gate matrix, routing — hit-in-agent-process → `agent_tool`, exactly-one-read-call regression guard — config plumbing).
- **Context tracker: banked-once dropped-token counter, honest INACTIVE state, ignore-listed agent-internal reads.** Three defects found and verified live: (1) `ctx_dropped_tokens_total` re-added the ENTIRE current clean set to the cumulative counter on every `context_set_checkpoint`/`context_get_dirty` call — N polls inflated the total N× the same clean set (proven live: 82.87M → 165.73M after a single `get_dirty`); each clean file is now banked exactly once. (2) The clean set was poisoned by daemon-side serve-through reads that were never in any agent context — 303 of 334 tracked files were WebUI session transcripts (~380MB) — so every "potential savings" figure was overstated by orders of magnitude; `[tracker].ignore_read_prefixes` (env `TOOLRECALL_TRACKER_IGNORE_PREFIXES`) now excludes agent session transcripts/cache paths by default (empty list = old behavior). (3) `toolrecall top` printed INACTIVE purely on `dropped == 0`, while the daemon's startup auto-checkpoint (`daemon_start`) banks 0 with an empty read set — a fresh daemon always read INACTIVE and checkpoint 1 did NOT mean the flow was armed; the tracker now carries an `agent_armed` flag (startup auto-checkpoint passes `armed=False`), and the TUI distinguishes INACTIVE / armed-nothing-banked / potential. `get_stats()` returns `agent_armed`; estimates remain bytes//4 (estimates, not tokenizer counts — not money). Tests: `tests/test_context_tracker.py` (bank-once regression guard incl. poll-stability, armed/disarmed/reset lifecycle, ignore-prefix + glob filtering; 27 unit + integration).
- **`tokens_read_from_disk` no longer inflated by ttl=0 reads** — never-cache reads (session transcripts: 3MB ≈ 775K tokens, rewritten every turn) were added to the cacheable miss denominator while being excluded from hits/misses, producing bogus savings ratios. New separate `tokens_read_uncacheable` bucket (schema + idempotent `_add_column` migration), exposed in `get_stats()`. Tests: `tests/test_uncacheable_bucket.py` (2).
- **`toolrecall top` Ctrl+C** exits cleanly (KeyboardInterrupt caught around `curses.wrapper`; terminal already restored by wrapper) instead of a traceback.
- **`toolrecall top` sqlite fallback survives WAL-without-shm** — `sqlite3.connect()` is lazy; the ro-open failure surfaced at first query (when the `-shm` index couldn't be created). `_open_ro()` now probes with a real `sqlite_master` read and falls back to a copy-snapshot (db + `-wal` into a writable temp dir), recovering committed-but-uncheckpointed WAL data without touching the original.
- **Docs: Claude Code / context-tracker positioning synced with verified platform docs.** CONTEXT_STALE.md no longer instructs readers to pass a `{path: tool_use_id}` map to Anthropic context editing — `clear_tool_uses_20250919` selection is threshold/keep-N only (`trigger`/`keep`/`clear_at_least`/`exclude_tools`; no per-ID targeting, no clean/dirty signal input). AGENT_COMPATIBILITY.md gains a "Why there is no fix from ToolRecall's side" section (hooks are forward-looking/observational only; API context editing is harness-owned), replaces a dead placeholder gist link with pointers to the in-doc evidence, and now states the constructive guidance: use Anthropic's native context editing in Claude Code, reserve the tracker for prunable harnesses. CONTEXT_TRACKER.md adds the native-context-editing comparison row and an append-only-harness limitation row; README + CONTEXT_TRACKER auto-hint wording corrected to match the checkpoint opt-in shipped in the 0.8.20 line (hints are NOT appended to "every tool response" — only after the client's first `context_set_checkpoint`; Claude Code receives zero hint text).

## [0.8.20] — 2026-09-06

### Added
- **Central logging rail (`toolrecall logging_setup`, default ON)** — daily-rotating file log (`~/.toolrecall/logs/toolrecall.log`, 7-day retention, `TOOLRECALL_LOG_MAX_DAYS`/`[log] max_days` to change; level `TOOLRECALL_LOG_LEVEL`/`[log] level`, default INFO). Payload-free by design: only paths, hashes, sizes, durations, outcomes — sensitive keys/payloads are redacted structurally (`redact()`) and secret-shaped free text is scrubbed by a last-line filter. Stdlib only (`dependencies=[]` preserved), fail-soft (unwritable path → no logging), hermetic-test safe, `propagate=False` so the host agent's logging is untouched. Wired into: daemon startup banner + per-request trace (`req=N cmd=… outcome=… dur=…ms`, previously invisible; unexpected handler crashes now log tracebacks instead of being silently swallowed), forward proxy (MISS→forward timing: status/dur/bytes), and the `mcp_github`/`mcp_fetch` MCP servers (replacing their non-rotating raw FileHandlers). New CLI verb `toolrecall logs [--tail N] [--level X]` to inspect the log. Tests: `tests/test_logging_setup.py` (10).

### Changed
- **`[sources].scan_dirs` default no longer `$HOME`** — the unconfigured default indexed the entire home directory (multi-GB junk DB; the 3.4 GB `knowledge.db` bloat incident). Default is now the curated, bounded pair `<agent_home>/memories` + `<agent_home>/skills`, resolved from the agent home (`AGENT_HOME` env → `[paths].agent_home` → `~/.hermes` fallback) — agent-agnostic, so any agent that sets `AGENT_HOME` gets its own memory and skills indexed. Explicit config always wins; `scan_dirs = []` disables home-scan indexing and auto-refresh entirely. Auto-refresh now also runs against the safe default (previously gated off for unconfigured installs).

### Added
- **Self-healing knowledge index** — the FTS knowledge DB stamps `last_index` on every indexing run; `docs_search()` against an index older than `[docs].index_ttl` (default 86400 s, env `TOOLRECALL_DOCS_INDEX_TTL`, `0` = off) triggers a background re-index that never blocks the query. Single-flight lock prevents parallel refreshes. Auto-refresh is disabled when sources are unconfigured (default `scan_dirs = [$HOME]`) to avoid background home-directory walks. Documented in `KNOWLEDGE_DB.md` / `CONFIG_REFERENCE`; tests in `tests/test_docs_refresh.py` (15).
- **Warp adapter + edge relay** — custom-inference-endpoint adapter for the Warp agent harness: full-chain tests, live public-URL rig (cloudflared quick tunnel + mock upstream), whitespace-tolerant edge auth, true SSE streaming relay (no full-body buffering), SSE keepalive during upstream silence, and `TOOLRECALL_EDGE_CANONICALIZE=auto` for edge-side warp profile application. Documented in `toolrecall/adapters/README.md`; ingress auth + trust model in `SECURITY.md` §8.
- **Stream cache for the forward proxy** — canonical-profile requests tee raw SSE into the `api_cache` and replay HITs as synthesized SSE: byte-exact passthrough framing (`Content-Length`, `[DONE]` terminal), tool-call delta reassembly, provider-shape-mirroring replay (content:null on tool-call deltas, created/model fields), truncated-stream rejection (no `[DONE]` → never cached or replayed). Canonicalization (CR normalization, blank-line collapse, whitespace-tolerant keys) applies to both streaming and non-streaming bodies, stabilizing keys across non-deterministic agent harnesses.
- **Proxy resilience** — retry with jittered backoff + circuit breaker on `_forward()`; request coalescing on the terminal miss path; stale-while-revalidate + adaptive TTL across terminal/MCP/API layers; per-path file TTLs (folder/filetype globs, trust windows, never-cache). Config keys and behavior documented in `docs/RESILIENCE.md` / `CONFIG_REFERENCE`.
- **Canonical command keys + fuzzy TTL classification** in the normalizer — equivalent commands collapse to one cache key regardless of flag order/spacing.
- **A7 cache regression gate** — cold/warm/invalidation bench harness on an isolated daemon (`make bench-gate`, CI workflow `ci(bench)`); warp bench rig v2 (shared-context, retry-probe, 10 instances, billing-verified costs) with energy + CO2e metrics and a claims-verdict table mapping every pitch claim to a measured row.
- **Opt-out auto-updater** — default ON, zero dependencies, the daemon never checks; `pipx`-aware upgrade path (`pipx upgrade toolrecall` instead of naked pip). Windows handover fixes for 0.8.19: setup crash, daemon lock, restart crash, cp1252.
- **Stats clarity** — token metrics renamed for attribution: `served_from_disk`/`served_from_cache` vs `not_sent_to_llm`; `tr-warp-stats` reports the identical-request fraction (and billed-token share) of any proxy usage log.

### Fixed
- **cwd-scoped terminal cache keys** — terminal output cache keys now include the working directory (constitution gap A1), preventing wrong-cwd cache hits.
- **Per-agent security policies** — `mcp_client_policy` gain for the A4 SecurityGate; constitution gaps A2/A3/A5/A8 closed.
- **Wildcard TCP host normalization** at the parse boundary (CodeQL bind-socket finding).
- **Daemon lifecycle** — instance-lock file unlinked on graceful shutdown; stale daemon locks swept; virtual-FS paths excluded from the shim; env-leak auto-starts stopped with dead-env-path override warnings.
- **DB migrations idempotent** via `PRAGMA table_info` — no new silent swallows; 3 pre-existing `except-pass` handlers narrowed.
- **Knowledge-index durability** — FTS self-heal no longer silently swallows rebuild failures; index compaction reclaims FTS bloat from re-index churn; curated default `scan_dirs` never index `$HOME`.
- **Warp canon** — CR normalization + blank-line collapse for edge canonicalization; edge upstream timeout raised 120s → 300s; HIT replay framing fixed (byte-exact `Content-Length`, `X-ToolRecall-No-Cache` escape hatch).

## [0.8.19] — 2026-08-24

### Added
- **Context recall tier (`toolrecall recall`)** — new optional stack, default-off gated on `[recall].enabled`: `recall_cache` schema table, `recall store/get` CLI + daemon `recall_store`/`recall_get` commands, MCP `recall_store`/`recall_get` tools, `recall_stats` with per-sink accounting, and a reproducible content classifier. Purpose documented in README / `RECALL_TIER.md` / `CONFIG_REFERENCE` with TTL-behavior tests.
- **TTL expiry for recall entries** — recall cache entries support time-to-live expiry; `docs(recall)` clarifies purpose, TTL behavior + tests.
- **Agent-agnostic `.pth` shim** — venv discovery + opt-in `.pth` shim (`toolrecall shim`) now works across agents; CLI reference + agent-type mechanism matrix added (`--venv`/`--all`/`--status`/`--uninstall`).
- **Generalized healthcheck** — `toolrecall healthcheck` generalized; persistent shim disable/enable.
- **`make` bench/docker/validate targets** — `make` gains bench/docker/validate targets; uv dev-deps + mypy gating fixed.
- **Cross-platform setup** — relative DB-path robustness + cross-platform setup hardening.

### Fixed
- **Shim no longer intercepts `subprocess.run`/`subprocess.Popen` (Option B)** — the shim now patches only `builtins.open` for read-only `r`/`rt` access (keyed on path + mtime + size); terminal output runs natively in the agent's process, never transparently cached at the shim layer. `cached_shell_exec`/`cached_terminal` remain as explicit daemon-side calls (gated by `SecurityGate.check_terminal`). Regression tests: `tests/test_shim.py::TestOptionBNoSubprocess`.
- **Shim serves cache hits as real files + size-aware invalidation** — `fix(shim)`.
- **Socket divergence fixed** — shim + transport layer.

### Changed
- **CodeReview/security** — security scan (shell=True/eval/exec, `/etc`/`/dev` allowlist), doc/architecture audit, pre-commit hygiene: all clean.
- **MCP multiplexer docs** — removed orphaned `end` in mermaid diagram, defined `dedup` correctly; ARCHITECTURE table row fixed; LiteLLM standalone hook added to adapter docs.

## [0.8.18] — 2026-08-13

### Security
- **`cached_shell_exec` now gated by `SecurityGate.check_terminal`** — the daemon's `cached_shell_exec` dispatch previously executed commands with **no** terminal allowlist check (unlike `cached_terminal`), so a client could run shell commands even with `allow_terminal=false` or outside `allowed_terminal_commands`. It now routes through `_handle_shell_exec`, which strips agent wrappers and gates the inner command identically to `_handle_terminal`. Regression tests: `tests/test_shell_exec_gate.py`.
- **Shipped `config.toml` defaults hardened** — removed broad `allowed_paths` entries `/etc` and `/dev` (now `["~"]` only) and set `allow_terminal = false` (opt-in). Also fixed a pre-existing TOML section-placement bug so `allow_terminal`, `allow_invalidate`, `emit_context_hints`, and `allowed_terminal_commands` actually parse under `[mcp]` where the code reads them.

### Added
- **`toolrecall.adapters.litellm`** — LiteLLM Gateway Hook: stubs byte-identical duplicate large text blocks per request (keep-first, `protected_tail=2`, fails-open). Measured on **10 real SWE-bench Lite instances × 8 accumulated turns (80 requests/arm, DeepSeek V4 Flash via OpenRouter, billing-verified)**: **32.3% fewer prompt tokens** (417,256 → 282,688) and **30.0% lower billed cost** ($0.0191 → $0.0134), with no prefix-cache damage (effective $/M $0.0474 vs $0.0459). Savings are a curve that grows with session length (0% turns 1–3, ~50% by turn 8).

### Changed
- **README token-savings wording corrected** — removed the synthetic harness's "73–91%" and "~97%" request-token figures (those came from a codegen loop, not real tasks). The only billing-verified figure stated is the LiteLLM Gateway Hook's **32.3%/30%** from real SWE-bench Lite. File / Terminal Cache row now describes bounded context growth qualitatively without an unverified percentage.

### Fixed
- **TCP transport no longer binds to all interfaces** — `bind_socket` now coerces any wildcard host (`''`, `0.0.0.0`, `::`) to loopback `127.0.0.1` before binding, so a `tcp://0.0.0.0:port` or `tcp://:port` path can never expose the IPC socket to the network (CodeQL `py/bind-socket-all-network-interfaces`). New `_safe_bind_host()` helper; regression tests in `tests/test_transport.py`.
- **Daemon single-instance lock** — `run_daemon` now acquires an atomic `flock` guard keyed on the socket path before binding. Previously `bind_socket` unconditionally unlinked/rebound the UDS, so repeated `toolrecall daemon` calls could stack orphaned instances (all listening on fd 6) — the leaked-daemon bug seen in the field. flock serializes racing starts (second one exits with "already running"), is auto-released on process death (no stale-lock trap), and is per-socket so tests with temp sockets keep independent locks. Regression tests: `tests/test_daemon_pid_guard.py::TestDaemonSingleInstanceLock`.
- **Test isolation / skip guards** — `test_e2e_adk_adapter.py` and `test_e2e_langchain_adapter.py` now `pytest.importorskip` their optional deps (google-adk, langchain) instead of failing when not installed; `test_adapters.py` skips the langchain-dependent test the same way; `test_shim.py` lambdas re-accept the `source='shim'` kwarg `_shim_open` passes (regression from 78ad6c17); `test_context_tracker.py`'s `_check_daemon` fixture now skips on the `{"error": "daemon_unavailable"}` dict that `send()` returns when no daemon is up (previously treated the error dict as a live response).
- **`_CachedPopen` context-manager support** — the shim's cached-Popen wrapper now implements `__enter__`/`__exit__`. `subprocess.run()` internally uses `with Popen(...) as process:`, so when the shim routed a cached command through `_CachedPopen` it crashed with `'_CachedPopen' object does not support the context manager protocol`. This only surfaced when a daemon was running (shim active); with no daemon it fell back and passed, making it look flaky. Regression tests: `tests/test_e2e_shim.py`.
- **`test_client.py` env restore** — `TestClientFallbackDirect.tearDown` now restores `TOOLRECALL_MCP_ALLOWED_PATHS` / `TOOLRECALL_SCAN_DIRS`. A test set the allowlist env var but never restored it, leaking a stale allowlist that pointed every later `E2EDaemon` child at a dead tmpdir (they rejected their own fresh temp dirs with `Path not allowed: access denied`) — the cause of the order-dependent `test_e2e_cache_socket` failures in a full run.

## [0.8.17] — 2026-07-27

### Added
- **`docs/AGENTS.md`** — agent instructions for MCP context tracker integration pattern (checkpoint → read → dirty → drop → repeat). 7.4× endurance documented with stale-file awareness.
- **`toolrecall/path_utils.py`** — shared path allowlist validation extracted from daemon + client. Single source for `check_path_allowed()`.
- **`--multiplexer-only` flag** — `toolrecall mcp --multiplexer-only` exposes only `mcp_call`/`mcp_list_servers` for agents where file caching costs more than it saves (Claude Code, Cursor).
- **`emit_context_hints` config option** — `[mcp] emit_context_hints = true` controls whether 🧹 drop-clean hints are appended after tool calls. Automatically disabled in multiplexer-only mode. Default: `true` for stateless agents.
- **`_maybe_stub_terminal` dedup** — repeated identical terminal output (git status, test runs, ls) replaced with a content-hash stub, matching the existing `_maybe_stub` pattern for file reads.
- **`StartLimitInterval` / `StartLimitBurst`** in systemd unit — stale-socket takeover retries without failing.
- **Claude Code setup prompt** — `toolrecall setup` now detects Claude Code and offers multiplexer-only install (avoids the tested 2.4× cost increase).
- **Terminal output dedup** — `_session_terminal` hash maps command string → sha256 output. Same command in same session gets a stub instead of full content.

### Changed
- **MCP tool surface reduced** — 18 → 17 tools. Context-tracker tools (context_set_checkpoint, context_get_dirty, context_get_stats, context_get_hint, context_get_stale) always visible. Original tool count adjusted from 14 to 13 (native-named aliases removed).
- **Compaction cap re-armed** — `_maybe_stub` now enforces maximum consecutive stubs before re-sending full content, preventing Claude Code's compaction blindness.
- **`tokens_saved` → `tokens_not_read_from_disk`** — metric renamed to accurately describe what it measures (disk I/O avoided = latency saved, not cost saved). `tokens_saved_adjusted` → `tokens_not_read_from_disk_adjusted`.
- **`context_tokens_saved` zeroed** when `emit_context_hints=false` — prevents reporting misleading "savings" in append-only harnesses that can't drop content.
- **Context hints gated** — `🧹 drop-clean` hints only emitted when `emit_context_hints=true`. Prevents unusable hints in append-only harnesses.
- **`configs/README.md` rewritten** — 135→30 lines, focused on non-Python agents, context tracker limitations documented.
- **`go-client/README.md`** — removed "pre-built install" section (no releases published; build from source instead).
- **AGENT_COMPATIBILITY.md restructured** — per-feature verdict table (forward proxy ✅, multiplex ✅, file cache ❌ 2.4×, context tracker ❌ inert). Claude Code section rewritten with real A/B test data.
- **README file cache qualification** — hero section now explicitly states file caching is for stateless agents. When-to-use table with "Works for" column.
- **BENCHMARK.md scope caveat** — 7.4× endurance figure explicitly qualified as Hermes-only; append-only harness caveat added.
- **Domain migration to toolrecall.dev complete** — URL migration applied across LICENSE, Dockerfile, pyproject.toml, README, configs, docs.

### Fixed
- **Claude Code token regression** — compaction cap re-arm + bypass hint in stub prevent unbounded stub accumulation.
- **Terminal dedup stub** — `_maybe_stub_terminal` for repeated command output within a session.
- **go-client/README** — removed non-existent pre-built install instructions.
- **docs audit fixes** — CONTEXT_TRACKER.md stale `tokens_saved` metric; AGENTS.md 7× → 7.4× rounding; ARCHITECTURE.md module listing missing `path_utils.py`.
- **Symlink escape fix** — `path_utils.py` now checks the original path (before `realpath`) against allowed dirs first, so `/etc/os-release → /usr/lib/os-release` and `/usr/lib/python3.11/EXTERNALLY-MANAGED` are no longer falsely blocked as escaping the allowlist.
- **Loopback proxy HTTPS → HTTP** — forwarding to `localhost:8569` used `HTTPSConnection`, which fails with `SSL WRONG_VERSION_NUMBER` since the daemon speaks plain HTTP. Both `_forward()` and `_forward_streaming()` now detect loopback hosts (localhost, 127.0.0.1, ::1) and use `HTTPConnection`.
- **DB corruption auto-recovery** — `cache.py` adds `_ensure_db_integrity()`, called from `_record()` every 10 min via `PRAGMA integrity_check`, and `_recover_database()` which dumps recoverable content via `sqlite3 .dump`, renames the corrupt DB to `.bak`, creates a fresh DB, and re-imports the dump. `api_cache_check` also triggers recovery on a `malformed` exception.

### Documentation
- `docs/AGENT_COMPATIBILITY.md` — Hermes description clarified: ToolRecall is built *for* Hermes, not part of official Hermes.
- `docs/AGENTS.md` — new agent context tracker integration guide
- `docs/AGENT_COMPATIBILITY.md` — rewritten with Claude Code A/B test data, feature verdict table, multiplexer-only recommendation
- `docs/BENCHMARK.md` — scope caveat: 7.4× is Hermes-only, not transferable
- `docs/CONFIG_REFERENCE.md` — `emit_context_hints` added to all three reference tables
- `docs/CONTEXT_TRACKER.md` — `tokens_saved` → `tokens_not_read_from_disk`
- `README.md` — file cache qualified for stateless agents; when-to-use "Works for" column added
- `configs/README.md` — full rewrite for non-Python agent audience
- `ARCHITECTURE.md` — `path_utils.py` added to module listing

---

## [0.8.16] — 2026-07-23

### Added
- **`tokens_saved_adjusted`** — new stats metric reporting net token savings after subtracting disk I/O overhead, giving a truthful picture of cache benefit vs cost.

### Fixed
- **Benchmark silent failures** — context tracker failures during benchmark runs now surface visibly instead of passing silently, preventing misleading "all green" results when the tracker is broken.

### Changed
- **Version alignment** — `__init__.py` bumped to match `pyproject.toml` (both now 0.8.16), fixing test collection error caused by version drift.

### Documentation
- **toolrecall.dev website link** — README now features a site badge in the hero section and lists the website as the primary documentation portal.
- **Hermes shim instructions** — `AGENT_COMPATIBILITY.md` documents the `uv tool install` alternative and manual shim fallback for Hermes users.
- **Critique-driven doc fixes** — dead/broken links repaired across README, ARCHITECTURE, and CLI.md; missing CLI reference entries restored; outdated CLI command names corrected.

---

## [0.8.15] — 2026-07-22

### Added
- **context_get_stale** — `cache.context_get_stale(path)` detects provably stale content by comparing mtime + size against the cached record. Returns `True`/`False` without pulling content from disk. Enables agent-level cache awareness without a full read.
- **Direct DeepSeek API support** — `bench/agent.py` now supports `provider=deepseek` with full 1M context window via `api.deepseek.com`. Default model: `deepseek-chat`.
- **Direct Gemini API support** — `bench/agent.py` now supports `provider=gemini` via Google's OpenAI-compatible endpoint. Default model: `gemini-2.5-flash`.
- **Per-run benchmark databases** — each benchmark run gets its own `.db` file under `bench-runs/<run_id>.db`, eliminating WAL corruption from concurrent writes to a shared `benchmark.db`.
- **Honest token accounting** — `get_stats()` now exposes `tokens_saved_cumulative` (raw DB accumulator) alongside `tokens_saved` (real cumulative savings). New metrics: `cached_content_tokens` (byte sum / 4 heuristic) for file_cache capacity, `unique_files` count.
- **Agent-tool source tagging** — `cached_read` requests tagged with `source: "agent_tool"`, enabling per-source tracking of context tokens saved.
- **`toolrecall/storage/README.md`** — documents the pluggable storage backend layer: architecture, backend table (sqlite/libsql/libsql-sync), the contract for adding a new backend.

### Benchmark Fixes & Improvements
- **Benchmark write simulation** — `bench/agent.py`'s toolrecall arm now calls `cached_write()` for files in `step.writes` after the LLM responds, so the context tracker sees real dirty state. Previously all files were always "clean" (never written through the daemon), causing all file content to be stripped every turn regardless of write metadata — making the bugfix workload behave identically to the read-only review workload.
- **`context_get_dirty()` returns checkpoint-scoped results** — no-argument branch (use current checkpoint) returned ALL dirty files since `reset()` instead of only those since the current checkpoint. Unified both branches into a single filtered path. Also fixed `target` computation that silently replaced checkpoint=0 (valid post-reset ID) with the current counter.
- **Benchmark marker formatting** — correct marker tags, DB path resolution, seed isolation across runs, schema alignment.
- **Context tokens_saved inflation** — distinguished shim reads from agent-tool reads so the counter doesn't double-count.
- **Critique-driven benchmark report fixes**:
  - **Dynamic column headers** — `analyze.py` no longer hardcodes `naive|prefix|toolrecall` columns; renders whatever arms are present, preventing cost values from appearing under wrong column headers.
  - **Wilcoxon paired test** — now pairs on `(workload_id, turn_index)` instead of `(run_id, turn_index)`. Run_ids differ across arms so the old pairing always returned an empty intersection (`n=0`).
  - **Claims table auto-populated** — C1 (growth rates), C2 (ratio widening), C3 (exhaustion comparison), C4 (probe recall) filled from computed data. C5 remains placeholder pending micro-benchmark fix.
  - **Honest positioning** — moved from buried text to headline: "ToolRecall doesn't save money — it enables work that naive/prefix cannot complete."
- **`cmd_stats` returns JSON always** — CLI no longer returns a formatted string when daemon is unreachable; consistent JSON response regardless of daemon state.
- **Remove go-client/tr binary from tracking** — 3.1MB unstripped binary no longer committed to repo; replaced with build-from-source instructions.
- **Mermaid participant declarations** — added `participant` lines to all `sequenceDiagram` blocks (GitHub Mermaid requires explicit declarations when `End` is a reserved keyword).
- **Stale benchmark artifacts removed** — `BENCHMARK_REPORT.md`, `benchmark_stats.txt` cleaned from repo root.

### Changed
- **docs/BENCHMARK.md fully rewritten** — old single-session case study replaced with three-arm controlled benchmark (naive vs prefix vs toolrecall). 6 runs, 239 turns, DeepSeek V4 Flash, seed=42 interleaved. Key finding: TR survives 140 turns vs naive's 17 (7.4× longer), sends 9.5× fewer tokens at turn-matched comparison. Version caveat added: generated with v0.8.14 (review workload only — write-simulation fix in v0.8.15 does not affect read-only results).
- **Benchmark provider consolidation** — `bench/run_arm.py` provider choices expanded to `openrouter`, `anthropic`, `gemini`, `deepseek`. Default switched to `openai/gpt-4o-mini` (was `deepseek/deepseek-v4-flash`).
- **Per-run DB directory** — `bench/analyze.py`, `turnlog.py`, `interleave.py` all migrated to per-run DBs under `~/.toolrecall/bench-runs/`.
- **Workload file validation** — `tests/benchmark_workload.py` now fails fast with clear error if any source file is missing. Reduced file set: removed `docs.py`, `mcp_server.py`, `BOTTLENECK_SOLVED.md`.
- **ARCHITECTURE.md restructured** — merged architecture diagrams, added design principles section, full README restructuring. 3 plain-text sequence diagrams converted to mermaid (`sequenceDiagram` block).

### Fixed
- **Daemon forward proxy silent failure** — `except Exception: pass` in `DaemonServer.start()` now prints a visible warning when proxy fails to start (port in use, import error).

### Removed
- `tests/benchmark_mcp.py` — obsolete MCP benchmark (superseded by per-run system)
- `tests/benchmark_on2.py` — obsolete O(N²) benchmark (replaced by three-arm)
- `BENCHMARK_REPORT.md`, `benchmark_stats.txt` — stale auto-generated artifacts
- `go-client/tr` — 3.1MB unstripped binary (build instructions replace it)

### Documentation
- `docs/BENCHMARK.md` — complete rewrite with three-arm controlled benchmark data + honest positioning + version caveat
- `docs/ARCHITECTURE.md` — merged diagrams, mermaid conversion, design principles, README restructure
- `docs/README.md` — removed Turso mention from hero section
- `toolrecall/storage/README.md` — pluggable storage backend layer documentation

---

## [0.8.14] — 2026-07-19

### Added
- **MCP bridge mcp_cache tracking** — bridge tags all UDS tool calls (`read_file`, `write_file`, `patch`, `terminal`) with `mcp_origin=True`. Daemon records `mcp_cache` hit/miss stats alongside primary `file_cache`/`terminal_cache` stats. `toolrecall stats` and healthcheck output now show non-zero `mcp_hits`.
- **Forward proxy auth-based routing** — detects upstream provider from API key prefix in the `Authorization` header. `Bearer sk-or-*` → `openrouter.ai`, `Bearer sk-ant-*` → `api.anthropic.com`, `Bearer xai-*` → `api.x.ai`. All three override path-based routing for any path.
- **OpenRouter path rewrite** — proxy rewrites `/v1/...` → `/api/v1/...` when routing to `openrouter.ai` (OpenRouter's API lives at `/api/v1`, not `/v1`).
- **Content-Length on proxy responses** — `resp.read()` handles upstream chunked encoding, but the response was sent without `Content-Length` and with `Connection: keep-alive`. Clients hung forever waiting for EOF. Now every non-streaming response includes `Content-Length`.
- **Agent-agnostic env vars** — `OPENAI_BASE_URL=http://localhost:8569/v1` and `ANTHROPIC_BASE_URL=http://localhost:8569` added to `~/.profile` and `~/.bashrc`. Any agent reading these routes through the proxy automatically.
- **Hermes config integration** — `model.base_url: http://localhost:8569/v1` set in Hermes config. New Hermes sessions route through the proxy by default.

### Changed
- `toolrecall/proxy.py`: header-based tiebreaker replaced with general auth-based routing (key prefix detection). Old Anthropic-only check (`x-api-key`, `anthropic-version`) kept as fallback.

### Fixed
- **Daemon forward proxy silent failure** — when the forward proxy failed to start (port in use, import error), the `except Exception: pass` in `DaemonServer.start()` swallowed all errors silently. Now prints a visible warning with the error message so operators know why port :8569 isn't listening.
- **Proxy 401 on OpenRouter requests** — path routing sent all `/v1/chat/completions` to `api.openai.com`. OpenRouter keys now correctly route to `openrouter.ai`.
- **Proxy 404 on OpenRouter requests** — path `/v1/chat/completions` forwarded as-is, but OpenRouter expects `/api/v1/chat/completions`.
- **Proxy timeout on all requests** — responses lacked `Content-Length`, causing HTTP/1.0 clients (Python `http.client`, some SDKs) to hang indefinitely.
- **Proxy STREAM logging** — prompt token estimates and body SHA-256 hash on streamed responses, so proxy logs and CSV are useful for SSE/non-parseable responses.

### Documentation
- `docs/FORWARD_PROXY.md` — fully rewritten with auth routing table, path rewrite table, agent-agnostic setup, provider list with routing method.

---

## [0.8.13] — 2026-07-16

### Added
- **Storage backend refactor** — backend code extracted from `_db.py` to `toolrecall/storage/` package. `sqlite.py` (stdlib, default) and `libsql.py` (optional extra) behind an `open_backend(cfg)` factory. The daemon and cache modules contain zero backend-specific imports.
- **`tr turso` subcommand** — `init`, `enable`, `disable`, `status` for Turso Cloud setup via the Platform REST API (no Turso CLI binary required). Sync stays off by default (`sync_enabled = false`). Tokens default to expiring (30d). Config files written with 0600 perms.
- **daemon sync worker** — background thread calls `db_sync()` on the shared singleton connection, with exponential backoff on failure. Never opens a separate file handle.
- **Documentation:**
  - `docs/ARCHITECTURE.md` — new §5b with storage-backend-layer mermaid diagram + design-decisions table
  - `docs/LIBSQL_COMPARISON.md` — backend comparison, selection flow, security section on what sync uploads
  - `docs/ARCHITECTURE_DIAGRAM.md` — cache storage label updated
  - `SECURITY.md` — §6.3 updated: "Never by default" with Turso caveat
  - `docs/CONFIG_REFERENCE.md` — all [storage] keys documented

### Changed
- **`_db.py`** — slimmed from ~600 to 353 lines. Singleton/RLock/blocklist stays; backend code delegates to `toolrecall.storage` with backward-compat re-exports.
- **`daemon.py`** — sync worker uses `storage.sync_configured()` instead of three inline backend-specific conditions.
- **`cache.py`** — `get_stats()` delegates to `storage.stats_info()`.
- **`pyproject.toml`** — `libsql` extra pinned `libsql-experimental>=0.0.55,<0.1`.
- **config.toml** — full security warning restored in ASCII.

### Changed
- **README repositioning** — from speed-first to determinism-first. Problem statement leads with MCP sprawl, unrepeatable runs, API costs, no sandboxing. Feature priority table ranked by defensible value (MCP Multiplexer #1, Replay #2, Proxy #3, Security Gate #4, Caching #5-6). Quickstart now leads with MCP Bridge (was buried). Replay Mode promoted to its own section with CI example.
- **`DEFAULT_CACHEABLE` trimmed** — removed `ls`, `cat`, `head`, `tail`, `wc`, `grep`, `rg`, `find`, `fd`, `git status`, `git diff`, `git log`, `ps`, `du`, `df`, `date`, `cal`, `which`, `python3 --version`, `node --version`, `pip list`. Only 8 static commands remain: `hostname`, `whoami`, `pwd`, `uname -a`, `uptime`, `free -h`, `df -h /`, `crontab -l`. Matches documented README contract.
- **`cached_terminal` ttl=0 bypass** — ported from `cached_mcp_check` logic. `ttl=0` now skips cache lookup and storage entirely.
- **Cognitive scan scoped to MCP args only** — removed from `_handle_write` and `_handle_patch` handlers. File content scanning was scope creep; the scan was designed for MCP tool arguments per SECURITY.md.
- **Version bump** — 0.8.12 → 0.8.13.
- **Benchmark provenance** — labeled with actual version it ran on (v0.8.8+), not v0.8.12. README benchmark section now includes caveat that numbers were measured with original `DEFAULT_CACHEABLE`.
- **Proxy threading** — replaced single-threaded `HTTPServer` with `ThreadedHTTPServer` (ThreadingMixIn). One streaming request no longer blocks all other proxy traffic.
- **`cmd_serve`** — now checks if daemon is running before binding. Prints message and returns early when daemon manages the proxy, preventing EADDRINUSE.
- **AGENT_COMPATIBILITY.md** — rewritten with decision-table framing (agent per row, integration layer per column). Claude Code section updated: no longer warns about stale-state risk from file caching (dynamic commands are un-cached, writes fail-closed). Recommends forward proxy + multiplex-only.
- **`ctx_dropped_tokens`** — `get_stats()` now returns only confirmed cumulative total from `get_dirty()` calls, not inflated by pending tokens. Double-counting regression fixed.

### Fixed
- **Daemon shutdown zombie** — `os.kill(os.getpid(), SIGTERM)` replaces `sys.exit(0)` in daemon thread. `sys.exit()` in a non-main thread only kills the thread, leaving the process as an orphan.
- **Client write/patch fallback** — `cached_write` and `cached_patch` now fail closed when daemon is unavailable (consistent with `cached_terminal`). Previously bypassed the path allowlist.
- **`normalize_json`/`normalize_tool_args`/`normalize_command` lazy import** — replaced `locals()[name]` (raises `KeyError`) with explicit `_alias_map` dict (raises `AttributeError` as expected). Added `invalidate_file` and `refresh_file` to `__all__`.
- **`docs_get_page` argument swap** — daemon.py called `_docs_get_page(source, path)` but `docs.py` defines `(path, source)`. Fixed all call sites + client.py signature.
- **`docs_get_page` literal `\\\\n` bug** — exact-match branch used `\\\\n` (escaped backslash-n) instead of actual newlines.
- **Proxy Content-Encoding** — `Accept-Encoding` stripped from outgoing requests; `Content-Encoding` stripped from stored headers. Prevents gzipped responses being stored as corrupted UTF-8.
- **Proxy routing specificity** — `/v1beta` (Google) checked before `/v1`; `/v1/messages` (Anthropic) checked before `/v1/chat/completions` (OpenAI). Ordered tuple list replaces unordered dict iteration.

### Security
- **Fail-closed write/patch** — client refuses write operations when daemon is unreachable, enforcing the daemon's path allowlist as single source of truth.
- **Daemon shutdown** — `os.kill(SIGTERM)` triggers the registered signal handler which does proper cleanup (multiplexer, socket, PID file) before exiting.

### Documentation
- README: proxy disclaimer — X-Target-Host header needed for DeepSeek, xAI, Mistral, Groq, Together, OpenRouter (path routing can't distinguish OpenAI-compatible providers).
- README: scrubbed strategy-doc voice — removed "strategic error", "(the wedge feature)", "Competition" column (→ "When you need it"), "Three docs sections confirm this behavior".
- README: removed phantom `caching = false` claim (config key doesn't exist).
- README: `"1 tick instead of 4"` restored alongside `"warm daemon"` framing.
- README: fabricated cost numbers ($4.20 → $0.31) removed.
- README: shim marked experimental, moved to Layer 3 under Agent Integration.
- Benchmarks now caveated with original DEFAULT_CACHEABLE scope.
- `docs/BENCHMARK.md` version label corrected to v0.8.8+.
- Various docs: version bumps (v0.8.10 → v0.8.12), CONTEXT_TRACKER.md mermaid cleanup, removed 'Files to Create/Modify' planning sections.

---

## [0.8.12] — 2026-07-15

### Added
- **ctx_dropped_tokens metric** — Context Tracker now estimates tokens dropped from LLM context. When `get_dirty()` or `get_hint()` returns clean files, their size is estimated (file bytes / 4) and accumulated. Exposed in `toolrecall daemon --status`, ping response, and `context_get_stats`.
- **3 new tests** for `ctx_dropped_tokens` (tracking, accumulation, reset).
- **Healthcheck reports ctx_dropped** — hourly healthcheck output now includes `ctx_dropped=N` showing estimated tokens the agent saved by dropping clean files.

### Changed
- `context_tracker.py`: `get_stats()` no longer calls `get_dirty()` internally to avoid double-counting `ctx_dropped_tokens`.

---

## [0.8.11] — 2026-07-14

### Added
- **Auto-checkpoint on daemon start** — daemon calls `set_checkpoint(name="daemon_start")` at boot, so context tracker starts with checkpoint=1 instead of 0. Dirty/clean tracking is meaningful from the first tool call.
- **Context tracker stats in ping response** — `toolrecall daemon --status` and `{"cmd": "ping"}` now include `context_tracker: {checkpoint, dirty, clean, total_read}` for live monitoring.
- **7 new integration tests** for context tracker daemon integration (auto-checkpoint, read tracking, write tracking, ping stats, hint endpoint, status output).

### Fixed
- **Pipx editable install** — symlinked pipx venv `toolrecall` package to source, so daemon picks up code changes immediately without manual `cp`.
- **Pytest crash** — downgraded from 9.1.0 to 8.0.0 (capture plugin crash in this environment).
- **Context tracker tests** — test suite now handles shared daemon state correctly (path-based assertions instead of count-based).

### Documentation
- `docs/CLI.md` — `--remove` → `--uninstall` (matches actual CLI).
- `docs/HERMES_TRANSPARENT_CACHE.md` — `--remove` → `--uninstall` (2 occurrences).
- `docs/ARCHITECTURE.md` — `93.8% O(n)² reduction` → `~90% reduction`.
- `docs/APPENDIX.md` — `76 KB` → `~132 KB install`; `v0.6.0 roadmap` → `v0.8.10 roadmap delivered` with 7 items.
- `docs/TESTING.md` — `~330 tests (v0.7.5)` → `550+ tests across 38 files (v0.8.10)`.
- `tests/README.md` — `~150+ tests across 30 files` → `550+ tests across 38 files (v0.8.10)`.
- `docs/BENCHMARK.md` — `v0.3.0` → `v0.8.8+`.
- `docs/ARCHITECTURE_DIAGRAM.md` — `v0.7.0` → `v0.8.10`.
- `docs/AGENT_COMPATIBILITY.md` — Hermes row notes Context Tracker auto-hint.
- `README.md` — `default_ttl` under `[mcp]` → `terminal_default_ttl` under `[cache]` matching actual config structure.
- `CHANGELOG.md` — previous entry `138+` → `550+`.

---

## [0.8.10] — 2026-07-14

### Added
- **Context Tracker auto-hint** — daemon injects `_agent_hint` in `context_get_dirty` response with clean/dirty file lists. New `context_get_hint` daemon command for lightweight hint-only queries.
- **MCP bridge auto-trigger** — after every non-context tool call, the bridge calls `context_get_hint` and appends the hint to the tool response. Agents get context awareness on every turn without explicit tracker calls.
- `_format_context_hint()` — shared helper in daemon for emoji-coded hint generation.

### Documentation
- `docs/CONTEXT_TRACKER.md` — updated to document auto-hint, context_get_hint endpoint, and MCP bridge auto-trigger behavior.
- `README.md` — Context Tracker feature row updated to mention auto-hint.

---

## [0.8.9] — 2026-07-13

### Added
- **Round 2: MCP Context Tracker tools** — `context_set_checkpoint`, `context_get_dirty`, `context_get_stats`, `context_reset` exposed as MCP tools for any MCP-capable agent.
- **Round 4: Forward proxy streaming support** — detects `"stream": true` in request bodies via regex, bypasses cache, relays upstream response chunk by chunk (SSE passthrough). No buffering, no caching of streaming responses.
- `universal_newlines=True` alias for `text=True` in shim routing (old Python convention).
- Configurable upstream timeout via `TOOLRECALL_FORWARD_TIMEOUT` (default 30s) and `TOOLRECALL_FORWARD_STREAM_TIMEOUT` (default 300s) env vars.

### Fixed
- **Bug 2 (shim):** `_is_safe_string_command` was inverted — rejected `capture_output=True` (the most common agent pattern), so terminal caching never engaged. Now **requires** `capture_output=True` (or `stdout=PIPE`) AND `text=True`/`universal_newlines=True`. Rejects `cwd`/`env`/`input`/`check`. Calls without capture fall through to original `subprocess.run`.
- **Bug 1 (shim):** `_shim_open` improperly handled `OSError` re-raise — now correctly re-raises after path detection.
- **Bug 3 (shim):** `_shim_run` only returned stdout, not stderr — now includes both in `CompletedProcess`.
- **Bug 4 (shim):** `apply()` was using substring `in` check for pytest detection — now uses `os.path.basename()` to avoid false positives on scripts with "test" in their path.
- **Bug 5 (shim):** `Popen` was patched with a no-op wrapper — removed entirely.
- **Bug 6 (shim):** `tr` binary initialization could fail silently — now handled.
- **`capture_output` guard (v0.8.8 regression):** inverted logic — now correctly routes **only** when `capture_output=True` or `stdout=PIPE`, not when it's absent.
- **Stream detection (v0.8.8):** byte-literal `b'stream': true` missed compact JSON (`{"stream":true}`) — replaced with `rb'"stream"\s*:\s*true'` regex catching all whitespace variations.
- **Replay docstring:** falsely claimed "daemon checks Replay mode" — corrected to "planned integration".
- **CONTEXT_TRACKER.md:** "Three MCP Tools" heading listed 4 tools — fixed to "Four MCP Tools".

### Changed
- **O(n²) breakdown docs:** every-5-turns drop model replaced with **every-turn drop** model. Context oscillates between dirty-only (~15K) and full-turn (~65K). Reduction figure updated from 93.8% → ~90% (more accurate for per-turn semantics).
- **README install size:** updated from 76 KB → ~132 KB (package grew with more modules, adapters, docs).
- **CONTEXT_TRACKER.md:** Agent pattern section updated to show end-of-turn cleanup cycle.

### Documentation
- `docs/CONTEXT_TRACKER.md` — heading, O(n²) math, agent pattern, comparison table all updated.
- `toolrecall/replay.py` — docstring corrected to reflect planned (not wired) daemon integration.
- `toolrecall/adapters/herdr.py` — context tracker listing now accurate (tools are live).
- `explainer.html` — SVG chart green path changed to oscillation pattern; label `~268K flat · −93.3%` → `~65K bounded · −90%`.
- `index.html` — FAQ Q4 test count updated to 550+.

---

## [0.8.8] — 2026-07-10

- Initial public release on PyPI.

---

## v0.8.7 (2026-07-12)

- **Fix:** Shim exclude prefixes now configurable via `[shim].exclude_prefixes` in `toolrecall.toml` or `TOOLRECALL_SHIM_EXCLUDE_PREFIXES` env var. Defaults skip `/tmp/hermes-cwd-*` and `/tmp/hermes-snap-*` (Hermes terminal infra files). Empty list = bypass nothing.
- **Fix:** `context_tokens_saved` column added to `cache_stats` — tracks only cache hits from agent-tool reads (`source="agent_tool"`), not from internal infrastructure reads. Separates actual LLM-context savings from general disk-read avoidance (`tokens_saved`).
- **Fix:** `client.cached_read()` sends `source="agent_tool"` to daemon so agent file reads count toward context token savings.
- **Docs:** `HERMES_TRANSPARENT_CACHE.md` — added risk section on infrastructure file noise with config examples, plus new section on visibility-into-agent-behavior side effect.
- **Docs:** `CONFIG_REFERENCE.md` — added `TOOLRECALL_SHIM_EXCLUDE_PREFIXES` to env var table.

## v0.8.6 (2026-07-09)

- **Feature:** Cache key normalizer — deterministic JSON sorting, whitespace stripping, noise key removal (timestamps, session IDs). Opt-in via `[norm].enabled = true` or `TOOLRECALL_NORM_ENABLED=true`.
- **Feature:** Replay mode — record and replay agent tool calls for deterministic, offline, zero-cost CI testing. `toolrecall replay record <name>` / `toolrecall replay replay <name>`. Scenarios export as portable JSON.
- **Feature:** Framework adapters — Google ADK (`@cached_tool` decorator), LangChain (`ToolRecallCache` BaseCache + callback handler), herdr (integration guide via `tr` binary + MCP bridge). Thin wrappers around `toolrecall.client`, no new dependencies.
- **Feature:** Go client (`tr` binary) — cached file reads, terminal commands, and status from any language. Connects to the daemon over UDS.
- **Feature:** Forward proxy — cache LLM API responses by request body hash. Set SDK base URL to `http://localhost:8569`.
- **Feature:** Native-named MCP tools — `read_file`, `write_file`, `patch`, `terminal` as aliases for `cached_read`, `cached_write`, `cached_patch`, `cached_terminal`. Agents pick these naturally.
- **Fix:** `cached_write` and `cached_patch` now invalidate `_file_cache` after writing — prevents stale reads when the shim is active and mtime resolution doesn't change on fast writes.
- **Fix:** `_db.py` singleton now detects `TOOLRECALL_CACHE_DB` env var changes and reconnects — eliminates "no such table" warnings when tests switch DB paths.
- **Fix:** `test_mcp_bridge.py` — updated tool count assertions (10→14), tool name expectations, and replaced `importlib.reload` with `unittest.mock.patch` to prevent module state corruption.
- **Fix:** `test_regression_v078_v0711.py` — updated `TestMCPCacheFS` to use native tool names (`read_file`, `terminal`, `write_file`, `patch`).
- **Feature:** `__main__.py` — `python -m toolrecall` now works (used by `_handle_restart` fallback)
- **Feature:** `cached_run` / `cached_exec` docs added — documented alongside `cached_read`/`cached_terminal`
- **Fix:** Shim-cache double-counting — `_check_cache` no longer increments hit/miss stats twice on the same lookup
- **Fix:** Test isolation — UDS path collision, MCP Cache FS daemon startup restored, graceful skip for missing `toolrecall` binary
- **Fix:** `test_context_tracker` skips gracefully when `toolrecall` binary not on PATH
- **Fix:** CORS status in `docs/APPENDIX.md` updated to reflect fixed code
- **Clean:** Removed `go-client/` empty stub, `github-auth-permanent-fix.md`, `test_mcp_transparent_cache.py`
- **Clean:** Removed dead `mcp-legacy` reference from `mcp_bridge.py` docstring
- **Clean:** Removed dead VS Code extension step from uninstaller
- **Docs:** All stale references cleaned across 10+ doc files (hooks.py/store.py, tomli-w, VS Code, google-adk dead links, ARCHITECTURE_DIAGRAM formatting, APPENDIX, AGENT_COMPATIBILITY table, MCP_MULTIPLEXER typo, KNOWLEDGE_DB ASCII→Mermaid)
- **Docs:** pipx as primary install method throughout (README, SECURITY, CLI.md, docstrings, scripts)
- **Docs:** Removed user-specific reference from ARCHITECTURE.md
- **Scripts:** `setup.sh` formatting and output wording improved
- **Scripts:** `uninstall.py` docstring updated for install method clarity

## v0.8.5 (2026-07-07)

- **Removed:** `hermes_init.py` and `init_scripts` mechanism — Hermes Agent has no `init_scripts` config key, the script was never loaded. The OS-level `.pth` shim (`toolrecall/shim.py`) is the agent-agnostic mechanism for all Python-based agents.
- **Removed:** `patch_shim.py` / `toolrecall_patch.py` — dead `PYTHONSTARTUP` mechanism, `toolrecall_patch` module never existed in the installed package.
- **Removed:** Init script references from `toolrecall setup`, all docs, and uninstaller.
- **Fixed:** Live `~/.toolrecall/config.toml` now has `allow_terminal = true` with 27 read-only regex patterns — terminal cache was blocked because the config had `false` and no allowlist. (Source config was already updated in v0.8.4, but live config was never synced.)
- **Fixed:** Terminal regex patterns now correctly match bare commands (`cat`, `grep`, `find`, etc.) — `^cat\s` didn't match `cat` without args, changed to `^cat(\s+|$)`.
- **Fixed:** `setup.sh` now detects `pipx` (preferred for CLI tools), falls back to `pip`. Hermes section installs the `.pth` shim instead of writing `hermes_init.py`.
- **Fixed:** `scripts/uninstall.py` now checks `pipx list` before `pip show` — handles both install methods.

## v0.8.4 (2026-07-07)

- **Feature:** `toolrecall setup` auto-detects Hermes Agent, Claude Code, OpenCode/Crush — writes MCP config and instruction snippets automatically (Hermes uses the OS-level `.pth` shim, no per-agent config needed)
- **Feature:** Daemon duplicate-instance guard — `run_daemon()` pings the socket before starting, refuses if daemon already responds
- **Feature:** SQLite WAL retry — `_db()` retries once on `SQLITE_BUSY` with 100ms sleep
- **Feature:** 13 E2E tests with real daemon subprocess — lifecycle, cache ops, CLI, stress (10 concurrent, 5x rapid restart), isolated temp socket + DB
- **Docs:** `docs/AGENT_COMPATIBILITY.md` — per-agent value matrix with guidance
- **Docs:** Agent config files for Cline, OpenCode, Aider, Windsurf, Continue
- **Docs:** `tests/README.md` translated to English, full 30-file overview table
- **Docs:** `configs/README.md` rewritten with per-agent sections and 7-agent compatibility table
- **Docs:** All Claude Code references caveated across docs; shim claims scoped to Python agents only
- **Config:** `[tool.pytest.ini_options]` — e2e marker added to pyproject.toml
- **Chore:** `.gitignore` — .hermes, .ruff_cache, .pytest_cache, editor swp files

## v0.8.2 (2026-07-04)

- **Feature:** `toolrecall/toml_serializer.py` — zero-dependency TOML writer (replaces `tomli-w`)
- **Feature:** 42 unit tests for TOML serializer (round-trip verified via stdlib `tomllib`)
- **Refactor:** `config.py` `save_config()` now uses built-in serializer — no `tomli-w` dependency needed
- **Refactor:** `cli.py` `cmd_init()` — default allowed paths now include `/tmp` (in addition to `~/.toolrecall`)
- **Refactor:** `cli.py` `cmd_init()` — generated config now has `allow_terminal = true` by default
- **Fix:** `cli.py` `cmd_restart()` — handles systemd exit -15 (SIGTERM) gracefully with fallback to direct daemon start
- **Docs:** All Mermaid diagrams use plain theme (no `%%{init}` blocks) for GitHub dark mode compatibility
- **Docs:** `configs/README.md` translated from German to English
- **Chore:** `pyproject.toml` v0.8.2

## v0.8.1 (2026-07-01)

- **Feature:** `mcp_fetch.py` — built-in stdlib-only HTTP Fetch MCP server (zero deps, replaces `uvx mcp-server-fetch`)
- **Feature:** `TOOLRECALL_FETCH_MAX_BYTES` env var — configurable content size limit (default 500KB, 0 = no limit)
- **Feature:** MCP Server Registry (`toolrecall/mcp_registry.py`) — auto-resolve server names to commands, no `servers_config` needed
- **Feature:** `toolrecall mcp list` — CLI subcommand to list all registered servers with their source and command
- **Refactor:** `fetch` moved from external (uvx) to built-in server in registry
- **Refactor:** `config.py` — removed `_parse_agent_mcp_servers()` (-110 LOC), auto-resolution replaces Hermes config.yaml fallback
- **Config:** `config.toml` — `servers` default changed to `["time", "github", "sequential-thinking"]`
- **Docs:** MCP_MULTIPLEXER.md — Registry tables updated, fetch is now built-in, env var documented
- **Docs:** SECURITY.md — Fetch Layer OOM mitigation documented
- **Docs:** README.md — built-in/external tables updated, config comment fixed
- **Tests:** +50 new tests (registry, config resolve, fetch env var, PID guard) — 328 total, all passing

## v0.7.2 (2026-06-30)

- **Docs:** Full architecture diagram — system (flowchart) + sequence (read/write/cache) diagrams
- **Docs:** Transport Layer section — UDS vs TCP, framed JSON protocol, TOOLRECALL_TRANSPORT override
- **Docs:** Context Tracker section in architecture diagram + feature table in README
- **Docs:** Removed duplicate deployment section, clean split: Installation vs Deployment (Production)
- **Docs:** README CLI reference — added missing `stats`, `index-memory`, `shim` commands
- **Refactor:** Removed all dashboard/proxy_router/llama_server references from docs
- **Fix:** `start_services.sh` — stale PID cleanup, port check before `--status`

## v0.7.1 (2026-06-29)

- **Feature:** Context Tracker — checkpoint-based dirty-file tracking to break O(n²) context growth (docs/CONTEXT_TRACKER.md)
- **Daemon:** +4 new IPC commands: context_set_checkpoint, context_get_dirty, context_get_stats, context_reset
- **Client:** +4 Python API functions: context_set_checkpoint(), context_get_dirty(), context_get_stats(), context_reset()
- **Daemon:** cached_write/cached_patch auto-mark files as dirty; cached_read auto-marks as read
- **Benchmark:** 93.3% O(n²) reduction confirmed — 19 tests, 277 total (0 regressions)
- **Chore:** bump v0.7.0 → v0.7.1

## v0.7.0 (2026-06-22)

- **Refactor:** Remove all Hermes-specific code — fully agent-agnostic
- **Feature:** Transparent OS-level cache shim via `.pth` file (`toolrecall shim --install`)
- **Shim:** Auto-patches `builtins.open()` + `subprocess.run()` in every Python process
- **Shim:** Zero imports needed — `.pth` loads on interpreter startup
- **Shim:** Per-process disable via `TOOLRECALL_SHIM_DISABLE=1`
- **Config:** agent_home resolution chain: `AGENT_HOME` → `HERMES_HOME` → `~/.hermes`
- **Config:** `[hermes]` section removed, `[mcp_multiplex]` is the universal config
- **Config:** Skill dirs via `TOOLRECALL_SKILL_DIRS` env or `[paths].skill_dirs` config
- **Fix:** FTS5 auto-repair — `docs_search()` detects malformed index, transparently rebuilds, retries
- **Fix:** Multi-threaded DB guard — race condition on concurrent FTS5 index rebuilds
- **Docs:** ARCHITECTURE_DIAGRAM.md — Mermaid sequence diagram (read/write cache flow)
- **Docs:** Universal MCP config snippet works with any SDK (not just OPENAI_BASE_URL)
- **Docs:** OS-level shim documented across all architecture docs

## v0.6.1 (2026-06-19)

- **Cleanup:** removed `vscode-extension/`, `mcp_server.py`, `dataset.py`, `examples/` — legacy/experimental code never used in production
- **Docs:** restructured 27→12 files. Added APPENDIX.md, MCP_MULTIPLEXER.md. Deleted stale/duplicate docs
- **Docs:** Architecture disclaimer, fixed UDS path, fixed dead link (CTO_QUESTIONS→APPENDIX), fixed ASCII table in ARCHITECTURE.md
- **Docs:** ALL docstrings translated German→English (client.py, daemon.py)
- **Docs:** dead comment in cache.py fixed (`# ── 3. Cache miss ──` → `# 2. SQLite hit`)
- **README:** rewritten — agent-agnostic, "1 Tick Instead of 4" hero, required vs optional marked, integration table (Hermes, Claude Code, Cursor, Cline), nginx labeled optional
- **Fix:** XDG_RUNTIME_DIR vs real UID mismatch — `_default_socket_path()` validates against `os.getuid()`
- **Fix:** cache blocked — `allowed_paths` package default changed from `~/.toolrecall` to the operator's home directory
- **Fix:** `proxy.py` — `run_server()` now binds to passed `bind` arg, not hardcoded `127.0.0.1`
- **Fix:** `daemon.py` — hardcoded `v0.3.0` replaced with `from toolrecall import __version__`
- **Fix:** config.toml — `[REDACTED]` IPs replaced with `127.0.0.1`
- **Fix:** test helper `_patch_transport()` uses `set_socket_path()` instead of direct attribute patching
- **Chore:** `.gitignore` — added `vscode-extension/`
- **Tests:** 258 tests, all passing (was 275, after removing legacy code paths and their tests)

## v0.5.3 (2026-06-13)

- **Hermes:** transparent_cache=transparent now default in setup.sh
- **setup.sh:** detects Claude Code, Cursor, OpenCode, Cline — asks per-agent to write config snippets
- **OpenCode:** auto-updates opencode.json instructions
- **README:** explains why agents don't pick cached_read (training exposure, not bias/limitation)
- **README:** config snippets for all 5 supported agents
- **Docs:** docs/HERMES_TRANSPARENT_CACHE.md (DE/EN, risks, config)

## v0.5.2 (2026-06-11)

- **Security:** TOOLRECALL_ALLOW_SENSITIVE env override for _is_sensitive_path()
- **Security:** SECURITY.md — Interface Exposure & Default Transport Security
- **Cleanup:** vitest + happy-dom removed from experimental browser extension (CVE fix applied first)
- **Cleanup:** uv.lock untracked, hardcoded paths in tests/uninstallers replaced
- **Docs:** README flow diagram, elevator pitch, HOW_IT_WORKS.md, APPENDIX.md
- **Docs:** stale terminal-cache claims fixed across README and doc files

## v0.5.1 (2026-06-11)

- **Feature:** browser-extension + api-cache (experimental)
- **Cleanup:** unused imports removed across cache.py, daemon.py, client.py, proxy.py, docs.py
- **Publish:** v0.5.1 on PyPI

## v0.5.0 (2026-06-11)

- **VS Code Extension** — transparent file-read caching via ToolRecall
- **Windows Compatibility** — native TCP fallback, no WSL needed
- **Pluggable hardening** — SHA256 hash mode, shell fallback logging, env overrides
- **Daemon reliability** — fork-safe executor, silent crash fix, watchdog auto-healing, systemd service
- **CLI:** toolrecall init, toolrecall serve --help, TOOLRECALL_* env vars
- **Security:** 4 audit findings fixed (CORS, token leak, null-byte, lazy import)
- **Dead code removed:** cmd_gc(), index_hermes_memory()
- **176/176 tests passing**

## v0.4.9 (2026-06-10)

- Fix: 2 more _send → send (cached_patch, docs_get_page)

## v0.4.8 (2026-06-10)

- Fix: 7x _send → send rename, tokens_saved keyerror
- Fix: nginx is optional, README cleanup

## v0.4.7 (2026-06-10)

- **Zero deps:** pip install toolrecall adds nothing but toolrecall
- README rewrite, log banner fix, minimal allowed_paths

## v0.4.6 (2026-06-10)

- **Agent-agnostic defaults:** no Hermes paths in config.toml
- macOS ready, platform support table in README

## v0.4.5 (2026-06-10)

- GitHub MCP opt-in, tool_access_control default empty
- Request logging

## v0.4.4 — skipped (version bump)

## v0.4.3 (2026-06-09)

- Version bump (0.4.0 → 0.4.3), deprecation cleanup
- README URL fix, "What Is ToolRecall?" section added

## v0.4.2 (2026-06-09)

- Rename: Sandbox WAF → MCP Keyword Filter
- Fix doc exaggeration

## v0.4.1 (2026-06-09)

- Uninstaller, update script
- refresh_file + bypass_cache for cached_read

## v0.4.0 (2026-06-09)

- **Initial public release**
- MCP multiplexer, FTS5 knowledge base, zero-trust WAF
- Hermes init_script integration (separate mode)
- Daemon with SQLite + In-Memory LRU
- HTTP proxy (forward + bridge)
- Security audit: WAF, path canonicalization, sensitive file blocklist
- 155 tests
