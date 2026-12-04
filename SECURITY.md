# Security Architecture — Input Sanitation & Exploit Mitigation

ToolRecall is designed with **defense-in-depth** for Large Language Model (LLM) agents. Because autonomous agents operate on untrusted data (e.g., reading web pages or open-source repositories), they are highly vulnerable to **Prompt Injection**. 

ToolRecall assumes the LLM *will* be compromised. Its architecture ensures that a compromised agent cannot pivot from a prompt injection into a system compromise.

## 1. Input Sanitation & Exploit Mitigations

ToolRecall applies 5 layers of mathematical input sanitation to all data passing between the Agent and the Host OS:

### A. SQL Injection Prevention
All tool arguments and state-hashes are stored in the local SQLite database. 
- **Mitigation:** ToolRecall strictly utilizes parameterized queries (`?` placeholders) via the Python `sqlite3` library (e.g., `conn.execute("SELECT ... WHERE command_hash = ?", (cmd_hash,))`).
- **Result:** It is mathematically impossible for an agent to inject executable SQL commands, drop tables, or manipulate the cache logic via chat payloads.

### B. Directory Traversal (Default-Deny Path Allowlist + Sensitive File Blocklist)
A compromised agent might attempt to read sensitive host files outside its working directory using relative paths (e.g., `read_file("../../../etc/shadow")` or `~/.ssh/id_rsa`).

#### B1. Default-Deny Path Allowlist (Primary Control)
- ToolRecall uses a **default-deny** allowlist: when `mcp.allowed_paths` is empty, NO paths are readable.
- The user MUST explicitly add directories to `allowed_paths` in `config.toml`.
- **What the default actually is.** The rule above is what the gate enforces; what ends up in the list depends on how the config was made. With **no user config**, the packaged base applies: `allowed_paths = ["~"]` — your whole home directory (the sensitive-file blocklist still applies). `toolrecall init` / `toolrecall setup` write `["/tmp", "~/.toolrecall"]` (or the directories you enter) into *your* config, and a list in your config **replaces** the base. Set it to the directories your agent needs; set `[]` to refuse everything.
- Every file read is checked against the allowlist via `os.path.realpath()` canonicalization — the resolved absolute path must start with one of the allowed directory prefixes.
- **Consequences of adding a path:** Every file under that directory becomes accessible through ToolRecall's MCP layer. If the agent is prompt-injected, an attacker could read files under allowed paths. For best security, list only directories the agent needs to read.
- Setup: `toolrecall init` walks the user through an interactive security banner explaining these consequences before creating the config.

#### B2. Sensitive File Blocklist (Secondary Safety Net)
- Even within allowed paths, a built-in blocklist prevents access to known credential files: `.env`, `.ssh/` directories, `.pem`/`.key`/`.cert` files, `.gitconfig`, `.npmrc`, `.netrc`, cloud CLI configs (`.aws/`, `.azure/`, `.config/gcloud/`, `.config/gh/`), other agents' login files (`~/.claude/.credentials.json`, `~/.claude.json`, `~/.hermes/auth.json`, `~/.codex/auth.json`, `~/.gemini/oauth_creds.json`, `~/.copilot/config.json`, OpenCode `auth.json`), credential stores (`.git-credentials`, `.pgpass`, `.pypirc`, `.kube/config`, `.gnupg/`, `.password-store/`, keyrings, browser profiles), and shell/REPL history (`.bash_history`, `.zsh_history`, `.python_history`, …), and others.
- The blocklist is a **path-name regex check** — renaming a file bypasses it. It is a safety net, not a primary security control. Real protection comes from keeping the `allowed_paths` allowlist tightly scoped.
- Both mechanisms compose: the allowlist defines trust (what the agent *may* touch), the blocklist prevents accidental credential disclosure within trusted directories.
- **Design rationale:** The allowlist is the trust boundary (deny by default). The blocklist catches slips — a user who adds `~/` to `allowed_paths` still cannot have their `.env` or `.ssh` read through ToolRecall.

### C. Buffer Overflows & OOM (Out-of-Memory) Attacks
A malicious payload might attempt to crash the ToolRecall Daemon by streaming gigabytes of data into the context or asking the tool to read a 10GB log file, exhausting RAM.
| **Mitigation (IPC Layer):** The Unix Domain Socket daemon enforces a strict 4-byte header check. If the incoming JSON payload exceeds **1 Megabyte**, the connection is instantly severed (`Request too large`) before the string is decoded into memory.
| **Mitigation (File Layer):** The `cached_read` tool enforces a hard **5 Megabyte** limit using `os.stat()`. Files larger than 5MB are rejected to protect both the Daemon's RAM and the LLM's context window.
| **Mitigation (Fetch Layer):** The built-in `fetch` MCP server (`toolrecall.mcp_fetch`) enforces a configurable content size limit (default **500KB**). The user can override via `TOOLRECALL_FETCH_MAX_BYTES` env var (in bytes, set to `0` to disable). This prevents a single HTTP response from consuming all available RAM — the fetch server reads the response body in one chunk and truncates at the limit. The `fetch_url` tool also accepts a `max_bytes` parameter, which is capped at the configured hard limit.

