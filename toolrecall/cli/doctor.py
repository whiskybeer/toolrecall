"""CLI — diagnostics, agent hooks, transcript audits, replay-miss tracing,
self-update.

Commands defined here:

- ``toolrecall update`` — check the pinned index for a release and install it
  (``--check``: report only)
- ``toolrecall hook`` — agent lifecycle hook dispatch
- ``toolrecall keytrace`` — explain forward-proxy replay misses from a
  TOOLRECALL_KEY_TRACE_DIR trace
- ``toolrecall audit`` — read-only token audits of agent session transcripts
- ``toolrecall doctor`` — environment, agent compatibility, and configuration
  diagnostics

Flags and output: ``docs/CLI.md``.
"""

import json
import logging
import os
import sys

logger = logging.getLogger("toolrecall.cli")


def cmd_update():
    """`toolrecall update` — check PyPI, apply upgrade; --check = no apply;
    --status = show updater state without any network activity."""
    from toolrecall import updater

    args = sys.argv[2:]
    if "--help" in args or "-h" in args:
        print("Usage: toolrecall update [--check] [--status]")
        print()
        print("Check PyPI for a newer toolrecall and apply the upgrade.")
        print("A background update check also runs at CLI entry. By default a")
        print("newer release is ANNOUNCED (terminal + agent tool-output hint),")
        print("never installed silently — set [update] auto_apply = true (or")
        print("TOOLRECALL_UPDATE_AUTO_APPLY=1) to restore install-on-detect.")
        print()
        print("Options:")
        print("  --check, -c     Check only — report newer version, do not apply")
        print("  --status, -s    Show updater state (last check/apply, failures) — no network")
        return
    if "--status" in args or "-s" in args:
        updater.run_status_cli()
        return
    force = "--check" in args or "-c" in args
    updater.run_update_cli(force_check=force, apply=not force)


def _maybe_auto_update():
    """Opportunistic update check at CLI entry (opt-out; see [update] config).

    Never raises, never blocks >1s (PyPI timeout), never runs for the
    daemon/serve paths. Failures are recorded in the updater state file —
    surfaced via `toolrecall update --status`, not swallowed silently.

    Install behavior: [update] auto_apply (default FALSE, review 2026-09 —
    a compromised PyPI account must not mean silent code execution on the
    next CLI run). When False, prints the available version and records it
    in the state file, where the agent-facing hint channel
    (updater.pending_update_hint) picks it up. Installing is then an
    explicit `toolrecall update`.
    """
    # Never in these paths: they are long-lived processes or latency-critical.
    # `hook` runs on every agent tool call and its stdout is machine-parsed JSON.
    if sys.argv[1:2] in (["daemon"], ["serve"], ["mcp"], ["debug"], ["replay"], ["hook"]):
        return
    # Explicit update/healthcheck commands handle their own state.
    if sys.argv[1:2] in (["update"], ["healthcheck"]):
        return
    try:
        from toolrecall import updater
        from toolrecall import config as _config_mod

        cfg = _config_mod.load_config()
        # Explicit gate before any state I/O: disabled = fully inert.
        if not updater._update_enabled(cfg):
            return
        latest = updater.check_for_update(cfg)
        if latest:
            if cfg.update_auto_apply:
                # stderr, not stdout: `toolrecall stats | jq` must stay valid JSON.
                print(
                    f"  ⬆️  ToolRecall {latest} available — updating "
                    f"(disable: [update] auto_apply = false)",
                    file=sys.stderr,
                )
                if updater.apply_update(latest):
                    print(
                        "  ✅ Updated — run `toolrecall restart` to refresh the daemon.",
                        file=sys.stderr,
                    )
                else:
                    print(
                        "  ⚠️  Auto-update failed — run `toolrecall update` for details.",
                        file=sys.stderr,
                    )
            else:
                print(
                    f"  ⬆️  ToolRecall {latest} available — run `toolrecall update` to install "
                    f"(auto-apply is off: [update] auto_apply = true to change).",
                    file=sys.stderr,
                )
    except Exception as e:  # noqa: BLE001 — updater must never break the command
        # Recorded degradation, not a silent swallow: state file + stderr note.
        import warnings

        warnings.warn(f"ToolRecall auto-update check skipped: {type(e).__name__}: {e}")


