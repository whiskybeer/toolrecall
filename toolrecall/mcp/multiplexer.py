"""ToolRecall MCP Multiplexer — persistent stdio MCP server pool.

Extracted from ``toolrecall.daemon`` so MCP child-process lifecycle,
environment scoping, and catalog caching live in their own subsystem.
"""

import atexit
import collections
import json
import logging
import os
import signal
import subprocess
import threading
import time
import weakref

from toolrecall import __version__
from toolrecall import mcp_catalog
from toolrecall.telemetry.local_metrics import record_mcp_call, record_mcp_lifecycle


# ─── Live MCP session registry (leak guard) ───────────────────────────────
# Every started MCP subprocess is tracked here so it can be reaped when this
# process goes away, even if no caller ever invoked shutdown(). Without it, any
# short-lived owner (tests, CLIs, a daemon killed before teardown) orphans its
# servers: one pytest run left 84 `uvx mcp-server-sqlite` processes running
# (168 with their uv wrappers), which starved the host of memory and made every
# unrelated service on the box look "slow".
# WeakSet, deliberately: the registry must observe sessions, never own them.
# A strong set would pin every session for the life of the process, so
# ``MCPClientSession.__del__`` could never fire and an abandoned session's
# server would live on — the leak this guard exists to prevent, inverted.
_LIVE_MCP_SESSIONS: "weakref.WeakSet" = weakref.WeakSet()
_LIVE_MCP_SESSIONS_LOCK = threading.Lock()


def shutdown_all_mcp_sessions() -> int:
    """Best-effort shutdown of every live MCP session in this process.

    Safe to call from test teardown, atexit, or a signal handler. Returns the
    number of sessions that were stopped.
    """
    with _LIVE_MCP_SESSIONS_LOCK:
        sessions = list(_LIVE_MCP_SESSIONS)
    stopped = 0
    for session in sessions:
        try:
            session.shutdown()
            stopped += 1
        except Exception:
            pass
    return stopped


atexit.register(shutdown_all_mcp_sessions)


# Variables a scoped MCP child keeps from the daemon's environment: enough for
# interpreters, package runners (npm/uvx), TLS and proxies to work — and nothing
# that looks like a credential.
_SCOPED_BASE_ENV = frozenset(
    {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TERM",
        "TMPDIR", "TEMP", "TMP", "XDG_RUNTIME_DIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
        "XDG_DATA_HOME", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS", "PYTHONPATH", "VIRTUAL_ENV", "UV_CACHE_DIR", "UV_PYTHON",
        "NPM_CONFIG_CACHE", "AGENT_HOME", "HERMES_HOME",
        "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR",
    }
)  # fmt: skip
_SCOPED_PROXY_ENV = frozenset({"http_proxy", "https_proxy", "no_proxy", "all_proxy"})
_SECRETISH = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "KEY", "CREDENTIAL")


def _scoped_keeps(name: str) -> bool:
    """True if a scoped child may inherit *name* without being asked."""
    if name in _SCOPED_BASE_ENV or name.startswith("LC_") or name.lower() in _SCOPED_PROXY_ENV:
        return True
    # ToolRecall's own settings (transport socket, fetch limits, ...) — but never
    # TOOLRECALL_NETWORK_TOKEN and friends.
    return name.startswith("TOOLRECALL_") and not any(w in name for w in _SECRETISH)


def build_child_env(
    parent: "dict[str, str] | os._Environ[str]",
    server_env: dict,
    dotenv: dict,
    *,
    scoped: bool,
    passthrough=(),
) -> dict:
    """Environment for one MCP child process.

    ``scoped=False`` is the historical behaviour: everything in the daemon's
    environment, then the server's own ``env`` table, then every ``.env`` entry.
    ``scoped=True`` keeps only the small base set, the names in *passthrough*
    (taken from the daemon environment or ``.env``), and the server's own
    ``env`` table — which is explicit configuration, so it is always passed.
    """
    if not scoped:
        env = dict(parent)
        env.update(server_env)
        env.update(dotenv)
        return env
    names = set(passthrough)
    env = {k: v for k, v in parent.items() if _scoped_keeps(k)}
    for name in names:
        if name in parent:
            env[name] = parent[name]
    env.update(server_env)
    env.update({k: v for k, v in dotenv.items() if k in names})
    return env


