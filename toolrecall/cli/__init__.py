"""ToolRecall CLI — modular subpackage entrypoint and backwards-compatible facade.

Submodules:
  - ``toolrecall.cli.setup``  (init, setup, platform services, agent integration)
  - ``toolrecall.cli.daemon`` (daemon, stop, restart, serve, proxy, mcp, logs, top, healthcheck)
  - ``toolrecall.cli.stats``  (status, stats, agent, trend, context, failures, invalidate)
  - ``toolrecall.cli.docs``   (index, index-memory, index-dir, index-remote, docs-rejects)
  - ``toolrecall.cli.shim``   (shim install/uninstall)
  - ``toolrecall.cli.doctor`` (doctor, audit, hook, keytrace, update)
"""

import logging
import os  # noqa: F401 — kept for legacy monkeypatch callers (cli.os.path.expanduser)
import sys
import types

from toolrecall.cli import daemon as _daemon
from toolrecall.cli import doctor as _doctor
from toolrecall.cli import setup as _setup

from toolrecall.cli.daemon import (  # noqa: F401
    _clean_daemon_env,
    _ensure_daemon,
    cmd_config_set,
    cmd_daemon,
    cmd_debug,
    cmd_healthcheck,
    cmd_logs,
    cmd_mcp,
    cmd_mcp_list,
    cmd_nginx,
    cmd_proxy,
    cmd_restart,
    cmd_serve,
    cmd_stop,
    cmd_top,
)
from toolrecall.cli.docs import (  # noqa: F401
    cmd_docs_rejects,
    cmd_index,
    cmd_index_antigravity,
    cmd_index_claude,
    cmd_index_compact,
    cmd_index_dir,
    cmd_index_memory,
    cmd_index_remote,
)
from toolrecall.cli.doctor import (  # noqa: F401
    _DOCTOR_HEADLESS_PATTERNS,
    _DOCTOR_SCAN_MAX_BYTES,
    _DOCTOR_SCAN_MAX_DEPTH,
    _DOCTOR_SCAN_MAX_FILES,
    _DOCTOR_SCAN_MAX_SECONDS,
    _DOCTOR_SCAN_NAMES,
    _DOCTOR_SCAN_SKIP_DIRS,
    _DOCTOR_SCAN_SUFFIXES,
    _collect_claude_mcp_servers,
    _diagnose_antigravity,
    _diagnose_claude_code,
    _find_repo_root,
    _maybe_auto_update,
    _scan_headless_hint,
    cmd_audit,
    cmd_doctor,
    cmd_hook,
    cmd_keytrace,
    cmd_update,
)
from toolrecall.cli.security_audit import cmd_security_audit  # noqa: F401
from toolrecall.cli.setup import (  # noqa: F401
    LAUNCH_AGENT_PLIST,
    SYSTEMD_SERVICE_CONTENT,
    _CLAUDE_INSTRUCTION_SNIPPET,
    _MANUAL_AGENT_GUIDE,
    _PROXY_WIRING_FILES,
    _announce_all,
    _attach_hermes_to_proxy,
    _confirm_all,
    _confirm_install,
    _detach_hermes_from_proxy,
    _ensure_agent_integration,
    _host_os,
    _install_macos_launch_agent,
    _install_windows_scheduled_task,
    _merge_mcp_json_config,
    _prepare_antigravity_config,
    _prepare_cline_config,
    _prepare_cursor_config,
    _prepare_opencode_config,
    _print_antigravity_notice,
    _proxy_alive,
    _revert_proxy_wiring,
    _revert_proxy_wiring_in_text,
    _stdin_is_interactive,
    _strip_jsonc,
    _toolrecall_command_for_mcp,
    _write_claude_json_config,
    cmd_init,
    cmd_setup,
)
from toolrecall.cli.shim import cmd_shim  # noqa: F401
from toolrecall.cli.fit import cmd_fit
from toolrecall.cli.stats import (  # noqa: F401
    _AGENT_COUNTERS,
    _agent_totals,
    _cli_arg_value,
    _context_flow_snapshot,
    cmd_agent,
    cmd_context,
    cmd_dedup_stats,
    cmd_failures,
    cmd_invalidate,
    cmd_reset_stats,
    cmd_stats,
    cmd_status,
    cmd_tool_usage,
    cmd_trend,
)

