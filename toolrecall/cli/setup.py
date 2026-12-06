"""CLI — first-run commands: ``toolrecall init`` and ``toolrecall setup``.

``init`` writes ``~/.config/toolrecall/toolrecall.toml`` (default-deny) and a
mode-600 ``.env``. ``setup`` runs the whole first-run sequence: config,
autostart service (systemd user unit on Linux, LaunchAgent on macOS), daemon
start, MCP registration with detected agents (Claude Code, Cursor, Cline,
OpenCode, Antigravity), the opt-in ``.pth`` shim for a Hermes venv, and the
opt-in proxy attach for Hermes. Also holds the helpers ``toolrecall proxy``
and ``toolrecall stop`` use to attach and detach agents' base URLs.

Commands defined here:

- ``toolrecall init`` — create boilerplate config and .env for users with
  interactive setup
- ``toolrecall setup`` — the first-run sequence above

Flags and output: ``docs/CLI.md``.
"""

import logging
import os
import sys

logger = logging.getLogger("toolrecall.cli")


def _get_daemon_cli():
    from toolrecall.cli import daemon as _cli_daemon

    return _cli_daemon


def _stdin_is_interactive() -> bool:
    """True only when a prompt could actually get an answer.

    Non-tty stdin (CI, cron, a closed fd, pytest's capture) cannot answer a
    question, and it makes ``input()`` raise ``OSError`` where callers used to
    catch only ``EOFError`` — which crashed ``toolrecall setup`` on a scripted
    run instead of taking its documented non-interactive default. This is the
    gate for DECIDING whether to offer a prompt; prompt sites additionally
    treat an unreadable stdin as "no answer" (see ``_confirm_install``) so that
    a piped ``yes | toolrecall shim --install`` keeps working.
    """
    try:
        return sys.stdin.isatty()
    except (ValueError, OSError):  # detached or closed stdin
        return False


def cmd_init():
    """Create boilerplate config and .env for users with interactive setup."""
    import os
    import sys

    cfg_dir = os.path.expanduser("~/.config/toolrecall")
    os.makedirs(cfg_dir, exist_ok=True)

    cfg_path = os.path.join(cfg_dir, "toolrecall.toml")
    env_path = os.path.join(cfg_dir, ".env")

    # ─── Security banner ───────────────────────────────
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  ⚠️  ToolRecall Security Setup                          ║")
    print("║                                                          ║")
    print("║  ToolRecall uses DEFAULT-DENY path access control.       ║")
    print("║  The agent can ONLY read files under directories you     ║")
    print("║  explicitly allow below.                                ║")
    print("║                                                          ║")
    print("║  ⚠️  IMPORTANT — Consequences of allowing a path:        ║")
    print("║   • Every file under that path becomes readable          ║")
    print("║     through ToolRecall's MCP layer.                      ║")
    print("║   • If the agent is prompt-injected, files under         ║")
    print("║     allowed paths could be exfiltrated.                  ║")
    print("║   • Credential files (.env, .ssh/, .pem, .gitconfig)    ║")
    print("║     are still blocked inside allowed paths.              ║")
    print("║                                                          ║")
    print("║  Best practice: only add directories the agent needs.    ║")
    print("╚══════════════════════════════════════════════════════════╝")
    print()

    # ─── Interactive path collection (fallback to default if non-TTY) ─
    default_paths = ["/tmp", "~/.toolrecall"]
    paths = []

    if not sys.stdin.isatty():
        # Non-TTY (e.g. CI, Docker, pipe) — use defaults silently
        paths = list(default_paths)
        print("📄 Non-interactive shell detected — using default allowed paths.")
        print(f"   Allowed: {', '.join(default_paths)}")
        print("   Edit ~/.config/toolrecall/toolrecall.toml later to add more paths.")
        print()
    else:
        print("Enter the directories your agent should be able to read.")
        print("One path per line. Empty line when done.")
        print(f"Default (press Enter): {', '.join(default_paths)}")
        print()
        print("  ⚠️  Home directory (~/) is NOT in the default allowlist.")
        print("     Add only what the agent needs — keep everything else off-limits.")
        print()

        first = True
        while True:
            prompt = "Path 1: " if first else f"Path {len(paths) + 1}: "
            user_input = input(prompt).strip()
            first = False
            if not user_input:
                if not paths:
                    paths = list(default_paths)
                    print(f"  → Using defaults: {', '.join(default_paths)}")
                break
            expanded = os.path.expanduser(user_input)
            if not os.path.isdir(expanded):
                print(f"  ⚠️  Directory does not exist: {expanded}")
                yn = input("  Add anyway? [y/N] ").strip().lower()
                if yn != "y":
                    continue
            paths.append(user_input)

        print()

    # ─── Cache key normalization toggle ──────────────────
    print()
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  🔑 Cache Key Normalization (Track 1 — Semantic Intent) ║")
    print("║                                                          ║")
    print("║  Normalizes tool call arguments before cache key         ║")
    print("║  generation so that semantically identical calls         ║")
    print("║  produce the same cache key:                            ║")
    print("║                                                          ║")
    print("║  • Sorts JSON keys — {b:2, a:1} == {a:1, b:2}          ║")
    print('║  • Strips whitespace — "  /tmp  " == "/tmp"            ║')
    print("║  • Removes noise — timestamps, session IDs, trace IDs   ║")
    print('║  • Lowercases command names — "LS -la" == "ls -la"     ║')
    print("║                                                          ║")
    print("║  ⚠️  Changes existing cache keys — existing entries      ║")
    print("║     become orphans until they expire or are overwritten. ║")
    print("╚══════════════════════════════════════════════════════════╝")
    print()

    norm_enabled = False
    if sys.stdin.isatty():
        resp = input("Enable cache key normalization? [y/N] ").strip().lower()
        norm_enabled = resp == "y"
        if norm_enabled:
            print("  ✅ Normalization enabled — broader cache hits across rephrased queries.")
        else:
            print("  ℹ️  Normalization disabled (default) — can be enabled later via config.")
        print()
    else:
        print("  ℹ️  Non-interactive — normalization disabled (default).")
        print("     Set [norm].enabled = true in config.toml to enable.")
        print()

    norm_toml = f"""
[norm]
# Cache key normalization — deterministic JSON + noise stripping.
# When enabled, tool call arguments are normalized before cache key
# generation: keys sorted, whitespace stripped, non-semantic fields
# (timestamps, session IDs, request IDs, trace IDs, nonces) removed.
# ⚠️ Changing this invalidates existing cache entries.
enabled = {"true" if norm_enabled else "false"}
"""

    # ─── Build config content ──────────────────────────
    paths_toml = ",\n    ".join(f'"{p}"' for p in paths)

    cfg_content = f"""# ToolRecall Configuration
# Created by `toolrecall init`

[storage]
backend = "sqlite"

[cache]
file_ttl = -1          # read_file: until file modification
skill_ttl = -1         # skill_view: until a skill file changes (0 = never, N = max age s)
terminal_default_ttl = 300

[security]
tool_access_control = false
dangerous_tool_keywords = []

[mcp]
# ⚠️ SECURITY: Default-deny file access control.
# The agent can ONLY read files under these directories.
# Add paths the agent needs — nothing more.
# Credential files (.env, .ssh/, .pem) are still blocked inside
# allowed paths as a secondary safety net.
allowed_paths = [
    {paths_toml}
]
allow_terminal = true
allow_invalidate = false

[mcp_multiplex]
enabled = true
default_ttl = 60
# Server names: auto-resolved via built-in registry.
# Built-in (stdlib, no deps): time, github, sequential-thinking
# External (needs uvx): fetch, filesystem, git, memory, brave-search, playwright, slack
servers = ["time", "sequential-thinking"]
idle_minutes = 15

# Custom server overrides (optional — auto-resolve is the default).
# Uncomment to override auto-resolved servers or add custom ones:
# [mcp_multiplex.servers_config]
# github = {{ command = "npx", args = ["-y", "@modelcontextprotocol/server-github"] }}
# fetch = {{ command = "uvx", args = ["mcp-server-fetch"] }}

[forward_proxy]
# ToolRecall Daemon starts the forward proxy on :8569 automatically.
# Set TOOLRECALL_FORWARD_PORT to change the default port.
# Point your API client at http://localhost:8569 to get cached API responses.
{norm_toml}"""

    env_content = """# ToolRecall Secrets
# Loaded safely by the Daemon. Do NOT commit this file.
# Example for GitHub MCP:
GITHUB_PERSONAL_ACCESS_TOKEN=""
"""

    created_cfg = False
    if not os.path.exists(cfg_path):
        with open(cfg_path, "w") as f:
            f.write(cfg_content)
        created_cfg = True
    else:
        print("ℹ️  toolrecall.toml already exists — not overwriting.")
        print("   Run `toolrecall config-set mcp.allowed_paths [...]` to update paths.")
        print()

    created_env = False
    if not os.path.exists(env_path):
        with open(env_path, "w") as f:
            f.write(env_content)
        os.chmod(env_path, 0o600)
        created_env = True

    print(f"ToolRecall directory: {cfg_dir}")
    if created_cfg:
        print("✅ Created ~/.config/toolrecall/toolrecall.toml")
        print(f"   Allowed paths: {', '.join(paths)}")
    if created_env:
        print("✅ Created .env (API keys — keep secret!)")

    print()
    print("Next steps:")
    print(f"  1. Edit {env_path} to add your API keys (if needed)")