_MCP_RESPONSE_TIMEOUT = 30.0  # seconds to wait for one response from an MCP child
_MCP_MAX_LINE = 16 * 1024 * 1024  # a single JSON-RPC line larger than this is a runaway child


def _server_env_passthrough(name_lower: str, srv_config: dict) -> list[str]:
    """Secrets a server may receive in scoped mode: registry defaults + its own list."""
    from toolrecall.mcp_registry import DEFAULT_ENV_PASSTHROUGH

    names = list(DEFAULT_ENV_PASSTHROUGH.get(name_lower, ()))
    extra = srv_config.get("env_passthrough", [])
    if isinstance(extra, str):
        extra = [extra]
    names.extend(str(n) for n in extra if n)
    return names


def _drain_mcp_stderr(proc: subprocess.Popen, name: str, tail: collections.deque) -> None:
    """Keep an MCP child's stderr flowing; retain a short tail for error messages.

    Module-level on purpose (see MCPClientSession._start): it must not hold a
    reference to the session. Lines go to the DEBUG log only — a server's
    stderr is untrusted free text, not something to put in the operator log.
    """
    log = logging.getLogger("toolrecall.mcp." + name)
    try:
        assert proc.stderr is not None
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()[:500]
            if line:
                tail.append(line)
                log.debug("%s", line)
    except (OSError, ValueError) as e:
        log.debug("stderr pipe closed: %s", e)  # normal during shutdown