logger = logging.getLogger(__name__)


def main():
    if sys.platform == "win32":
        # Windows consoles default to legacy code pages (cp1252) that cannot
        # encode the CLI's emoji/box-drawing output — reconfigure to UTF-8
        # with lossy fallback so status/setup never crash mid-output.
        for _stream in (sys.stdout, sys.stderr):
            # hasattr guard (not try/except) keeps the silent-swallow audit
            # frozen: streams without reconfigure (pytest capture, io.StringIO
            # redirect) keep their default encoding and still work.
            if hasattr(_stream, "reconfigure"):
                _stream.reconfigure(encoding="utf-8", errors="replace")

    # Auto-update check (opt-out, interval-gated, 1s timeout) — before
    # dispatch so every user-facing command sees it, after the skip-list
    # guard inside _maybe_auto_update() itself.
    _maybe_auto_update()

    if len(sys.argv) < 2 or sys.argv[1] in ("--help", "-h"):
        print("Usage: toolrecall <command>")
        print()
        print("Commands:")
        print("  setup           One-shot setup: config + systemd service + shim + start")
        print("  restart         Health check + clean daemon restart")
        print("  stop            Stop daemon + revert forward-proxy base-URL wiring")
        print("  init            Create default toolrecall.toml and .env (~/.config/toolrecall/)")
        print("  status          Cache status and stats")
        print("  stats           Detailed stats (JSON)")
        print("  trend           Daily hit-rate trend + worst miss classes (--days N --json)")
        print("  invalidate      Clear all caches")
        print("  reset-stats     Reset statistics counters (preserves cache entries)")
        print(
            "  index           Build/update knowledge database (--memory, --antigravity, --claude, --all)"
        )
        print("  index-antigravity Index Antigravity skills, plugins, and brain artifacts")
        print("  index-claude    Index Claude Code commands, skills, and instructions")
        print("  index-memory    Index agent memory stores (MEMORY.md, USER.md)")
        print("  index-compact   Rebuild FTS index + VACUUM knowledge DB (reclaim bloat)")
        print("  index-dir       Index a directory into knowledge DB (e.g. Obsidian vault)")
        print(
            "  index-remote    Sync remote doc sources ([[sources.remote]]) into the knowledge DB"
        )
        print("  docs-rejects    Remote doc pages skipped or flagged most, and why")
        print("  tool-usage      Which agent-facing tools are actually called, and how often")
        print("  dedup-stats     Per-tool breakdown of what request dedup stubbed")
        print("  config-set      Set a config value (section.key = value)")
        print("  serve           Start forward proxy (cache API responses)")
        print("  debug           Start debug/demo server (test cached_read via curl)")
        print("  nginx           Generate nginx config")
        print("  mcp             Start MCP Bridge (requires daemon); `mcp list` shows servers")
        print("  daemon          Start/stop/manage cache daemon (--foreground --stop --status)")
        print("  logs            Tail the rotating ToolRecall log (--tail N --level X)")
        print("  shim            Install/uninstall transparent cache shim (.pth)")
        print("  context         Context tracker: status, stale, manifest, cost, recall")
        print("  failures        Cross-agent failure ledger: search, stats, resolve")
        print("  top             Live TUI dashboard (stats/log/trend/context; --once snapshot)")
        print("  proxy           Attach/detach agent LLM traffic to the API proxy (attach|detach)")
        print("  update          Check PyPI for a newer version / apply upgrade (--check/--status)")
        print("  replay          Record/replay tool call scenarios (Replay mode)")
        print("  turso           Turso Cloud sync: init, enable, disable, status")
        print("  agent           Per-agent cache stats: ls, show, prune")
        print(
            "  hook            Agent lifecycle hooks (claude print-config, rc-settings, staleness)"
        )
        print("  audit           Token audit of agent transcripts (claude-code)")
        print("  doctor          Agent compatibility and environment diagnostics (claude, all)")
        print("  keytrace        Explain proxy replay misses (needs TOOLRECALL_KEY_TRACE_DIR)")
        print("  healthcheck     One-shot daemon/cache health (--json, --clean-stale; exit 0/1/2)")
        print("  fit             Would ToolRecall pay off on THIS traffic? (savings-fit audit)")
        return

    if sys.argv[1] in ("--version", "-V", "-v"):
        from toolrecall import __version__

        print(f"ToolRecall {__version__}")
        return

    cmd = sys.argv[1]

    # Commands that need the daemon running
    _DAEMON_REQUIRED = {
        "status",
        "stats",
        "invalidate",
        "reset-stats",
        "serve",
        "debug",
        "mcp",
        "restart",
        "index",
        "index-antigravity",
        "index-claude",
        "index-memory",
        "index-dir",
        "index-remote",
        "context",
    }
    if cmd in _DAEMON_REQUIRED:
        if not _ensure_daemon():
            print(f"  ⚠️  Could not start daemon — running '{cmd}' in direct mode.", file=sys.stderr)

    commands = {
        "init": cmd_init,
        "setup": cmd_setup,
        "restart": cmd_restart,
        "stop": cmd_stop,
        "status": cmd_status,
        "stats": cmd_stats,
        "fit": cmd_fit,
        "trend": cmd_trend,
        "invalidate": cmd_invalidate,
        "reset-stats": cmd_reset_stats,
        "index": cmd_index,
        "index-antigravity": cmd_index_antigravity,
        "index-claude": cmd_index_claude,
        "index-compact": cmd_index_compact,
        "index-memory": cmd_index_memory,
        "index-dir": cmd_index_dir,
        "tool-usage": cmd_tool_usage,
        "index-remote": cmd_index_remote,
        "docs-rejects": cmd_docs_rejects,
        "dedup-stats": cmd_dedup_stats,
        "config-set": cmd_config_set,
        "serve": cmd_serve,
        "debug": cmd_debug,
        "nginx": cmd_nginx,
        "mcp": cmd_mcp,
        "daemon": cmd_daemon,
        "shim": cmd_shim,
        "update": cmd_update,
        "healthcheck": cmd_healthcheck,
        "logs": cmd_logs,
        "context": cmd_context,
        "failures": cmd_failures,
        "top": cmd_top,
        "proxy": cmd_proxy,
        "agent": cmd_agent,
        "hook": cmd_hook,
        "audit": cmd_audit,
        "doctor": cmd_doctor,
        "security-audit": cmd_security_audit,
        "keytrace": cmd_keytrace,
    }

    if cmd in commands:
        commands[cmd]()
    elif cmd == "replay":
        from toolrecall.replay_cli import cmd_replay

        cmd_replay(sys.argv[2:])
    elif cmd == "turso":
        from toolrecall.turso_cli import cmd_turso

        cmd_turso(sys.argv[2:])
    else:
        print(f"Unknown command: {cmd}")
        print()
        print("Available commands:")
        for name in commands:
            print(f"  {name}")
        print("  replay")
        print("  turso")
        print()
        print("Run `toolrecall --help` for descriptions, or `toolrecall <command> --help`")
        print("for per-command usage.")


