"""CLI — daemon lifecycle and the servers it runs.

Commands defined here:

- ``toolrecall config-set`` — set one config value in ``toolrecall.toml``
- ``toolrecall serve`` — start the forward proxy (caches LLM API responses)
- ``toolrecall mcp`` — run the MCP bridge (what agents launch); ``mcp list``
  shows registered servers
- ``toolrecall debug`` — start minimal debug/demo server on :8574
- ``toolrecall daemon`` — start the daemon (cache, MCP bridge, forward proxy
  on ``:8569``), or ``stop`` / ``status`` it; what the autostart service runs
- ``toolrecall proxy`` — attach/detach Hermes' LLM traffic to the ToolRecall
  API proxy
- ``toolrecall nginx`` — generate an nginx reverse-proxy config for the forward
  proxy
- ``toolrecall stop`` — stop the ToolRecall daemon and revert agent proxy
  base-URL wiring
- ``toolrecall restart`` — health check + restart via systemd: config check →
  systemctl --user restart → verify
- ``toolrecall logs`` — tail/filter the rotating ToolRecall log (payload-free,
  redacted)
- ``toolrecall top`` — live TUI dashboard (curses, zero deps)
- ``toolrecall healthcheck`` — run the generalized daemon/cache healthcheck

Flags and output: ``docs/CLI.md``.
"""

import logging
import os
import sys
from typing import Any

from toolrecall.cli import setup as _cli_setup

logger = logging.getLogger("toolrecall.cli")


def cmd_config_set():
    """Set a config value in config.toml.

    Usage:
        toolrecall config-set proxy.port 9090
        toolrecall config-set mcp.allow_terminal true
        toolrecall config-set mcp.allowed_paths "['/data', '/projects']"
    """
    from toolrecall.config import load_config, save_config

    # save_config uses built-in TOML serializer — no external deps

    args = sys.argv[2:]
    if len(args) < 2 or "--help" in args or "-h" in args:
        print("Usage: toolrecall config-set <section.key> <value>")
        print()
        print("Examples:")
        print("  toolrecall config-set proxy.port 9090")
        print("  toolrecall config-set mcp.allow_terminal true")
        print(
            "  toolrecall config-set security.tool_access_control true  # MCP keyword access control (not OS sandbox)"
        )
        print("  toolrecall config-set mcp.allowed_paths \"['/data', '/projects']\"")
        return

    key = args[0]
    val = args[1]
    parts = key.rsplit(".", 1)

    if len(parts) != 2:
        print(f"❌ Invalid key: '{key}'. Use section.key format (e.g. proxy.port)")
        return

    section, name = parts
    cfg_path = os.path.expanduser("~/.config/toolrecall/toolrecall.toml")
    cfg = load_config(cfg_path)

    # Parse value
    parsed_val: Any = val
    if val.lower() == "true":
        parsed_val = True
    elif val.lower() == "false":
        parsed_val = False
    else:
        try:
            parsed_val = int(val)
        except ValueError:
            try:
                parsed_val = float(val)
            except ValueError:
                # Try as list
                if val.startswith("[") and val.endswith("]"):
                    import ast

                    try:
                        parsed_val = ast.literal_eval(val)
                    except Exception:
                        pass
                # Keep as string

    # Apply
    if section not in cfg._data:
        cfg._data[section] = {}
    cfg._data[section][name] = parsed_val

    if save_config(cfg_path, cfg):
        print(f"✅ Set {key} = {parsed_val!r} in {cfg_path}")
        print("⚠️  Restart the daemon for changes to take effect.")
    else:
        print(f"❌ Failed to write {cfg_path}")


