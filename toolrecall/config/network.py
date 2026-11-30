"""``Config`` properties for the shared network daemon (``[network]``).

``enabled``, ``bind``, ``port`` (default 8570), ``token``, ``tls`` /
``tls_cert`` / ``tls_key``, ``allow_public``, and ``clients`` — the per-member
policy table keyed by token-id. An empty token keeps the listener off; a
token-id without a ``clients`` entry is denied everything. User docs:
``docs/NETWORK_DAEMON.md``; threat model: ``SECURITY.md`` §9.
"""

import os
from typing import TYPE_CHECKING, Any


class NetworkConfigMixin:
    """Network bind, TLS, token, and per-client policy properties for ``Config``."""

    if TYPE_CHECKING:

        def get(self, *keys: Any, default: Any = None) -> Any: ...

    # ─── Network Daemon (A6) Properties ───────────────

    @property
    def network_enabled(self) -> bool:
        """Shared network daemon master switch. Default: False (opt-in).

        When False the daemon binds UDS only — behavior is byte-identical
        to pre-A6. Env override: TOOLRECALL_NETWORK_ENABLED=true
        """
        val = self.get("network", "enabled", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    @property
    def network_bind(self) -> str:
        """Bind address for the TCP listener. Default: 127.0.0.1 (loopback).

        A non-loopback bind exposes the cache to the network — only do this
        behind a VPN/SSH tunnel, and pair it with [network].tls=true.
        Env override: TOOLRECALL_NETWORK_BIND
        """
        return self.get("network", "bind", default="127.0.0.1")

    @property
    def network_port(self) -> int:
        """TCP port for the network daemon. Default: 8570.

        8568 = Windows IPC TCP, 8569 = forward proxy, 8571 = Warp edge,
        8574 = `toolrecall debug` (8572/8573 are the Warp bench rig) — 8570 keeps
        them apart.
        Env override: TOOLRECALL_NETWORK_PORT
        """
        try:
            return int(self.get("network", "port", default=8570))
        except (TypeError, ValueError):
            return 8570

    @property
    def network_token(self) -> str:
        """Pre-shared HMAC token for the network daemon. Default: "" (none).

        An empty token disables the listener even when enabled=true — a
        network daemon without auth must never start. Remote clients must
        present hmac_sha256(token, nonce) during the auth handshake.
        Env override: TOOLRECALL_NETWORK_TOKEN (preferred — keeps the
        secret out of toolrecall.toml; chmod 600 the file if you use it).
        """
        val = self.get("network", "token", default="")
        return val.strip() if isinstance(val, str) else ""

    @property
    def network_tls(self) -> bool:
        """TLS on the network listener. Default: False (opt-in).

        Off: HMAC auth only — fine on loopback or inside a VPN/SSH tunnel.
        On: listener speaks TLS (stdlib `ssl`, zero extra deps); requires
        tls_cert + tls_key. Clients enable via TOOLRECALL_NETWORK_TLS.
        Env override: TOOLRECALL_NETWORK_TLS
        """
        val = self.get("network", "tls", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    @property
    def network_allow_public(self) -> bool:
        """Allow binding a PUBLIC (non-local) address. Default: False.

        Local-networks-only by default (user requirement 2026-09-08):
        loopback, RFC1918 (10/8, 172.16/12, 192.168/16), link-local and
        IPv6 ULA bind fine; a public IP or 0.0.0.0 is refused with an
        explicit startup message. Set true ONLY when the daemon must be
        internet-reachable deliberately — pair with tls = true.
        Env override: TOOLRECALL_NETWORK_ALLOW_PUBLIC
        """
        val = self.get("network", "allow_public", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    @property
    def network_tls_cert(self) -> str | None:
        """PEM certificate chain path for [network].tls=true."""
        val = self.get("network", "tls_cert", default=None)
        return os.path.expanduser(val) if val else None

    @property
    def network_tls_key(self) -> str | None:
        """PEM private-key path for [network].tls=true. chmod 600."""
        val = self.get("network", "tls_key", default=None)
        return os.path.expanduser(val) if val else None

    @property
    def network_clients(self) -> dict:
        """Per-token-id agent policy for remote connections.

        Maps token-id → [mcp.clients] policy entry (A4 machinery). A
        token-id NOT listed here gets global-deny on remote: no allowed
        paths, no terminal, no invalidate — "compromised token = exactly
        the scoped policy, nothing more" requires explicit scoping.
        """
        raw = self.get("network", "clients", default={})
        return raw if isinstance(raw, dict) else {}
