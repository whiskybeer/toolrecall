"""``Config`` properties for MCP access policy and the MCP multiplexer.

- ``[mcp]`` — ``allowed_paths`` (default-deny path allowlist),
  ``allow_terminal`` / ``allowed_terminal_commands``, ``allow_invalidate``,
  ``emit_context_hints``, per-client hint policy (``[mcp.clients."<name>"]``).
- ``[security]`` — ``tool_access_control`` / ``dangerous_tool_keywords``
  (default-deny for state-changing tools), the cognitive and AST injection
  checks, ``allow_symlink_escapes``.
- ``[mcp_multiplex]`` — ``enabled``, ``servers``, gateway mode
  (``gateway``, ``gateway_exclude``, ``gateway_exclude_tools``),
  ``scoped_env``, ``idle_minutes``, ``default_ttl``, ``transparent_cache``,
  ``fetch_revalidate``.

``mcp_multiplex_servers_config`` resolves each configured server name to a
launch command: an explicit ``[mcp_multiplex.servers_config]`` entry, else the
registry in ``toolrecall.mcp_registry``.
"""

import os
import sys
from typing import TYPE_CHECKING, Any

from toolrecall.mcp_registry import resolve_server as _resolve_mcp_server


class McpConfigMixin:
    """MCP security policy and multiplexer server properties for ``Config``."""

    if TYPE_CHECKING:

        def get(self, *keys: Any, default: Any = None) -> Any: ...

    # ─── MCP Security Properties ──────────────────────

    @property
    def mcp_allowed_paths(self) -> list:
        """Paths allowed for cached_read.

        Default-deny security: when this list is empty, NO paths are readable
        through ToolRecall's MCP file-caching tools. The user MUST explicitly
        add directories here — there is no fallback to "allow everything".

        Consequences of allowing a path:
          - Any file under that path becomes readable through ToolRecall's MCP
            file-caching tools (cached_read, cached_mcp tools)
          - If the agent is prompt-injected, an attacker can read files under
            allowed paths via the MCP layer
          - The sensitive file blocklist (.env, .ssh/, .pem, etc.) still
            applies within allowed paths as a secondary safety net
          - Files outside allowed paths are always rejected — even with
            a direct cache lookup

        Example safe defaults:
            allowed_paths = ["~/projects", "~/.hermes/skills"]
        """
        raw = self.get("mcp", "allowed_paths", default=[])
        if raw is None:
            return []
        if isinstance(raw, str):
            raw = [raw]
        return [os.path.expanduser(p) for p in raw]

    @property
    def mcp_allow_terminal(self) -> bool:
        """Allow cached_terminal tool (default: False — security risk)."""
        return self.get("mcp", "allow_terminal", default=False)

    @property
    def mcp_allow_symlink_escapes(self) -> bool:
        """Permit reads through symlinks located INSIDE an allowed directory
        even when their target is not (path_utils Layer B, F1).

        Default False (review 2026-09): a stock install enforces strict
        realpath-only containment — no symlink inside an allowed dir can
        widen what is readable. This is the safe direction on Windows,
        where junction attacks against the Layer-B rescue are easiest.
        Distro/venv layouts that legitimately need the rescue
        (/etc/os-release → /usr/lib/os-release, site-packages links) opt
        in by setting this true (or TOOLRECALL_ALLOW_SYMLINK_ESCAPES=1).
        The sensitive-file blocklist applies either way.
        """
        val = self.get("security", "allow_symlink_escapes", default=False)
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() not in ("0", "false", "no", "off")

    @property
    def mcp_allowed_terminal_commands(self) -> list:
        """Regex allowlist for terminal commands (e.g. ['^npm run (lint|test)$']).
        If list is empty but allow_terminal=True, all commands are allowed (DANGEROUS).
        """
        raw = self.get("mcp", "allowed_terminal_commands", default=[])
        return raw if isinstance(raw, list) else []

    @property
    def mcp_allow_invalidate(self) -> bool:
        """Allow cache_invalidate tool (default: False)."""
        return self.get("mcp", "allow_invalidate", default=False)

    @property
    def mcp_emit_context_hints(self) -> bool:
        """Emit context-hint text and stale-file markers after tool calls.

        Default: True (on). The ~60 B/tool-call overhead is negligible
        compared to the token savings from dropping clean files from context.
        Set False in append-only harnesses (Claude Code, Cursor) that
        cannot act on the hint.
        """
        return bool(self.get("mcp", "emit_context_hints", default=True))

    @property
    def mcp_client_hint_policy(self) -> dict:
        """Per-client hint policy (subset view of mcp_client_policy()).

        Kept for backward compatibility with existing callers/tests: maps
        client name → emit_context_hints bool, only for clients that set it.
        """
        return {
            name: entry["emit_context_hints"]
            for name, entry in self.mcp_client_policy().items()
            if "emit_context_hints" in entry
        }

    def mcp_client_policy(self) -> dict:
        """Full per-client policy table, keyed by MCP clientInfo.name.

        Recognized keys per client: emit_context_hints (bool),
        allowed_paths (list), allow_terminal (bool),
        allowed_terminal_commands (list). Unlisted keys are ignored with a
        config warning (unknown-key check in _load). Unlisted clients fall
        back to the global [mcp] settings.
        """
        clients = self.get("mcp", "clients", default={})
        if not isinstance(clients, dict):
            return {}
        policy: dict = {}
        for name, opts in clients.items():
            if isinstance(opts, dict):
                entry: dict = {}
                if "emit_context_hints" in opts:
                    entry["emit_context_hints"] = bool(opts["emit_context_hints"])
                if "allowed_paths" in opts:
                    entry["allowed_paths"] = list(opts["allowed_paths"] or [])
                if "allow_terminal" in opts:
                    entry["allow_terminal"] = bool(opts["allow_terminal"])
                if "allowed_terminal_commands" in opts:
                    entry["allowed_terminal_commands"] = list(
                        opts["allowed_terminal_commands"] or []
                    )
                if entry:
                    policy[name] = entry
        return policy

    @property
    def mcp_cognitive_check_enabled(self) -> bool:
        """Enable cognitive semantic scan on tool arguments (default: True)."""
        return bool(self.get("security", "cognitive_check_enabled", default=True))

    @property
    def mcp_ast_check_enabled(self) -> bool:
        """Enable AST structural validation on tool arguments (default: True)."""
        return bool(self.get("security", "ast_check_enabled", default=True))

    @property
    def mcp_tool_access_control(self) -> bool:
        """Keyword-based access control for MCP tools.

        Blocks tools whose names contain dangerous substrings (write, delete, etc.).
        This is a STRING MATCH on tool names — not process isolation, not an OS sandbox.
        A tool named 'post_message' passes through even if it modifies state.
        For real isolation, pair with Docker/gVisor.
        """
        return bool(self.get("security", "tool_access_control", default=False))

    @property
    def mcp_dangerous_tool_keywords(self) -> list:
        """Keywords that indicate a tool modifies state. Used by tool_access_control."""
        default_keywords = [
            "write",
            "edit",
            "delete",
            "remove",
            "terminal",
            "bash",
            "exec",
            "run",
            "push",
            "commit",
            "update",
            "create",
        ]
        val = self.get("security", "dangerous_tool_keywords", default=default_keywords)
        return val if isinstance(val, list) else default_keywords

    # ─── MCP Multiplex Properties ─────────────────────

    @property
    def mcp_multiplex_enabled(self) -> bool:
        """Enable MCP Multiplexer (default: True)."""
        return self.get("mcp_multiplex", "enabled", default=True)

    @property
    def mcp_multiplex_servers(self) -> list:
        """Allowlist of server names to multiplex. Empty = all configured."""
        return self.get("mcp_multiplex", "servers", default=[])

    @property
    def mcp_multiplex_gateway(self) -> bool:
        """Expose multiplexed servers' tools as first-class bridge tools.

        When true the bridge advertises each configured server's tools in
        ``tools/list`` as ``mcp__<server>__<tool>`` and routes those calls
        through the same daemon ``mcp_call`` path. Default OFF: it changes
        every client's tool surface, so it is opt-in.

        Why it exists: the `mcp_call`-only surface measured ZERO organic
        traffic (2026-09-26) — an agent must list servers, learn the names,
        then take two indirections; nothing does that spontaneously.
        """
        return bool(self.get("mcp_multiplex", "gateway", default=False))

    @property
    def mcp_multiplex_gateway_exclude(self) -> list:
        """Server names the gateway must NOT advertise (default: none).

        Surface control, not enforcement: a hidden server's tools stay callable
        through ``mcp_call`` (and by an agent that already knows the name).
        Use ``security.tool_access_control`` when the goal is to BLOCK.
        """
        return self.get("mcp_multiplex", "gateway_exclude", default=[])

    @property
    def mcp_multiplex_gateway_exclude_tools(self) -> list:
        """Tool names the gateway must NOT advertise, across all servers.

        Matched case-insensitively, so ``["write_query", "create_table"]``
        hides those names everywhere while the read tools stay visible — the
        usual intent when a server points at a live database.
        """
        return self.get("mcp_multiplex", "gateway_exclude_tools", default=[])

    @property
    def mcp_multiplex_scoped_env(self) -> bool:
        """Give each multiplexed MCP server a minimal environment (default: False).

        Off (historical): every server inherits the daemon's whole environment
        plus every entry of ``~/.toolrecall/.env`` — a third-party server then
        sees the secrets meant for the others. On: a server gets a small base
        environment, its own ``[servers_config.<name>].env`` table, and only the
        secrets it names in ``env_passthrough``. Configured via
        ``[mcp_multiplex].scoped_env``.
        """
        return bool(self.get("mcp_multiplex", "scoped_env", default=False))

    @property
    def mcp_multiplex_fetch_revalidate(self) -> bool:
        """ETag revalidation for the fetch server (opt-in, default OFF).

        When true, a transparent-cache MISS with an expired-but-validated
        row triggers one If-None-Match request: 304 keeps the old body (no
        body transfer), 200 replaces it. Requires the row to have an etag
        captured on the original store (see fetch_revalidate tool).
        """
        return self.get("mcp_multiplex", "fetch_revalidate", default=False)

    @property
    def mcp_multiplex_idle_minutes(self) -> int:
        """Minutes of inactivity before an MCP server is shut down (default: 15).
        Set to 0 to keep servers alive forever."""
        return self.get("mcp_multiplex", "idle_minutes", default=15)

    @property
    def mcp_multiplex_transparent_cache(self) -> bool:
        """Transparent caching: cache MCP tool responses automatically.
        When true, every tools/call response is cached by default (TTL per server).
        Works with ANY MCP client — not Hermes-specific."""
        return self.get("mcp_multiplex", "transparent_cache", default=True)

    @property
    def mcp_multiplex_default_ttl(self) -> int:
        """Default TTL for transparently cached MCP responses (seconds).
        Per-server TTLs in servers_config override this."""
        return self.get("mcp_multiplex", "default_ttl", default=60)

    @staticmethod
    def _mcp_registry_command(name_lower: str) -> tuple[str, list[str]] | None:
        """Registry command/args for a server name; built-ins run under the
        active interpreter (same substitution as the auto-resolve path)."""
        resolved = _resolve_mcp_server(name_lower)
        if resolved is None:
            return None
        cmd, args, source = resolved
        if source == "builtin":
            return sys.executable, list(args)
        return cmd, list(args)

    @property
    def mcp_multiplex_servers_config(self) -> dict:
        """Resolve server configurations from the registry + optional overrides.

        Resolution priority (highest wins):
          1. Explicit [mcp_multiplex.servers_config] in config.toml
          2. Auto-resolved from registry for names in the `servers` list
             that aren't already explicitly configured

        Returns dict: {name: {command, args, env, ttl, ...}}
        """
        # 1. Explicit config.toml servers_config (user overrides)
        raw = self.get("mcp_multiplex", "servers_config", default={})
        result = dict(raw) if isinstance(raw, dict) else {}
        # A partial override (e.g. only `ttl` or `env`) must NOT erase the
        # registry's command/args — the auto-resolved command is what makes
        # the server runnable. Found live 2026-09-22: `fetch = { ttl = 300 }`
        # produced command="" → "Permission denied: ''" on every fetch call.
        # Merge: user keys win, registry command/args fill the gaps.
        for _name, _entry in list(result.items()):
            if isinstance(_entry, dict) and "command" not in _entry:
                _pair = self._mcp_registry_command(str(_name).lower())
                if _pair is not None:
                    _entry.setdefault("command", _pair[0])
                    _entry.setdefault("args", _pair[1])
                else:
                    # Unknown name without a command can never start.
                    _entry.setdefault("command", "")
        result = {k: v for k, v in result.items() if isinstance(v, dict) and v.get("command")}

        # 2. Auto-resolve remaining server names from registry
        allow_servers = self.mcp_multiplex_servers
        for name in allow_servers:
            name_lower = name.lower()
            if name_lower in result:
                continue  # Already explicitly configured — no override
            resolved = _resolve_mcp_server(name_lower)
            if resolved is not None:
                cmd, args, source = resolved
                # Skip external servers that require uvx when uvx is not installed
                from toolrecall.mcp_registry import has_uvx

                if source == "external" and cmd == "uvx" and not has_uvx():
                    continue
                result[name_lower] = {
                    "name": name,
                    "command": cmd,
                    "args": list(args),
                }
                if source == "builtin":
                    # Use the active Python interpreter for built-in servers
                    result[name_lower]["command"] = sys.executable

        return result