def cmd_serve():
    """Start the forward proxy (caches LLM API responses).

    Note: The daemon already starts the forward proxy automatically.
    This command is only needed if you want a standalone instance
    on a different port while the daemon is NOT running.
    """
    # Parse --port from argv
    port_override = None
    clean_argv = []
    i = 0
    while i < len(sys.argv):
        if sys.argv[i] == "--port" and i + 1 < len(sys.argv):
            port_override = int(sys.argv[i + 1])
            i += 2
        elif sys.argv[i].startswith("--port="):
            port_override = int(sys.argv[i].split("=", 1)[1])
            i += 1
        else:
            clean_argv.append(sys.argv[i])
            i += 1
    sys.argv = clean_argv

    if "--help" in sys.argv or "-h" in sys.argv:
        print("Usage: toolrecall serve [--port PORT]")
        print()
        print("Start the forward proxy — caches LLM API responses (OpenAI, Anthropic, etc.)")
        print("before they leave your machine. On cache hit, returns cached response")
        print("without contacting the provider.")
        print()
        print("Note: The forward proxy also starts automatically with `toolrecall daemon`.")
        print("Use `toolrecall serve` only if you need a standalone instance on a different port.")
        print()
        print("Options:")
        print("  --help, -h          Show this help message")
        print("  --port PORT         Override forward proxy port")
        print()
        print(f"Default port: {_forward_port()}")
        print()
        print("Examples:")
        print("  toolrecall serve                    # Forward proxy on :8569")
        print("  toolrecall serve --port 9090        # Forward proxy on :9090")
        print()
        print("Use with:")
        print("  export OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1")
        print("  export ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com")
        print("  (local server: OPENAI_BASE_URL=http://127.0.0.1:8569/t/127.0.0.1:8080/v1)")
        return

    # Check if daemon is already running (it starts the proxy on default port)
    from toolrecall.transport import TransportClient

    daemon_check = TransportClient()
    daemon_ping = daemon_check.send({"cmd": "ping"})
    daemon_running = daemon_ping.get("pong", False)

    if daemon_running and (port_override is None or port_override == _forward_port()):
        print("The daemon already manages the forward proxy on port 8569.")
        print("To run a standalone proxy on a different port, use:")
        print("  toolrecall serve --port <PORT>")
        print("while the daemon is stopped.")
        return

    from toolrecall.proxy import run_forward_proxy

    port = port_override if port_override is not None else _forward_port()
    run_forward_proxy(port=port)


def cmd_mcp():
    """MCP Bridge & Registry commands.

    Subcommands:
      list    List registered and active MCP servers
      <none>  Start MCP Bridge (stdio -> Daemon)
    """
    if len(sys.argv) >= 3:
        sub = sys.argv[2]
        if sub == "list":
            return cmd_mcp_list()
        elif sub in ("--help", "-h", "help"):
            print("Usage: toolrecall mcp [list]")
            print()
            print("Start the MCP Bridge (stdio → daemon) — connect any MCP agent by")
            print("adding `toolrecall mcp` to its MCP config. The bridge serves")
            print("cached_read / cached_terminal / docs_search / multiplexed MCP tools.")
            print()
            print("Subcommands:")
            print("  list    List registered MCP servers (builtin/external, command, args)")
            print()
            print("Flags:")
            print("  --multiplexer-only    No file/terminal cache tools; multiplexer + docs only")
            print("                        (recommended for Claude Code — see docs/CLI.md)")
            print()
            print("Requires the daemon: `toolrecall daemon`.")
            return

    # Default: start MCP Bridge
    from toolrecall.mcp_bridge import main as bridge_main

    bridge_main()


def cmd_mcp_list():
    """List registered MCP servers with status."""
    from toolrecall.mcp_registry import list_registered_servers, has_uvx

    servers = list_registered_servers()
    if not servers:
        print("No MCP servers registered.")
        return

    print(f"MCP Server Registry  ({len(servers)} total)")
    print(f"{'Name':<25} {'Source':<10} {'Command':<30} {'Args'}")
    print("-" * 100)
    for srv in servers:
        source = srv["source"]
        cmd = srv["command"]
        args = " ".join(srv["args"])
        print(f"{srv['name']:<25} {source:<10} {cmd:<30} {args}")

    # Check uvx
    if not has_uvx():
        print()
        print("⚠️  uvx not found on PATH — external servers (fetch, filesystem, git, ...)")
        print("   will NOT start until uvx is installed.")
        print("   Install: curl -LsSf https://astral.sh/uv/install.sh | sh")

    print()
    print("Active via daemon:")
    print("  Run `toolrecall status` or connect MCP Bridge to see live servers.")


def cmd_debug():
    """Start minimal debug/demo server on :8574."""
    from toolrecall.proxy import run_debug_server

    port_override = None
    for i, arg in enumerate(sys.argv[2:], 2):
        if arg == "--port" and i + 1 < len(sys.argv):
            port_override = int(sys.argv[i + 1])
        elif arg.startswith("--port="):
            port_override = int(arg.split("=", 1)[1])

    if "--help" in sys.argv or "-h" in sys.argv:
        print("Usage: toolrecall debug [--port PORT]")
        print()
        print("Start minimal debug/demo server.")
        print("Endpoints:")
        print("  GET /read?path=X   cached_read demo")
        print("  GET /term?cmd=X    cached_terminal demo")
        print("  GET /stats         cache statistics")
        print("  GET /health        daemon status")
        print()
        print("Example:")
        print("  time curl http://localhost:8574/read?path=README.md")
        return

    run_debug_server(port=port_override or 8574)