class MCPClientSession:
    """Manages a persistent MCP subprocess over stdio JSON-RPC.

    Handles connect, keepalive, reconnect (max 3 attempts),
    and proper shutdown.
    """

    def __init__(
        self,
        name: str,
        command: str,
        args: list,
        env: dict | None = None,
        *,
        scoped_env: bool = False,
        env_passthrough=(),
    ):
        self.name = name
        self.command = command
        self.args = args
        self.env = env or {}
        self.scoped_env = scoped_env
        self.env_passthrough = tuple(env_passthrough)
        self._proc: subprocess.Popen | None = None
        # SECURITY: RLock (not Lock) to prevent deadlock when _send_raw
        # recursively calls itself on reconnect — a non-reentrant Lock
        # would deadlock the calling thread forever on the first reconnect.
        self._lock = threading.RLock()
        self._reconnect_count = 0
        self._max_reconnects = 3
        self._req_id = 0
        self._rbuf = b""  # bytes read from the child's stdout, not yet split into lines
        self._stderr_tail: collections.deque = collections.deque(maxlen=20)

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _start(self):
        """Start the subprocess with env vars from ~/.toolrecall/.env."""
        # Load env vars from ~/.toolrecall/.env for persistent secrets
        dotenv: dict[str, str] = {}
        env_file = os.path.expanduser("~/.toolrecall/.env")
        if os.path.exists(env_file):
            try:
                with open(env_file) as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            key, val = line.split("=", 1)
                            key, val = key.strip(), val.strip().strip('"').strip("'")
                            if key and val:
                                dotenv[key] = val
            except Exception:
                pass
        full_env = build_child_env(
            os.environ,
            self.env,
            dotenv,
            scoped=self.scoped_env,
            passthrough=self.env_passthrough,
        )
        # Resolve $AGENT_HOME and $HOME in args for agent-agnostic paths
        resolved_args = []
        agent_home = full_env.get("AGENT_HOME") or full_env.get("HERMES_HOME") or ""
        for arg in self.args:
            arg = arg.replace("$AGENT_HOME", agent_home).replace("${AGENT_HOME}", agent_home)
            arg = arg.replace("$HERMES_HOME", agent_home).replace("${HERMES_HOME}", agent_home)
            arg = os.path.expanduser(arg)
            resolved_args.append(arg)
        self._rbuf = b""
        self._stderr_tail = collections.deque(maxlen=20)  # fresh per process: no stale lines
        self._proc = subprocess.Popen(
            [self.command, *resolved_args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,  # raw pipes: _read_line owns all buffering (select() + a buffered readline() lose data)
            env=full_env,
            # POSIX only: own session/process group so shutdown() can kill the
            # whole tree. start_new_session (not preexec_fn) is the
            # multithread-safe way — the daemon is heavily threaded.
            start_new_session=(os.name != "nt"),
        )
        # Nothing else reads stderr; an undrained pipe blocks the server once
        # the ~64 KB OS buffer fills, which then looks like a response timeout.
        # The thread gets the pipe and the tail deque, NOT self: a bound method
        # would keep an abandoned session alive and defeat the __del__ leak guard.
        self._stderr_thread = threading.Thread(
            target=_drain_mcp_stderr,
            args=(self._proc, self.name, self._stderr_tail),
            name=f"mcp-stderr-{self.name}",
            daemon=True,
        )
        self._stderr_thread.start()
        with _LIVE_MCP_SESSIONS_LOCK:
            _LIVE_MCP_SESSIONS.add(self)

    def _read_line(self, proc: subprocess.Popen, deadline: float) -> bytes:
        """Next newline-terminated line from the child's stdout, before *deadline*.

        Reads the raw descriptor into ``self._rbuf`` — mixing select() with a
        buffered readline() misses lines that are already buffered and then
        times out for a response that is sitting in memory.
        """
        import select

        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        while True:
            nl = self._rbuf.find(b"\n")
            if nl >= 0:
                line, self._rbuf = self._rbuf[:nl], self._rbuf[nl + 1 :]
                return line
            if len(self._rbuf) > _MCP_MAX_LINE:
                raise ConnectionError("MCP subprocess line exceeds %d bytes" % _MCP_MAX_LINE)
            remaining = deadline - time.monotonic()
            readable = select.select([fd], [], [], remaining)[0] if remaining > 0 else []
            if not readable:
                raise ConnectionError(
                    f"MCP subprocess response timeout ({_MCP_RESPONSE_TIMEOUT:g}s)"
                )
            chunk = os.read(fd, 65536)
            if not chunk:
                t = getattr(self, "_stderr_thread", None)
                if t is not None:
                    t.join(timeout=0.5)  # let the last stderr lines land before we quote them
                tail = " | ".join(self._stderr_tail)
                raise ConnectionError(
                    "Empty response from subprocess" + (f" (stderr: {tail})" if tail else "")
                )
            self._rbuf += chunk

    def __del__(self):
        # Leak guard: a session dropped without an explicit shutdown() would
        # leave its server process running with no remaining owner.
        try:
            if getattr(self, "_proc", None) is not None:
                self.shutdown()
        except Exception:
            pass

    def _send_raw(self, payload: dict) -> dict:
        """Send JSON-RPC line, read response line. Thread-safe."""
        with self._lock:
            if not self.running:
                self._start()
            self._req_id += 1
            payload["id"] = self._req_id
            line = json.dumps(payload) + "\n"
            try:
                proc = self._proc
                assert proc is not None and proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(line.encode("utf-8"))
                proc.stdin.flush()
                # Bounded wait: a hung child (common with Node.js on startup)
                # must not hold a worker thread forever — a handful of hung
                # servers would otherwise exhaust the pool.
                deadline = time.monotonic() + _MCP_RESPONSE_TIMEOUT
                while True:
                    parsed = json.loads(self._read_line(proc, deadline).decode("utf-8"))
                    # Only the RESPONSE to this request counts. Notifications
                    # (log/progress lines) and server->client requests carry a
                    # "method"; returning one of those as the answer would hand
                    # the caller somebody else's message.
                    if (
                        isinstance(parsed, dict)
                        and "method" not in parsed
                        and parsed.get("id") == payload["id"]
                    ):
                        break
                self._reconnect_count = 0
                return parsed
            except Exception:
                # Terminate the broken/hung subprocess before respawning so we
                # never leak orphan MCP server processes.
                self.shutdown()
                if self._reconnect_count < self._max_reconnects:
                    self._reconnect_count += 1
                    self._start()
                    if payload.get("method") != "initialize":
                        self.initialize()
                    return self._send_raw(payload)
                raise

    def _notify(self, method: str) -> None:
        """Send a JSON-RPC notification (no id, no reply expected). Best-effort."""
        with self._lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                return
            try:
                msg = {"jsonrpc": "2.0", "method": method, "params": {}}
                proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
                proc.stdin.flush()
            except OSError as e:
                # dead pipe: the next request sees it and reconnects
                logging.getLogger("toolrecall.mcp." + self.name).debug(
                    "could not send %s: %s", method, e
                )

    def initialize(self) -> dict:
        """Send initialize handshake, then ``notifications/initialized``.

        MCP requires the client to announce it is ready before any other
        request; strict servers refuse tools/list and tools/call without it.
        """
        resp = self._send_raw(
            {
                "jsonrpc": "2.0",
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "toolrecall", "version": __version__},
                },
            }
        )
        self._notify("notifications/initialized")
        return resp

    def list_tools(self) -> list:
        """Fetch tools/list from the subprocess."""
        resp = self._send_raw(
            {
                "jsonrpc": "2.0",
                "method": "tools/list",
                "params": {},
            }
        )
        result = resp.get("result", {})
        return result.get("tools", [])

    def call_tool(self, tool_name: str, arguments: dict | None = None) -> dict:
        """Call a tool on the subprocess."""
        resp = self._send_raw(
            {
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": arguments or {},
                },
            }
        )
        return resp

    def shutdown(self):
        """Graceful shutdown of entire process group."""

        if self._proc is not None:
            pid = self._proc.pid
            try:
                # Kill the entire process group to eradicate Node.js zombie trees
                os.killpg(os.getpgid(pid), signal.SIGTERM)
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except Exception:
                    pass
        self._proc = None
        try:
            with _LIVE_MCP_SESSIONS_LOCK:
                _LIVE_MCP_SESSIONS.discard(self)
        except Exception:
            pass