### D. Shell Command Escapes (`shlex`)
If terminal execution is enabled (`allow_terminal = true`), an injected agent might attempt to concatenate destructive commands (e.g., `git status; rm -rf /`).
- **Mitigation:** ToolRecall parses caching-safe shell commands through Python's `shlex.split(posix=True)`. This ensures that concatenated malicious instructions are treated as literal string arguments to the primary command, rather than being evaluated by a sub-shell.

### E. Protocol Strictness
- **Mitigation:** ToolRecall does not accept raw text. All inputs over the multiplexer must be strictly formed JSON-RPC 2.0 payloads. Malformed escape sequences or corrupted payloads crash the `json.loads()` decoder instantly and are discarded.

### F. Outbound Fetch SSRF Protections (F14)
The built-in `fetch` MCP server (`toolrecall.mcp_fetch`) is reachable by any connected agent, so its outbound HTTP is constrained:
- **Destination validation:** `_validate_url` resolves the target host via `socket.getaddrinfo` and rejects non-public addresses — loopback, RFC 1918 private ranges, carrier-grade NAT (100.64/10), link-local (incl. the cloud metadata endpoint 169.254.169.254), reserved/multicast/unspecified, IPv6 unique-local, and IPv4-mapped IPv6 spellings. Numeric IP spellings (decimal/octal/hex) are covered because the *resolved* address is checked, not the hostname string.
- **No credentials in URLs** (userinfo would confuse host validation).
- **No redirects:** 3xx responses are surfaced to the caller instead of followed — a redirect target is never implicitly trusted. An agent can re-request the redirect target explicitly, which validates it like any other URL.
- **Residual risk (documented):** validation is resolve-then-request, so a DNS-rebinding window remains (TOCTOU between `getaddrinfo` and the connection). Closing it requires pinning the connection to the validated IP (custom HTTPS connection pool) — not implemented. Public-instance operators should run the fetch tool inside an egress-restricted network.

### G. Argument Scans on Multiplexed MCP Calls (Cognitive + AST)

Every tool call routed through the daemon's MCP multiplexer (`mcp_call`) has its arguments scanned **before** the cache lookup, so a cached result is subject to the same check. Both scans are text heuristics and are **on by default**; both walk nested dict/list arguments.

| Scan | Switch | Refuses |
|---|---|---|
| Cognitive | `[security] cognitive_check_enabled` | Prompt-injection phrasing in any string argument: "ignore previous instructions", "you are now / act as", credential fishing ("reveal your system prompt"), jailbreak tags (DAN, GODMODE), context-overflow phrasing, base64 / percent-encoded blobs, exfiltration-shaped URLs |
| AST | `[security] ast_check_enabled` | Any string argument of 10+ characters that parses as Python and contains an `exec` / `eval` / `compile` / `__import__` call, an `import` statement, or a function definition |

**What it costs.** Matching is on text, not intent, so legitimate calls are refused too: an issue or commit body that quotes "ignore previous instructions", a file-push tool whose `content` argument is a Python file containing a `def` or `import`, a base64 payload. There is **no per-tool exemption** today; the switches are global for multiplexed tools.

**What it does not catch.** The AST scan understands only Python: other languages, and text that is not valid Python, pass. The cognitive patterns are an English-language blocklist; paraphrase, other languages and encodings evade them (§5). They reduce accidents and the laziest injections. They are not a sandbox, and they do not apply to file reads (path allowlist, §1.B), terminal commands (terminal allowlist) or forward-proxy traffic.

---

## 2. MCP Keyword Access Control

The **MCP Keyword Access Control** (`tool_access_control`) is a **keyword-based access control on MCP tool names**, not an OS sandbox.

**What it is:** A string-substring filter on tool names passing through the MCP multiplexer.

**What it is NOT:**
- ❌ NOT Docker/gVisor process isolation
- ❌ NOT cgroups or namespace-based containment
- ❌ NOT a guarantee against all state-modifying operations

**How it works:**
- Enabled via `[security] tool_access_control = true` in `config.toml`.
- It intercepts every MCP tool call targeting any multiplexed server.
- If the tool name contains a substring from `dangerous_tool_keywords` (e.g. `write`, `delete`, `push`, `commit`), the call is dropped.
- Tools whose names do NOT contain any keyword (e.g. `post_to_slack`, `run_migration`, `execute_query`) pass through — even if they modify state.