def _clean_daemon_env() -> dict:
    """Copy os.environ minus path overrides that must not leak into a daemon.

    Auto-started daemons inherit the caller's environment. When the caller is
    a pytest process (hermetic fixtures set TOOLRECALL_CACHE_DB /
    TOOLRECALL_KNOWLEDGE_DB to per-test temp paths), a daemon spawned from
    that context would silently serve a scratch database — or one that is
    deleted moments later — while looking like the production daemon on the
    production socket. Strip the path-overriding variables so the spawned
    daemon resolves its DB paths from config, exactly as a systemd-started
    daemon would.
    """
    import os

    env = os.environ.copy()
    for var in (
        "TOOLRECALL_CACHE_DB",
        "TOOLRECALL_KNOWLEDGE_DB",
        "TOOLRECALL_UDS_PATH",
        "TOOLRECALL_CONFIG",
    ):
        env.pop(var, None)
    return env


def _ensure_daemon():
    """Auto-start the ToolRecall cache daemon if not running.

    Tries (in order):
    1. systemd --user (Linux with systemd)
    2. Direct fork + run_daemon() (Docker, macOS, Codespaces)
    3. Windows fallback (subprocess.DETACHED_PROCESS)

    Returns True if daemon is running after attempt, False otherwise.

    Note: auto-starts the daemon silently (output goes to DEVNULL). To start
    it explicitly with visible output, run ``toolrecall daemon`` separately.
    """
    from toolrecall.transport import TransportClient, DEFAULT_PATH
    import time

    # Test/ci gate: hermetic runs set TOOLRECALL_NO_AUTOSTART=1 so a ping
    # miss can never start the systemd service or spawn a daemon from
    # inside pytest (the escaped-daemon failure mode pinned in
    # test_daemon_env_hygiene.py).
    if os.environ.get("TOOLRECALL_NO_AUTOSTART") == "1":
        return False

    # ── 1. Already running? ──
    try:
        tc = TransportClient(DEFAULT_PATH)
        resp = tc.send({"cmd": "ping"})
        if resp.get("pong"):
            return True
    except Exception:
        pass

    # ── 2. systemd user service ──
    import subprocess

    try:
        result = subprocess.run(
            ["systemctl", "--user", "start", "toolrecall-daemon"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode == 0:
            for _ in range(10):
                time.sleep(0.5)
                try:
                    tc = TransportClient(DEFAULT_PATH)
                    resp = tc.send({"cmd": "ping"})
                    if resp.get("pong"):
                        return True
                except Exception:
                    continue
    except FileNotFoundError:
        pass  # No systemd — fall through

    # ── 3. Direct subprocess (no systemd) ──
    # Use subprocess instead of fork to avoid venv-vs-system conflicts.
    # start_new_session=True detaches from the parent process group so the
    # daemon survives the CLI process exiting (e.g. when opencode ends a session).
    # Important: use the binary (toolrecall daemon --foreground) not python -m,
    # because toolrecall has no __main__.py and `python -m toolrecall` fails.
    import sys as _sys
    import subprocess as _sp
    import shutil as _shutil

    try:
        print(
            "[ToolRecall] Daemon not running — auto-starting silently in background...",
            file=_sys.stderr,
            flush=True,
        )
        _toolrecall_bin = _shutil.which("toolrecall")
        if not _toolrecall_bin:
            # Fallback: locate the installed package's cli module directly
            _toolrecall_bin = _sys.executable
            _sp.Popen(
                [
                    _toolrecall_bin,
                    "-c",
                    "from toolrecall.cli import cmd_daemon; import sys; sys.argv = ['toolrecall', 'daemon', '--foreground']; cmd_daemon()",
                ],
                env=_clean_daemon_env(),
                stdout=_sp.DEVNULL,
                stderr=_sp.DEVNULL,
                start_new_session=True,
            )
        else:
            _sp.Popen(
                [_toolrecall_bin, "daemon", "--foreground"],
                env=_clean_daemon_env(),
                stdout=_sp.DEVNULL,
                stderr=_sp.DEVNULL,
                start_new_session=True,
            )
        for _ in range(10):
            time.sleep(0.5)
            try:
                tc = TransportClient(DEFAULT_PATH)
                resp = tc.send({"cmd": "ping"})
                if resp.get("pong"):
                    return True
            except Exception:
                continue
    except Exception:
        pass

    # ── 4. Windows fallback ──
    import sys as _sys

    if _sys.platform == "win32":
        try:
            import subprocess as _sp

            _sp.Popen(
                ["toolrecall", "daemon", "--foreground"],
                env=_clean_daemon_env(),
                creationflags=getattr(_sp, "DETACHED_PROCESS", 0),  # Windows-only constant
                stdout=_sp.DEVNULL,
                stderr=_sp.DEVNULL,
            )
            for _ in range(10):
                time.sleep(0.5)
                try:
                    tc = TransportClient(DEFAULT_PATH)
                    resp = tc.send({"cmd": "ping"})
                    if resp.get("pong"):
                        return True
                except Exception:
                    continue
        except Exception:
            pass

    return False


def cmd_daemon():
    """Manage the ToolRecall Cache Daemon.

    Starts cache daemon + MCP bridge + forward proxy (:8569)."""
    from toolrecall.daemon import run_daemon, stop_daemon, daemon_status

    if "--help" in sys.argv or "-h" in sys.argv:
        print("Usage: toolrecall daemon [--foreground] [--stop] [--status]")
        print()
        print("Start the ToolRecall cache daemon.")
        print("  • MCP bridge: agents connect via stdio MCP")
        print("  • Forward proxy: http://127.0.0.1:8569 (caches API responses)")
        print("  • Use --foreground to run in terminal (not daemonized)")
        print()
        print(
            "Then point agents at it, naming the upstream: OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1"
        )
        return

    # Accept both --stop (flag) and "stop" (positional subcommand)
    args = sys.argv[2:]  # everything after "toolrecall daemon"
    if "--stop" in args or "stop" in args:
        stop_daemon()
    elif "--status" in args or "status" in args:
        daemon_status()
    elif "--foreground" in args or "foreground" in args:
        run_daemon(foreground=True)
    else:
        run_daemon(foreground=False)


def cmd_proxy():
    """Attach/detach Hermes' LLM traffic to the ToolRecall API proxy.

    proxy attach — point llm.base_url at http://127.0.0.1:8569/t/<current upstream>
                   (health-checked; config backup kept)
    proxy detach — restore the backed-up config
    """
    sub = sys.argv[2:3]
    if sub == ["attach"]:
        ok, msg = _cli_setup._attach_hermes_to_proxy()
        print(("✅ " if ok else "⚠️  ") + msg)
        if ok and "already" not in msg:
            print("   restart Hermes to route LLM traffic through the proxy")
        sys.exit(0 if ok else 1)
    if sub == ["detach"]:
        sys.exit(_cli_setup._detach_hermes_from_proxy())
    print("Usage: toolrecall proxy <attach|detach>")
    print()
    print("  attach   point Hermes' llm.base_url at the local forward proxy")
    print("           (health-gated, backup kept — see toolrecall serve)")
    print("  detach   restore the pre-attach config from backup")
    sys.exit(1)


def _forward_port() -> int:
    """Forward-proxy port from ``TOOLRECALL_FORWARD_PORT`` (default 8569).

    A non-numeric value is a user error, so it exits with a message instead of
    a traceback (the CLI fails soft everywhere else).
    """
    raw = os.environ.get("TOOLRECALL_FORWARD_PORT", "8569")
    try:
        return int(raw)
    except ValueError:
        print(f"❌ TOOLRECALL_FORWARD_PORT={raw!r} is not a port number")
        sys.exit(1)


def _render_nginx_config(
    *, site_name: str, domain: str, port: int, ssl: bool, ssl_cert: str, ssl_key: str
) -> str:
    """Render the reverse-proxy template from ``[nginx]`` settings (pure, testable)."""
    location = f"""    location /{site_name}/ {{
        proxy_pass http://127.0.0.1:{port}/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_connect_timeout 5s;
        proxy_read_timeout 300s;   # streaming completions
        proxy_send_timeout 30s;
        proxy_buffering off;       # pass SSE through unbuffered
        # Recommended: restrict access — the forward proxy spends your API keys.
        # auth_basic "ToolRecall";
        # auth_basic_user_file /etc/nginx/.htpasswd_{site_name};
    }}
"""
    head = f"""# ToolRecall — Nginx Reverse Proxy Config
# Generated by `toolrecall nginx` from [nginx] in toolrecall.toml
# Install: sudo cp <this file> /etc/nginx/sites-available/{site_name}
#          sudo ln -s /etc/nginx/sites-available/{site_name} /etc/nginx/sites-enabled/
#          sudo nginx -t && sudo systemctl reload nginx

"""
    if not ssl:
        return (
            head
            + f"""server {{
    listen 80;
    server_name {domain};

    proxy_cache off;
    proxy_no_cache 1;
    proxy_cache_bypass 1;

{location}}}
"""
        )
    return (
        head
        + f"""server {{
    listen 80;
    server_name {domain};
    return 301 https://$host$request_uri;
}}

server {{
    listen 443 ssl;
    server_name {domain};
    ssl_certificate {ssl_cert};
    ssl_certificate_key {ssl_key};

    proxy_cache off;
    proxy_no_cache 1;
    proxy_cache_bypass 1;

{location}}}
"""
    )


def cmd_nginx():
    """Generate an nginx reverse-proxy config for the forward proxy.

    Reads ``[nginx]``: ``site_name`` (location prefix and file name, default
    ``toolrecall``), ``domain`` (``server_name``, default ``localhost``),
    ``ssl`` (emit an HTTPS server plus an HTTP→HTTPS redirect, default false),
    ``ssl_cert`` / ``ssl_key`` (default: Let's Encrypt paths for ``domain``).
    The upstream port follows ``TOOLRECALL_FORWARD_PORT`` (default 8569).
    """
    import re as _re

    from toolrecall.config import load_config

    cfg = load_config()
    site_name = str(cfg.get("nginx", "site_name", default="toolrecall") or "toolrecall")
    domain = str(cfg.get("nginx", "domain", default="localhost") or "localhost")
    # Both values land in an nginx config file and a filename: refuse anything
    # that could inject directives or escape the output directory.
    if not _re.fullmatch(r"[A-Za-z0-9._-]+", site_name) or site_name.startswith("."):
        print(f"❌ [nginx] site_name {site_name!r} must match [A-Za-z0-9._-]+")
        sys.exit(1)
    if not _re.fullmatch(r"[A-Za-z0-9.*_ -]+", domain):
        print(f"❌ [nginx] domain {domain!r} must be a list of hostnames")
        sys.exit(1)
    ssl = bool(cfg.get("nginx", "ssl", default=False))
    first = domain.split()[0]
    ssl_cert = str(
        cfg.get("nginx", "ssl_cert", default="") or f"/etc/letsencrypt/live/{first}/fullchain.pem"
    )
    ssl_key = str(
        cfg.get("nginx", "ssl_key", default="") or f"/etc/letsencrypt/live/{first}/privkey.pem"
    )
    for label, path in (("ssl_cert", ssl_cert), ("ssl_key", ssl_key)):
        if any(c in path for c in ";{}\n\r"):
            print(f"❌ [nginx] {label} contains characters nginx would interpret")
            sys.exit(1)
    port = _forward_port()

    cfg_dir = os.path.expanduser("~/.toolrecall")
    os.makedirs(cfg_dir, exist_ok=True)
    out_path = os.path.join(cfg_dir, f"nginx-{site_name}.conf")
    with open(out_path, "w") as f:
        f.write(
            _render_nginx_config(
                site_name=site_name,
                domain=domain,
                port=port,
                ssl=ssl,
                ssl_cert=ssl_cert,
                ssl_key=ssl_key,
            )
        )
    print(f"Nginx config written to: {out_path}")
    print(
        f"  server_name {domain} · location /{site_name}/ → 127.0.0.1:{port}"
        + (" · HTTPS" if ssl else "")
    )
    print()
    print("To install:")
    print(f"  sudo cp {out_path} /etc/nginx/sites-available/{site_name}")
    print(f"  sudo ln -s /etc/nginx/sites-available/{site_name} /etc/nginx/sites-enabled/")
    print("  sudo nginx -t && sudo systemctl reload nginx")


def cmd_stop():
    """Stop the ToolRecall daemon and revert agent proxy base-URL wiring."""
    args = sys.argv[2:]
    if "--help" in args or "-h" in args:
        print("Usage: toolrecall stop")
        print()
        print("Stop the ToolRecall daemon and revert agent forward-proxy base-URL wiring.")
        return
    from toolrecall.daemon import stop_daemon

    print("=" * 56)
    print("  ToolRecall Stop")
    print("=" * 56)
    stop_daemon()
    print()
    print("  Reverting forward-proxy base-URL wiring (agents → direct provider)...")
    changed = _cli_setup._revert_proxy_wiring()
    if changed:
        for c in changed:
            print(f"    ⚙️  {c}")
    else:
        print("    ℹ️  No :8569 base-URL overrides found — nothing to revert.")
    print()
    print("✅ ToolRecall stopped. Agents now call their providers directly.")
    print("   Restart with: toolrecall daemon")


def cmd_restart():
    """Health check + restart via systemd: config check → systemctl --user restart → verify.
    Auto-installs OS-level shim if not present."""
    if "--help" in sys.argv[2:] or "-h" in sys.argv[2:]:
        print("Usage: toolrecall restart")
        print()
        print("Health check + clean daemon restart:")
        print("  1. config check (allowed_paths, terminal, multiplexer)")
        print("  2. systemctl --user restart toolrecall-daemon")
        print("     (falls back to a direct daemon restart without systemd)")
        print("  3. wait for UDS readiness, print summary")
        print()
        print("Auto-installs the OS-level shim if missing. Takes no options.")
        print("Related: `toolrecall daemon --status`, `toolrecall healthcheck`.")
        return
    import os
    import subprocess
    import time

    print("=" * 56)
    print("  ToolRecall Restart — health check + systemd restart")
    print("=" * 56)
    print()

    # ─── 1. Config check ────────────────────────────
    print("🔍 Checking configuration...")
    cfg_path = os.path.expanduser("~/.config/toolrecall/toolrecall.toml")
    found = []
    errors = []

    if os.path.exists(cfg_path):
        found.append(f"config: {cfg_path}")
        from toolrecall.config import load_config

        cfg = load_config()
        allowed = cfg.mcp_allowed_paths
        if allowed:
            found.append(f"allowed_paths ({len(allowed)} dirs): {', '.join(allowed)}")
            for p in allowed:
                expanded = os.path.expanduser(p) if "~" in p else p
                if not os.path.isdir(expanded):
                    errors.append(f"allowed_path '{p}' → {expanded} does not exist")
        else:
            errors.append("allowed_paths is empty — all file reads blocked!")

        if cfg.mcp_allow_terminal:
            found.append("terminal: ENABLED")
        else:
            found.append("terminal: disabled (default)")

        if cfg.mcp_multiplex_enabled:
            servers = cfg.mcp_multiplex_servers
            found.append(f"MCP multiplexer: enabled ({len(servers)} servers)")
        else:
            found.append("MCP multiplexer: disabled")
    else:
        errors.append(
            f"config not found at {cfg_path} — run 'toolrecall setup' or 'toolrecall init'"
        )

    for msg in found:
        print(f"  ✅ {msg}")
    if errors:
        print()
        for msg in errors:
            print(f"  ❌ {msg}")
        print()

    # ─── 2. systemd restart ─────────────────────────
    # Windows (and systems without systemd) skip straight to the direct
    # fallback below. Previously the unguarded subprocess.run crashed with
    # FileNotFoundError on Windows before the fallback was reachable
    # (handover report 0.8.19, bug 3).
    import shutil

    use_systemd = _cli_setup._host_os() != "windows" and shutil.which("systemctl") is not None
    result = None
    if use_systemd:
        print("🔄 Restarting via systemd --user...")
        try:
            result = subprocess.run(
                ["systemctl", "--user", "restart", "toolrecall-daemon"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except FileNotFoundError:
            result = None

    if result is None or result.returncode != 0:
        if result is not None:
            print(f"  ⚠️  systemctl restart returned exit {result.returncode}")
            print("     (exit -15 = SIGTERM = daemon was killed; exit 3 = not running)")
            if result.stderr.strip() and result.returncode not in (-15, 3):
                for line in result.stderr.strip().split("\n"):
                    print(f"     {line}")
        print("  → Falling back to direct daemon restart...")
        print()

        # Fallback: start daemon directly
        from toolrecall.daemon import stop_daemon

        stop_daemon()
        if _ensure_daemon():
            print("  ✅ Daemon started via fallback")
        else:
            print("  ❌ Could not start daemon — try 'toolrecall daemon --foreground'")
            print()
            print("=" * 56)
            return

    print("  ✅ systemd restart issued successfully")

    # ─── 3. Wait for readiness ─────────────────────
    from toolrecall.transport import TransportClient, DEFAULT_PATH

    print("  Waiting for daemon to accept connections...")
    for attempt in range(10):
        time.sleep(0.5)
        try:
            tc = TransportClient(DEFAULT_PATH)
            resp = tc.send({"cmd": "ping"})
            if resp.get("pong"):
                print(
                    f"  ✅ Daemon ready (PID {resp.get('pid')}) — connected (attempt {attempt + 1})"
                )
                break
        except Exception:
            continue
    else:
        print(
            "  ⚠️  Daemon started but not responding after 5s — check 'toolrecall daemon --status'"
        )

    # ─── 4. Summary ─────────────────────────────
    print()
    print("=" * 56)
    if errors:
        print(f"  ⚠️  Restarted with {len(errors)} config issue(s) to fix")
        for msg in errors:
            print(f"     ❌ {msg}")
        print()
        print("  Fix config issues above, then run 'toolrecall restart' again.")
    else:
        print("  ✅ Restart complete — everything looks good")
    print("=" * 56)


def cmd_logs():
    """Tail/filter the rotating ToolRecall log (payload-free, redacted)."""
    import argparse as _ap
    from pathlib import Path

    parser = _ap.ArgumentParser(prog="toolrecall logs")
    parser.add_argument("--tail", "-n", type=int, default=50, help="Lines to show (default 50)")
    parser.add_argument(
        "--level",
        type=str,
        default=None,
        help="Minimum level: DEBUG/INFO/WARNING/ERROR (default: show all)",
    )
    parser.add_argument("--file", type=str, default=None, help="Log file override (rarely needed)")
    args = parser.parse_args(sys.argv[2:])

    from toolrecall.config import load_config
    from toolrecall.logging_setup import resolve_log_file

    # Same resolution as the writer: --file > TOOLRECALL_LOG_FILE > [log] file > default.
    log_file = os.path.expanduser(args.file or resolve_log_file(load_config().get("log", "file")))
    log_path = Path(log_file)
    if not log_path.exists():
        print(f"No log file at {log_path} — nothing logged yet (or logging disabled).")
        return

    order = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
    min_rank = order.get((args.level or "").upper(), 0)
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    selected = []
    for line in lines:
        rank = 0
        for name, val in order.items():
            if f" {name} " in line:
                rank = val
                break
        if rank >= min_rank:
            selected.append(line)
    out = selected[-args.tail :] if min_rank else lines[-args.tail :]
    print("\n".join(out) if out else "(no matching lines)")


def cmd_top():
    """`toolrecall top` — live TUI dashboard (curses, zero deps).

    Read-only: per-cache hit rates + token accounting + access-log tail.
    Talks to the daemon over UDS; falls back to read-only SQLite when the
    daemon is down. Non-tty runs print a single plain-text snapshot.
    """
    from toolrecall.tui_top import main as tui_main

    sys.exit(tui_main(sys.argv[2:]))


def cmd_healthcheck():
    """Run the generalized daemon/cache healthcheck.

    Local-only: reuses ToolRecall's own transport/pid/lock paths. Flags:
      --json         machine-readable JSON object (health + warnings)
      --clean-stale  first remove a provably dead daemon.pid and orphaned
                     daemon-*.lck files (flock-verified), then report health

    Exit code:
      0  healthy
      1  daemon down or abnormal pid/lock/socket state
      2  hard failure (e.g. healthcheck module import error) or bad usage
    """
    args = sys.argv[2:]
    unknown = [a for a in args if a not in ("--json", "--clean-stale")]
    if unknown:
        print(f"toolrecall healthcheck: unknown argument(s): {' '.join(unknown)}", file=sys.stderr)
        print("  usage: toolrecall healthcheck [--json] [--clean-stale]", file=sys.stderr)
        sys.exit(2)
    try:
        from toolrecall import healthcheck as _hc

        code = _hc.run(as_json="--json" in args, clean_stale="--clean-stale" in args)
    except Exception as e:  # noqa: BLE001  (surface a hard failure as exit 2)
        print(f"toolrecall healthcheck error: {e}")
        code = 2
    sys.exit(code)
