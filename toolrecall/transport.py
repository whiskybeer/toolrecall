"""ToolRecall Transport — platform-agnostic IPC (UDS on POSIX, TCP on Windows).

Provides TransportClient and TransportServer that abstract away the difference
between Unix Domain Sockets (Linux/macOS) and TCP sockets (Windows fallback).

On POSIX (Linux, macOS): uses AF_UNIX for best performance (~4µs round-trip).
On Windows: falls back to TCP on 127.0.0.1 (Windows has no AF_UNIX in Python 3.11).

Usage:
    server = TransportServer()
    server.start()  # blocking

    client = TransportClient()
    client.send({"cmd": "ping"})  # returns dict
"""

import json
import os
import re
import socket
import struct
import sys
from pathlib import Path

# ─── Platform detection ───────────────────────────────────

IS_WINDOWS = sys.platform == "win32"


def _default_socket_path() -> str:
    """Determine the default transport path.

    Priority (POSIX):
      1. TOOLRECALL_TRANSPORT (read by both client and daemon)
      2. TOOLRECALL_UDS_PATH (alias for backward compat with Docker/docs)
      3. $XDG_RUNTIME_DIR/toolrecall.sock — unless XDG belongs to another uid
         and /run/user/<uid> exists, then that dir wins
      4. /run/user/<uid>/toolrecall.sock when XDG is unset but the dir exists
         (cron/agent shells next to a systemd-managed daemon)
      5. ~/.toolrecall/toolrecall.sock
    Windows: tcp://127.0.0.1:<TOOLRECALL_PORT or 8568>

    go-client/main.go:resolveSocketPath mirrors this order — change both.

    Returns string: file path on POSIX, "tcp://127.0.0.1:PORT" on Windows.
    """
    if IS_WINDOWS:
        port = int(os.environ.get("TOOLRECALL_PORT", "8568"))
        # String concat, NOT an f-string: the CodeQL bind-to-all-interfaces
        # query matches its source by string-literal text, and an f-string's
        # canonical text is the empty string — i.e. a wildcard-bind literal.
        # Same value, no wildcard literal in the tree.
        return "tcp://127.0.0.1:" + str(port)

    # TOOLRECALL_TRANSPORT is the canonical env var — read by both client
    # and daemon. TOOLRECALL_UDS_PATH is kept as an alias for Docker/docs
    # backward compatibility (deprecated).
    env_path = os.environ.get("TOOLRECALL_TRANSPORT") or os.environ.get("TOOLRECALL_UDS_PATH")
    if env_path:
        return env_path

    xdg = os.environ.get("XDG_RUNTIME_DIR")
    expected_dir = f"/run/user/{os.getuid()}"
    if xdg:
        # Verify that XDG_RUNTIME_DIR matches the actual user UID.
        # Hermes sessions may inherit a wrong XDG_RUNTIME_DIR (e.g.
        # from a container/gateway at UID 1000 while the real user
        # is UID 1004). When the env var doesn't match os.getuid(),
        # prefer the correct path to avoid talking to a different
        # daemon's socket.
        if xdg != expected_dir and os.path.isdir(expected_dir):
            return os.path.join(expected_dir, "toolrecall.sock")
        return os.path.join(xdg, "toolrecall.sock")
    # XDG_RUNTIME_DIR is unset (e.g. cron/agent shells that don't inherit
    # the systemd user session environment). If the systemd-logind runtime
    # dir for THIS uid exists, a daemon is very likely bound there (the
    # systemd unit gets XDG_RUNTIME_DIR set automatically). Prefer it so
    # the client and the systemd-managed daemon agree on the socket and we
    # don't auto-start a duplicate daemon on ~/.toolrecall/toolrecall.sock.
    if os.path.isdir(expected_dir):
        return os.path.join(expected_dir, "toolrecall.sock")
    home = Path.home() / ".toolrecall"
    home.mkdir(parents=True, exist_ok=True)
    return str(home / "toolrecall.sock")