**Limitations:**
1. **Substring match only** — `create_comment` is blocked (matches `create`), but `post_message` is not.
2. **Only MCP multiplexer** — direct `cached_terminal` calls bypass this entirely.
3. **Keyword list must be hand-maintained** — new tools need new keywords.
4. **No behavioral analysis** — a tool named `read_and_delete` could be blocked by `delete` but `safe_delete_all` also matches `delete`.
5. **English-only** — non-English tool names bypass the filter.

**Use case:** Safety net for exploratory sessions. For real OS-level sandboxing, combine with Docker, gVisor, or Firecracker.

---

## 3. Network & Secrets Isolation

### Air-Gapped API Keys
Standard agents load API keys into their environment variables, making them trivial to steal via a prompt-injected `echo $GITHUB_TOKEN`.
ToolRecall manages MCP servers internally as isolated subprocesses. The daemon authenticates with external APIs using `~/.toolrecall/.env`. **The LLM never sees the actual tokens**, preventing exfiltration.

**Second hop — servers.** By default every multiplexed server inherits the daemon's whole environment and every `.env` entry, so a third-party MCP server can read tokens meant for another. `[mcp_multiplex] scoped_env = true` gives each server a minimal environment plus only the secrets it names in `env_passthrough` (see [MCP Multiplexer](docs/MCP_MULTIPLEXER.md#which-server-gets-which-secrets)). It is opt-in because it can remove variables an existing server relied on.

### Unix Domain Sockets (IPC)
The Daemon does not open any TCP ports for its IPC layer. All daemon-to-bridge communication happens over Unix Domain Sockets (`/run/user/1000/toolrecall.sock`). This renders the daemon's IPC layer immune to Server-Side Request Forgery (SSRF) and remote port-scanning attacks.

*The forward proxy* (a separate component for HTTP API caching) listens on TCP `:8569` — this is intentional for SDK compatibility and is not part of the daemon's transport layer.

---

## 4. Trust Boundary

| Layer | Trusted | Untrusted |
|---|---|---|
| Daemon process | ✅ Runs on your machine, under your user | ❌ Not audited by third party |
| MCP subprocesses | ✅ Isolated stdio, no network exposure to daemon | ❌ Downstream MCP servers (GitHub API, etc.) |
| LLM agent | ❌ Assumed compromised (prompt injection) | — |
| SQLite cache DB | ✅ Local file, no remote access | ❌ Readable by any process under your user |
| Install path | `pipx install toolrecall` (or `pip install toolrecall`) — standard PyPI | `bash <(curl ...)` — NOT recommended, not advertised |

**Install security recommendation:** Use `pipx install toolrecall`. The repo no longer advertises curl-pipe install. The `scripts/setup.sh` script is intended for use after a `git clone` — verify the source before running it locally.

**Author trust:** The project is authored by Robin Schultka (whiskybeer) as a solo open-source project. There is no third-party security audit, no CVE history, and no formal verification. Apply standard open-source risk assessment before deploying in production.

**Auditability:** The entire codebase is MIT-licensed and readable. The daemon is covered by a ~2,500-test unit suite including cache logic, security gates, and injection vectors. The cognitive-scan and AST-validation test suites are standalone and reproducible (`tests/test_cognitive_scan.py`, `tests/test_ast_security.py`).

---

## 5. Known Limitations