def _announce_all(targets, verb: str) -> None:
    """Print the impact of a machine-wide shim operation before it runs."""
    print()
    print("⚠️  MACHINE-WIDE SHIM OPERATION (--all)")
    print(f"   Environments: {len(targets)}")
    for v in targets:
        print(f"     - {v.root}")
    if verb == "install":
        print("   Each target gets:")
        print("     • the toolrecall package installed/upgraded in its venv")
        print("     • site-packages/tr_shim.pth, which patches builtins.open for")
        print("       EVERY future Python process started from that venv")
        print("   Impact to expect:")
        print("     • benchmark / measurement venvs become cache-contaminated")
        print("       (a 'naive' arm starts hitting ToolRecall's cache)")
        print("     • code that reads changing files can be served cached bytes")
        print("     • the change persists until `toolrecall shim --uninstall -v <path>`")
    else:
        print("   Removes tr_shim.pth from each target; new processes in those")
        print("   environments stop being cached. The package stays installed.")
    print("   Safer alternatives: --venv <path>, or --reconcile for declared runtimes.")
    print("   Docs: docs/CLI.md → “Machine-wide installs”.")


def _confirm_all(targets, verb: str) -> bool:
    """One consolidated opt-in prompt for a machine-wide operation (default NO)."""
    try:
        resp = input(f"  Proceed with {verb} in ALL {len(targets)} venv(s)? [y/N] ").strip().lower()
    except (EOFError, OSError, KeyboardInterrupt):
        return False
    return resp in ("y", "yes")


def _confirm_install(v) -> bool:
    """Show the opt-in prompt for shimming a Python venv. Default DISABLED (N)."""
    try:
        print()
        if v is not None:
            print(f"Detected Python agent venv: {v.root}")
        print("  ToolRecall's .pth shim patches open()/subprocess for EVERY python")
        print("  process in this venv for transparent caching.")
        print()
        print("  Risks:    broad interception of non-agent reads; stale-content caching;")
        print("            behavior changes if daemon is down.")
        print("  Benefits: zero-config cache, ~99% hit rate, terminal dedup, token savings.")
        print()
        resp = input("  Enable shim? [y/N] ").strip().lower()
    except (EOFError, OSError, KeyboardInterrupt):
        # OSError is the non-tty case: "reading from stdin while output is
        # captured" (pytest, CI, a closed fd). Catching it here — rather than
        # gating on isatty() — keeps a piped `yes | toolrecall shim --install`
        # working while never crashing on stdin that cannot answer.
        return False
    return resp in ("y", "yes")


SYSTEMD_SERVICE_CONTENT = """[Unit]
Description=ToolRecall Cache Daemon
After=network.target

[Service]
Type=simple
ExecStart=%s
Restart=on-failure
RestartSec=5s
# Kill the daemon quickly on stop — the daemon's accept() loop has a 1s
# poll timeout and exits cleanly within ~2s.  The default 90s timeout
# leaves a hung daemon blocking restarts for over a minute.
TimeoutStopSec=10

[Install]
WantedBy=default.target
"""


def _host_os() -> str:
    """Classify the host OS: 'macos', 'windows', or 'linux'.

    systemd autostart only applies on Linux; macOS uses launchd, and
    Windows has no per-user service manager we target here.
    """
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("win"):
        return "windows"
    return "linux"


# macOS LaunchAgent plist (equivalent of the Linux systemd user service).
# Loaded at login via RunAtLoad; KeepAlive restarts the daemon if it exits.
LAUNCH_AGENT_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{toolrecall_bin}</string>
        <string>daemon</string>
        <string>--foreground</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
