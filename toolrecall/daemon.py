"""ToolRecall Daemon — Central cache process with IPC interface + MCP Multiplexer.

The daemon holds the In-Memory LRU + SQLite and accepts requests
via Unix Domain Socket (POSIX) or TCP (Windows fallback).
All access paths (Python import, MCP, HTTP)
communicate with the daemon — one cache, always warm.

|The MCP Multiplexer manages persistent subprocesses for external MCP
|servers (github, time, fetch, ...). Agents then only need a single
|MCP server in their config (toolrecall mcp) instead of all individually.

Usage:
    toolrecall daemon [--socket PATH] [--foreground]

Architektur:
    ┌─────────────────────────────────┐
    │  ToolRecall Daemon              │
    │                                 │
    │  ┌──────────┐  ┌────────────┐   │
    │  │ LRU Cache│  │ SQLite     │   │
    │  │ (warm)   │  │ (WAL mode) │   │
    │  └──────────┘  └────────────┘   │
    │  ┌──────────────────────────┐   │
    │  │ MCP Multiplexer          │   │
    │  │ ├── Server A (stdio)     │   │
    │  │ ├── Server B (stdio)     │   │
    │  │ └── ...                  │   │
    │  └──────────────────────────┘   │
    └─────────────────────────────────┘
"""

import json
import logging
import itertools
import os
import signal
import socket
import subprocess
import sys
import threading
import warnings
import time
from concurrent.futures import ThreadPoolExecutor

from toolrecall import __version__
from toolrecall.telemetry.stats import record_tool_call
from toolrecall.transport import (
    TransportClient,
    create_socket,
    bind_socket,
    send_message,
    PROTOCOL_VERSION,
    receive_message,
    IS_WINDOWS,
)
from toolrecall.config import load_config
from toolrecall.daemon_handlers import (
    AdminHandlersMixin,
    CacheHandlersMixin,
    ContextHandlersMixin,
    McpHandlersMixin,
)
from toolrecall.runtime import RuntimeContext
from toolrecall.security.gate import SecurityGate, _iter_string_values  # noqa: F401
from toolrecall.mcp.multiplexer import (  # noqa: F401
    MCPClientSession,
    MCPMultiplexer,
    _LIVE_MCP_SESSIONS,
    _LIVE_MCP_SESSIONS_LOCK,
    _MCP_MAX_LINE,
    _MCP_RESPONSE_TIMEOUT,
    _SCOPED_BASE_ENV,
    _SCOPED_PROXY_ENV,
    _SECRETISH,
    _drain_mcp_stderr,
    _scoped_keeps,
    _server_env_passthrough,
    build_child_env,
    shutdown_all_mcp_sessions,
)

# ─── Defaults ─────────────────────────────────────────────

PID_FILE = os.path.expanduser("~/.toolrecall/daemon.pid")


def _should_manage_pid_file(socket_path: str | None) -> bool:
    """True when this daemon owns the PRODUCTION socket.

    Only the production daemon may read/write/remove the shared
    ``~/.toolrecall/daemon.pid``. Hermetic daemons (pytest, e2e rigs) bind
    sockets under the system temp dir, and on 2026-09-10 one of them — a
    ``/tmp/toolrecall_e2e_*/toolrecall.sock`` daemon that then lost the global
    ``:8569`` bind race and exited — still overwrote the production PID file
    with its own (soon dead) PID. ``toolrecall healthcheck`` and
    ``daemon --stop`` then pointed at a non-existent process.

    Mirrors the tempdir exemption used by the production-path guard in
    ``tests/conftest.py``: the classification must NOT go through
    ``transport._default_socket_path()``, which honors ``TOOLRECALL_TRANSPORT``
    and would therefore call a test socket "production".

    Non-path transports (``tcp://`` on Windows) keep the legacy behavior —
    there the PID file is the stop mechanism.
    """
    if not socket_path:
        return False
    if socket_path.startswith("tcp://"):
        return True
    import tempfile

    try:
        real = os.path.realpath(socket_path)
        tmp = os.path.realpath(tempfile.gettempdir())
    except OSError:
        return False
    return real != tmp and not real.startswith(tmp + os.sep)


def _instance_lock_path(socket_path: str) -> str:
    """Return a lock-file path for a given socket path.

    The lock is keyed on the socket path so that daemons bound to
    *different* sockets (e.g. e2e tests using a temp socket) each get
    their own lock, while multiple attempts to start a daemon on the
    *same* socket serialize and only one wins.

    Hermetic daemons bound under temp directories keep their lock file
    in their own temp directory (next to the socket) rather than polluting
    ~/.toolrecall (which may be read-only or owned by production).
    """
    import hashlib

    # nosemgrep: insecure-hash-algorithm-md5 — non-crypto lockfile name, socket path only
    digest = hashlib.md5(socket_path.encode("utf-8")).hexdigest()[:16]  # nosemgrep
    if not _should_manage_pid_file(socket_path) and os.path.isabs(socket_path):
        # Hermetic test daemon: place lock file sibling to test socket or in tempdir
        lock_dir = os.path.dirname(os.path.realpath(socket_path))
        return os.path.join(lock_dir, f"daemon-{digest}.lck")
    return os.path.join(os.path.dirname(PID_FILE), f"daemon-{digest}.lck")