| Claim/Feature | Honest Assessment |
|---|---|
| `allowed_paths` security | **Default-deny:** empty list = NO readable paths. The blocklist (.env, .ssh, .pem) applies even within allowed paths as a secondary safety net. The allowlist is the primary trust boundary — the blocklist catches slips. **Symlinks (F1):** realpath containment is always enforced. The additional Layer-B allowance (a path whose *lexical* location is inside an allowed directory is permitted even when its symlink target is not) is **opt-in** since the 2026-09 review: `[security] allow_symlink_escapes = true` (or `TOOLRECALL_ALLOW_SYMLINK_ESCAPES=1`). Default `false` — strict realpath-only containment on a stock install, the safe direction on Windows where junction attacks against Layer B are easiest. Opt in ONLY for distro/venv layouts that need it (e.g. `/etc/os-release`); with it on, a writer inside an allowed directory can publish a symlink to anywhere readable through the gate — the sensitive-file blocklist still applies within it. |
| Scope of the security gate | The path allowlist, terminal policy and blocklist bind **agents that reach files and commands through ToolRecall** (MCP bridge, client, HTTP bridge). They cannot stop a process that can run code itself: an agent with a shell or a Python interpreter can call `open()` or `subprocess` directly, and the in-process shim is a cache, not a boundary. For an untrusted agent, add OS-level isolation (separate user, container or sandbox). |
| `tool_access_control = true` | **Substring match on tool names** — not an OS sandbox. A tool named `post_message` passes through even if it modifies state. The keyword list (`write`, `delete`, `push`, etc.) is a best-effort allowlist. For real OS isolation, pair with Docker/gVisor. |
| Python shim (`toolrecall.shim`) | **Monkey-patches `builtins.open()` (read mode only)** for transparent caching; writes and other opens pass through and reset any stub state for the path. **`subprocess` is NOT patched** (removed in v0.8.19: routing commands through the daemon ran them in the wrong cwd/env). Only affects Python processes where the `.pth` is installed. **Blast radius:** once installed in a venv, every Python process using that interpreter gets `open()` patched — a wrong cache hit could silently hand stale bytes to unrelated programs. Don't install on multi-tenant machines or where unrelated Python services run. Node.js agents (Claude Code, Codex, Cursor) are unaffected. |
| Deterministic injection detection | **Regex + AST scan, not ML.** Covers ~86% of patterns in the labeled test corpus (70 injection, 50 legitimate). Remaining 14% are encoding-evasion variants, fabricated URLs, and zero-day patterns. The ONNX classifier (cold path fallback) is optional and unverified. |
| Outbound egress guard (`[security].egress_mode`) | **Opt-in high-precision regex scanner** (`off | warn | redact | block`, default `off`) covering anchored API keys (`sk-ant-...`, `sk-proj-...`, `sk-or-v1-...`), GitHub/Slack tokens, AWS access key IDs (`AKIA`/`ASIA`), and PEM private key headers (`toolrecall/egress.py`). Scans outbound POST bodies in the forward proxy and multiplexed MCP arguments (`daemon.py`) without logging or persisting secret values; configurable per-rule exemptions via `egress_allow_rules`. |
| Token reduction | **73-81% fewer input tokens** is measured on a specific workload (13-file project, 3-10x re-reads). At 3× re-read: 73% measured. At 10+ re-reads: ~81%. Real cost savings depend on provider prefix caching and context window management — see docs/BENCHMARK.md for realistic estimates. |
| Server-side prompt caching | **Requires same-temperature, same-model runs** across turns. Agent-imposed randomness (sampling params, multi-turn conversation drift) busts this. The daemon freezes OS output, but cannot control the LLM API's internal cache policy. |
| Micro-RAG | **Agent must actively drop and re-fetch cache entries.** ToolRecall provides the cache backend — it doesn't enforce eviction. The agent (or its system prompt) decides when to re-fetch. |

## 6. Data Storage & Lifecycle

ToolRecall stores cached data in a local SQLite database. This section describes what data is stored, how long it lives, who can access it, and how to control or delete it.

### 6.1 What Data Is Stored

| Cache Table | Content Stored | Source |
|-------------|---------------|--------|
| `file_cache` | Full file contents (text files read through `cached_read`) | Files on your local filesystem |
| `terminal_cache` | Command stdout + exit code | Shell commands run through `cached_terminal` |
| `mcp_cache` | MCP tool call responses (e.g. GitHub API, fetch results) | Multiplexed MCP server responses |
| `api_cache` | Full LLM API responses (prompt + completion) | Forward proxy intercepting LLM provider requests |
| `browser_cache` | Page content (HTML text) | Browser extension / page fetches |
| `access_log` | File path, hit/miss, timestamp, token count | Every cache access (daemon path only) |
| `cache_stats` | Cumulative hit/miss/tokens counters | Aggregated from `_record()` calls |

**No authentication credentials, API keys, or secrets are stored in the cache.** The sensitive-file blocklist (`_is_sensitive_path()`) prevents `.env`, `.ssh/*`, `credentials.json`, `.netrc`, `.pem`/`.key` files, and similar from being cached. See §1.B2 for the full list.

### 6.2 Data Retention

| Cache Type | Invalidation Strategy | Maximum Age |
|------------|----------------------|-------------|
| `file_cache` | mtime-based — invalidated when file modification time changes | Indefinite (until mtime changes or manual invalidation) |
| `terminal_cache` | TTL-based per command pattern | 5 min (unknown commands) to 1h (deterministic commands) |
| `mcp_cache` | TTL-based per server | 60s default (configurable) |
| `api_cache` | TTL-based | 300s (5 min) |
| `browser_cache` | Hash-based — re-cached when page DOM changes | Until next page load with different hash |
| `cache_stats` | Auto-reset by periodic GC | Reset after 24h of inactivity |
| `access_log` | Rolling window | Last 50000 entries (approx ~5 days, FIFO eviction) |

**Cache entries survive daemon restarts.** The SQLite database persists on disk until explicitly invalidated. See §6.4 for invalidation commands.

### 6.3 Where Data Lives

- **Database file:** `~/.toolrecall/cache.db` (or `$XDG_RUNTIME_DIR/toolrecall.db`)
- **Permissions:** `600` (owner read/write only)
- **Encryption at rest:** No. The SQLite database is unencrypted. Any process running under your user account can read it directly (`sqlite3 ~/.toolrecall/cache.db`).
- **Network transmission:** Never by default. When the storage backend is set to libSQL with sync enabled (opt-in), cache contents are replicated to Turso Cloud. See [LIBSQL_COMPARISON.md](docs/LIBSQL_COMPARISON.md) for the security implications.
- **Cloud / third-party access:** None by default. Turso syncing (when explicitly enabled) sends the full cache to Turso Cloud. No telemetry, no analytics, no crash reporting.