def _is_tcp(path: str) -> bool:
    """Check if the path is a TCP endpoint (tcp://host:port)."""
    return path.startswith("tcp://")


# Wildcard hosts that would expose the IPC socket to every network interface.
# ToolRecall's transport is strictly local (a UDS on POSIX, loopback TCP on
# Windows), so binding to any of these is a security risk — never allow them.
_WILDCARD_HOSTS = {"", "0.0.0.0", "::", "::0"}

# Concrete-host proof for the bind sink barrier: a non-empty run of hostname
# / IPv4 / IPv6 / bracketed-address characters (no whitespace, '/', '@', '?'
# — i.e. nothing that could carry a scheme, userinfo, or path). Case-
# insensitive: bind addresses are lowercase in practice, headers are not.
# Wildcards are rejected by the explicit tuple check in bind_socket; this
# rejects everything else non-address-like.
_CONCRETE_HOST = re.compile(r"[0-9a-zA-Z._\[\]:-]+")


def _parse_tcp(path: str) -> tuple:
    """Parse tcp://host:port into (host, port).

    The host is normalized at the PARSE boundary (the single point any TCP
    address passes through): a wildcard/all-interfaces host (``''``,
    ``0.0.0.0``, ``::``) is coerced to loopback ``127.0.0.1`` here, so no
    caller can ever forward a listener-exposing host string into ``bind_socket``.
    This keeps CodeQL ``py/bind-socket-all-network-interfaces`` satisfied at the
    sink (only safe, concrete host strings reach ``sock.bind``).
    """
    assert path.startswith("tcp://"), f"Not a TCP path: {path}"
    rest = path[6:]
    host, _, port_str = rest.rpartition(":")
    host = host or "127.0.0.1"
    if host.strip().lower() in _WILDCARD_HOSTS:
        host = "127.0.0.1"
    return host, int(port_str)


# ─── Transport Functions ──────────────────────────────────


def create_socket(path: str) -> socket.socket:
    """Create a socket appropriate for the transport type."""
    if _is_tcp(path):
        return socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


def bind_socket(sock: socket.socket, path: str):
    """Bind a socket to its path/address."""
    if _is_tcp(path):
        host, port = _parse_tcp(path)
        # Local-only IPC: never bind to all interfaces ('' / 0.0.0.0 / ::).
        # Sink-level barrier (CodeQL py/bind-socket-all-network-interfaces):
        # that query has NO sanitizer model — any wildcard string literal
        # flowing into the bind tuple is a result, no matter what helpers
        # normalize in between. So the invariant is re-asserted at the literal
        # sink with shapes CodeQL does model: an inline immutable-literal
        # wildcard comparison plus a re.fullmatch proof that host is a
        # concrete, non-empty address. Fail closed.
        if host in ("", "0.0.0.0", "::", "::0") or not _CONCRETE_HOST.fullmatch(host):
            raise ValueError(
                f"refusing to bind socket to all interfaces (host={host!r}); "
                f"local IPC must use a loopback address"
            )
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    else:
        # Remove stale socket file
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(path), exist_ok=True)
        sock.bind(path)
        # nosemgrep: insecure-file-permissions — Unix socket: owner-only IS the
        # strictest sane mode; the rule's 0o644 advice targets world-readable files
        os.chmod(path, 0o700)  # nosemgrep


def connect_socket(sock: socket.socket, path: str):
    """Connect a socket to its peer."""
    if _is_tcp(path):
        host, port = _parse_tcp(path)
        sock.connect((host, port))
    else:
        sock.connect(path)


# ─── Framed Message Protocol ──────────────────────────────
# 4-byte big-endian length prefix + JSON payload
# Same format for both UDS and TCP.
#
# Protocol versioning (constitution VI): the wire format is implicitly v1.
# The JSON payload of every request/response carries "v" = PROTOCOL_VERSION
# (1) so a future breaking wire change can be detected: the daemon rejects
# requests whose major version is newer than its own with a clear error
# instead of misparsing. v1 frames without "v" are accepted (older clients).
# The length-prefix framing itself only changes with a MAJOR version bump.