</dict>
</plist>
"""


def _install_macos_launch_agent() -> tuple[bool, str]:
    """Install a macOS LaunchAgent that starts the ToolRecall daemon at login.

    Writes a plist to ~/Library/LaunchAgents and, if possible, loads it
    immediately with launchctl. Even when launchctl is unavailable, the
    RunAtLoad plist guarantees an autostart at the next login.
    """
    import shutil as _shutil
    import subprocess as _sp

    label = "toolrecall-daemon"
    agents_dir = os.path.expanduser("~/Library/LaunchAgents")
    plist_path = os.path.join(agents_dir, label + ".plist")

    # Prefer the on-disk binary and resolve to an absolute path -- launchd
    # does NOT expand "~" inside ProgramArguments.
    toolrecall_bin = _shutil.which("toolrecall") or os.path.expanduser("~/.local/bin/toolrecall")
    if not toolrecall_bin or not os.path.exists(toolrecall_bin):
        return False, "macOS autostart skipped: toolrecall binary not found"

    try:
        os.makedirs(agents_dir, exist_ok=True)
        with open(plist_path, "w") as f:
            f.write(LAUNCH_AGENT_PLIST.format(label=label, toolrecall_bin=toolrecall_bin))
        # Best-effort immediate load; non-fatal, next-login start still applies.
        _sp.run(["launchctl", "load", plist_path], capture_output=True, timeout=10)
        return True, f"macOS autostart: LaunchAgent installed ({plist_path})"
    except Exception:
        return False, "macOS autostart could not be installed"


def _install_windows_scheduled_task() -> tuple[bool, str]:
    """Install a per-user Windows Scheduled Task that starts the daemon at logon.

    Windows equivalent of the macOS LaunchAgent / Linux systemd user unit:
    `schtasks /SC ONLOGSTART` runs at every login, needs no admin rights,
    and is idempotent (/F overwrites an existing task).
    """
    import shutil as _shutil
    import subprocess as _sp

    task_name = "ToolRecall Daemon"
    toolrecall_bin = _shutil.which("toolrecall")
    if not toolrecall_bin:
        return False, "Windows autostart skipped: toolrecall binary not found"
    tr = f'"{toolrecall_bin}" daemon'
    try:
        r = _sp.run(
            [
                "schtasks",
                "/Create",
                "/TN",
                task_name,
                "/TR",
                tr,
                "/SC",
                "ONLOGSTART",
                "/RL",
                "LIMITED",
                "/F",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode == 0:
            return True, f"Windows autostart: scheduled task '{task_name}' created (ONLOGSTART)"
        return False, f"Windows autostart failed: {(r.stderr or r.stdout).strip()[:200]}"
    except FileNotFoundError:
        return False, "Windows autostart skipped: schtasks not found"
    except Exception as e:
        return False, f"Windows autostart could not be installed: {e}"


def cmd_setup():
    """One-shot setup: init config → install autostart service → ensure daemon + shim."""
    import os

    args = sys.argv[2:]
    if "--help" in args or "-h" in args:
        print("Usage: toolrecall setup")
        print()
        print("One-shot setup: create config, install autostart service, configure agents,")
        print("install the Python shim, and start the daemon.")
        return

    print("=" * 56)
    print("  ToolRecall Setup — one-time installation")
    print("=" * 56)
    print()

    steps_ok: list[str] = []
    errors: list[str] = []

    # ─── 1. Config / init ───────────────────────────
    cfg_path = os.path.expanduser("~/.config/toolrecall/toolrecall.toml")
    if not os.path.exists(cfg_path):
        print("📄 No config found — running 'toolrecall init'...")
        cmd_init()
        print()
    else:
        steps_ok.append("config: found")

    # ─── 2. Autostart service (OS-specific) ────────
    if _host_os() == "macos":
        ok, msg = _install_macos_launch_agent()
        (steps_ok if ok else errors).append(msg)
    elif _host_os() == "linux":
        import subprocess

        try:
            systemd_dir = os.path.expanduser("~/.config/systemd/user")
            service_path = os.path.join(systemd_dir, "toolrecall-daemon.service")
            os.makedirs(systemd_dir, exist_ok=True)

            toolrecall_bin = os.path.expanduser("~/.local/bin/toolrecall")
            if not os.path.exists(toolrecall_bin):
                import shutil

                toolrecall_bin = shutil.which("toolrecall") or toolrecall_bin
            service_content = SYSTEMD_SERVICE_CONTENT % (toolrecall_bin + " daemon --foreground")
            with open(service_path, "w") as f:
                f.write(service_content)

            subprocess.run(
                ["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=10
            )
            enabled = subprocess.run(
                ["systemctl", "--user", "enable", "toolrecall-daemon"],
                capture_output=True,
                timeout=10,
            )
            if enabled.returncode == 0:
                steps_ok.append("systemd service: written + enabled")
            else:
                steps_ok.append(
                    "systemd service: written (enable failed — run "
                    "`systemctl --user enable toolrecall-daemon`)"
                )
        except FileNotFoundError:
            # No systemctl on this Linux (e.g. minimal container) — daemon
            # still starts via _ensure_daemon's direct-launch fallback.
            steps_ok.append(
                "systemd service: written (systemctl not found — daemon runs via direct launch)"
            )
    else:  # windows
        ok, msg = _install_windows_scheduled_task()
        (steps_ok if ok else errors).append(msg)

    # ─── 3. Daemon (auto-start) ────────────
    if _get_daemon_cli()._ensure_daemon():
        steps_ok.append("daemon: running")
    else:
        errors.append("daemon could not be started")

    # ─── 4. Agent integration ────────────────
    agents = _ensure_agent_integration()
    found_agents = [k for k, v in agents.items() if v]
    if found_agents:
        steps_ok.append(f"agent integration: {', '.join(found_agents)}")
    else:
        steps_ok.append("agent integration: none detected")

    # ─── 5. API proxy attachment (billed-token savings path) ────
    # Only automatic on explicit opt-in (--yes) or interactive yes: pointing
    # an agent's LLM traffic at the proxy changes its failure mode, so this
    # is gated AND health-checked (never attach to a dead proxy).
    import shutil as _shutil_step5

    if _shutil_step5.which("hermes"):
        yes = "--yes" in sys.argv
        # isatty too: without it a scripted/CI run printed an interactive
        # question and then hit the prompt's OSError (2026-09-28). The env
        # var remains the explicit opt-out; this makes the flag honest.
        interactive = "TOOLRECALL_NONINTERACTIVE" not in os.environ and _stdin_is_interactive()
        if yes:
            ok, msg = _attach_hermes_to_proxy()
            (steps_ok if ok else errors).append(f"API proxy: {msg}")
        elif interactive:
            print()
            print("  Attach the detected agent's LLM traffic to the ToolRecall API proxy?")
            print("  This is what enables billed-token savings (api_cache replay")
            print("  + usage capture). Proxy is health-checked; a backup of your")
            print("  config is kept; detach anytime: toolrecall proxy detach")
            if _confirm_install(None):
                ok, msg = _attach_hermes_to_proxy()
                (steps_ok if ok else errors).append(f"API proxy: {msg}")
            else:
                steps_ok.append("API proxy: not attached (opt-in later: toolrecall proxy attach)")
        else:
            steps_ok.append(
                "API proxy: not attached (non-interactive; use --yes or toolrecall proxy attach)"
            )
    else:
        steps_ok.append("API proxy: Hermes not detected — skipped")

    # ─── Summary ──────────────────────────────────
    print()
    for msg in steps_ok:
        print(f"  ✅ {msg}")
    for msg in errors:
        print(f"  ❌ {msg}")
    print()
    print("=" * 56)
    if errors:
        print(f"  ⚠️  Setup finished with {len(errors)} issue(s)")
    else:
        print("  ✅ Setup complete — ToolRecall is ready")
    if not found_agents:
        print()
        print(_MANUAL_AGENT_GUIDE)
    else:
        print()
        print("  ℹ️  ToolRecall MCP tools available on next agent restart")
        print("     Agents must be told to use cached_read/cached_terminal over native tools")
        print("     (ToolRecall instruction snippets appended to agent configs where applicable)")
        print()
        print("  📦 Cached terminal commands (read-only):")
        print("     System: hostname(3600), whoami(3600), pwd(3600), uptime(300), uname(3600)")
        print("     Files:  ls(60), cat(30), head(30), tail(30), wc(30)")
        print("     Search: grep(60), rg(60), find(60), fd(60)")
        print("     Git:    status(30), diff(30), log(30), branch(300), stash(300)")
        print(
            "     Env:    which(3600), python3 --version(3600), pip list(600), node --version(3600)"
        )
        print("     Disk:   du(120), df(120)")
        print()
        print("  ⚠️  Security: only read-only commands are cached. Dangerous commands")
        print("     (rm, sudo, mv, git push, kill) are NEVER cached. Use ttl=0 to bypass.")
    print("=" * 56)


def _ensure_agent_integration():
    """Auto-detect supported agents and wire up ToolRecall access.

    Python agents with their own venv (Hermes, Codex, OpenCode) get the
    transparent cache via a ``.pth`` shim dropped into that venv's
    site-packages. This is **opt-in and default-disabled**: installing a shim
    patches open()/subprocess for EVERY python process in the venv, so we only
    do it after an explicit yes (or ``--yes`` / ``TOOLRECALL_NONINTERACTIVE``
    with ``--yes``). The ✅ is only printed after a probe confirms
    ``import toolrecall.shim`` works in that venv from a neutral cwd.

    Non-Python agents use the MCP bridge instead:
      - Claude Code: prefers `claude mcp add` (automatic), falls back to
        writing ~/.claude.json directly.
      - OpenCode/Crush: writes ~/.opencode/opencode.jsonc.

    Returns dict with keys: 'hermes', 'opencode', 'antigravity', 'claude', 'cline', 'cursor' — bool per agent.
    """
    import os
    import subprocess
    import json
    import shutil

    result = {}

    # ─── Hermes Agent (and any Python agent in its own venv) ───────────────
    # The OS-level .pth shim is agent-agnostic; detection is just "is there a
    # Python env we could shim?". We only auto-install into the Hermes venv on
    # explicit opt-in. This REPLACES the old behavior that printed an
    # unverified "✅ active" just because the `hermes` binary existed on PATH.
    from toolrecall import venvs as venv_mod

    hermes_bin = shutil.which("hermes")
    if hermes_bin:
        # Locate the Hermes venv via generic discovery (by venv containing the
        # hermes launcher, or by matching the binary's own environment).
        target = None
        for v in venv_mod.discover_python_venvs():
            launcher_bin = os.path.join(os.path.dirname(v.python), "hermes")
            if os.path.isfile(launcher_bin):
                target = v
                break
        if target is None:
            # Fall back to the current interpreter if it has a `hermes` launcher
            cur_l = os.path.join(os.path.dirname(sys.executable), "hermes")
            if os.path.isfile(cur_l):
                for p in sys.path:
                    if p.endswith("site-packages") and os.path.isdir(p):
                        target = venv_mod.Venv(
                            root=os.path.dirname(os.path.dirname(p)),
                            python=sys.executable,
                            site_packages=p,
                        )
                        break

        if target is not None:
            yes = "--yes" in sys.argv
            interactive = "TOOLRECALL_NONINTERACTIVE" not in os.environ
            if yes:
                # Explicit --yes → auto-install with verification
                done = venv_mod.ensure_shim(target)
                result["hermes"] = done
                if done:
                    print(
                        f"  ✅ Hermes transparent cache active in {target.root} "
                        "(verified: import toolrecall.shim probe passed)"
                    )
                else:
                    print(f"  ⚠️  Hermes shim install FAILED in {target.root}")
                    print(
                        "     `toolrecall` may not be installed in that venv "
                        "or the venv is read-only."
                    )
            elif interactive:
                # Interactive without --yes → show opt-in prompt (default N)
                if not _confirm_install(target):
                    print("  ℹ️  Hermes detected but shim not enabled (opt-in, default off).")
                    result["hermes"] = False
                else:
                    done = venv_mod.ensure_shim(target)
                    result["hermes"] = done
                    if done:
                        print(
                            f"  ✅ Hermes shim active in {target.root} "
                            "(verified: import toolrecall.shim OK)"
                        )
                    else:
                        print(f"  ⚠️  Hermes shim install FAILED in {target.root}")
                        print(
                            "     `toolrecall` may not be installed in that venv "
                            "or the venv is read-only."
                        )
            else:
                # Non-interactive without --yes (e.g. `setup` in CI) → leave off
                result["hermes"] = False
        else:
            result["hermes"] = False

    # ─── OpenCode / Crush ────────────────────────────────────────────────
    xdg_config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    oc_xdg_dir = os.path.join(xdg_config, "opencode")
    oc_legacy_dir = os.path.expanduser("~/.opencode")
    oc_bin = shutil.which("opencode") or (
        os.path.join(oc_legacy_dir, "bin", "opencode")
        if os.path.isfile(os.path.join(oc_legacy_dir, "bin", "opencode"))
        else None
    )
    oc_config_path = None
    if os.path.isdir(oc_xdg_dir) or oc_bin:
        json_cand = os.path.join(oc_xdg_dir, "opencode.json")
        jsonc_cand = os.path.join(oc_xdg_dir, "opencode.jsonc")
        oc_config_path = (
            json_cand
            if os.path.isfile(json_cand) and not os.path.isfile(jsonc_cand)
            else jsonc_cand
        )
    else:
        for fname in ("opencode.jsonc", "opencode.json"):
            cand = os.path.join(oc_legacy_dir, fname)
            if os.path.isfile(cand):
                oc_config_path = cand
                break

    if oc_config_path:
        wrote, warn = _prepare_opencode_config(oc_config_path)
        if wrote:
            print(f"  ✅ OpenCode MCP config written (automatic): {oc_config_path}")
            result["opencode"] = True
        else:
            print(f"  ⚠️  OpenCode MCP config NOT written: {warn}")
            result["opencode"] = False
    else:
        result["opencode"] = False

    # ─── Google Antigravity (2.0 / IDE / CLI) ───────────────────────────
    # All Antigravity surfaces read ~/.gemini/config/mcp_config.json (global)
    # or .agents/mcp_config.json (workspace). We write the global file —
    # workspace files belong to the project. Merge-preserving: existing
    # servers stay untouched, only the "toolrecall" entry is added.
    ag_home = os.path.expanduser("~/.gemini")
    if os.path.isdir(ag_home):
        ag_config_path = os.path.join(ag_home, "config", "mcp_config.json")
        wrote, warn = _prepare_antigravity_config(ag_config_path)
        if wrote:
            print(f"  ✅ Antigravity MCP config written (automatic): {ag_config_path}")
            result["antigravity"] = True
            _print_antigravity_notice()
            try:
                from toolrecall import docs

                agy_idx = docs.index_antigravity()
                if agy_idx.get("total", 0) > 0:
                    print(
                        f"  ✅ Antigravity skills & plugins auto-indexed ({agy_idx['total']} pages in FTS5)"
                    )
            except Exception as err:
                logger.debug("Antigravity auto-index failed: %s", err)
        else:
            print(f"  ⚠️  Antigravity MCP config NOT written: {warn}")
            result["antigravity"] = False
    else:
        result["antigravity"] = False

    # ─── Claude Code ────────────────────────────────
    claude_bin = shutil.which("claude")
    # Initialize unconditionally: when the `claude` binary is absent but a
    # ~/.claude.json fallback fires, this variable must still exist below.
    # Default to multiplexer-only: file caching via MCP was tested on Claude
    # Code and showed a 2.4× cost increase (Claude Code manages its own context).
    claude_multiplexer_only = True
    claude_skip = False

    claude_json_path = os.path.expanduser("~/.claude.json")
    local_stdio_mcps = []
    remote_http_mcps = []
    if os.path.exists(claude_json_path):
        try:
            with open(claude_json_path, encoding="utf-8") as _f:
                _cc_cfg = json.load(_f)
                _mcps = _cc_cfg.get("mcpServers") or {}
                for _name, _spec in _mcps.items():
                    if _name == "toolrecall":
                        continue
                    if isinstance(_spec, dict):
                        if _spec.get("command"):
                            local_stdio_mcps.append(_name)
                        elif _spec.get("url") or _spec.get("type") in ("http", "sse"):
                            remote_http_mcps.append(_name)
        except (OSError, json.JSONDecodeError):
            local_stdio_mcps = []
            remote_http_mcps = []

    if claude_bin:
        # Prompt user: offer full bridge mode only if explicitly desired.
        if "--yes" not in sys.argv and "TOOLRECALL_NONINTERACTIVE" not in os.environ:
            print()
            print("  ℹ️  Claude Code detected:")
            if remote_http_mcps and not local_stdio_mcps:
                print(
                    f"     • Found {len(remote_http_mcps)} remote HTTP MCP server(s): {', '.join(remote_http_mcps)}"
                )
                print("       (Remote HTTP MCPs have no local subprocesses to pool).")
                print("     • Claude Code manages context and stubs unchanged file reads natively.")
                print("     • Interactive sessions will not see token savings from ToolRecall.")
                print("     • ToolRecall benefits Claude Code in headless CI replay ('claude -p').")
                print()
                print("  Options:")
                print("    s) Skip Claude Code setup — recommended for interactive use (default)")
                print(
                    "    m) Multiplexer-only — host-wide MCP pooling (if you add local stdio MCPs later)"
                )
                print(
                    "    f) Full bridge — file cache + multiplexer (warning: 2.4× cost increase tested)"
                )
                print()
                try:
                    claude_choice = input("  Install [S/m/f]: ").strip().lower()
                    if claude_choice == "f":
                        claude_multiplexer_only = False
                    elif claude_choice == "m":
                        claude_multiplexer_only = True
                    else:
                        claude_skip = True
                except (EOFError, OSError, KeyboardInterrupt):
                    claude_skip = True
            else:
                if local_stdio_mcps:
                    print(
                        f"     • Found {len(local_stdio_mcps)} local stdio MCP server(s): {', '.join(local_stdio_mcps)}"
                    )
                print(
                    "     • ToolRecall's MCP multiplexer pools local stdio MCP servers host-wide, cutting RAM by ~70%."
                )
                print(
                    "     • (Note: Full MCP file caching increases cost on Claude Code by 2.4× and is not recommended)."
                )
                print()
                print("  Options:")
                print(
                    "    m) Multiplexer-only — host-wide MCP pooling, no file stubs (recommended, default)"
                )
                print("    s) Skip Claude Code setup (if you use Claude Code only interactively)")
                print(
                    "    f) Full bridge — file cache + multiplexer (warning: 2.4× cost increase tested)"
                )
                print()
                try:
                    claude_choice = input("  Install [M/s/f]: ").strip().lower()
                    if claude_choice == "f":
                        claude_multiplexer_only = False
                    elif claude_choice == "s":
                        claude_skip = True
                except (EOFError, OSError, KeyboardInterrupt):
                    pass  # Non-interactive (or non-tty stdin) → default to multiplexer-only

        if claude_skip:
            print(
                "  ⏭️  Skipped Claude Code integration (Claude Code manages context natively in interactive sessions)"
            )
            result["claude"] = False
        else:
            # Automatic: uses Claude's own CLI to register the MCP server
            mcp_args = ["toolrecall", "mcp"]
            if claude_multiplexer_only:
                mcp_args.append("--multiplexer-only")
            try:
                r = subprocess.run(
                    [claude_bin, "mcp", "add", "toolrecall", "-s", "user", "--"] + mcp_args,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if r.returncode == 0:
                    label = "multiplexer-only" if claude_multiplexer_only else "full"
                    print(
                        f"  ✅ Claude Code MCP server registered ({label} — via 'claude mcp add')"
                    )
                    result["claude"] = True
                else:
                    print(
                        f"  ⚠️  'claude mcp add' returned exit {r.returncode} — falling back to direct config"
                    )
                    if r.stderr.strip():
                        print(f"     stderr: {r.stderr.strip()[:200]}")
                    _write_claude_json_config(multiplexer_only=claude_multiplexer_only)
                    result["claude"] = True
            except FileNotFoundError:
                _write_claude_json_config(multiplexer_only=claude_multiplexer_only)
                result["claude"] = True
            except subprocess.TimeoutExpired:
                print("  ⚠️  'claude mcp add' timed out — falling back to direct config")
                _write_claude_json_config(multiplexer_only=claude_multiplexer_only)
                result["claude"] = True
    else:
        # Fallback: detect via ~/.claude.json
        claude_json = os.path.expanduser("~/.claude.json")
        if os.path.exists(claude_json):
            _write_claude_json_config(multiplexer_only=claude_multiplexer_only)
            label = "multiplexer-only" if claude_multiplexer_only else "full"
            print(f"  ✅ Claude Code MCP config written ({label}, automatic): {claude_json}")
            result["claude"] = True

    # Instruction snippet: tell Claude to prefer cached tools (only for full mode)
    claude_dotdir = os.path.expanduser("~/.claude/claude_dotfiles")
    claude_md = os.path.join(claude_dotdir, "claude.md")
    if result.get("claude") and not claude_multiplexer_only and not os.path.exists(claude_md):
        os.makedirs(claude_dotdir, exist_ok=True)
        try:
            with open(claude_md, "w") as f:
                f.write(_CLAUDE_INSTRUCTION_SNIPPET)
            print(f"  ✅ Claude Code instruction snippet written (automatic): {claude_md}")
        except (OSError, IOError) as e:
            print(f"  ⚠️  Could not write instruction snippet: {e}")
    elif result.get("claude") and not claude_multiplexer_only and os.path.exists(claude_md):
        try:
            with open(claude_md) as f:
                content = f.read()
                if "ToolRecall" not in content:
                    with open(claude_md, "a") as f2:
                        f2.write(_CLAUDE_INSTRUCTION_SNIPPET)
                    print(f"  ✅ Appended ToolRecall instruction to {claude_md}")
        except (OSError, IOError) as e:
            print(f"  ⚠️  Could not check/update instruction snippet: {e}")

    if result.get("claude"):
        try:
            from toolrecall import docs

            cc_idx = docs.index_claude_code()
            if cc_idx.get("total", 0) > 0:
                print(
                    f"  ✅ Claude Code instructions & skills auto-indexed ({cc_idx['total']} pages in FTS5)"
                )
        except Exception as err:
            logger.debug("Claude Code auto-index failed: %s", err)

    # ─── Cline ───────────────────────────────────────────────────────────
    cline_bin = shutil.which("cline")
    cline_dir = os.path.expanduser("~/.config/cline")
    cline_rules = os.path.expanduser("~/.clinerules")
    vscode_cline_dir = os.path.expanduser(
        "~/.config/Code/User/globalStorage/saoudrizwan.claude-dev/settings"
    )

    cline_target = None
    if os.path.isdir(vscode_cline_dir):
        cline_target = os.path.join(vscode_cline_dir, "cline_mcp_settings.json")
    elif os.path.isdir(cline_dir) or os.path.isfile(cline_rules) or cline_bin:
        cline_target = os.path.join(cline_dir, "mcp_settings.json")

    if cline_target:
        wrote, info = _prepare_cline_config(cline_target)
        if wrote:
            print(f"  ✅ Cline MCP config written (automatic): {cline_target}")
            result["cline"] = True
        else:
            print(f"  ⚠️  Cline MCP config NOT written: {info}")
            result["cline"] = False
    else:
        result["cline"] = False

    # ─── Cursor ──────────────────────────────────────────────────────────
    cursor_bin = shutil.which("cursor")
    cursor_dir = os.path.expanduser("~/.cursor")
    cursor_config_dir = os.path.expanduser("~/.config/Cursor")

    if cursor_bin or os.path.isdir(cursor_dir) or os.path.isdir(cursor_config_dir):
        cursor_target = os.path.join(cursor_dir, "mcp.json")
        wrote, info = _prepare_cursor_config(cursor_target)
        if wrote:
            print(f"  ✅ Cursor MCP config written (multiplexer-only, automatic): {cursor_target}")
            result["cursor"] = True
        else:
            print(f"  ⚠️  Cursor MCP config NOT written: {info}")
            result["cursor"] = False
    else:
        result["cursor"] = False

    return result


_CLAUDE_INSTRUCTION_SNIPPET = """
## ToolRecall Cache
ToolRecall is installed. When reading files, use `cached_read` via MCP instead of `read_file`.
When running terminal commands, use `cached_terminal` instead of `terminal`.
"""


def _proxy_alive(timeout: float = 3.0) -> bool:
    """True when the forward proxy answers on 127.0.0.1:8569.

    Gate for the provider base_url rewrite: we never point an agent's LLM
    traffic at a dead proxy. Any response (even 401 from upstream auth)
    proves the proxy is listening and routing; only connection errors
    count as down.
    """
    import urllib.error
    import urllib.request

    port = os.environ.get("TOOLRECALL_FORWARD_PORT", "8569")
    try:
        # nosemgrep: dynamic-urllib-use-detected — loopback-only probe of our own
        # proxy; port from env, no user URL
        urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=timeout)  # nosemgrep
        return True
    except urllib.error.HTTPError:
        return True  # proxy answered (upstream auth error) — it's alive
    except Exception:
        return False


# Documented API endpoints of the providers a Hermes config can name without a
# base_url. Used by `proxy attach` to write the upstream into the proxy URL.
_PROVIDER_BASE_URLS = {
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "deepseek": "https://api.deepseek.com/v1",
    "xai": "https://api.x.ai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "groq": "https://api.groq.com/openai/v1",
    "together": "https://api.together.xyz/v1",
}


def proxy_base_for(upstream_url: str, port: str | int) -> str | None:
    """ToolRecall proxy base URL that names ``upstream_url`` explicitly (``/t/<host>``).

    ``https://openrouter.ai/api/v1`` -> ``http://127.0.0.1:8569/t/openrouter.ai/api/v1``.
    None when the proxy could not reproduce the scheme (plain http to a remote host).
    """
    from urllib.parse import urlsplit

    u = urlsplit(upstream_url.strip())
    if not u.netloc or u.scheme not in ("http", "https"):
        return None
    host = u.hostname or ""
    loop = host in ("localhost", "::1") or host.startswith("127.")
    if (u.scheme == "http") != loop:
        return None
    return f"http://127.0.0.1:{port}/t/{u.netloc}{u.path.rstrip('/')}"


def _attach_hermes_to_proxy() -> tuple[bool, str]:
    """Point the detected agent's LLM provider at the ToolRecall proxy.

    Agent-agnostic target resolution (first existing wins):
      1. TOOLRECALL_PROXY_TARGET env — explicit config path
      2. $AGENT_HOME/config.yaml (any agent honoring AGENT_HOME; Hermes
         sets it via its systemd unit)
      3. ~/.hermes/config.yaml (Hermes default)
    The `model:`/`llm:` section base_url line-edit works for any
    OpenAI-compatible YAML config with that shape.

    Writes a <config>.toolrecall-bak backup; `toolrecall proxy detach`
    restores it. Inserts a base_url line when the section carries none.
    Refuses when: no config found, no model:/llm: section to insert into,
    base_url already proxied, or proxy unreachable. Returns (ok, message).
    """
    explicit = os.environ.get("TOOLRECALL_PROXY_TARGET")
    candidates = []
    if explicit:
        candidates.append(os.path.expanduser(explicit))
    agent_home = os.environ.get("AGENT_HOME") or os.environ.get("TOOLRECALL_AGENT_HOME")
    if agent_home:
        candidates.append(os.path.join(os.path.expanduser(agent_home), "config.yaml"))
    candidates.append(os.path.expanduser("~/.hermes/config.yaml"))
    cfg_path = next((c for c in candidates if os.path.isfile(c)), None)
    if cfg_path is None:
        return False, (
            "no agent config found (tried: "
            + ", ".join(candidates)
            + ") — for other clients set OPENAI_BASE_URL=http://127.0.0.1:"
            + os.environ.get("TOOLRECALL_FORWARD_PORT", "8569")
            + "/v1 manually"
        )

    port = os.environ.get("TOOLRECALL_FORWARD_PORT", "8569")

    with open(cfg_path) as f:
        lines = f.readlines()

    # locate the primary LLM section's base_url line. Hermes uses `model:`
    # as the top-level key (with llm: as legacy alias); also match `llm:`
    # for older configs. The FIRST matching top-level section wins.
    section_keys = ("model:", "llm:")
    in_llm = False
    section_idx = None
    target_idx = None
    current_url = ""
    provider = ""
    for i, line in enumerate(lines):
        stripped = line.strip()
        if any(line.startswith(k) for k in section_keys) and stripped.endswith(":"):
            if section_idx is None:
                section_idx = i
            in_llm = True
            continue
        if in_llm and line and not line[0].isspace():  # next top-level key
            in_llm = False
            continue
        if in_llm and stripped.startswith("provider:"):
            provider = stripped.split(":", 1)[1].split("#", 1)[0].strip().strip("'\"").lower()
        if in_llm and stripped.startswith("base_url:"):
            target_idx = i
            current_url = stripped.split(":", 1)[1].strip().strip("'\"")
            break

    if (
        current_url
        and f":{port}/" in current_url + "/"
        and ("127.0.0.1" in current_url or "localhost" in current_url)
    ):
        return True, f"Hermes already points at the ToolRecall proxy ({current_url})"
    if section_idx is None:
        return False, (
            "no model:/llm: section in Hermes config — cannot insert a base_url line; set "
            "OPENAI_BASE_URL=http://127.0.0.1:" + port + "/t/<provider host>/v1 manually"
        )
    # The upstream is never guessed: it is the configured base_url, else the
    # documented endpoint of the configured provider.
    upstream = current_url or _PROVIDER_BASE_URLS.get(provider, "")
    if not upstream:
        return False, (
            f"no base_url and no known provider ({provider or 'none'}) in Hermes config — set "
            "base_url to your provider (e.g. https://openrouter.ai/api/v1 or "
            "http://127.0.0.1:8080/v1), then attach again"
        )
    proxy_base = proxy_base_for(upstream, port)
    if proxy_base is None:
        return False, (
            f"cannot route {upstream!r} through the proxy: it forwards to cloud hosts over "
            "HTTPS and to loopback servers over HTTP only"
        )

    inserted = False
    if target_idx is None:
        # The LLM section exists but carries no base_url line. A partial
        # revert or a hand edit leaves configs in exactly that state, and a
        # missing line means "not proxied yet" — not "config broken". Insert
        # one as the section's first key instead of refusing.
        if section_idx is None:
            return False, (
                "no model:/llm: section in Hermes config — cannot insert a "
                "base_url line; set OPENAI_BASE_URL=http://127.0.0.1:"
                + port
                + "/t/<provider host>/v1 manually"
            )
        indent = "  "
        for line in lines[section_idx + 1 :]:
            if not line.strip():  # blank line — keep looking for a child key
                continue
            if not line[0].isspace():  # next top-level key: section has no child
                break
            indent = line[: len(line) - len(line.lstrip())]
            break
        target_idx = section_idx + 1
        lines.insert(
            target_idx,
            f"{indent}base_url: {proxy_base}  # toolrecall proxy (detach: toolrecall proxy detach)\n",
        )
        inserted = True

    if not _proxy_alive():
        return False, (
            f"forward proxy not reachable on :{port} — refusing to redirect "
            "LLM traffic to a dead proxy (start the daemon first)"
        )

    backup = cfg_path + ".toolrecall-bak"
    if not os.path.exists(backup):
        import shutil

        shutil.copy2(cfg_path, backup)

    if not inserted:
        indent = lines[target_idx][: len(lines[target_idx]) - len(lines[target_idx].lstrip())]
        lines[target_idx] = (
            f"{indent}base_url: {proxy_base}  # toolrecall proxy (detach: toolrecall proxy detach; was {current_url})\n"
        )
    with open(cfg_path, "w") as f:
        f.writelines(lines)
    return True, (
        f"agent llm.base_url → {proxy_base} "
        f"({'inserted' if inserted else 'updated'}; config: {cfg_path}; backup: {backup})"
    )


def _detach_hermes_from_proxy() -> int:
    """Restore the pre-proxy agent config (reversal of _attach).

    Searches the same candidate list as attach for a config with a
    .toolrecall-bak sibling (agent-agnostic).
    """
    candidates = []
    explicit = os.environ.get("TOOLRECALL_PROXY_TARGET")
    if explicit:
        candidates.append(os.path.expanduser(explicit))
    agent_home = os.environ.get("AGENT_HOME") or os.environ.get("TOOLRECALL_AGENT_HOME")
    if agent_home:
        candidates.append(os.path.join(os.path.expanduser(agent_home), "config.yaml"))
    candidates.append(os.path.expanduser("~/.hermes/config.yaml"))
    for cfg_path in candidates:
        backup = cfg_path + ".toolrecall-bak"
        if os.path.exists(backup):
            import shutil

            shutil.copy2(backup, cfg_path)
            os.remove(backup)
            print(f"✅ restored {cfg_path} from backup — agent no longer uses the proxy")
            print("   restart the agent to pick up the change")
            return 0
    print("no backup found (searched: " + ", ".join(candidates) + ")")
    print("nothing to detach — or already detached")
    return 1


_MANUAL_AGENT_GUIDE = """
No supported agent detected on this machine.