### 6.4 User Control

| Action | Command |
|--------|---------|
| View cache status | `toolrecall status` |
| Invalidate all caches | `toolrecall invalidate` |
| Invalidate a single file | MCP tool `cache_refresh_file` (or `toolrecall.client.refresh_file(path)`; `Enter` on a stale file in `toolrecall top`) |
| Reset statistics | `toolrecall reset-stats` |
| Disable caching entirely | Remove `mcp` entry from agent's MCP config, or set `TOOLRECALL_SHIM_DISABLE=1` |
| Delete cached data permanently | `rm ~/.toolrecall/cache.db` (daemon must be stopped first) |
| Exclude a directory | Keep it out of `allowed_paths` in `~/.config/toolrecall/toolrecall.toml` |

### 6.5 Uninstall Cleanup

Uninstalling ToolRecall (`pip uninstall toolrecall` or `pipx uninstall toolrecall`) does **not** delete the cache database, config, or logs. To fully remove all traces:

```bash
toolrecall daemon stop
rm -rf ~/.toolrecall           # cache.db, config.toml, logs
rm -f /run/user/$(id -u)/toolrecall.sock  # UDS socket
pip uninstall toolrecall
```

---

## 7. Interface Exposure & Default Transport Security

ToolRecall's security depends not just on what it *blocks*, but on what it *exposes*. A caching layer that opens ports or sockets is itself an attack surface.

### Default Transport: UDS (POSIX) / TCP Loopback (Windows)

| Platform | Default Transport | Path/Address | Accessible from |
|----------|-----------------|-------------|-----------------|
| Linux | Unix Domain Socket | `~/.toolrecall/toolrecall.sock` (or `$XDG_RUNTIME_DIR/toolrecall.sock`) | Same user, same machine only. Socket file permissions: `600`. |
| macOS | Unix Domain Socket | `~/.toolrecall/toolrecall.sock` | Same as Linux. |
| Windows | TCP loopback | `127.0.0.1:8568` | Localhost only — no remote access. |

### Agent Connection Path — Never Direct Socket Access

External agents (Claude Code, Cursor, Cline, Hermes[^notall]) do **not** connect to the socket directly:

```
Agent ──stdio──► toolrecall mcp (bridge) ──TransportClient──► Daemon
                                                                    │
                                                          SecurityGate checks:
                                                           • allowed_paths
                                                           • _is_sensitive_path()
                                                           • tool_access_control
                                                           • cognitive scan
                                                           • API key air-gap
```

The `toolrecall mcp` bridge process authenticates via UDS to the daemon and applies ALL security checks. An attacker who compromises only the MCP bridge (a stdio subprocess) has no way to bypass the SecurityGate — all commands pass through the daemon's validation loop.

### Shared Memory (SHM) — Not Exposed to Agents

A common concern: "If agents use shared memory, a swarm of compromised agents could read each other's state."

**ToolRecall's architecture does not expose SHM to agents.** The `demo_shm/` proof-of-concept was a latency micro-benchmark (daemon-internal, between process threads) and has been deleted. The actual implementation:

- **Agents → UDS only** (validated, slow path)
- **Daemon internal → SQLite + LRU** (no SHM)

There is no SHM transport in any deployed version of ToolRecall. The architecture never exposed it.

### Multi-User Systems

On a multi-user Linux machine, the UDS socket file is created in the user's home directory (`~/.toolrecall/toolrecall.sock`) with `600` permissions. Only the owning user can connect. A different user on the same machine cannot access the socket even if they know its path — the OS enforces file permissions on AF_UNIX sockets.

### Swarm / Fleet Risk

For deployments at scale (100+ agents on one machine, or agents across machines):

| Risk | Mitigation | Status |
|------|-----------|--------|
| Another process connects to UDS | Socket in `$HOME` with `600` perms | ✅ OS-enforced |
| Cross-machine socket access | UDS is machine-local. TCP bound to `127.0.0.1`. | ✅ Network-isolated |
| Agent reads another agent's cache | Cache entries are process-visible. Cache DB is single-user. | ⚠️ Single-user assumption |
| MCP bridge bypasses SecurityGate | All commands pass through daemon validation. Bridge is a thin proxy. | ✅ Validated per call |

**Summary:** ToolRecall exposes no network ports for IPC, no SHM, and no cross-user sockets. The primary transport is a user-scoped UDS file (POSIX) or localhost TCP (Windows). Every command passes through SecurityGate validation — no bypass path exists from any agent interface. The forward proxy (a separate HTTP API cache) opens TCP `:8569` by design for SDK compatibility.

---

## 8. Warp Edge & Public-Endpoint Trust Model