def _acquire_instance_lock(socket_path: str):
    """Atomically claim a single-instance lock for this socket.

    Returns an open file object held for the daemon's lifetime, or None
    if another process already holds the lock for this socket.

    Uses fcntl.flock on POSIX / msvcrt.locking on Windows — the OS releases
    the lock automatically when the holding process exits/crashes, so a
    stale lock file can never permanently block a restart (the classic
    pid-file trap).

    NOTE: The returned file object MUST be kept referenced for the
    lifetime of the daemon — the lock is tied to the open file
    description/handle; if the object is garbage collected, the lock is
    silently released (true on both POSIX and Windows).
    """
    if IS_WINDOWS:
        # Windows: byte-range lock via msvcrt.locking instead of fcntl.flock.
        # Previously this branch returned None unconditionally, so every
        # start attempt looked like "already running" and the daemon could
        # never start on Windows (fixed 2026-09-04, handover report 0.8.19).
        import msvcrt

        lock_path = _instance_lock_path(socket_path)
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        # Append mode so we never truncate the file (and thus erase another
        # holder's PID) before we've actually won the lock. msvcrt.locking
        # with LK_NBLCK is non-blocking and raises OSError when held.
        fh = open(lock_path, "a+")
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]  # Windows-only module; no stubs on POSIX
        except OSError:
            fh.close()
            return None
        # Record the owning PID so humans/debuggers can see who holds it.
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    import fcntl

    lock_path = _instance_lock_path(socket_path)
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    # Use append mode so we never truncate the file (and thus erase another
    # holder's PID) before we've actually won the lock. We only truncate+write
    # our own PID after a successful flock.
    fh = open(lock_path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    # Record the owning PID so humans/debuggers can see who holds it.
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def _default_socket_path():
    """Default IPC path: UDS on POSIX, TCP on Windows."""
    from toolrecall.transport import _default_socket_path as _tsp

    return _tsp()


# ─── IPC Server ──────────────────────────────────────────


# ─── A6 bind guard: local-networks-only (default), public = explicit opt-in ──


# ─── A6 remote command allow-list (A6-3, review 2026-09-08) ────
# The ONLY commands a network (TCP) client may invoke, enforced in
# _handle_tcp BEFORE routing. Cache-relevant operations that the
# per-token [network.clients] policy then path-gates individually.
# Deliberately EXCLUDED (local-only): docs_* (knowledge-DB disclosure,
# no allowlist), recall_* (cross-member blob store), mcp_call/mcp_*
# (runs the OPERATOR's multiplexed servers with operator credentials —
# privilege escalation), cache_invalidate/cache_status (cache
# management/info), context_* (per-agent tracker), shutdown/restart
# (daemon lifecycle), cached_browser_*/cached_api_* (store primitives
# — a remote caller can poison shared entries unbound by any path
# policy; local-only until a policy surface exists for them).
REMOTE_ALLOWED_COMMANDS = frozenset(
    {
        "ping",
        "cached_read",
        "cached_shell_exec",
        "cached_terminal",
        "cached_skill",
        "cached_write",  # A6-1 fix: routed through the remote-aware gate
        "cached_patch",  # A6-1 fix: routed through the remote-aware gate
        "cache_refresh_file",
        # Read-only, validator-gated MCP result serving (2026-09-20).
        # Safe to expose where the store primitives are not, because the
        # handler structurally cannot write and cannot reach private rows:
        #   - read-only: no write path exists, so poisoning is impossible
        #     (the store primitives stay local-only for exactly that reason);
        #   - shared namespace ONLY: the command derives its key with
        #     scope="shared", so a local/private row is unreachable;
        #   - validator required: rows without an ETag are refused loudly
        #     rather than served on a clock guess. Phase C measured ~29%
        #     wrong deliveries for clock-based serving vs 0% for
        #     validate-before-serve on a mutating origin, and a wrong result
        #     handed to another agent is the failure mode this design exists
        #     to prevent.
        # Data disclosure is bounded by what the operator explicitly stored in
        # the shared namespace. Rate limiting and per-token policy remain the
        # transport layer's job (see docs/MCP_CACHE_POLICY.md).
        "cached_mcp_serve",
    }
)

# Backwards-compat alias for the import in _handle_tcp.
_REMOTE_ALLOWED_COMMANDS = REMOTE_ALLOWED_COMMANDS


def _is_local_network_bind(host: str) -> bool:
    """True when `host` is a LOCAL network address (A6 hardening).

    Allowed: loopback (127/8, ::1), RFC1918 private (10/8, 172.16/12,
    192.168/16), link-local (169.254/16, fe80::/10), IPv6 ULA (fc00::/7),
    and hostnames that RESOLVE to those (localhost, a VM's internal name).
    Refused: public IPs, wildcard 0.0.0.0/:: (binds every interface incl.
    public), unresolvable names — fail-closed.

    Note: `ipaddress.is_private` is NOT used alone — it also flags
    documentation ranges (192.0.2/24, 198.51.100/24, 203.0.113/24),
    benchmark nets (198.18/15) and IANA special blocks, which are NOT
    local networks. Explicit RFC1918/ULA/link-local/loopback membership
    is the contract.

    Rationale (user requirement 2026-09-08): the shared daemon is a team
    cache; a stray config value must not expose it to the internet. A
    public bind stays possible via [network] allow_public = true —
    explicit and logged at startup.
    """
    import ipaddress as _ip
    import socket as _s

    _LOCAL_NETS = [
        _ip.ip_network("127.0.0.0/8"),
        _ip.ip_network("10.0.0.0/8"),
        _ip.ip_network("172.16.0.0/12"),
        _ip.ip_network("192.168.0.0/16"),
        _ip.ip_network("169.254.0.0/16"),
        _ip.ip_network("::1/128"),
        _ip.ip_network("fe80::/10"),
        _ip.ip_network("fc00::/7"),
    ]

    def _local(ip) -> bool:
        return any(ip in net for net in _LOCAL_NETS)

    hostname = host.strip().lower()
    if hostname in ("", "0.0.0.0", "::", "*"):
        return False  # wildcard = every interface, not "local only"
    try:
        _ip.ip_address(hostname)
        candidates = [hostname]
    except ValueError:
        # Hostname: resolve it. Split-DNS safe — EVERY address must be local.
        try:
            candidates = [str(ai[4][0]) for ai in _s.getaddrinfo(hostname, None)]
        except OSError:
            return False
        if not candidates:
            return False
    for a in candidates:
        try:
            ip = _ip.ip_address(a)
        except ValueError:
            return False
        if not _local(ip):
            return False
    return True


def _fetch_revalidate_once(url: str, etag: str) -> dict | None:
    """One conditional HTTP GET for ETag revalidation (stdlib, no subprocess).

    Mirrors mcp_fetch's security posture exactly: same URL validation
    (SSRF), no redirects, same size cap. Returns the mcp_fetch-style result
    dict — {status: 304, revalidated: True} on unchanged content,
    {status: 200, content, etag} on changed content, None on network
    failure (revalidate_mcp_entry leaves the stale row untouched).
    """
    # Import inside: keeps the daemon's module-import surface unchanged and
    # avoids a daemon↔fetch-tool circular import.
    import importlib.util
    import socket
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, build_opener

    spec = importlib.util.find_spec("toolrecall.mcp_fetch")
    if spec is None or spec.origin is None or spec.loader is None:
        return None
    mcp_fetch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mcp_fetch)  # stdlib-only module; safe to load twice

    try:
        # The fetch server's own SSRF validator (F14) — same posture as the
        # real fetch tool so revalidation can never reach somewhere the
        # plain fetch could not.
        err = mcp_fetch._validate_url(url)
        if err:
            return {"status": 0, "error": err}
        req = Request(url, method="GET")
        req.add_header("User-Agent", "toolrecall-fetch-mcp/0.1")
        req.add_header("If-None-Match", etag)
        opener = build_opener(mcp_fetch._no_redirects())
        try:
            with opener.open(req, timeout=mcp_fetch.TIMEOUT_SECONDS) as resp:
                headers = dict(resp.headers)
                raw = resp.read(mcp_fetch.MAX_CONTENT_BYTES)
                try:
                    content = raw.decode("utf-8")
                except UnicodeDecodeError:
                    content = raw.decode("latin-1", errors="replace")
                return {
                    "status": resp.status,
                    "content": content,
                    "content_type": headers.get("Content-Type", ""),
                    "etag": headers.get("ETag"),
                }
        except HTTPError as e:
            if e.code == 304:
                return {
                    "status": 304,
                    "revalidated": True,
                    "etag": etag,
                }
            return {"status": e.code, "error": str(e.reason)}
    except (URLError, socket.timeout, ConnectionError, OSError):
        return None


def _record_tool_failure_best_effort(
    tool: str, request: object, error_msg: str, *, cfg=None
) -> None:
    """Best-effort recording of failed tool calls into the cross-agent failure ledger."""
    try:
        active_cfg = cfg if cfg is not None else load_config()
        if not bool(active_cfg.get("cache", "failure_ledger", default=True)):
            return
        from toolrecall.failures import record_failure

        agent_id = ""
        if isinstance(request, dict):
            agent_id = str(request.get("agent_id") or request.get("client") or "")
        record_failure(str(tool or ""), str(error_msg or "error"), agent_id=agent_id)
    except Exception as e:
        logging.getLogger("toolrecall.daemon").debug("failure ledger record skipped: %s", e)


def _count_tool_call(tool, handler, request):
    """Run an agent-facing handler and count the call — success or failure.

    Counting failures too is the point: a tool that is called and always errors
    must not look identical to a tool that nobody calls.

    The counter is best-effort by construction (record_tool_call logs and never
    raises), so instrumenting a handler can never turn a working tool call into
    a failed one.
    """
    try:
        result = handler(request)
    except Exception as exc:
        record_tool_call(tool, ok=False)
        _record_tool_failure_best_effort(tool, request, str(exc) or type(exc).__name__)
        raise
    ok = not (isinstance(result, dict) and result.get("error"))
    record_tool_call(tool, ok=ok)
    if not ok:
        err_msg = result.get("error", "") if isinstance(result, dict) else "error"
        _record_tool_failure_best_effort(tool, request, str(err_msg))
    return result


def _warm_gateway_catalog(mux, logger) -> None:
    """Thread target for the gateway warm-up: log the outcome, never raise.

    The pass itself stays synchronous and testable in MCPMultiplexer; this
    wrapper only absorbs the threading consequences. Every outcome is logged —
    there is no silent-swallow path here.
    """
    try:
        outcome = mux.warm_catalog()
    except Exception as e:
        logger.warning("gateway catalog warm-up failed: %s", e)
        return
    logger.info(
        "gateway catalog warm-up: %s started, %s failed",
        len(outcome["started"]),
        len(outcome["failed"]),
    )
    if outcome["failed"]:
        logger.debug("gateway warm-up failures: %s", outcome["failed"])