ToolRecall works with any AI coding agent via MCP. To integrate manually:

  Hermes Agent:
    toolrecall shim --install
    → OS-level .pth shim patches open()/subprocess.run() in every Python process.
      No per-agent config needed.

  Claude Code:
    claude mcp add toolrecall -s user -- toolrecall mcp
    → Adds cached_read/cached_terminal as MCP tools

  OpenCode / Crush:
    Add to ~/.config/opencode/opencode.jsonc under "mcp" key:
    { "toolrecall": { "type": "local", "command": ["toolrecall", "mcp", "--multiplexer-only"], "enabled": true } }

  Cursor:
    Add to .cursorrules: "Use cached_read for file reads, cached_terminal for terminal commands"

  Cline / Roo Code:
    Add to .clinerules: same instruction as Cursor

  Any MCP-compatible agent:
    Add an MCP server with command "toolrecall" and args ["mcp"]

After configuring your agent: make sure the ToolRecall daemon is running:
    toolrecall daemon
    toolrecall status
"""


def _write_claude_json_config(multiplexer_only: bool = True):
    """Write toolrecall MCP entry to ~/.claude.json.

    Reads existing config, merges toolrecall into mcpServers, writes back.
    Used as fallback when 'claude mcp add' CLI command is unavailable.
    Defaults to multiplexer_only=True to prevent 2.4× cost increase from file stubs.
    """
    import os
    import json

    claude_json = os.path.expanduser("~/.claude.json")
    config = {}
    if os.path.exists(claude_json):
        try:
            with open(claude_json) as f:
                config = json.load(f)
        except (json.JSONDecodeError, Exception):
            config = {}

    if "mcpServers" not in config:
        config["mcpServers"] = {}
    cmd_line = _toolrecall_command_for_mcp()
    args = list(cmd_line[1:])
    if multiplexer_only and "--multiplexer-only" not in args:
        args.append("--multiplexer-only")
    config["mcpServers"]["toolrecall"] = {
        "command": cmd_line[0],
        "args": args,
    }

    with open(claude_json, "w") as f:
        json.dump(config, f, indent=2)


def _toolrecall_command_for_mcp() -> list[str]:
    """Command + args that launch the TR MCP bridge from an MCP client.

    Resolves the absolute path of the `toolrecall` executable — MCP servers
    spawned by GUI processes (Antigravity IDE on macOS/Windows especially)
    may not inherit a shell PATH where pipx/uv tool shims live. Absolute path
    keeps it working everywhere; falls back to the bare name if resolution
    fails (client-PATH lookup then applies).
    """
    import os as _os
    import shutil as _shutil

    # shutil.which only returns existing executables — trust it outright
    # (it runs in the user's shell at setup time, where pipx/uv shims are
    # on PATH; Antigravity then launches the recorded absolute path).
    resolved = _shutil.which("toolrecall")
    if resolved:
        return [resolved, "mcp"]
    fallback = _os.path.expanduser("~/.local/bin/toolrecall")
    for candidate in (fallback, fallback + ".exe", fallback + ".cmd", fallback + ".bat"):
        if _os.path.isfile(candidate):
            return [candidate, "mcp"]
    return ["toolrecall", "mcp"]


def _strip_jsonc(text: str) -> str:
    """Strip // and /* */ comments and trailing commas without touching string literals."""
    import re

    def _repl(match: "re.Match[str]") -> str:
        return "" if match.group(1) is not None else match.group(0)

    cleaned = re.sub(r'"(?:\\.|[^"\\])*"|(//[^\n]*|/\*[\s\S]*?\*/)', _repl, text)
    return re.sub(r",(\s*[}\]])", r"\1", cleaned)