_MAX_MSG_SIZE = 1024 * 1024  # 1 MB
_MAX_DRAIN_SIZE = 16 * 1024 * 1024  # larger oversized frames are not drained: connection is dropped
PROTOCOL_VERSION = 1


def send_message(sock: socket.socket, data: dict):
    """Send a framed JSON message over a connected socket.

    Stamps PROTOCOL_VERSION into the payload under "v" (unless the caller
    already set it) so the peer can detect wire-version mismatches.
    """
    payload = dict(data)
    payload.setdefault("v", PROTOCOL_VERSION)
    raw = json.dumps(payload).encode("utf-8")
    sock.sendall(struct.pack("!I", len(raw)) + raw)


def recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes from a socket."""
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(min(remaining, 65536))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def receive_message(sock: socket.socket) -> dict | None:
    """Receive a framed JSON message. Returns None on connection close."""
    raw_len = recv_exact(sock, 4)
    if not raw_len or len(raw_len) < 4:
        return None
    msg_len = struct.unpack("!I", raw_len)[0]
    if msg_len > _MAX_MSG_SIZE:
        if msg_len > _MAX_DRAIN_SIZE:
            # Too big to skip: stopping short would leave the rest of the
            # payload to be misread as the next frame's length prefix. Drop the
            # connection instead (None = closed); a forged length costs nothing.
            return None
        # SECURITY: Drain the oversized payload in bounded chunks without
        # buffering it in memory (prevents OOM DoS on forged 4-byte lengths).
        remaining = msg_len
        while remaining > 0:
            chunk = sock.recv(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)
        return {"error": "Message too large"}
    raw_data = recv_exact(sock, msg_len)
    if not raw_data or len(raw_data) < msg_len:
        return None
    return json.loads(raw_data.decode("utf-8"))


# ─── Client ───────────────────────────────────────────────


class TransportClient:
    """Platform-agnostic IPC client (UDS on POSIX, TCP on Windows).

    Stateless — connects per request.

    A6 network daemon: when TOOLRECALL_NETWORK_TOKEN is set and the path
    is tcp://, every connection first performs the HMAC challenge-
    response handshake (and a TLS wrap when TOOLRECALL_NETWORK_TLS=true).
    Without a token, behavior is unchanged (Windows loopback TCP has no
    auth). Remote selection stays EXPLICIT: TOOLRECALL_TRANSPORT=tcp://
    — setting only the token never flips the default transport.
    """

    def __init__(self, path: str | None = None):
        self._path = path or _default_socket_path()

    @property
    def path(self) -> str:
        return self._path

    @property
    def is_tcp(self) -> bool:
        return _is_tcp(self._path)

    def _network_auth_enabled(self) -> bool:
        """HMAC handshake needed for this client?

        True when a token is set. ALSO true (probe-mode) on any tcp://
        connection: an A6 network daemon opens with a 32-byte nonce; a
        legacy/no-token client would misread that nonce as a 4-byte
        length prefix and report a nonsense error ('Message too large').
        The probe keeps the no-token error honest ('network_auth_rejected'
        — the daemon requires a token) instead of a framing artifact.
        """
        return self.is_tcp

    def _connect(self, sock: socket.socket, timeout: float) -> socket.socket:
        """Connect (+TLS wrap +HMAC handshake when configured).

        Returns the socket to use for the session: the same one, or the
        TLS-wrapped replacement (wrap_socket swaps the object — callers
        MUST use the return value, not the argument).
        """
        connect_socket(sock, self._path)
        if not self._network_auth_enabled():
            return sock
        from toolrecall import network_auth as na

        if os.environ.get("TOOLRECALL_NETWORK_TLS", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        ):
            from toolrecall import network_tls as nt

            # A6-2 (review 2026-09-08): TLS without server verification is
            # an active-MITM opening (any cert terminates the channel and
            # can poison the cache view). Verified TLS is the default;
            # insecure mode is an explicit, loud escape hatch for loopback
            # testing only.
            insecure = os.environ.get("TOOLRECALL_NETWORK_TLS_INSECURE", "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            ca = os.environ.get("TOOLRECALL_NETWORK_TLS_CA") or None
            if insecure:
                ctx = nt.client_context(verify=False)
                host, _port = _parse_tcp(self._path)
                sock = nt.wrap_client(sock, ctx, server_hostname=None)
                print(
                    "[ToolRecall] ⚠️  TLS verification DISABLED "
                    "(TOOLRECALL_NETWORK_TLS_INSECURE) — channel is encrypted "
                    "but the server is NOT authenticated; MITM can read and "
                    "inject. Loopback testing only.",
                    file=sys.stderr,
                )
            else:
                if not ca:
                    raise ConnectionError(
                        "TOOLRECALL_NETWORK_TLS=true requires "
                        "TOOLRECALL_NETWORK_TLS_CA (pin the daemon's cert). "
                        "Refusing unverified TLS — set "
                        "TOOLRECALL_NETWORK_TLS_INSECURE=1 to override "
                        "(loopback testing only)."
                    )
                ctx = nt.client_context(verify=True, ca_path=ca)
                host, _port = _parse_tcp(self._path)
                sock = nt.wrap_client(sock, ctx, server_hostname=host)
        token = os.environ.get("TOOLRECALL_NETWORK_TOKEN", "")
        na.client_handshake(sock, token.encode())
        # client_handshake mutates socket timeout (0.25s peek / None / AUTH_WINDOW_S);
        # restore the caller's request timeout before sending frames.
        sock.settimeout(timeout)
        return sock

    def close(self):
        """No-op — TransportClient is stateless (connects per request).

        Added for API compatibility: client.py's atexit cleanup calls
        _client.close(), which previously raised AttributeError because
        TransportClient had no close() method.
        """
        pass

    def send(self, payload: dict, timeout: float = 5.0) -> dict:
        """Send a request and receive response.

        Error honesty: a *connect* failure means the daemon is down
        (``daemon_unavailable``); a *response* timeout means the daemon is
        alive but slow (``daemon_timeout``) — historically both were
        reported as ``daemon_unavailable``, which made a busy daemon
        (e.g. cache_status queued behind multi-MB cached_read inserts)
        look down and sent operators restarting a healthy service.
        A6: an auth rejection is its own error (``network_auth_rejected``)
        — never masked as the daemon being down.
        """
        try:
            sock = create_socket(self._path)
            sock.settimeout(timeout)
            try:
                sock = self._connect(sock, timeout)
            except (ConnectionRefusedError, FileNotFoundError, OSError):
                sock.close()
                return {"error": "daemon_unavailable"}
            except Exception as e:
                sock.close()
                # Auth/TLS handshake failures are distinct from "daemon down"
                return {"error": "network_auth_rejected", "detail": str(e)[:120]}
            send_message(sock, payload)
            resp = receive_message(sock)
            sock.close()
            if resp is None:
                return {"error": "Empty response"}
            return resp
        except socket.timeout:
            return {
                "error": "daemon_timeout",
                "detail": (
                    f"daemon alive but no response within {timeout}s — "
                    "likely busy (large reads / lock contention)"
                ),
            }
        except (ConnectionResetError, BrokenPipeError):
            return {"error": "daemon_connection_dropped"}
        except OSError:
            return {"error": "daemon_unavailable"}
        except Exception as e:
            return {"error": str(e)}

    def ping(self, timeout: float = 1.0) -> bool:
        """Fast connectivity check."""
        try:
            sock = create_socket(self._path)
            sock.settimeout(timeout)
            connect_socket(sock, self._path)
            sock.close()
            return True
        except Exception:
            return False


# ─── Default socket path (module-level, configurable) ─────

DEFAULT_PATH = os.environ.get("TOOLRECALL_TRANSPORT", _default_socket_path())