class DaemonServer(  # noqa: E302 — placed immediately before its section
    CacheHandlersMixin,
    McpHandlersMixin,
    ContextHandlersMixin,
    AdminHandlersMixin,
):
    """IPC server — Unix Domain Socket (POSIX) or TCP (Windows).

    Uses ThreadPoolExecutor for connection handling.
    The transport.py layer handles platform selection automatically.
    """

    def __init__(self, socket_path: str | None = None, *, runtime: RuntimeContext | None = None):
        # Central logging rail (payload-free, redacting, daily rotation).
        # setup_logging() is idempotent and fails soft — safe at every entry.
        from toolrecall.logging_setup import setup_from_config

        cfg = runtime.cfg if runtime is not None else load_config()
        setup_from_config(cfg)
        self.logger = logging.getLogger("toolrecall.daemon")
        self.socket_path = socket_path or _default_socket_path()
        self.runtime = runtime if runtime is not None else RuntimeContext.build(cfg=cfg)
        self.cfg = self.runtime.cfg
        self.security = self.runtime.security
        self.multiplexer = self.runtime.multiplexer
        self._context = self.runtime.context
        # Compaction epoch: a monotone counter bumped when a harness tells us
        # it compacted its transcript (cmd "context_compacted" — e.g. a
        # PreCompact hook). Bridges read it on their next tool response and
        # drop their session-scoped "the agent already holds this" state: the
        # signal is exact, where the stub TTL/call budget can only guess at
        # the compaction horizon. Daemon-wide on purpose — one bridge's
        # compaction invalidates every bridge's assumption.
        self._compaction_epoch = 0
        self._compaction_lock = threading.Lock()
        # Restore persisted tracker state (option A): keeps the checkpoint
        # flow alive across daemon restarts instead of resetting it. TTL
        # gated ([tracker].persist_ttl, default 6h — a read set from a
        # previous session must not describe this session's context) and
        # mtime re-validated inside restore(). Fail-soft: any problem
        # leaves the fresh in-memory tracker as before.
        try:
            _restored = self._context.restore(ttl=self.cfg.tracker_persist_ttl)
            if _restored.get("restored"):
                self.logger.info(
                    "tracker restored from persisted state: %s paths, %s dirty, cp=%s",
                    _restored.get("paths", 0),
                    _restored.get("dirty", 0),
                    _restored.get("reason", "?"),
                )
        except Exception as e:  # noqa: BLE001 — restore is an optimization, never a boot gate
            warnings.warn(f"ToolRecall: tracker state restore skipped: {e}")
        # Startup checkpoint: banks nothing (read set is empty) and does
        # NOT arm the flow — armed only becomes true on an agent-driven
        # checkpoint, so the TUI can distinguish "daemon restarted" from
        # "flow actively driven". AFTER restore(): the restored state keeps
        # its checkpoint counter/armed flag, and this call banks nothing
        # extra (a restored read set that was already banked is guarded by
        # the restored _banked set; a restored-but-unbanked read set banks
        # exactly once here, same as it would have on the pre-restart side).
        self._context.set_checkpoint(name="daemon_start", armed=False)
        self._server: socket.socket | None = None
        self._running = False
        # Set by the auto-update refresher: the process was stopped ON PURPOSE
        # so a supervisor starts the new version (see _exit_if_restart_requested).
        self.restart_requested = False
        # ⚠ ThreadPoolExecutor is NOT created here — it must be created AFTER
        # fork() to avoid corrupted locks in the child process.
        # See _init_post_fork() which is called from start().
        self._executor: ThreadPoolExecutor | None = None
        # Monotonic request counter for the per-request trace log (req=N).
        self._req_counter = itertools.count(1)

    def _run_periodic_gc(self):
        """Runs garbage collection every 4 hours in a background thread."""
        from toolrecall.cache import garbage_collect

        while self._running:
            # Sleep in small increments so we can exit instantly on stop()
            for _ in range(14400):  # 4 hours
                if not self._running:
                    return
                time.sleep(1)
            try:
                garbage_collect()
            except Exception as e:  # noqa: BLE001 — never break the loop, but never hide it
                # A silently failing GC is how dead rows accumulate unnoticed: the
                # api_cache backlog this function now purges went unreported for weeks
                # (12,281 expired rows, 1,103 MB of a 1,190 MB file).
                self.logger.warning("periodic cache GC failed: %s", e)

    def _run_periodic_checkpoint(self):
        """Checkpoint the SQLite WAL into the main DB every 60 seconds.

        WAL mode keeps committed frames in ``-wal`` until merged into the
        main ``.db`` file. If the daemon dies without a checkpoint — or
        ``-wal``/``-shm`` sidecars were unlinked by a competing process —
        every entry still in the WAL is lost. A 60s checkpoint bounds that
        loss to the last minute; the shutdown checkpoint in ``stop()``
        makes normal stops lossless.
        """
        from toolrecall._db import db_checkpoint

        while self._running:
            for _ in range(60):  # 60 seconds
                if not self._running:
                    return
                time.sleep(1)
            # Tracker snapshot piggybacks on this cadence (crash insurance):
            # a SIGKILL/OOM only loses the last 60s of read/dirty tracking,
            # not the whole flow. Must run BEFORE db_checkpoint so the row
            # is inside the WAL that's about to be merged.
            try:
                self._context.snapshot()
            except Exception as e:  # noqa: BLE001 — insurance, never break the loop
                self.logger.debug("periodic tracker snapshot failed: %s", e)
            try:
                db_checkpoint(truncate=True)
            except Exception as e:  # noqa: BLE001 — never break the loop, but never hide it
                # Visibility matters more than usual here: the commit path no
                # longer auto-checkpoints (storage/sqlite.py sets
                # wal_autocheckpoint=0), so THIS thread is what bounds the WAL.
                # A silently failing checkpoint would mean unbounded -wal growth
                # with no signal at all.
                self.logger.warning("periodic WAL checkpoint failed: %s", e)

    def _run_update_refresher(self):
        """Periodic PyPI check in a background thread (interval-gated).

        The CLI hook only runs when a user types a command — agent-driven
        setups can go weeks without one, and with auto_apply = false the
        notify-only path then has nothing to notify about. This keeps
        latest_seen fresh so the hint channel has current data. Honors the
        same [update] enabled gate; failures just mean a stale latest_seen.
        First attempt 60s after start (let the daemon boot cleanly); the
        updater's own interval gate makes every attempt cheap — real
        network happens at most once per check_interval_hours.
        """
        from toolrecall import updater

        first = True
        while self._running:
            wait = 60 if first else 3600
            first = False
            # Sleep in 1s slices so daemon shutdown isn't delayed.
            for _ in range(wait):
                if not self._running:
                    return
                time.sleep(1)
            try:
                cfg = getattr(self, "cfg", None) or load_config()
                if updater._update_enabled(cfg):
                    latest = updater.check_for_update(cfg)
                    if latest and cfg.update_auto_apply and not updater._is_editable_install():
                        if updater.apply_update(latest):
                            logging.getLogger("toolrecall.daemon").info(
                                "auto-updated to v%s; exiting so the supervisor restarts the daemon",
                                latest,
                            )
                            self.restart_requested = True
                            self.stop()
                            return
            except Exception:  # noqa: BLE001 — refresher is best-effort
                pass

    def _start_sync_worker(self):
        """Start the storage-sync background thread (backend-agnostic).

        Whether sync applies at all is the storage layer's call — the
        daemon only asks storage.sync_configured(cfg), which encodes the
        full opt-in policy (capability AND explicit enable, default off,
        AND credentials). The daemon never imports a backend module.
        """
        from toolrecall.storage import sync_configured

        cfg = self.cfg
        if not sync_configured(cfg):
            return  # backend has no sync, or user hasn't opted in
        interval = cfg.libsql_sync_interval
        if interval <= 0:
            return

        def _sync_loop():
            """Periodically sync the embedded replica via the singleton connection."""
            from toolrecall._db import db_sync

            logger = logging.getLogger("toolrecall.daemon.sync")
            backoff = interval

            while self._running:
                try:
                    if db_sync():
                        backoff = interval  # reset after success
                except Exception as e:
                    logger.warning(
                        "storage sync failed (%s: %.120s) — retrying in %ds",
                        type(e).__name__,
                        str(e),
                        backoff,
                    )
                    backoff = min(backoff * 2, 3600)  # exponential backoff, cap 1h
                # Sleep in 1s slices so daemon shutdown isn't delayed
                # by up to a full sync interval.
                slept = 0
                while self._running and slept < backoff:
                    time.sleep(1)
                    slept += 1

        thread = threading.Thread(target=_sync_loop, daemon=True, name="Storage-Sync")
        thread.start()
        print(f"  storage sync: enabled, every {interval}s")

    # ─── Network listener (A6: shared team daemon, opt-in) ───

    def _should_start_network_listener(self) -> bool:
        """A6 gate: TCP listener starts ONLY on explicit opt-in + auth.

        enabled=false → never. enabled=true but NO token anywhere (neither
        shared [network].token nor any [network.clients.*].token) → never
        (a network daemon without auth must not exist); start() prints
        why. Everything defaults off, so a config without [network] is
        byte-identical to pre-A6 behavior.
        """
        if not self.cfg.network_enabled:
            return False
        if self.cfg.network_token:
            return True
        # A6-4: per-member tokens count as auth.
        return any(
            isinstance(e, dict) and e.get("token") for e in self.cfg.network_clients.values()
        )

    def _network_tokens(self) -> dict:
        """{token-bytes: token-id} for the auth handshake.

        A6-4 (review): per-member tokens. Each [network.clients."<id>"]
        entry may carry its own `token`; a token in the members table
        SHADOWS the single shared [network].token (removing a member's
        entry revokes them). With no member tokens configured, the
        single shared token maps to the "network-client" id (back-compat).
        """
        tokens: dict[bytes, str] = {}
        for member_id, entry in self.cfg.network_clients.items():
            t = entry.get("token") if isinstance(entry, dict) else None
            if t:
                tokens[t.encode() if isinstance(t, str) else t] = str(member_id)
        if tokens:
            return tokens
        # Single-token deployments: one shared token, one id.
        return {self.cfg.network_token: "network-client"}

    def _member_ns(self, token_id: str) -> str:
        """A6-7 cache namespace for a remote member's WRITES.

        - private_writes=true  → member-level ns ("m:<id>"): full isolation,
          the member's writes/reads never touch any other member's entries.
        - default              → scope-level ns ("s:<sha256(allowed_paths)>"):
          members with an IDENTICAL scope share a namespace (they already
          trust each other's writes — same paths, same policy), while a
          member with a different scope can never collide with them. The
          GLOBAL namespace stays reserved for local (operator) traffic,
          which is the trusted warming source for the team cache.
        """
        entry = self.cfg.network_clients.get(token_id, {})
        if not isinstance(entry, dict):
            return ""
        if entry.get("private_writes"):
            return f"m:{token_id}"
        scope = entry.get("allowed_paths", [])
        from toolrecall.keys import digest16

        scope_json = json.dumps(sorted(scope), sort_keys=True).encode()
        return "s:" + digest16(scope_json)

    def _run_tcp_listener(self, host: str, port: int):
        """Accept loop for the TCP listener. Runs in its own thread.

        One bad connection must never take the listener down: every
        per-connection failure is caught, logged (outcome only, payload-
        free), and the loop continues.
        """
        from toolrecall import network_tls as nt

        # Local-networks-only guard (A6 hardening, default ON): refuse a
        # public bind unless [network] allow_public = true. Loopback,
        # RFC1918, link-local, ULA always pass.
        if not self.cfg.network_allow_public and not _is_local_network_bind(host):
            print(
                f"  ⚠️  Network daemon REFUSED to bind {host}: not a local "
                f"network address (loopback/RFC1918/link-local/ULA only). "
                f"To bind a public address deliberately, set "
                f"[network] allow_public = true — and pair it with "
                f"tls = true (SECURITY.md §9)."
            )
            self.logger.warning(
                "network listener refused: bind=%s not local, allow_public=false", host
            )
            return

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind((host, port))
        except OSError as e:
            print(f"  ⚠️  Network listener failed to bind {host}:{port}: {e}")
            return
        srv.listen(16)
        self._tcp_srv = srv
        actual_port = srv.getsockname()[1]
        tls_desc = "TLS" if self.cfg.network_tls else "HMAC-only"
        print(
            f"  Network daemon: tcp://{host}:{actual_port} ({tls_desc}, "
            f"token auth — remote requests run under the daemon's policy)"
        )
        # A6-2 fail-closed (review 2026-09-08): a non-loopback bind without
        # TLS serves cache CONTENTS in cleartext over the LAN. HMAC protects
        # the token, not the data. Refuse rather than warn.
        if not self.cfg.network_tls and host not in ("127.0.0.1", "::1", "localhost"):
            print(
                f"  ⚠️  Network daemon SHUTTING DOWN: tls=false on a non-loopback "
                f"bind ({host}). HMAC authenticates but does NOT encrypt — "
                f"cache contents would cross the LAN in cleartext. Set "
                f"[network] tls = true (+ tls_cert/tls_key), or bind 127.0.0.1."
            )
            self.logger.warning("network listener refused: non-loopback bind %s without TLS", host)
            try:
                srv.close()
            except OSError:
                pass
            self._tcp_srv = None  # type: ignore[assignment]  # shutdown reads it via getattr(..., None)
            return
        self._tcp_port = actual_port

        tokens = self._network_tokens()
        tls_ctx = None
        if self.cfg.network_tls:
            try:
                tls_ctx = nt.server_context(self.cfg.network_tls_cert, self.cfg.network_tls_key)
            except nt.TLSConfigError as e:
                print(f"  ⚠️  Network TLS disabled: {e}")
                tls_ctx = None

        while self._running:
            try:
                srv.settimeout(1.0)
                conn, addr = srv.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                break  # listener closed
            if self._executor is not None:
                self._executor.submit(self._handle_tcp, conn, tokens, tls_ctx)
        try:
            srv.close()
        except OSError:
            pass

    def _handle_tcp(self, conn: socket.socket, tokens: dict | None = None, tls_ctx=None):
        """Handle one remote connection: TLS wrap (optional) → HMAC auth →
        same framed request loop as the UDS path.

        Identity: after auth, EVERY request's "client" field is over-
        written with the authenticated token-id — a remote caller cannot
        inherit another agent's [mcp.clients] policy by asserting its
        name (A4 spoof-proofing at the transport boundary).
        """
        from toolrecall import network_auth as na

        if tokens is None:
            tokens = self._network_tokens()

        request = None
        try:
            if tls_ctx is not None:
                from toolrecall import network_tls as _nt

                conn = _nt.wrap_server(conn, tls_ctx)
            token_id = na.server_handshake(conn, tokens)
        except Exception:
            # Auth failure / TLS failure / mid-handshake disconnect:
            # outcome-only log, no payload, connection dropped.
            self.logger.info("net outcome=auth_rejected")
            try:
                conn.close()
            except OSError:
                pass
            return

        try:
            conn.settimeout(30.0)
            while True:
                request = receive_message(conn)
                if request is None:
                    break
                # ── Identity override (A6 security boundary) ──
                request["client"] = token_id
                # Mark as remote: policy resolves from [network.clients]
                # only (per-request flag — the UDS path is unaffected)
                request["_remote"] = True
                # A6-7: the member's write namespace travels with every
                # request — cache writes land under their scope (or
                # member-level for private_writes=true), never global.
                request["_ns"] = self._member_ns(token_id)
                # ── Remote command allow-list (A6-3, review 2026-09-08) ──
                # One choke point BEFORE routing: a remote caller may only
                # invoke the cache-relevant commands. Everything else —
                # docs_*, recall_*, mcp_* (operator credentials!), cache
                # management, context tracker, shutdown/restart — is
                # local-only. Default-deny: a NEW handler added to _route
                # is NOT remote-reachable until listed here deliberately.
                if request.get("cmd") not in _REMOTE_ALLOWED_COMMANDS:
                    self.logger.info(
                        "net cmd=%s outcome=remote_denied (not in remote allow-list)",
                        request.get("cmd", "?"),
                    )
                    send_message(
                        conn,
                        {
                            "error": (
                                f"remote_denied: '{request.get('cmd')}' is not "
                                "available to network clients (local-only command). "
                                "See SECURITY.md §9.2."
                            )
                        },
                    )
                    continue
                # Protocol version gate — identical to the UDS path.
                req_v = request.get("v", 1)
                try:
                    req_v = int(req_v)
                except (TypeError, ValueError):
                    req_v = 1
                if req_v > PROTOCOL_VERSION and request.get("cmd") != "ping":
                    send_message(
                        conn,
                        {
                            "error": (
                                f"protocol_version_mismatch: client wire v{req_v} > "
                                f"daemon v{PROTOCOL_VERSION}. Upgrade the daemon: "
                                f"pip install --upgrade toolrecall"
                            ),
                            "daemon_protocol_version": PROTOCOL_VERSION,
                        },
                    )
                    break
                request_id = next(self._req_counter)
                t0 = time.perf_counter()
                response = self._route(request)
                _dt_ms = (time.perf_counter() - t0) * 1000
                if "error" in response:
                    self.logger.info(
                        "net req=%d cmd=%s outcome=error dur=%.1fms err=%s",
                        request_id,
                        request.get("cmd", "?"),
                        _dt_ms,
                        str(response.get("error", ""))[:120],
                    )
                else:
                    self.logger.info(
                        "net req=%d cmd=%s outcome=ok dur=%.1fms",
                        request_id,
                        request.get("cmd", "?"),
                        _dt_ms,
                    )
                send_message(conn, response)
        except (
            socket.timeout,
            json.JSONDecodeError,
            ConnectionResetError,
            BrokenPipeError,
            OSError,
        ):
            pass
        except Exception:
            self.logger.exception(
                "net req cmd=%s handler crashed", request.get("cmd", "?") if request else "?"
            )
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def start(self):
        """Start the IPC server (blocking). Must be called AFTER fork()."""
        # Lazy-init ThreadPoolExecutor AFTER fork — avoids corrupted locks
        executor = self._executor = ThreadPoolExecutor(
            max_workers=16, thread_name_prefix="TRWorker"
        )

        try:
            server = self._server = create_socket(self.socket_path)
            bind_socket(server, self.socket_path)
            server.listen(10)

            self._running = True

            transport_type = "TCP" if IS_WINDOWS else "UDS"
            print(f"ToolRecall Daemon v{__version__}")
            print(f"  Transport: {transport_type} at {self.socket_path}")
            print(f"  PID: {os.getpid()}")
            print(
                f"  Path allowlist: {', '.join(self.security.allowed_paths) if self.security.allowed_paths else 'NONE (default-deny)'}"
            )
            print(f"  Terminal: {'ENABLED' if self.security.allow_terminal else 'DISABLED'}")
            print(f"  Invalidate: {'ENABLED' if self.security.allow_invalidate else 'DISABLED'}")

            # Start MCP Multiplexer (lazy — no servers started yet)
            if self.cfg.mcp_multiplex_enabled:
                print("\nMCP Multiplexer:")
                self.multiplexer.start()
                # Gateway discovery needs one server start before it has
                # anything to advertise: the catalog persists across restarts,
                # but a fresh install (or a removed catalog) would otherwise
                # list nothing, never be called, and therefore never start
                # anything. Run here in start() (never in __init__) and skip
                # for hermetic test daemons so unit/e2e runs never spawn real
                # user-configured MCP servers (e.g. uvx sqlite against the
                # live cache DB) and race test teardown.
                if self.multiplexer.gateway_enabled and _should_manage_pid_file(self.socket_path):
                    threading.Thread(
                        target=_warm_gateway_catalog,
                        args=(self.multiplexer, self.logger),
                        daemon=True,
                        name="tr-mcp-warmup",
                    ).start()
            print("")

            # Start forward proxy (caches API responses) in daemon thread.
            # Hermetic test daemons bind ephemeral port 0 unless TOOLRECALL_FORWARD_PORT
            # is explicitly set, so e2e runs never collide with production :8569.
            try:
                from toolrecall.proxy import run_forward_proxy

                is_hermetic = not _should_manage_pid_file(self.socket_path)
                fp_port = (
                    0 if (is_hermetic and "TOOLRECALL_FORWARD_PORT" not in os.environ) else None
                )
                fp_thread = threading.Thread(
                    target=run_forward_proxy,
                    kwargs={"port": fp_port, "keep_retrying": True},
                    daemon=True,
                    name="ForwardProxy",
                )
                fp_thread.start()
            except Exception as e:
                print(f"  ⚠️  Forward proxy failed to start: {e}")
                print("     API response caching on :8569 is unavailable.")

            # Start shared network daemon (A6) — opt-in, default OFF.
            if self._should_start_network_listener():
                self._tcp_thread = threading.Thread(
                    target=self._run_tcp_listener,
                    args=(self.cfg.network_bind, self.cfg.network_port),
                    daemon=True,
                    name="NetworkListener",
                )
                self._tcp_thread.start()
            elif self.cfg.network_enabled and not self._should_start_network_listener():
                print(
                    "  ⚠️  [network] enabled but no token — network daemon NOT "
                    "started. Set TOOLRECALL_NETWORK_TOKEN (or [network].token), "
                    'or give a [network.clients."<id>"] entry its own token. '
                    "A network daemon without auth must not exist."
                )

            # Start periodic GC background thread
            self._gc_thread = threading.Thread(target=self._run_periodic_gc, daemon=True)
            self._gc_thread.start()

            # Durability: periodically merge the WAL into the main DB so a
            # crash loses at most the last minute of cache writes.
            self._checkpoint_thread = threading.Thread(
                target=self._run_periodic_checkpoint, daemon=True
            )
            self._checkpoint_thread.start()

            # Start storage sync background worker (backend decides; opt-in)
            self._start_sync_worker()

            # Update refresher: keeps latest_seen current so the agent-facing
            # hint channel (update_pending_hint) has data even when the user
            # never runs the CLI. Interval-gated by the updater state file.
            if self.cfg.update_enabled:
                self._update_thread = threading.Thread(
                    target=self._run_update_refresher, daemon=True, name="Update-Refresher"
                )
                self._update_thread.start()

            # Set a accept timeout so the main loop periodically checks
            # self._running instead of blocking forever on accept().
            # Without this, SIGTERM → stop() → _server.close() does NOT
            # reliably unblock accept() on Linux (closing a socket from
            # another thread doesn't interrupt a blocked accept syscall).
            # The daemon then hangs until systemd's TimeoutStopSec (90s)
            # expires and SIGKILLs it, leaving the service in "failed" state.
            server.settimeout(1.0)

            while self._running:
                try:
                    conn, addr = server.accept()
                    executor.submit(self._handle, conn)
                except socket.timeout:
                    continue  # No connection — loop back and check _running
                except OSError:
                    break  # Server closed

        except BaseException:
            # Ensure cleanup on any crash so we don't leave stale socket
            self.stop()
            raise

    def stop(self):
        """Graceful shutdown."""
        self._running = False
        if self._executor:
            self._executor.shutdown(wait=False)
        # Tracker snapshot (option A) BEFORE the WAL checkpoint: the row is
        # written through _db(), and the truncate-checkpoint below merges
        # those WAL frames into the main DB — so the tracker state survives
        # even if -wal/-shm sidecars are later unlinked by a competitor.
        try:
            _snap = self._context.snapshot()
            if _snap.get("saved"):
                self.logger.info(
                    "tracker snapshot saved: %s read paths, %s dirty, cp=%s",
                    _snap.get("paths", 0),
                    _snap.get("dirty", 0),
                    _snap.get("checkpoint", 0),
                )
        except Exception as e:  # noqa: BLE001 — shutdown must never abort on snapshot failure
            warnings.warn(f"ToolRecall: tracker snapshot failed during shutdown: {e}")
        # Durability: merge WAL frames into the main DB before we unlink
        # anything or exit, so every committed cache entry survives the
        # daemon's shutdown — even if the -wal/-shm sidecars were unlinked
        # by a competing process that opened the same DB.
        try:
            from toolrecall._db import db_checkpoint

            db_checkpoint(truncate=True)
        except Exception as e:  # noqa: BLE001 — shutdown must never abort on checkpoint failure
            warnings.warn(f"ToolRecall: shutdown checkpoint failed: {e}")
        self.multiplexer.shutdown()
        try:
            if self._server is not None:  # stop() before start() bound a socket
                self._server.close()
        except Exception as e:  # noqa: BLE001 — shutdown must never abort mid-teardown
            warnings.warn(f"ToolRecall: server close failed during shutdown: {e}")
        # A6: close the TCP listener too (it loops on _running, but close()
        # unblocks a pending accept() immediately).
        tcp_srv = getattr(self, "_tcp_srv", None)
        if tcp_srv is not None:
            try:
                tcp_srv.close()
            except Exception:
                pass
        # Clean up socket file (UDS only — TCP sockets aren't files)
        if not IS_WINDOWS:
            try:
                os.unlink(self.socket_path)
            except Exception:
                pass
        print("ToolRecall Daemon stopped.")

    def _handle(self, conn: socket.socket):
        """Handle one client connection."""
        try:
            conn.settimeout(30.0)
            request = receive_message(conn)
            if request is None:
                conn.close()
                return
            # Protocol version gate (constitution VI): reject requests from a
            # NEWER major wire version with a clear error instead of
            # misparsing unknown fields. Same/older versions pass — backward
            # compatibility is the contract. "ping" bypasses the gate so a
            # client can always discover the daemon's version.
            req_v = request.get("v", 1)
            try:
                req_v = int(req_v)
            except (TypeError, ValueError):
                req_v = 1
            if req_v > PROTOCOL_VERSION and request.get("cmd") != "ping":
                send_message(
                    conn,
                    {
                        "error": (
                            f"protocol_version_mismatch: client wire v{req_v} > "
                            f"daemon v{PROTOCOL_VERSION}. Upgrade the daemon: "
                            f"pip install --upgrade toolrecall"
                        ),
                        "daemon_protocol_version": PROTOCOL_VERSION,
                    },
                )
                conn.close()
                return
            request_id = next(self._req_counter)
            t0 = time.perf_counter()
            response = self._route(request)
            _dt_ms = (time.perf_counter() - t0) * 1000
            # One payload-free INFO line per request: outcome + duration only.
            # Args/response bodies are never logged (sensitive-data no-go).
            if "error" in response:
                self.logger.info(
                    "req=%d cmd=%s outcome=error dur=%.1fms err=%s",
                    request_id,
                    request.get("cmd", "?"),
                    _dt_ms,
                    str(response.get("error", ""))[:120],
                )
            else:
                self.logger.info(
                    "req=%d cmd=%s outcome=ok dur=%.1fms",
                    request_id,
                    request.get("cmd", "?"),
                    _dt_ms,
                )
            send_message(conn, response)
        except (socket.timeout, json.JSONDecodeError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as e:
            # Unexpected handler crash: respond to the client, and record the
            # traceback in the log (previously silently swallowed).
            self.logger.exception(
                "req cmd=%s handler crashed", request.get("cmd", "?") if request else "?"
            )
            try:
                send_message(conn, {"error": str(e)})
            except Exception:
                pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # cmd → handler method name, resolved with getattr at call time (a test or
    # subclass can replace a handler on the instance). Adding a command means
    # adding a row here; tests/test_daemon_route_table.py checks every row
    # names a real method. Remote callers are filtered earlier, by
    # _REMOTE_ALLOWED_COMMANDS — a new row is NOT remote-reachable by default.
    _ROUTES: dict[str, str] = {
        "cached_read": "_handle_read",
        "cached_shell_exec": "_handle_shell_exec",
        "cached_terminal": "_handle_terminal",
        "cached_skill": "_handle_skill",
        "cached_write": "_handle_write",
        "cached_patch": "_handle_patch",
        "docs_search": "_handle_docs_search",
        "docs_get_page": "_handle_docs_get_page",
        "cache_status": "_handle_status",
        "cache_internals": "_handle_cache_internals",
        "cache_invalidate": "_handle_invalidate",
        "dedup_tokens": "_handle_dedup_tokens",
        "stub_declined": "_handle_stub_declined",
        "local_hits": "_handle_local_hits",
        "work_store": "_handle_work_store",
        "work_lookup": "_handle_work_lookup",
        "cache_refresh_file": "_handle_refresh_file",
        "mcp_call": "_handle_mcp_call",
        "mcp_list_servers": "_handle_mcp_list_servers",
        "mcp_tools_catalog": "_handle_mcp_tools_catalog",
        "cached_mcp_check": "_handle_mcp_check",
        "cached_mcp_serve": "_handle_mcp_serve",
        "cached_mcp_store": "_handle_mcp_store",
        "cached_browser_check": "_handle_browser_check",
        "cached_browser_store": "_handle_browser_store",
        "cached_api_check": "_handle_api_check",
        "cached_api_store": "_handle_api_store",
        "cached_api_forget": "_handle_api_forget",
        "ping": "_handle_ping",
        "shutdown": "_route_shutdown",
        "restart": "_handle_restart",
        "context_set_checkpoint": "_handle_context_set_checkpoint",
        "context_arm": "_handle_context_arm",
        "context_get_dirty": "_handle_context_get_dirty",
        "context_get_hint": "_handle_context_get_hint",
        "update_pending_hint": "_handle_update_pending_hint",
        "context_get_stale": "_handle_context_get_stale",
        "context_get_stats": "_handle_context_get_stats",
        "context_reset": "_handle_context_reset",
        "context_compacted": "_handle_context_compacted",
        "context_get_manifest": "_handle_context_get_manifest",
        "context_get_anchors": "_handle_context_get_anchors",
        "context_attribute_turn": "_handle_context_attribute_turn",
        "failures_search": "_handle_failures_search",
        "failures_resolve": "_handle_failures_resolve",
        "egress_event": "_handle_egress_event",
        "recall_store": "_handle_recall_store",
        "recall_get": "_handle_recall_get",
        "recall_stats": "_handle_recall_stats",
        "spill_output": "_handle_spill_output",
    }
    # Agent-facing tools whose calls are counted for `toolrecall tool-usage`.
    _COUNTED_ROUTES: frozenset[str] = frozenset(
        {
            "docs_search",
            "docs_get_page",
            "cache_status",
            "mcp_call",
            "mcp_list_servers",
        }
    )

    def _route_shutdown(self, request: dict) -> dict:
        # Graceful shutdown — clean up PID, socket, then exit
        self._handle_shutdown()
        return {"result": "Shutting down"}

    def _route(self, request: dict) -> dict:
        """Route a request to the appropriate handler."""
        cmd = request.get("cmd", "")

        # Transport-driven arming: any client that identifies itself with an
        # agent_id is an agent session, so the flow arms on its first request.
        # This keeps activation independent of harness-specific hooks AND of the
        # agent calling context_set_checkpoint every turn (a convention no
        # shipped harness follows — live 2026-11-11: agent_armed=false after 61
        # days while the benchmark harness that does call it reported 7.4×).
        # No extra request, no extra state on the client: the arming rides on
        # the traffic that was going to happen anyway.
        if request.get("agent_id") and not self._context.is_armed():
            self._context.arm(source=cmd)

        try:
            name = self._ROUTES.get(cmd)
            if name is None:
                return {"error": f"Unknown command: {cmd}"}
            handler = getattr(self, name)
            if cmd in self._COUNTED_ROUTES:
                return _count_tool_call(cmd, handler, request)
            return handler(request)
        except Exception as e:
            return {"error": str(e)}


# ─── Entry Points ─────────────────────────────────────────

_server_instance = None
# Keeps the flock'd single-instance lock file object referenced for the
# daemon's lifetime. If this went out of scope / got GC'd, the lock would
# be silently released and a duplicate daemon could start. On POSIX the
# fd is inherited across fork() by the daemonized child (which is the one
# that keeps running), so the child holds it for the whole process life.
_instance_lock_fh = None


def _release_instance_lock() -> None:
    """Unlink this daemon's instance-lock file and close the fd.

    flock is released by the OS on any exit (clean or crash), but the lock
    FILE is left behind — keyed per-socket-path, so e2e test daemons on temp
    sockets each accumulate one orphaned file in ~/.toolrecall. Graceful
    shutdown (SIGTERM/SIGINT) unlinks its own file; crash leftovers are
    harmless (the flock is gone) and cleaned by `rm ~/.toolrecall/daemon-*.lck`.
    """
    global _instance_lock_fh
    if _instance_lock_fh is None:
        return
    log = logging.getLogger(__name__)
    try:
        os.unlink(_instance_lock_fh.name)
    except OSError as e:
        # Already gone / raced with a cleanup — expected during shutdown, not fatal.
        log.debug("instance-lock unlink skipped: %s", e)
    try:
        _instance_lock_fh.close()
    except OSError as e:
        log.debug("instance-lock close failed: %s", e)
    _instance_lock_fh = None


# Exit status for "stopped on purpose, please start me again". Non-zero because
# the shipped systemd units use Restart=on-failure, which does NOT restart a
# clean exit(0) — an auto-updated daemon would otherwise stay down until the
# next manual start. 75 is sysexits EX_TEMPFAIL.
EXIT_RESTART_REQUESTED = 75


def _exit_if_restart_requested(server) -> None:
    """Turn a deliberate restart request (auto-update) into EXIT_RESTART_REQUESTED."""
    if getattr(server, "restart_requested", False):
        sys.exit(EXIT_RESTART_REQUESTED)


def _signal_handler(signum, frame):
    """Handle SIGTERM/SIGINT for graceful shutdown."""
    if _server_instance:
        _server_instance.stop()
    _release_instance_lock()
    sys.exit(0)


def _warn_on_env_path_overrides() -> None:
    """Print a warning when TOOLRECALL_* path overrides point at missing files.

    Catches the escaped-daemon failure mode: a daemon launched from a test
    (or any foreign context) inherits env overrides like
    TOOLRECALL_KNOWLEDGE_DB pointing at a temp file that no longer exists.
    The daemon then starts "successfully" but every knowledge-tier call
    reports "No knowledge database found". Visible at startup beats silent.
    """
    for var, label in (
        ("TOOLRECALL_CACHE_DB", "cache DB"),
        ("TOOLRECALL_KNOWLEDGE_DB", "knowledge DB"),
        ("TOOLRECALL_CONFIG", "config"),
    ):
        val = os.environ.get(var)
        if val and not os.path.exists(os.path.expanduser(val)):
            print(
                f"[toolrecall] WARNING: {var}={val} is set but the file does "
                f"not exist — the {label} will be unavailable. If this daemon "
                f"was auto-started from a test or another project's "
                f"environment, restart it from a clean shell or systemd.",
                file=sys.stderr,
                flush=True,
            )


def _sweep_stale_lock_files() -> int:
    """Unlink orphaned daemon-*.lck files from dead holders (startup sweep).

    ``_acquire_instance_lock`` keys the file on the socket path and the OS
    releases the flock when the holder dies — but SIGKILL/crash (and e2e
    kill-path teardown) leaves the FILE behind forever. Healthcheck then
    warns on exactly those orphans. The holder PID is written inside each
    file after a successful flock, so at startup we can safely unlink any
    lock whose recorded PID is no longer alive: a live holder's file is
    never touched, and a file whose flock we can still take is by
    definition unheld (belt-and-braces: flock it non-blocking first).

    Returns the number of files removed. Runs BEFORE our own lock is
    acquired, so a failure here never blocks daemon start.

    Safety rule (fixed 2026-09-08): a lock file is only removed when its
    flock can actually be taken non-blocking. The recorded-PID check alone
    is insufficient — e.g. the holder's /proc entry can be unreadable in
    other mount namespaces (containers), or the file can have been
    recreated after a manual `rm daemon-*.lck` while the true holder still
    flocks the original (now orphaned) inode. A file we can flock is by
    definition unheld; a file we cannot flock has a live owner and MUST be
    left alone, regardless of what its recorded PID says.
    """
    import fcntl as _fcntl
    import glob as _glob

    lock_dir = os.path.dirname(PID_FILE)
    log = logging.getLogger(__name__)
    removed = 0
    for path in _glob.glob(os.path.join(lock_dir, "daemon-*.lck")):
        # Belt-and-braces: try to flock the file non-blocking first. If the
        # flock succeeds the file is unheld — safe to remove. If it raises,
        # a live process holds it: never touch the file, whatever the
        # recorded PID says (PID reuse and cross-namespace reads lie; the
        # kernel lock cannot).
        try:
            fh = open(path, "a+")
        except OSError as e:
            log.debug("lock-file sweep skipped %s: %s", path, e)
            continue
        try:
            try:
                _fcntl.flock(fh, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except OSError:
                continue  # held by a live process — leave it alone
            try:
                os.unlink(path)
                removed += 1
            except FileNotFoundError:
                pass  # raced with another sweeper — that's the success case
            except OSError as e:
                log.debug("lock-file sweep skipped %s: %s", path, e)
        finally:
            fh.close()
    return removed


def run_daemon(socket_path: str | None = None, foreground: bool = False):
    """Start the ToolRecall daemon."""
    global _server_instance, _instance_lock_fh

    # Strip local source tree from sys.path — ensures we import from
    # site-packages (pip-installed) when running inside a venv whose
    # cwd/pyvenv.cfg leaks the project dir ahead of site-packages.
    # Uses __file__ to find the package dir dynamically (not hardcoded).
    import sys as _sys

    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _sys.path = [p for p in _sys.path if _pkg_dir not in p]

    # Surface inherited-but-dead env overrides early (escaped-daemon guard)
    _warn_on_env_path_overrides()

    if not socket_path:
        socket_path = _default_socket_path()

    # ── Stale lock-file sweep ─────────────────────────────────
    # SIGKILL/crash orphans daemon-*.lck files keyed on dead sockets; the
    # flock is gone but the file accumulates. Sweep (best-effort, never
    # fatal) BEFORE acquiring our own lock.
    try:
        _swept = _sweep_stale_lock_files()
        if _swept:
            _sweep_log = logging.getLogger(__name__)
            _sweep_log.info("startup sweep removed %d stale lock file(s)", _swept)
    except OSError as e:
        logging.getLogger(__name__).warning("startup lock-file sweep failed (continuing): %s", e)

    # ── Single-instance guard (atomic, flock-based) ──────────
    # flock is an atomic OS lock that (a) serializes two racing start
    # attempts so only one wins, and (b) is auto-released when the holder
    # dies — no stale-lock trap. Without this, repeated `daemon` calls can
    # stack orphaned instances: each rebinds the socket path while older
    # processes keep running on fd 6. Keyed on the socket path, so e2e
    # tests binding a distinct temp socket get their own independent lock.
    _instance_lock_fh = _acquire_instance_lock(socket_path)
    if _instance_lock_fh is None:
        lock_path = _instance_lock_path(socket_path)
        try:
            with open(lock_path) as _lf:
                holder = _lf.read().strip()
        except OSError:
            holder = "?"
        print(
            f"ToolRecall Daemon already running (lock held by PID {holder}) — refusing duplicate."
        )
        sys.exit(0)

    # ── Live-socket ownership check ──────────────────────────
    # The flock guard is inode-based: if a previous holder's lock FILE was
    # deleted while it ran (manual `rm daemon-*.lck`, runbook line), the old
    # daemon keeps listening on the live socket while we successfully flock a
    # freshly created lock file. bind_socket() below would then UNLINK the
    # live socket and steal the path, leaving TWO serving daemons — the exact
    # 3-proc leak seen 2026-09-08 (pipx copy on orphaned socket inode).
    # Defense: if the socket path already has a reachable live listener, do
    # NOT rebind. Exit cleanly (0): the shipped units use Restart=on-failure,
    # so a clean exit settles instead of crash-looping — whichever copy starts
    # first owns the socket, later copies attach-detect and stand down
    # (self-heal by converging).
    if not IS_WINDOWS and os.path.exists(socket_path):
        from toolrecall.client import _probe_socket_alive

        if _probe_socket_alive(socket_path):
            print(
                f"ToolRecall Daemon already serving on {socket_path} (live listener detected) "
                "— standing down instead of stealing the socket."
            )
            sys.exit(0)

    if os.path.exists(socket_path) and not IS_WINDOWS:
        try:
            os.unlink(socket_path)
        except OSError:
            pass

    # Disable file-read shim to prevent infinite recursion:
    # _shim_open -> client.cached_read -> daemon -> cached_read -> open -> _shim_open -> ...
    try:
        from toolrecall.shim import remove as _shim_remove

        _shim_remove()
    except ImportError:
        pass

    # Enable faulthandler so segfaults/aborts produce tracebacks.
    # Use sys.__stderr__ when sys.stderr has no fileno() (e.g. pytest --capture=sys).
    import faulthandler
    import io as _io

    try:
        faulthandler.enable()
    except (_io.UnsupportedOperation, AttributeError, ValueError):
        if sys.__stderr__ is not None:
            faulthandler.enable(file=sys.__stderr__)

    # Structured startup banner — replaces unstructured print()s; same info
    # (version, socket, PID, policy) now lands in the rotating log as well.
    from toolrecall.logging_setup import setup_from_config as _setup_logging

    _setup_logging(load_config())
    _banner_log = logging.getLogger("toolrecall.daemon")
    _banner_log.info(
        "daemon starting v%s socket=%s pid=%d foreground=%s",
        __version__,
        socket_path,
        os.getpid(),
        foreground,
    )

    # Register signal handlers (POSIX only)
    if not IS_WINDOWS:
        signal.signal(signal.SIGTERM, _signal_handler)
        signal.signal(signal.SIGINT, _signal_handler)

    _server_instance = DaemonServer(socket_path)

    if not foreground and not IS_WINDOWS:
        # Daemonize: fork, exit parent (POSIX only)
        pid = os.fork()
        if pid > 0:
            print(f"ToolRecall Daemon started (PID: {pid})")
            print(f"  Socket: {_server_instance.socket_path}")
            # ⚠ MUST be os._exit(), NOT sys.exit(). The SQLite connection was
            # opened at import time (toolrecall.cache module init), so parent
            # and child share the same WAL-mode connection across the fork.
            # sys.exit(0) runs interpreter teardown in the parent →
            # sqlite3.close() on the shared connection → the -wal/-shm
            # sidecars get unlinked while the child is still using them.
            # Every write then lands in orphaned inodes and is lost on daemon
            # exit (durability bug). os._exit skips teardown entirely; the OS
            # releases the parent's fds and flock automatically. Flush stdout
            # first — os._exit won't flush buffered stdio.
            sys.stdout.flush()
            os._exit(0)

        # Child process: Redirect standard streams, write PID file
        log_file = os.path.expanduser("~/.toolrecall/daemon.log")
        sys.stdout = open(log_file, "a")
        sys.stderr = sys.stdout
        if _should_manage_pid_file(socket_path):
            os.makedirs(os.path.dirname(PID_FILE), exist_ok=True)
            with open(PID_FILE, "w") as f:
                f.write(str(os.getpid()))
        else:
            _banner_log.info(
                "hermetic socket %s — not writing production PID file %s",
                socket_path,
                PID_FILE,
            )
    elif not foreground and IS_WINDOWS:
        # Windows: use multiprocessing instead of fork
        import multiprocessing as mp

        ctx = mp.get_context("spawn")
        p = ctx.Process(target=_server_instance.start)
        p.start()
        print(f"ToolRecall Daemon started (PID: {p.pid})")
        print(f"  Transport: {_server_instance.socket_path}")
        sys.exit(0)
    else:
        # Foreground mode (incl. systemd-managed, which runs --foreground):
        # write the PID file so `daemon --status`/`daemon --stop` reflect the
        # live daemon instead of a stale value from a previous background run.
        # Hermetic (tempdir) sockets are excluded — see _should_manage_pid_file.
        if not IS_WINDOWS:
            try:
                if _should_manage_pid_file(socket_path):
                    os.makedirs(os.path.dirname(PID_FILE), exist_ok=True)
                    with open(PID_FILE, "w") as f:
                        f.write(str(os.getpid()))
                else:
                    _banner_log.info(
                        "hermetic socket %s — not writing production PID file %s",
                        socket_path,
                        PID_FILE,
                    )
            except OSError:
                pass  # PID file is best-effort; socket ping is authoritative

    try:
        _server_instance.start()
    except SystemExit:
        raise  # Let SystemExit (incl. SIGTERM handler's sys.exit(0)) propagate cleanly
    except BaseException:
        # If start() crashes (e.g. socket bind failure, executor init failure),
        # print a traceback BEFORE exiting so logs show the root cause.
        import traceback

        traceback.print_exc()
        sys.exit(1)
    # start() returned normally (server shut down without a signal) — still
    # unlink the lock file so no orphan is left behind.
    _release_instance_lock()
    _exit_if_restart_requested(_server_instance)


def stop_daemon():
    """Stop the daemon via systemd, or by PID file on Windows."""
    # Try systemd first (Linux)
    if not IS_WINDOWS:
        result = subprocess.run(
            ["systemctl", "--user", "stop", "toolrecall-daemon"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode == 0:
            print("ToolRecall Daemon stopped (via systemd).")
            return
        # Fall through to PID file if systemd not available
    # PID file fallback (Windows / no-systemd)
    if not os.path.exists(PID_FILE):
        print("ToolRecall Daemon is not running.")
        return
    with open(PID_FILE) as f:
        pid = int(f.read().strip())
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
            print(f"Sent kill to Daemon (PID {pid})")
        else:
            os.kill(pid, signal.SIGTERM)
            print(f"Sent SIGTERM to Daemon (PID {pid})")
    except ProcessLookupError:
        print(f"Daemon (PID {pid}) not running. Cleaning up PID file.")
    finally:
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)
        socket_path = _default_socket_path()
        if os.path.exists(socket_path) and not IS_WINDOWS:
            try:
                os.unlink(socket_path)
            except Exception:
                pass


def daemon_status():
    """Print daemon status via socket, then systemd, then PID file."""
    # Socket is the source of truth: if the daemon answers a ping, it's
    # running regardless of what systemd or the PID file claims. This avoids
    # the false "DEAD (Stale PID file)" report when systemd is unreachable
    # from this shell (no user bus) but the daemon is actually alive.
    # NOTE: TransportClient.send() never raises — it returns
    # {"error": "daemon_unavailable"} (or an error string) on failure, so
    # no except-handler is needed here; the pong check below covers it.
    client = TransportClient(_default_socket_path())
    resp = client.send({"cmd": "ping"})
    if resp.get("pong"):
        pid = resp.get("pid", "?")
        print(f"ToolRecall Daemon: RUNNING (PID {pid})")
        print(f"  Transport: {_default_socket_path()}")
        print(f"  Path allowlist: {resp.get('allowed_paths', [])}")
        print(f"  Terminal enabled: {resp.get('allow_terminal', False)}")
        print(f"  MCP Multiplex: {'ENABLED' if resp.get('multiplex_enabled') else 'DISABLED'}")
        servers = resp.get("multiplex_servers", [])
        if servers:
            names = [s["name"] if isinstance(s, dict) else s for s in servers]
            print(f"  MCP Servers: {', '.join(names)}")
        ctx = resp.get("context_tracker", {})
        if ctx:
            print(
                f"  Context Tracker: checkpoint={ctx.get('checkpoint')}, dirty={ctx.get('dirty')}, clean={ctx.get('clean')}, total_read={ctx.get('total_read')}, ctx_dropped={ctx.get('ctx_dropped_tokens', 0)}"
            )
        return

    # Try systemd first (Linux)
    if not IS_WINDOWS:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", "toolrecall-daemon"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        active = result.stdout.strip()
        if active == "active":
            print("ToolRecall Daemon: RUNNING (via systemctl)")
            print(f"  Transport: {_default_socket_path()}")
            status = subprocess.run(
                [
                    "systemctl",
                    "--user",
                    "show",
                    "-P",
                    "ActiveEnterTimestamp",
                    "toolrecall-daemon",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if status.returncode == 0 and status.stdout.strip():
                print(f"  Since: {status.stdout.strip()}")
            return
        elif active == "inactive":
            print("ToolRecall Daemon: NOT RUNNING")
            return
        # fall through to PID file check
    # PID file fallback (Windows / no-systemd)
    if not os.path.exists(PID_FILE):
        print("ToolRecall Daemon: NOT RUNNING")
        return
    with open(PID_FILE) as f:
        pid = int(f.read().strip())
    try:
        os.kill(pid, 0)
        print(f"ToolRecall Daemon: RUNNING (PID {pid})")
        print(f"  Transport: {_default_socket_path()}")
    except ProcessLookupError:
        print("ToolRecall Daemon: DEAD (Stale PID file)")
        print("  The PID file is out of date. Clean it up with:")
        print("    toolrecall healthcheck --clean-stale")
        print("  or restart the daemon: systemctl --user restart toolrecall-daemon")