def _merge_mcp_json_config(
    config_path: str,
    servers_key: str,
    entry: dict,
    *,
    schema_url: str | None = None,
    strip_jsonc: bool = False,
) -> tuple[bool, str]:
    """Agent-agnostic JSON/JSONC MCP config merger with atomic write.

    Reads an existing config (if present), merges ``entry`` under
    ``config[servers_key]["toolrecall"]`` while keeping all user-defined servers
    verbatim, and writes atomically via temp file + ``os.replace``.
    Never clobbers an unreadable or non-object config.
    """
    import json
    import logging
    import os
    import tempfile

    config: dict = {}
    existing = False
    if os.path.exists(config_path):
        try:
            with open(config_path) as f:
                raw = f.read()
            if strip_jsonc:
                raw = _strip_jsonc(raw)
            config = json.loads(raw) if raw.strip() else {}
            existing = True
        except (json.JSONDecodeError, OSError) as e:
            return False, f"existing config unreadable ({e}) — fix or remove it first"

    if not isinstance(config, dict):
        return False, "existing config is not a JSON object"
    servers = config.setdefault(servers_key, {})
    if not isinstance(servers, dict):
        return False, f'"{servers_key}" is not an object'

    servers["toolrecall"] = entry
    if schema_url:
        config.setdefault("$schema", schema_url)

    cfg_dir = os.path.dirname(os.path.abspath(config_path))
    os.makedirs(cfg_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=cfg_dir, prefix=".mcp_config_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(config, f, indent=2)
            f.write("\n")
        os.replace(tmp_path, config_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError as cleanup_err:
            logging.getLogger("toolrecall.cli").debug(
                "mcp config tmp cleanup failed: %s", cleanup_err
            )
        raise
    return True, "updated" if existing else "created"


def _prepare_antigravity_config(
    config_path: str, multiplexer_only: bool = True
) -> tuple[bool, str]:
    """Read existing Antigravity mcp_config.json or create a fresh one, then
    merge the toolrecall MCP bridge entry into ``mcpServers``.

    Configured as ``--multiplexer-only`` by default: pools MCP servers host-wide
    without injecting redundant file-caching tools that cause the measured 2.4×
    cost increase in stateful agents.

    Merge-preserving: user-defined servers in the file are kept verbatim
    (Antigravity schema: stdio uses command/args/env; remote uses serverUrl).
    Writes atomically (tmp file + os.replace) so a crash mid-write can't
    leave a truncated config that would break Antigravity startup.

    Returns:
        (wrote, info): wrote=True → file written/updated (info = "created" or
        "updated"); warn non-empty with wrote=False → reason skipped
        (unreadable/corrupt existing file, schema mismatch).
    """
    cmd_line = _toolrecall_command_for_mcp()
    args = list(cmd_line[1:])
    if multiplexer_only and "--multiplexer-only" not in args:
        args.append("--multiplexer-only")
    return _merge_mcp_json_config(
        config_path,
        servers_key="mcpServers",
        entry={"command": cmd_line[0], "args": args},
    )


def _print_antigravity_notice() -> None:
    """One-time guidance after Antigravity MCP config write.

    Covers the rides-along capabilities the bridge unlocks (replay, FTS
    skills indexing, MCP multiplex opt-in) — the bridge entry alone is what
    was written; these are optional next steps, never auto-enabled.
    """
    print()
    print("  Antigravity + ToolRecall — next steps:")
    print("  • Configured as --multiplexer-only by default (host-wide MCP pooling,")
    print("    no redundant file stubs — avoids the measured 2.4× cost increase).")
    print("  • Restart Antigravity so it picks up the new MCP server.")
    print("  • Lifecycle hooks: generate config snippet via —")
    print("      toolrecall hook antigravity print-config")
    print("  • Index skills, plugins & past artifacts for 0.6ms docs_search —")
    print("      toolrecall index-antigravity")
    print("  • Audit transcript tokens and tool usage —")
    print("      toolrecall audit antigravity")
    print("  • Check compatibility and environment health —")
    print("      toolrecall doctor antigravity")
    print("  • SDK agents: decorate expensive custom tools —")
    print("      from toolrecall.adapters import antigravity")
    print("      @antigravity.cached_tool(ttl=300)")
    print("  • Record a session for offline replay:")
    print("      toolrecall replay record antigravity-session")
    print("  • Optional: fronted third-party MCP servers get transparent")
    print("    response caching — opt in via [mcp_multiplex] in the daemon")
    print("    config (set ttl = 0 on any server with write tools).")


def _prepare_cline_config(config_path: str) -> tuple[bool, str]:
    """Read existing Cline mcp_settings.json or create a fresh one, then
    merge the toolrecall MCP bridge entry into ``mcpServers``.

    Merge-preserving: user-defined servers in the file are kept verbatim.
    Writes atomically (tmp file + os.replace).

    Returns:
        (wrote, info): wrote=True -> "created" or "updated";
        wrote=False -> reason skipped.
    """
    cmd_line = _toolrecall_command_for_mcp()
    return _merge_mcp_json_config(
        config_path,
        servers_key="mcpServers",
        entry={"command": cmd_line[0], "args": cmd_line[1:]},
    )


def _prepare_cursor_config(config_path: str) -> tuple[bool, str]:
    """Read existing Cursor mcp.json or create a fresh one, then
    merge the toolrecall MCP bridge entry into ``mcpServers`` with --multiplexer-only.

    Cursor manages its own context aggressively; multiplexer-only provides
    host-wide MCP pooling without redundant file stubs.
    Merge-preserving: user-defined servers in the file are kept verbatim.
    Writes atomically (tmp file + os.replace).

    Returns:
        (wrote, info): wrote=True -> "created" or "updated";
        wrote=False -> reason skipped.
    """
    cmd_line = _toolrecall_command_for_mcp()
    args = list(cmd_line[1:])
    if "--multiplexer-only" not in args:
        args.append("--multiplexer-only")
    return _merge_mcp_json_config(
        config_path,
        servers_key="mcpServers",
        entry={"command": cmd_line[0], "args": args},
    )


def _prepare_opencode_config(config_path: str, multiplexer_only: bool = True) -> tuple[bool, str]:
    """Read existing OpenCode config (JSON/JSONC) or create a fresh one, then
    merge the toolrecall MCP bridge entry under ``mcp``.

    OpenCode expects ``"mcp": { "<name>": { "type": "local", "command": [...], "enabled": true } }``.
    Configured as ``--multiplexer-only`` by default so OpenCode keeps its native
    file/search tools without prompt bloat while sharing pooled MCP servers and
    ``docs_search``.
    """
    cmd_line = list(_toolrecall_command_for_mcp())
    if multiplexer_only and "--multiplexer-only" not in cmd_line:
        cmd_line.append("--multiplexer-only")
    return _merge_mcp_json_config(
        config_path,
        servers_key="mcp",
        entry={"type": "local", "command": cmd_line, "enabled": True},
        schema_url="https://opencode.ai/config.json",
        strip_jsonc=True,
    )


def _revert_proxy_wiring_in_text(path_hint: str, text: str) -> str:
    """Strip the exact :8569 base-URL override lines ToolRecall wires.

    Non-destructive: only removes lines that point at localhost/127.0.0.1:8569,
    leaving everything else (including real-host overrides) intact.
    """
    out = []
    for line in text.splitlines(keepends=True):
        if (
            ":" in line
            and "8569" in line
            and ("OPENAI_BASE_URL" in line or "ANTHROPIC_BASE_URL" in line or "base_url" in line)
            and ("localhost" in line or "127.0.0.1" in line)
        ):
            continue  # drop the ToolRecall proxy override
        out.append(line)
    return "".join(out)


_PROXY_WIRING_FILES = [
    os.path.expanduser("~/.bashrc"),
    os.path.expanduser("~/.profile"),
    os.path.expanduser("~/.hermes/config.yaml"),
]


def _revert_proxy_wiring() -> list:
    """Revert agent base-URL pointing at the ToolRecall forward proxy.

    Returns list of human-readable changes made. Backs up each touched file it
    actually edits (timestamped sibling), so the revert is reversible.
    """
    import shutil as _shutil
    import time as _time

    changed = []
    for path in _PROXY_WIRING_FILES:
        if not os.path.exists(path):
            continue
        try:
            with open(path) as f:
                text = f.read()
        except OSError:
            continue
        new_text = _revert_proxy_wiring_in_text(path, text)
        if new_text == text:
            continue
        backup = f"{path}.toolrecall-bak.{_time.strftime('%Y%m%d-%H%M%S')}"
        _shutil.copy2(path, backup)
        with open(path, "w") as f:
            f.write(new_text)
        changed.append(f"{path}  (backup: {backup})")
    return changed