def cmd_hook():
    """Agent lifecycle hook dispatch."""
    args = sys.argv[2:]
    if not args or args[0] in ("-h", "--help"):
        print("Usage: toolrecall hook <target> [options]")
        print("")
        print("Targets:")
        print("  antigravity     Antigravity hook adapter (stdin JSON or print-config)")
        print("  claude          Claude Code hook adapter (stdin JSON or print-config)")
        print("")
        print("Examples:")
        print("  toolrecall hook antigravity print-config")
        print("  toolrecall hook claude print-config")
        print(
            "  toolrecall hook claude ci-env [--port 8569]   # shell env for repeated headless runs"
        )
        return
    target = args[0]
    if target in ("antigravity", "agy"):
        from toolrecall.adapters import antigravity_hooks

        sys.exit(antigravity_hooks.main(args[1:]))
    elif target == "claude":
        from toolrecall.adapters import claude_code

        sys.exit(claude_code.main(args[1:]))
    else:
        print(f"Unknown hook target: {target}")
        sys.exit(1)


def cmd_keytrace():
    """Explain forward-proxy replay misses from a TOOLRECALL_KEY_TRACE_DIR trace."""
    from toolrecall import keytrace

    sys.exit(keytrace.main(sys.argv[2:]))


def cmd_audit():
    """Read-only token audits of agent session transcripts."""
    args = sys.argv[2:]
    if not args or args[0] in ("-h", "--help"):
        print("Usage: toolrecall audit <target> [options]")
        print("")
        print("Targets:")
        print("  antigravity     Antigravity transcript steps, tool executions, and tokens")
        print(
            "  claude-code     Where Claude Code session tokens go (starting context, parts, shares)"
        )
        print("")
        print("Examples:")
        print("  toolrecall audit antigravity --days 7")
        print("  toolrecall audit claude-code --days 30")
        return
    if args[0] in ("antigravity", "agy"):
        from toolrecall.adapters import antigravity_audit

        sys.exit(antigravity_audit.main(args[1:]))
    elif args[0] in ("claude", "claude-code"):
        from toolrecall.adapters import claude_code_audit

        sys.exit(claude_code_audit.main(args[1:]))
    print(f"Unknown audit target: {args[0]}")
    sys.exit(1)