The `warp` adapter (`toolrecall/adapters/warp.py`) exposes a small HTTP edge that
fronts the forward proxy so Warp's custom-inference-endpoint can reach it. Because
this is the only ToolRecall component designed to be reachable from the public
internet, its trust model is documented explicitly.

### 8.1 Layer map — who trusts whom

| Layer | Component | Exposure | Trust role |
|---|---|---|---|
| 5 | Agent (Hermes / Warp / any client) | local | Consumer of responses; already trusts the provider in the baseline |
| 4 | Shim / MCP bridge | local | Not in the API-response path |
| 3 | Daemon `api_cache` (SQLite, TTL 300s) | local | **Persistence**: caches upstream responses; a poisoned response replays to every local agent until TTL |
| 2 | Forward proxy (`:8569`) | loopback | **Ingestion point**: caches any 2xx upstream response by body hash; performs no semantic validation (none is possible for LLM output) |
| 1 | Warp edge (`warp.py`) | **public (if tunneled)** | Auth + relay only; stores nothing |
| 0 | LLM provider API host | internet | **Assumed honest.** This is an inherited assumption, not one ToolRecall creates |

### 8.2 Inherited provider trust (layers 2–3)

ToolRecall does not expand the trust you already grant your LLM provider — it
extends how long a provider's response survives locally:

- **Single-agent delta: zero.** A compromised provider serving a malicious
  response reaches your agent identically with or without ToolRecall.
- **Multi-agent delta: persistence.** One poisoned 2xx response is cached and
  replayed byte-identically to every local agent making the same request, until
  TTL expiry (`api_cache`: 300s default) or `toolrecall invalidate`.