class MCPMultiplexer:
    """Manages multiple MCP subprocesses — lazy start, idle timeout, session handover.

    Servers start on the first mcp_call(). They run persistently across sessions.
    Idle servers are automatically shut down after idle_timeout minutes (saving RAM).
    They are restarted on the next call.

    Usage:
        mux = MCPMultiplexer(cfg)
        mux.call("github", "list_issues", {"owner": "whiskybeer", "repo": "toolrecall"})
        # → first call starts github (~2s), subsequent calls are instant
        # → after 15min idle, github shuts down automatically
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self._sessions: dict[str, MCPClientSession] = {}
        self._configs: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._idle_timeout = cfg.mcp_multiplex_idle_minutes or 15  # minutes
        self._last_use: dict[str, float] = {}
        # Tool annotations per server (server → tool_lower → annotations), captured
        # from tools/list when the server starts. Lets the transparent cache decide
        # read vs write from the server's own readOnlyHint instead of guessing from
        # the tool name. Empty for a server that has never started.
        self._annotations: dict[str, dict[str, dict]] = {}
        self._reaper_running = False
        self._closed = False
        # Gateway discovery data (server → tools) lives outside the process so
        # an MCP tools/list never has to spawn a server; see mcp_catalog.
        self._catalog_path = mcp_catalog.catalog_path(cfg)

    # ─── Discovery ────────────────────────────────────

    def _discover_configs(self):
        """Read server configurations (runs once)."""
        if self._configs:
            return
        servers = self.cfg.mcp_multiplex_servers_config
        if not servers:
            return
        allow_servers = [s.lower() for s in self.cfg.mcp_multiplex_servers]
        for name, srv_config in servers.items():
            name_lower = name.lower()
            if allow_servers and name_lower not in allow_servers:
                continue
            self._configs[name_lower] = {
                "name": name,
                "command": srv_config.get("command", ""),
                "args": srv_config.get("args", []),
                "env": srv_config.get("env", {}),
                "env_passthrough": _server_env_passthrough(name_lower, srv_config),
            }

    # ─── Lazy Server Start ────────────────────────────

    def _ensure_server(self, name_lower: str) -> str | None:
        """Start server if needed. Returns error message or None on success."""
        lifecycle_event: str | None = None
        start_ms: float = 0.0
        err_msg: str | None = None

        with self._lock:
            if self._closed:
                return f"{name_lower}: multiplexer is shut down"
            was_restart = False
            if name_lower in self._sessions:
                existing = self._sessions[name_lower]
                if existing.running:
                    lifecycle_event = "warm_reuse"
                else:
                    # Stale session — restart
                    self._sessions.pop(name_lower, None)
                    was_restart = True

            if lifecycle_event is None:
                config = self._configs.get(name_lower)
                if not config:
                    return f"MCP server '{name_lower}' not configured"

                session: MCPClientSession | None = None
                t0 = time.perf_counter()
                try:
                    session = MCPClientSession(
                        name=config["name"],
                        command=config["command"],
                        args=config["args"],
                        env=config["env"],
                        # getattr: a custom/older config object may predate the flag
                        scoped_env=bool(getattr(self.cfg, "mcp_multiplex_scoped_env", False)),
                        env_passthrough=config.get("env_passthrough", ()),
                    )
                    init_resp = session.initialize()
                    if "error" in init_resp:
                        session.shutdown()
                        start_ms = (time.perf_counter() - t0) * 1000.0
                        lifecycle_event = "start_error"
                        err_msg = f"{name_lower}: init failed — {init_resp['error'].get('message', 'unknown')}"
                    else:
                        # Fetch tools for warmup
                        tools = session.list_tools()
                        self._annotations[name_lower] = {
                            t["name"].lower(): t.get("annotations") or {}
                            for t in tools
                            if isinstance(t, dict) and t.get("name")
                        }
                        self._sessions[name_lower] = session
                        # A running server is the only place tool schemas can come
                        # from (the registry carries command lines, not schemas) —
                        # persist them so the gateway can advertise them later
                        # without paying this cold start inside tools/list.
                        mcp_catalog.store(self._catalog_path, config["name"], tools)
                        print(f"  ✓ {name_lower}: {len(tools)} tools started on-demand")
                        start_ms = (time.perf_counter() - t0) * 1000.0
                        lifecycle_event = "restart" if was_restart else "cold_start"
                except Exception as e:
                    start_ms = (time.perf_counter() - t0) * 1000.0
                    lifecycle_event = "start_error"
                    if session is not None:
                        try:
                            session.shutdown()
                        except Exception as shutdown_err:
                            logging.getLogger("toolrecall.daemon").debug(
                                "cleanup shutdown failed for %s: %s", name_lower, shutdown_err
                            )
                    err_msg = f"{name_lower}: start failed — {e}"

        if lifecycle_event is not None:
            record_mcp_lifecycle(name_lower, lifecycle_event, start_ms=start_ms)
        return err_msg

    def tool_annotations(self, server: str, tool: str) -> dict | None:
        """Annotations for a tool from the last tools/list of ``server``.

        None when the server has not started (or does not list the tool) —
        the caller then falls back to name-based classification. Never starts
        a server: a cache check must not pay a cold start to decide
        cacheability (a HIT is supposed to avoid that start entirely).
        """
        with self._lock:
            per_server = self._annotations.get(server.lower())
        if not per_server:
            return None
        return per_server.get(tool.lower())

    # ─── Gateway Catalog ──────────────────────────────

    @property
    def gateway_enabled(self) -> bool:
        """True when the bridge advertises this multiplexer's tools by name.

        The warm-up below is only worth its price in that mode: without it
        nothing consumes the catalog.
        """
        return bool(self.cfg.mcp_multiplex_enabled and self.cfg.mcp_multiplex_gateway)

    def warm_catalog(self) -> dict:
        """Start the configured servers once so the gateway has tools to list.

        Why this exists: the gateway advertises tools from the persisted
        catalog, and that catalog is only written when a server starts. On a
        fresh install (or after the catalog is removed) nothing has started →
        nothing is advertised → no agent calls a tool it cannot see → nothing
        ever starts. One best-effort pass breaks that deadlock.

        Callers run it in a background thread: a cold ``uv run`` takes seconds
        and must never delay daemon startup. Failures are reported, not
        raised — the gateway keeps listing whatever else it has.
        """
        self._discover_configs()
        started: list[str] = []
        failed: dict[str, str] = {}
        for name_lower in list(self._configs):
            if self._closed:
                break
            try:
                err = self._ensure_server(name_lower)
            except Exception as e:  # a warm-up must never kill its thread silently
                failed[name_lower] = f"{type(e).__name__}: {e}"
                continue
            if err:
                failed[name_lower] = err
            else:
                started.append(name_lower)
        return {"started": started, "failed": failed}

    def catalog(self) -> dict:
        """Tool catalog for the gateway: fresh for running servers, disk for the rest.

        Never starts a server — discovery must not pay a cold ``uv run`` inside
        an MCP handshake. A tool absent from the catalog is merely not
        advertised yet: a call routes by name and still works.
        """
        self._discover_configs()
        with self._lock:
            running = [(n, s) for n, s in self._sessions.items() if s.running]
        for name_lower, session in running:
            try:
                tools = session.list_tools()
            except Exception as e:
                logging.getLogger("toolrecall.daemon").debug(
                    "mcp catalog refresh failed for %s: %s", name_lower, e
                )
                continue
            mcp_catalog.store(self._catalog_path, self._configs[name_lower]["name"], tools)
        return mcp_catalog.visible(
            mcp_catalog.load(self._catalog_path),
            exclude_servers=self.cfg.mcp_multiplex_gateway_exclude,
            exclude_tools=self.cfg.mcp_multiplex_gateway_exclude_tools,
            # A server dropped from the config must stop being advertised: the
            # catalog file is only rewritten when a server STARTS, so a removed
            # server's entry would linger forever and offer tools that cannot
            # route anywhere (e.g. `hermes-docs` after the switch to the
            # in-repo `docs` server).
            only_servers={e["name"] for e in self._configs.values()},
        )

    # ─── Idle Timeout (Reaper) ────────────────────────

    def _start_reaper(self):
        """Background thread: stops idle servers."""
        if self._reaper_running:
            return
        self._reaper_running = True

        def _reaper_loop():
            while True:
                time.sleep(60)  # Check every minute
                now = time.time()
                with self._lock:
                    idle_names = []
                    for name, last_used in list(self._last_use.items()):
                        if name not in self._sessions:
                            continue
                        idle_mins = (now - last_used) / 60
                        if idle_mins >= self._idle_timeout:
                            idle_names.append((name, idle_mins))
                    for name, mins in idle_names:
                        session = self._sessions.pop(name, None)
                        if session:
                            try:
                                session.shutdown()
                                # BUGFIX: was `idle_mins` (loop var from the first
                                # for-loop), which always printed the last item's
                                # idle time. Now uses `mins` — the current item.
                                print(f"  💤 {name}: idle shutdown ({int(mins)}min)")
                            except Exception:
                                pass
                            self._last_use.pop(name, None)

        t = threading.Thread(target=_reaper_loop, daemon=True, name="mcp-reaper")
        t.start()

    # ─── Public API ───────────────────────────────────

    def start(self):
        """Initialize configuration. Starts NO servers (lazy — first call starts each)."""
        self._discover_configs()
        self._start_reaper()
        n = len(self._configs)
        if n:
            print(f"  {n} servers configured (lazy start — first call starts each)")

    def shutdown(self):
        """Shutdown all running servers."""
        with self._lock:
            self._closed = True
            for name, session in list(self._sessions.items()):
                try:
                    session.shutdown()
                    print(f"  ✗ {name}: stopped")
                except Exception:
                    pass
            self._sessions.clear()
            self._last_use.clear()

    def __del__(self):
        # Leak guard: reaps every server this multiplexer started.
        try:
            self.shutdown()
        except Exception:
            pass

    def list_servers(self) -> list:
        """List all configured servers — running, idle, or not yet started."""
        self._discover_configs()
        # Collect session references under lock, then call list_tools()
        # outside the lock to avoid blocking all multiplexer.call() calls
        # while doing blocking I/O with each subprocess.
        with self._lock:
            config_snapshot = [
                (name_lower, dict(config)) for name_lower, config in self._configs.items()
            ]

        result = []
        for name_lower, config in config_snapshot:
            session = self._sessions.get(name_lower)
            if session and session.running:
                try:
                    tools = session.list_tools()
                    result.append(
                        {
                            "name": config["name"],
                            "running": True,
                            "status": "active",
                            "tools": len(tools),
                            "tool_names": [t.get("name") for t in tools],
                        }
                    )
                except Exception:
                    result.append(
                        {
                            "name": config["name"],
                            "running": False,
                            "status": "error",
                            "tools": 0,
                            "tool_names": [],
                        }
                    )
            else:
                result.append(
                    {
                        "name": config["name"],
                        "running": False,
                        "status": "idle",
                        "tools": 0,
                        "tool_names": [],
                    }
                )
        return result

    def call(self, server: str, tool: str, arguments: dict | None = None) -> dict:
        """Call a tool — lazy-starts server on first use, tracks idle."""
        server_lower = server.lower()

        # Ensure config known
        self._discover_configs()
        if server_lower not in self._configs:
            return {"error": f"MCP server '{server}' is not configured"}

        # Lazy start
        err = self._ensure_server(server_lower)
        if err:
            return {"error": err}

        # Mark used (for idle timeout) — inside lock to prevent
        # race with reaper thread reading _last_use concurrently.
        with self._lock:
            self._last_use[server_lower] = time.time()

        # Call
        with self._lock:
            session = self._sessions.get(server_lower)
            if not session:
                return {"error": f"MCP server '{server}' not available"}

        # Execute outside global multiplexer lock (session has its own lock)
        t_call = time.perf_counter()
        try:
            resp = session.call_tool(tool, arguments or {})
        except Exception as exc:
            duration_ms = (time.perf_counter() - t_call) * 1000.0
            exc_text = str(exc).lower()
            is_timeout = "timeout" in exc_text or "timed out" in exc_text
            record_mcp_call(
                server_lower,
                tool,
                duration_ms=duration_ms,
                error=True,
                timeout=is_timeout,
            )
            raise

        duration_ms = (time.perf_counter() - t_call) * 1000.0
        is_err = isinstance(resp, dict) and (
            "error" in resp
            or (isinstance(resp.get("result"), dict) and resp["result"].get("isError") is True)
        )
        err_text = str(resp.get("error", "")).lower() if is_err else ""
        is_timeout = is_err and ("timeout" in err_text or "timed out" in err_text)
        record_mcp_call(
            server_lower,
            tool,
            duration_ms=duration_ms,
            error=is_err,
            timeout=is_timeout,
        )

        with self._lock:
            self._last_use[server_lower] = time.time()

        return resp.get("result", resp)