# Repo scan limits for the headless hint: doctor must stay fast when run from $HOME.
_DOCTOR_SCAN_MAX_DEPTH = 4
_DOCTOR_SCAN_MAX_FILES = 2000
_DOCTOR_SCAN_MAX_BYTES = 256 * 1024
_DOCTOR_SCAN_MAX_SECONDS = 2.0
_DOCTOR_SCAN_SKIP_DIRS = frozenset(
    (".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".ruff_cache", "dist", "build")
)
_DOCTOR_SCAN_SUFFIXES = (".sh", ".bash", ".yml", ".yaml", ".mk", ".py", ".js", ".mjs", ".ts")
_DOCTOR_SCAN_NAMES = ("Makefile", "Jenkinsfile", "Justfile")
_DOCTOR_HEADLESS_PATTERNS = (
    r"\bclaude\s+(?:-p|--print)\b",
    r"[\"']claude[\"']\s*,\s*[\"'](?:-p|--print)[\"']",
    r"anthropics/claude-code-action",
)


def _find_repo_root(start):
    """Nearest ancestor of ``start`` that contains ``.git``, or None."""
    d = os.path.abspath(start)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _collect_claude_mcp_servers(cwd, repo_root):
    """Read every place Claude Code keeps MCP servers.

    Returns ``(servers, warnings)``. ``servers`` is a list of
    ``(name, scope, config)`` with Claude Code's scope names: ``user``
    (top-level ``~/.claude.json``), ``local`` (``projects[<dir>]`` in
    ``~/.claude.json``, the default of ``claude mcp add``) and ``project``
    (``.mcp.json`` at the repo root).
    """
    import json

    servers = []
    warnings = []
    dirs = [os.path.realpath(cwd)]
    if repo_root and os.path.realpath(repo_root) not in dirs:
        dirs.append(os.path.realpath(repo_root))

    claude_json = os.path.expanduser("~/.claude.json")
    if os.path.exists(claude_json):
        try:
            with open(claude_json, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            warnings.append(f"could not parse {claude_json}: {e}")
            data = {}
        if isinstance(data, dict):
            for name, cfg in (data.get("mcpServers") or {}).items():
                servers.append((name, "user", cfg))
            projects = data.get("projects") or {}
            for d in dirs:
                entry = projects.get(d) or {}
                for name, cfg in (entry.get("mcpServers") or {}).items():
                    servers.append((name, "local", cfg))

    if repo_root:
        mcp_json = os.path.join(repo_root, ".mcp.json")
        if os.path.exists(mcp_json):
            try:
                with open(mcp_json, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                warnings.append(f"could not parse {mcp_json}: {e}")
                data = {}
            if isinstance(data, dict):
                for name, cfg in (data.get("mcpServers") or {}).items():
                    servers.append((name, "project", cfg))

    return servers, warnings


def _scan_headless_hint(repo_root):
    """First non-comment line in the repo that runs Claude Code headless.

    Returns ``(relpath, lineno)`` or None. Only a hint: a script that runs
    ``claude -p`` does not show the same task is rerun on unchanged code,
    which is the only case the proxy replays.
    """
    import re
    import time

    patterns = [re.compile(p) for p in _DOCTOR_HEADLESS_PATTERNS]
    files_read = 0
    deadline = time.monotonic() + _DOCTOR_SCAN_MAX_SECONDS
    base_depth = repo_root.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(repo_root, topdown=True):
        if time.monotonic() > deadline:
            return None
        depth = root.rstrip(os.sep).count(os.sep) - base_depth
        if depth >= _DOCTOR_SCAN_MAX_DEPTH:
            dirs[:] = []
        else:
            # Hidden dirs hold tool state (.cargo, .vscode-server, ...), not
            # the repo's scripts; .github is the exception (CI workflows).
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in _DOCTOR_SCAN_SKIP_DIRS and (not d.startswith(".") or d == ".github")
            )
        for fname in sorted(files):
            if not (fname.endswith(_DOCTOR_SCAN_SUFFIXES) or fname in _DOCTOR_SCAN_NAMES):
                continue
            if files_read >= _DOCTOR_SCAN_MAX_FILES:
                return None
            fpath = os.path.join(root, fname)
            try:
                if os.path.getsize(fpath) > _DOCTOR_SCAN_MAX_BYTES:
                    continue
                files_read += 1
                with open(fpath, encoding="utf-8", errors="ignore") as f:
                    for lineno, line in enumerate(f, 1):
                        stripped = line.lstrip()
                        if stripped.startswith(("#", "//")):
                            continue
                        if any(p.search(line) for p in patterns):
                            return os.path.relpath(fpath, repo_root), lineno
            except OSError:
                continue
    return None


def _settings_env_base_url(path):
    """Return ``env.ANTHROPIC_BASE_URL`` from a Claude Code settings file, or ""."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    env = data.get("env")
    if not isinstance(env, dict):
        return ""
    value = env.get("ANTHROPIC_BASE_URL")
    return value if isinstance(value, str) else ""


def _claude_settings_base_url(repo_root):
    """Find an ANTHROPIC_BASE_URL override in Claude Code settings files.

    Unlike a per-shell ``export``, a settings-file override applies to every
    Claude Code invocation -- including features that insist on the official
    endpoint (``claude remote-control``). Returns ``(scope, base_url)``, scope
    ``""`` when unset.
    """
    candidates = [("user", os.path.expanduser("~/.claude/settings.json"))]
    for root in (repo_root, os.getcwd()):
        if root:
            candidates.append(("project", os.path.join(root, ".claude", "settings.json")))
    for scope, path in candidates:
        value = _settings_env_base_url(path)
        if value:
            return scope, value
    return "", ""


def _diagnose_claude_code(workflow=None):
    """Diagnostic check for Claude Code integration and compatibility.

    ``workflow`` is ``"headless"``, ``"interactive"`` or None (not stated:
    treated as interactive, the common case, with a hint if the repo has
    scripts that run Claude Code headless).
    """
    import shutil
    import subprocess

    print("══════════════════════════════════════════════════════════════")
    print("  ToolRecall Compatibility Audit: Claude Code")
    print("══════════════════════════════════════════════════════════════")

    claude_bin = shutil.which("claude")
    if not claude_bin:
        print("  ❌ 'claude' CLI binary not found on PATH.")
        print(
            "     If you use Claude Code, install it via: npm install -g @anthropic-ai/claude-code"
        )
        print("══════════════════════════════════════════════════════════════")
        print()
        return

    version_str = "unknown"
    try:
        r = subprocess.run([claude_bin, "--version"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            version_str = r.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        version_str = "unknown"

    print(f"  ├─ Binary:           {claude_bin} ({version_str})")

    # 1. MCP servers from every scope Claude Code reads
    cwd = os.getcwd()
    repo_root = _find_repo_root(cwd)
    servers, warnings = _collect_claude_mcp_servers(cwd, repo_root)
    local_stdio = []
    remote_http = []
    tr_registered = False
    tr_multiplexer_only = False
    for name, scope, s in servers:
        if not isinstance(s, dict):
            continue
        if name == "toolrecall":
            tr_registered = True
            if "--multiplexer-only" in (s.get("args") or []):
                tr_multiplexer_only = True
            continue
        if s.get("command"):
            local_stdio.append(f"{name} ({scope})")
        elif s.get("url") or s.get("type") in ("http", "sse"):
            remote_http.append(f"{name} ({scope})")

    print("  ├─ MCP Config:       ~/.claude.json (user + local scope), .mcp.json (project scope)")
    for w in warnings:
        print(f"  │  ├─ ⚠️  {w}")
    if local_stdio:
        print(
            f"  │  ├─ Local stdio:   {len(local_stdio)} server(s) [{', '.join(local_stdio)}] → can be pooled"
        )
    else:
        print("  │  ├─ Local stdio:   None")
    if remote_http:
        print(
            f"  │  ├─ Remote HTTP:   {len(remote_http)} server(s) [{', '.join(remote_http)}] → no local processes to pool"
        )
    else:
        print("  │  ├─ Remote HTTP:   None")

    if tr_registered:
        mode_desc = (
            "multiplexer-only (safe)"
            if tr_multiplexer_only
            else "full bridge (⚠️ 2.4× cost penalty tested)"
        )
        print(f"  │  └─ ToolRecall:    Registered ({mode_desc})")
    else:
        print("  │  └─ ToolRecall:    Not registered")

    # 2. Workflow: stated by the user; a repo scan can only hint at it
    headless = workflow == "headless"
    hint = None
    if workflow is None and repo_root:
        hint = _scan_headless_hint(repo_root)
    if workflow == "headless":
        print("  ├─ Workflow:         Headless repeat runs (--headless)")
    elif workflow == "interactive":
        print("  ├─ Workflow:         Interactive (--interactive)")
    else:
        print(
            "  ├─ Workflow:         Interactive (default; pass --headless for repeat 'claude -p' runs)"
        )
    if hint:
        print(f"  │  └─ Hint:          headless Claude Code call in {hint[0]}:{hint[1]}")

    # 3. Proxy configuration
    anthropic_base = os.environ.get("ANTHROPIC_BASE_URL", "")
    settings_scope, settings_base = _claude_settings_base_url(repo_root)
    proxy_routed = ":8569" in anthropic_base or ":8569" in settings_base
    if proxy_routed:
        where = anthropic_base or f"{settings_base} via {settings_scope} settings"
        print(f"  ├─ Proxy Routing:    Active ({where})")
    else:
        print("  ├─ Proxy Routing:    Inactive (ANTHROPIC_BASE_URL not set to :8569)")

    print("  ├─ Context Engine:   Claude Code native stubs active (append-only transcript)")
    print("  │")

    # 4. Verdict: one line per finding, not a single branch
    print("  └─ Verdict:")
    if settings_scope:
        print(f"     ⚠️  ANTHROPIC_BASE_URL is overridden in {settings_scope} Claude settings:")
        print(f"        {settings_base}")
        print("        A settings-file override is global -- it applies to every Claude Code")
        print("        invocation and disables features that require the official endpoint:")
        print("        `claude remote-control` exits immediately with 'Remote Control is")
        print("        only available when using Claude via api.anthropic.com'.")
        print("        Keep proxy routing per-shell (export), or give the verb an overlay:")
        print(
            "        toolrecall hook claude rc-settings --out ~/.config/toolrecall/claude-rc.settings.json"
        )
        print("        claude remote-control --settings <file> --spawn=same-dir --name <name>")
    if tr_registered and not tr_multiplexer_only:
        print("     ⚠️  ToolRecall is registered as the full MCP bridge: file caching through")
        print("        MCP measured 2.4× more expensive on Claude Code. Re-register with:")
        print("        claude mcp remove toolrecall -s user")
        print("        claude mcp add toolrecall -s user -- toolrecall mcp --multiplexer-only")
    if local_stdio:
        print(
            f"     ✅ {len(local_stdio)} local stdio MCP server(s) can be pooled: one shared process"
        )
        print("        per server across sessions instead of one per session.")
        if not tr_registered:
            print("        Register with: toolrecall setup")
    if headless:
        print("     ✅ Headless repeat runs: the proxy replays identical reruns.")
        print("        Measured (5 SWE-bench Lite tasks, Sonnet, 4 runs per task per arm):")
        print("        • identical rerun on unchanged code: $0 (every call replayed)")
        print("        • cumulative: −45% after 2 runs, −72% after 4; first run no saving")
        print("        • any commit breaks replay (git status/SHA in the first prompt);")
        print("          the 'claude-code-nogit' profile survives commits outside read files")
        print("        • replays repeat failures: use 'toolrecall replay forget <run>' in CI")
        if not proxy_routed:
            print(
                "        Route via: export ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com"
            )
    else:
        print("     ℹ️  ~0% token saving for interactive use: Claude Code already stubs")
        print("        unchanged re-reads, and turns differ so proxy replay does not hit.")
        if hint:
            print("        If you rerun the same 'claude -p' task on unchanged code:")
            print("        toolrecall doctor claude --headless")
    print("     📊 Your token history: toolrecall audit claude-code --days 30")
    print("══════════════════════════════════════════════════════════════")
    print()


def _diagnose_antigravity():
    """Diagnostic check for Google Antigravity integration and compatibility."""
    import json
    import os
    import shutil

    print("══════════════════════════════════════════════════════════════")
    print("  ToolRecall Compatibility Audit: Google Antigravity")
    print("══════════════════════════════════════════════════════════════")

    agy_bin = shutil.which("agy")
    candidates = [
        os.path.expanduser("~/.gemini/bin/agy"),
        os.path.expanduser("~/.local/bin/agy"),
    ]
    if not agy_bin:
        for c in candidates:
            if os.path.isfile(c) and os.access(c, os.X_OK):
                agy_bin = c
                break

    if agy_bin:
        print(f"  ├─ Binary:           {agy_bin}")
    else:
        print("  ├─ Binary:           'agy' CLI not found on PATH or ~/.gemini/bin")

    # 1. MCP Configuration
    global_mcp = os.path.expanduser("~/.gemini/config/mcp_config.json")
    ws_mcp = os.path.join(".agents", "mcp_config.json")
    checked_path = (
        global_mcp
        if os.path.exists(global_mcp)
        else (ws_mcp if os.path.exists(ws_mcp) else global_mcp)
    )

    tr_registered = False
    tr_multiplexer_only = False
    servers_count = 0

    if os.path.exists(checked_path):
        try:
            with open(checked_path, encoding="utf-8") as f:
                data = json.load(f)
                servers = data.get("mcpServers") or {}
                servers_count = len(servers)
                tr_spec = servers.get("toolrecall")
                if tr_spec:
                    tr_registered = True
                    args = tr_spec.get("args") or []
                    if "--multiplexer-only" in args:
                        tr_multiplexer_only = True
        except (OSError, json.JSONDecodeError):
            tr_registered = False

    print(f"  ├─ MCP Config:       {checked_path}")
    if tr_registered:
        mode_desc = (
            "multiplexer-only (✅ recommended, zero file schema bloat)"
            if tr_multiplexer_only
            else "full bridge (⚠️ warning: causes 2.4× cost increase if file tools are used)"
        )
        print(f"  │  └─ ToolRecall:    Registered ({mode_desc})")
        print(f"  │  └─ Total Servers: {servers_count} pooled host-wide")
    else:
        print("  │  └─ ToolRecall:    Not registered (run 'toolrecall setup' to configure)")

    # 2. Lifecycle Hooks
    ws_hooks = os.path.join(".agents", "hooks.json")
    global_hooks = os.path.expanduser("~/.gemini/config/hooks.json")
    hooks_path = (
        ws_hooks
        if os.path.exists(ws_hooks)
        else (global_hooks if os.path.exists(global_hooks) else ws_hooks)
    )
    hooks_registered = False

    if os.path.exists(hooks_path):
        try:
            with open(hooks_path, encoding="utf-8") as f:
                hdata = json.load(f)
                if "toolrecall" in hdata:
                    hooks_registered = True
        except (OSError, json.JSONDecodeError):
            hooks_registered = False

    print(f"  ├─ Lifecycle Hooks:  {hooks_path}")
    if hooks_registered:
        print("  │  └─ ToolRecall:    Active (WAF gate + out-of-band drift alerts enabled)")
    else:
        print(
            "  │  └─ ToolRecall:    Not configured (run 'toolrecall hook antigravity print-config' to generate)"
        )

    # 3. Knowledge DB / FTS5 index
    from toolrecall import docs

    db_path = docs._get_db_path()
    has_agy_index = False
    agy_count = 0
    if os.path.exists(db_path):
        try:
            conn = docs._get_db()
            row = conn.execute(
                "SELECT COUNT(*) FROM pages WHERE source LIKE 'antigravity%'"
            ).fetchone()
            if row and row[0] > 0:
                has_agy_index = True
                agy_count = row[0]
            conn.close()
        except Exception:
            has_agy_index = False

    if has_agy_index:
        print(f"  ├─ Skills Search:    Indexed ({agy_count} Antigravity pages in FTS5)")
    else:
        print(
            "  ├─ Skills Search:    Not indexed (run 'toolrecall index-antigravity' for 0.6ms docs_search)"
        )

    print("  │")
    print("  └─ Verdict:")
    if tr_registered and tr_multiplexer_only and hooks_registered:
        print("     ✅ Fully optimized for Antigravity:")
        print("        • Zero tool schema bloat (--multiplexer-only mode)")
        print("        • Out-of-band drift and staleness alerts active")
        print("        • Shared MCP server pooling host-wide")
    elif tr_registered and not tr_multiplexer_only:
        print("     ⚠️  Configured with full file caching tools:")
        print(
            "        • Antigravity is a stateful harness; MCP file caching causes a 2.4× cost increase."
        )
        print("        • Re-run 'toolrecall setup' or add '--multiplexer-only' to mcp_config.json.")
    elif not tr_registered:
        print("     ℹ️  ToolRecall is not yet attached to Antigravity.")
        print(
            "        • Run 'toolrecall setup' to automatically register --multiplexer-only MCP bridge."
        )
    else:
        print(
            "     ℹ️  MCP registered. Add lifecycle hooks via 'toolrecall hook antigravity print-config'."
        )
    print("══════════════════════════════════════════════════════════════")
    print()


def cmd_doctor():
    """Environment, agent compatibility, and configuration diagnostics."""
    args = sys.argv[2:]
    if any(a in ("-h", "--help") for a in args):
        print("Usage: toolrecall doctor [antigravity|claude|all] [--headless|--interactive]")
        print("")
        print("Audits local workspace and agent setups for ToolRecall compatibility.")
        print("")
        print("Supported targets: antigravity (or agy), claude (or claude-code), all")
        print("  --headless      you rerun the same 'claude -p' task on unchanged code")
        print("  --interactive   you use Claude Code as an interactive chat (default)")
        return

    workflow = None
    if "--headless" in args:
        workflow = "headless"
    elif "--interactive" in args:
        workflow = "interactive"
    positional = [a for a in args if not a.startswith("--")]
    target = positional[0] if positional else "all"

    if target in ("antigravity", "agy"):
        _diagnose_antigravity()
    elif target in ("claude", "claude-code"):
        _diagnose_claude_code(workflow)
    elif target == "all":
        _diagnose_antigravity()
        _diagnose_claude_code(workflow)
    else:
        print(f"Unknown doctor target: {target}")
        print("Supported targets: antigravity, claude, all")
        sys.exit(1)