- **Classification:** this is a documented trust assumption ("you trust your
  provider as much with cache replay as with direct responses"), not a
  code-level vulnerability. The equivalent exposure exists in every LLM response
  cache (provider prefix caches, LiteLLM response cache, etc.).
- **Bound:** TTL. `api_cache` entries expire after 300s by default; poison is
  never durable across TTL windows unless a provider repeatedly re-serves it.

### 8.3 Edge authentication requirement (layer 1)

**CWE-306 history (fixed pre-release):** the edge originally relayed requests
without authentication. Published via a quick tunnel (`*.trycloudflare.com`) or
any public URL, anyone who learned the URL could relay LLM API calls through it —
an open relay, though never a compromise vector (no inbound path to the daemon,
`FORWARD_HOSTS` SSRF allowlist, no stored keys). Found during an authorized live
public-URL test and fixed before any release; no CVE was issued because no
affected version was ever published.

**Requirement:** whenever the edge is reachable beyond loopback (tunnel, LAN),
`--auth-token` or `TOOLRECALL_EDGE_TOKEN` **must** be set. Requests without
`Authorization: Bearer <token>` are rejected 401 before any relay
(`hmac.compare_digest`, no timing side-channel). Loopback-only use may omit auth.
The edge prints its auth state at startup; treat `auth disabled` on a
non-loopback bind as a misconfiguration.

### 8.4 Why no OS / Python / cloudflared CVE applies

The platform layers were audited during the same investigation and all held
their guarantees:

- **OS / kernel:** the tunnel uses an outbound QUIC connection the OS policy
  already permits; Cloudflare multiplexes inbound traffic down that established
  socket. No unsolicited inbound ever reaches the host. Default-permit outbound
  is policy, not a vulnerability.
- **Python stdlib:** `http.server`, `socketserver`, `http.client`, `hmac` all
  behaved as specified. The unauthenticated relay was application logic (one
  missing `_authorized()` check), not a stdlib defect. The stdlib's "not
  hardened for production" notice on `http.server` is a supported limitation,
  not a CVE.
- **cloudflared:** quick tunnels being unauthenticated-by-design is documented
  Cloudflare behavior; the auth gap was in the edge behind it, not the tunnel.

### 8.5 Blast radius of a public edge, honestly stated

| Attacker capability via a public edge | Possible? |
|---|---|
| Relay LLM API calls through your machine (credit/egress abuse) | ✅ Without auth token; ❌ with token |
| Read any data back through the edge | ❌ Relay only — responses go to the requester, not stored or exposed |
| Reach the daemon UDS / file cache / filesystem | ❌ No inbound path exists; TCP is client-initiated, nothing listens *for* the provider |
| Pivot via redirects to internal services | ❌ Raw `http.client`, 30x never followed; allowlist enforced at the connection sink (`test_proxy_ssrf.py`) |
| Client-controlled target host | ❌ Edge overwrites `X-Target-Host` from its own `--provider` config |
| Steal your provider API key | ❌ Not stored anywhere; passes in-flight only (identical to the no-ToolRecall baseline) |

---

## 9. Shared Network Daemon (A6) Threat Model

The opt-in TCP listener (`[network] enabled=true`, default **off**) lets a team
share one warm cache. Everything in §1–§5 still applies; this section covers
what the network surface adds.

### 9.1 What the wire carries

- **Authentication:** HMAC-SHA256 challenge-response per connection
  (`network_auth.py`). The server sends a 32-byte random nonce; the client
  answers `HMAC_SHA256(token, nonce)`; the token itself NEVER crosses the
  wire. Constant-time compare; nonces are single-use (replay cache) with a
  3-second handshake window; explicit AUTH_ACCEPT frame so a rejection is
  distinguishable from a dead daemon.
- **Encryption:** none by default. With `[network] tls=true` (stdlib `ssl`,
  no extra deps) the channel is encrypted and — with
  `TOOLRECALL_NETWORK_TLS_CA` pinning the daemon's cert — the server is
  authenticated to the client (mitM resistance).
- **Payloads:** framed JSON, same as the UDS protocol — cache reads, terminal
  output, MCP payloads. **HMAC alone does not encrypt**: on loopback or inside
  a VPN/SSH tunnel that is fine; on any network where a third party can
  capture packets, TLS is REQUIRED (the daemon prints a warning when
  `bind != 127.0.0.1` without TLS).

### 9.2 Authorization: remote is default-deny

Two layers, both enforced before a remote command reaches a handler:

**Layer 1 — command allow-list (`REMOTE_ALLOWED_COMMANDS`, review A6-3).**
A remote caller may only invoke: `ping`, `cached_read`,
`cached_shell_exec`, `cached_terminal`, `cached_skill`, `cached_write`,
`cached_patch`, `cache_refresh_file`. Everything else — `mcp_*` (operator
credentials!), `docs_*`, `recall_*`, `cache_invalidate`, `cache_status`,
`context_*`, `shutdown`, `restart` — gets `remote_denied` before routing.
A command added to `_route` in the future is NOT remote-reachable until
deliberately added to the allow-list (default-deny by construction).

**Layer 2 — per-token policy.** Remote requests resolve policy ONLY from
`[network.clients."<token-id>"]` — the global `[mcp]` settings NEVER apply
to remote callers. A token-id with no entry is denied reads, terminal,
writes, everything:

| Capability | Local (UDS) | Remote (TCP), no entry | Remote, scoped entry |
|---|---|---|---|
| cached_read / cached_write / cached_patch | global allowed_paths | ❌ denied | only entry's allowed_paths (A6-1: writes share the read gate); writes land in the member's scope-ns (A6-7) |
| cached_terminal | global allow_terminal | ❌ denied | only if entry sets allow_terminal=true |
| mcp_call, docs_*, recall_*, cache_invalidate, cache_status, context_*, shutdown, restart | ✅ local | ❌ remote_denied (Layer 1) | ❌ remote_denied (Layer 1) |
| sensitive-file blocklist | ✅ always | ✅ always | ✅ always |

The authenticated token-id OVERWRITES `request["client"]` on every remote
request — a remote caller cannot inherit another agent's policy by asserting
its name. **Compromised token = exactly the scoped policy, nothing more.**

### 9.3 Attack scenarios, honestly stated

| Scenario | Outcome |
|---|---|
| Token sniffing (no TLS, open network) | Possible — HMAC proof is replay-protected but the channel is clear; cache CONTENTS also readable. Run TLS or a tunnel. |
| Replay a captured (nonce, response) | ❌ Nonce cache rejects; 3s window; only valid proofs claim nonces |
| Offline brute-force of the token | Feasible for weak tokens — the nonce+proof is all an attacker needs. Use `openssl rand -hex 32` (256-bit). |
| Spoof another agent's `[mcp.clients]` policy | ❌ Server overwrites `client` with the token-id |
| Unauthenticated listener | ❌ Empty token = listener refuses to start; enabled-without-token prints an explicit refusal |
| Compromised daemon host | Out of scope — the daemon holds the token and the cache; a host attacker wins regardless |
| Malicious team member | Limited by their `[network.clients]` scope; their writes (cached_write/patch) affect the SHARED cache — scope `allowed_paths` tightly and review A6-5 below. `allow_invalidate` and cache management are LOCAL-ONLY since the A6 review (remote command allow-list) |

### 9.4 Shared-cache trust model (A6-5, review 2026-09-08)

A network daemon means a **shared cache**: whatever member A writes, member B
may read as a hit. That is the feature — and its trust assumption. Stated
plainly:

1. **Cache integrity is collective.** `cached_write`/`cached_patch` are path-
   gated per member, but a file INSIDE a member's scope can be overwritten by
   that member with attacker-chosen content; everyone sharing that scope then
   reads the poisoned entry. A team daemon is only as trustworthy as the least
   privileged member with write scope. Read-mostly deployments (no
   `cached_write` in any member's scope, or writes confined to a scratch
   directory) keep the blast radius at "reads wrong data", not "runs wrong
   data" — prefer them.
2. **Write namespacing (A6-7, 2026-09-13) bounds the blast radius.**
   Remote member writes land under a scope namespace
   (`s:<sha256(allowed_paths)[:16]>`): members with an IDENTICAL scope
   share a namespace (they already trust each other's writes), different
   scopes never collide, and the GLOBAL namespace stays reserved for
   local (operator) traffic. A compromised member poisons only their own
   scope-namespace — the global view and other scopes stay clean. Reads
   fall through own-ns → global, so the team cache still warms from
   operator traffic. `private_writes = true` per member upgrades to full
   member-level isolation (`m:<id>`): their writes/reads touch no one
   else's entries. Members needing genuine data privacy (not just
   integrity) should use separate daemon instances.
3. **Provenance exists (A6-7).** `access_log.client` and
   `file_cache.client` record the identity behind every access and write
   ('' = local/unknown). Audit "who wrote this entry" is now a DB query,
   not guesswork; the daemon's payload-free log (`net req=N cmd=…`)
   remains the runtime trail.
4. **Revocation is config-driven.** Per-member tokens ([network.clients]
   token key) revoke at next handshake when the entry is removed. A member
   holding an active TLS connection keeps it until the next handshake.

### 9.5 Operational guidance

- **Bind is local-only by default (hardening, 2026-09-08):** the listener
  refuses non-local binds (public IPs, wildcard `0.0.0.0`) with an explicit
  startup message. Allowed without extra config: loopback, RFC1918
  (10/8, 172.16/12, 192.168/16), link-local, IPv6 ULA. A deliberate public
  deployment requires `[network] allow_public = true` AND `tls = true`.
- Token: `TOOLRECALL_NETWORK_TOKEN` env (preferred) or `[network].token` with
  `chmod 600` on the config file. Generate with `openssl rand -hex 32`.
- Bind: keep `127.0.0.1` unless the daemon MUST serve the network; if it must,
  `tls=true` + pinned CA + a `[network.clients]` entry per consumer.
- TLS certs: self-signed team cert is fine (pin it on clients via
  `TOOLRECALL_NETWORK_TLS_CA`); a real CA chain also works.
- Audit: remote requests log `net req=... outcome=...` (payload-free) in the
  daemon's rotating log; auth failures log `net outcome=auth_rejected`.

---

## 10. Posture Self-Check Against the Nine-Item Agent-Risk Checklist

Agent-security checklists circulate widely (prompt injection, excessive
permissions, runaway loops, data leakage, tool exploitation, side channels, goal
misalignment, cascading failures, weak auditing). Rather than answer them in
prose, this repo ships a command that scores an installation against them from
live configuration and live row counts:

```
toolrecall security-audit          # read-only; opens cache.db with mode=ro
toolrecall security-audit --json   # same verdicts, machine-readable
toolrecall security-audit --strict # CI: exit 2 on WARN, 1 on CRITICAL
```

Verdicts are `OK`, `WARN`, `CRITICAL`, `SCOPE-OUT` (a risk this layer does not
address — stated, never counted as safe) and `NOT-IMPLEMENTED` (a known gap,
with the tracked fix). Full crosswalk and severity rationale:
**[docs/SECURITY_AUDIT.md](docs/SECURITY_AUDIT.md)**.

Three items on that checklist are places where a cache layer **adds** risk. They
are stated here as amplifiers, because a release that only lists its controls is
not a security document:

1. **Runaway loops (risk 3) are not prevented.** A cache makes a loop cheaper per
   iteration. It does not count calls, refuse them, or stop them. Every measured
   cost reduction is therefore also a statement that a pathological session
   fails more quietly — read them together. Status: `NOT-IMPLEMENTED`.
2. **The shared cache is itself a side channel (risk 6).** Hit/miss state and
   per-path read counts reveal what another agent on the same daemon touched.
   `access_log` records a `client` per access so this is *attributable*, but on
   most installs local callers do not yet send an agent id, so reads are
   recorded without an owner (§7, §9.4).
3. **Caching extends the life of a poisoned observation (risk 5).** One
   manipulated tool result, once cached, is replayed to later sessions instead of
   being re-fetched. That is why validate-before-serve exists, why
   `cached_mcp_serve` has no write path, and why `require_validator` is
   `CRITICAL` whenever `[network]` is on without it (§8.2).

What the audit deliberately does **not** claim: encryption at rest (the cache is
a plain `0600` SQLite file — point `TOOLRECALL_CACHE_DB` at an encrypted volume
if you need it), process isolation, a measured injection-detection score beyond
the regex/AST heuristics in §1.G, or a tamper-evident log. `security_events` and
`access_log` are ordinary tables: they show what happened, they cannot prove
nothing was removed.

---

This project is maintained by a solo developer. For security issues, open a GitHub issue with the `security` label or contact the author directly. There is no bug bounty program.
[^notall]: Not all agents tested yet — please report bugs at https://github.com/whiskybeer/toolrecall/issues
