# Shared Network Daemon

One daemon, one warm cache, shared by a team or a set of CI runners over TCP.
Off by default. The daemon keeps its local Unix socket; the network listener
is an extra entry point with its own authentication and its own, default-deny
permissions.

Threat model: [SECURITY.md §9](../SECURITY.md#9-shared-network-daemon-a6-threat-model).
Design: [Architecture](ARCHITECTURE.md). Code: `toolrecall/network_auth.py`
(handshake), `toolrecall/transport.py` (client side), `toolrecall/daemon.py`
(listener, per-member namespaces).

## When it helps — and when it returns wrong content

A shared cache is correct only where all members would read the same bytes:

- **File reads** are keyed by absolute path. Machine B gets machine A's cached
  copy of `/srv/app/x.py` whether or not B's file is the same. Share file
  reads only over a shared filesystem (NFS, sshfs) or identical checkouts at
  the same commit; otherwise invalidate after pulls.
- **Terminal output** is keyed by command *and* working directory, so it is
  shared only between machines with the same paths, typically CI runners.
- **Writes are shared.** What one member writes through `cached_write`, others
  may read as a hit. Keep each member's `allowed_paths` tight.

## Server

```toml
# ~/.config/toolrecall/toolrecall.toml on the daemon host
[network]
enabled = true
bind = "127.0.0.1"   # a private address or VPN interface; public needs allow_public
port = 8570
tls = true           # required outside loopback or a VPN/SSH tunnel
tls_cert = "/etc/toolrecall/cert.pem"
tls_key = "/etc/toolrecall/key.pem"     # chmod 600

# One entry per member. The key ("alice") is the member's token-id.
[network.clients.alice]
token = "…"                        # openssl rand -hex 32; prefer env or a 600 file
allowed_paths = ["/srv/projects"]
allow_terminal = false

[network.clients.ci]
token = "…"
allowed_paths = ["/srv/projects"]
allow_terminal = true
allowed_terminal_commands = ["git status", "git log"]
```

- **No token, no listener.** With no token configured, `enabled = true` is
  refused and the listener does not start.
- **Per-member tokens** (`[network.clients."<id>"].token`) are the recommended
  form: removing a member's entry revokes them. With no member tokens, a single
  shared `[network].token` (or `TOOLRECALL_NETWORK_TOKEN`) maps to the
  token-id `network-client`.
- **Public addresses** are refused unless `allow_public = true`. Binding a
  non-loopback address without TLS prints a warning.

## Clients

```bash
export TOOLRECALL_TRANSPORT=tcp://daemon-host:8570
export TOOLRECALL_NETWORK_TOKEN=<this member's token>
export TOOLRECALL_NETWORK_TLS=true
export TOOLRECALL_NETWORK_TLS_CA=/path/to/daemon-cert.pem   # verify the server
```

Every ToolRecall client (Python client, MCP bridge, shim, `tr`) then talks to
the shared daemon instead of a local one.

## What a remote member can do

Two checks run before a remote request reaches a handler:

1. **Command allow-list.** Remote callers may only use `ping`, `cached_read`,
   `cached_write`, `cached_patch`, `cached_shell_exec`, `cached_terminal`,
   `cached_skill` and `cache_refresh_file`. MCP calls (which carry the
   operator's credentials), knowledge search, recall, invalidation, status,
   context tracking, shutdown and restart are local-only.
2. **Per-member policy.** Permissions come only from that member's
   `[network.clients."<id>"]` entry; the global `[mcp]` settings never apply
   remotely. A member without an entry can do nothing. The server overwrites
   the request's client name with the authenticated token-id, so a member
   cannot claim another's policy.

The sensitive-file blocklist (`.env`, `~/.ssh`, …) applies to everyone. A
member's writes land in that member's own cache namespace.

## How authentication works

HMAC-SHA256 challenge–response per connection: the server sends a 32-byte
random nonce, the client answers `HMAC(token, nonce)`. The token never crosses
the wire; nonces are single-use with a 3-second window. **HMAC does not
encrypt** — without TLS, cache contents travel in clear text. Use 256-bit
tokens: a captured handshake allows offline guessing of a weak one.

## Settings

| Key | Env | Default |
|---|---|---|
| `[network].enabled` | `TOOLRECALL_NETWORK_ENABLED` | `false` |
| `[network].bind` | `TOOLRECALL_NETWORK_BIND` | `127.0.0.1` |
| `[network].port` | `TOOLRECALL_NETWORK_PORT` | `8570` |
| `[network].token` | `TOOLRECALL_NETWORK_TOKEN` | empty (listener off) |
| `[network].tls` / `tls_cert` / `tls_key` | `TOOLRECALL_NETWORK_TLS` / `_TLS_CERT` / `_TLS_KEY` | off |
| `[network].allow_public` | `TOOLRECALL_NETWORK_ALLOW_PUBLIC` | `false` |
| — (client) | `TOOLRECALL_NETWORK_TLS_CA` | system trust store |
| `[network.clients."<id>"]` | — | none (default-deny) |