if __name__ == "__main__":
    main()


_FORWARDED_ATTRS: dict[str, types.ModuleType] = {
    "_ensure_daemon": _daemon,
    "_clean_daemon_env": _daemon,
    "_print_antigravity_notice": _setup,
    "_host_os": _setup,
    "_install_macos_launch_agent": _setup,
    "_install_windows_scheduled_task": _setup,
    "cmd_init": _setup,
    "_ensure_agent_integration": _setup,
    "_confirm_install": _setup,
    "_confirm_all": _setup,
    "_announce_all": _setup,
    "_proxy_alive": _setup,
    "_PROXY_WIRING_FILES": _setup,
    "_revert_proxy_wiring": _setup,
    "_attach_hermes_to_proxy": _setup,
    "_detach_hermes_from_proxy": _setup,
    "_DOCTOR_SCAN_MAX_SECONDS": _doctor,
    "_maybe_auto_update": _doctor,
}


class _CliFacadeModule(types.ModuleType):
    def __getattribute__(self, name: str):
        forwarded = super().__getattribute__("_FORWARDED_ATTRS")
        target = forwarded.get(name)
        if target is not None:
            return getattr(target, name)
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value):
        forwarded = super().__getattribute__("_FORWARDED_ATTRS")
        target = forwarded.get(name)
        if target is not None:
            setattr(target, name, value)
            return
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _CliFacadeModule
