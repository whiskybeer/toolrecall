"""ToolRecall Security Gate — filesystem, terminal, and injection policy checks.

Extracted from ``toolrecall.daemon`` so security policy enforcement can be
imported, tested, and evolved independently of daemon IPC transport.
"""

import logging

from toolrecall.cache import _is_sensitive_path


def _iter_string_values(obj, prefix: str = ""):
    """Yield ``(path, value)`` for every string inside nested dicts/lists.

    ``path`` is dotted/indexed (``files[0].content``) so a block message names
    the offending argument. Shared by the cognitive and AST scans — the two
    used to carry near-identical private copies that could drift apart.
    Non-string leaves are skipped.
    """
    if isinstance(obj, str):
        yield prefix or "<arg>", obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_string_values(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _iter_string_values(v, f"{prefix}[{i}]")


class SecurityGate:
    """Check requests against configured security rules.

    - cached_read: only within allowed_paths
    - cached_terminal: only if allow_terminal=true
    - cache_invalidate: only if allow_invalidate=true
    - mcp_call: only allowed servers
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.allowed_paths = cfg.mcp_allowed_paths or []
        self.allow_terminal = cfg.mcp_allow_terminal
        self.allowed_terminal_commands = cfg.mcp_allowed_terminal_commands or []
        self.allow_invalidate = cfg.mcp_allow_invalidate
        self.allow_multiplex = cfg.mcp_multiplex_enabled
        self.allowed_servers = [s.lower() for s in (cfg.mcp_multiplex_servers or [])]
        self.tool_access_control = cfg.mcp_tool_access_control
        # F1 symlink policy: lexical in-allowed-dir symlinks (path_utils
        # Layer B). Default False (strict realpath containment, review
        # 2026-09); distro/venv layouts opt in with allow_symlink_escapes
        # = true.
        self.allow_symlink_escapes = getattr(cfg, "mcp_allow_symlink_escapes", False)
        self.dangerous_tool_keywords = cfg.mcp_dangerous_tool_keywords or [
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
            "sudo",
            "chmod",
            "chown",
            "invalidate",
            "store",
            "set",
        ]
        self.cognitive_check = cfg.mcp_cognitive_check_enabled
        self.ast_check = cfg.mcp_ast_check_enabled
        # Per-agent policy table from [mcp.clients."<name>"], keyed by the MCP
        # clientInfo.name the bridge reports on each request. Unlisted agents
        # (or direct non-MCP callers with no client field) get the global
        # [mcp] settings — default-deny semantics are unchanged.
        self.client_policy = cfg.mcp_client_policy()
        # A6: policy table for REMOTE (TCP) callers, keyed by token-id from
        # [network.clients."<id>"]. Remote = untrusted-ish: the base policy
        # is empty-deny and ONLY a [network.clients] entry can grant — the
        # global [mcp] settings never leak to remote callers.
        # getattr: third-party/legacy configs (tests, embedders) may predate
        # A6 and not carry the attribute — empty table = remote default-deny.
        self.remote_policy = getattr(cfg, "network_clients", {})
        self.logger = logging.getLogger(__name__)

    @staticmethod
    def classify_error(err: str) -> str:
        """Map a SecurityGate error string to a normalized rule name."""
        msg = str(err or "")
        if "matches a sensitive file pattern" in msg:
            return "sensitive_file"
        if msg.startswith("Path not allowed:"):
            return "path_not_allowed"
        if msg.startswith("cached_terminal is disabled"):
            return "terminal_disabled"
        if "Terminal command not allowed by regex allowlist" in msg:
            return "terminal_allowlist"
        if msg.startswith("cache_invalidate is disabled"):
            return "invalidate_disabled"
        if msg.startswith("MCP multiplexer is disabled") or "not in allowed_servers" in msg:
            return "mcp_server_denied"
        if msg.startswith("ToolRecall MCP Access Control:"):
            return "mcp_tool_keyword"
        if msg.startswith("Cognitive scan blocked:"):
            return "cognitive_scan"
        if msg.startswith("AST injection blocked:"):
            return "ast_injection"
        return "security_block"

    def effective_policy(self, client: str | None, remote: bool = False) -> dict:
        """Resolve the effective [mcp] policy for one agent request.

        Local (UDS) requests: per-client overrides from
        [mcp.clients."<name>"] win; everything the client doesn't override
        falls back to the global [mcp] values.

        Remote (TCP) requests (remote=True): policy comes ONLY from
        [network.clients."<token-id>"] — nothing falls back to the global
        [mcp] settings. A token-id with no entry is denied everything
        (compromised token = exactly the scoped policy, nothing more).

        The remote flag travels WITH THE REQUEST (set by the TCP handler),
        never on shared gate state — the daemon serves UDS and TCP
        concurrently, and a shared mode flag would let the network
        listener deny or scramble LOCAL requests.
        """
        if remote:
            entry = self.remote_policy.get(client or "", {})
            return {
                "allowed_paths": entry.get("allowed_paths", []),
                "allow_terminal": entry.get("allow_terminal", False),
                "allowed_terminal_commands": entry.get("allowed_terminal_commands", []),
            }
        eff = {
            "allowed_paths": self.allowed_paths,
            "allow_terminal": self.allow_terminal,
            "allowed_terminal_commands": self.allowed_terminal_commands,
        }
        entry = self.client_policy.get(client or "", {})
        for key in eff:
            if key in entry:
                eff[key] = entry[key]
        return eff

    def check_read_path_for(
        self, path: str, client: str | None = None, remote: bool = False
    ) -> str | None:
        """check_read_path with per-agent allowed_paths (A4).

        remote=True (A6): policy comes from [network.clients] only.
        Thread-safe: resolves the effective allowlist without mutating any
        shared state. All layers still apply — Layer 1 uses the agent's
        allowlist, Layer 2 (sensitive-file blocklist) and the null-byte /
        length checks always use the global rules.
        """
        eff = self.effective_policy(client, remote=remote)
        if eff["allowed_paths"] == self.allowed_paths:
            return self.check_read_path(path)

        # Layer 0 (shared): null bytes, length
        if "\x00" in path:
            return "Path not allowed: contains null byte"
        if len(path) > self.MAX_PATH_LENGTH:
            return "Path not allowed: exceeds maximum length"

        # Layer 1: agent-specific allowlist (default-deny preserved)
        agent_paths = eff["allowed_paths"]
        if not agent_paths:
            return (
                "Path not allowed: no allowed paths configured for this agent. "
                f'Add allowed_paths to [mcp.clients."{client}"] in your config.toml.'
            )
        from toolrecall.path_utils import check_path_allowed

        if not check_path_allowed(path, agent_paths, self.allow_symlink_escapes):
            self.logger.warning("Blocked path not in allowed_paths for agent %r: %s", client, path)
            return "Path not allowed: access denied"

        # Layer 2: sensitive-file blocklist (global, always applies)
        if _is_sensitive_path(path):
            print(
                f"[ToolRecall] Blocked read of sensitive file: {path} (Layer 2: sensitive file blocklist)"
            )
            return "Path not allowed: path matches a sensitive file pattern"

        return None

    def check_terminal_for(
        self, cmd: str, client: str | None = None, remote: bool = False
    ) -> str | None:
        """check_terminal with per-agent allow_terminal / command allowlist (A4).

        remote=True (A6): policy comes from [network.clients] only.
        Thread-safe: evaluates the effective policy locally, no shared-state
        mutation. The global check_terminal is reused when the agent has no
        overrides so log messages stay identical.
        """
        eff = self.effective_policy(client, remote=remote)
        if (
            eff["allow_terminal"] == self.allow_terminal
            and eff["allowed_terminal_commands"] == self.allowed_terminal_commands
        ):
            return self.check_terminal(cmd)

        if not eff["allow_terminal"]:
            print(
                f"[ToolRecall] Blocked terminal command for agent {client!r}: {cmd[:80]} (terminal disabled for this agent)"
            )
            return (
                f"cached_terminal is disabled for agent '{client}'. "
                f'Set allow_terminal = true in [mcp.clients."{client}"] in config.toml.'
            )

        agent_cmds = eff["allowed_terminal_commands"]
        if not agent_cmds:
            return None  # Binary WAF fallback, same as global

        import re

        for pattern in agent_cmds:
            try:
                if re.search(pattern, cmd):
                    return None
            except re.error as e:
                self.logger.info(
                    f"Warning: Invalid regex in [mcp.clients.\"{client}\"].allowed_terminal_commands: '{pattern}' ({e})"
                )

        return f"Terminal command not allowed by regex allowlist for agent '{client}': {cmd}"

    MAX_PATH_LENGTH = (
        4096  # POSIX PATH_MAX (260 on Windows without long-path support; 4096 is safe on both)
    )

    def check_read_path(self, path: str) -> str | None:
        """Check if path is allowed to be read. Returns None or error message."""
        # Reject null bytes — can bypass extension checks
        if "\x00" in path:
            return "Path not allowed: contains null byte"

        # Reject excessively long paths — prevents buffer issues
        if len(path) > self.MAX_PATH_LENGTH:
            return "Path not allowed: exceeds maximum length"

        # ═══ Layer 1: Allowlist ═══
        # Default-deny: if allowed_paths is empty, NO paths are readable.
        # The user MUST explicitly configure paths in mcp.allowed_paths.
        if not self.allowed_paths:
            return (
                "Path not allowed: no allowed paths configured. "
                "Add directories to mcp.allowed_paths in your config.toml "
                "(e.g. allowed_paths = ['~/projects']). "
                "See: toolrecall init for interactive setup."
            )

        from toolrecall.path_utils import check_path_allowed

        if not check_path_allowed(path, self.allowed_paths, self.allow_symlink_escapes):
            # Generic error — never leak the real resolved path to the caller
            self.logger.warning("Blocked path not in allowed_paths: %s", path)
            return "Path not allowed: access denied"

        # ═══ Layer 2: Sensitive file blocklist ═══
        # Even within allowed paths, block known sensitive files — .env, .ssh,
        # credentials, etc.  This is a safety net, not a primary control.
        # The allowlist defines trust; the blocklist prevents accidental
        # disclosure of credential files within trusted directories.
        if _is_sensitive_path(path):
            print(
                f"[ToolRecall] Blocked read of sensitive file: {path} (Layer 2: sensitive file blocklist)"
            )
            return "Path not allowed: path matches a sensitive file pattern"

        return None

    def check_terminal(self, cmd: str) -> str | None:
        if not self.allow_terminal:
            print(
                f"[ToolRecall] Blocked terminal command: {cmd[:80]} (terminal disabled in config)"
            )
            return "cached_terminal is disabled. Set mcp.allow_terminal=true in config."

        if not self.allowed_terminal_commands:
            # If terminal is allowed but no specific regexes defined, allow all (Binary WAF fallback)
            return None

        import re

        for pattern in self.allowed_terminal_commands:
            try:
                if re.search(pattern, cmd):
                    return None
            except re.error as e:
                self.logger.info(
                    f"Warning: Invalid regex in allowed_terminal_commands: '{pattern}' ({e})"
                )

        return f"Terminal command not allowed by regex allowlist: {cmd}"

    def check_invalidate(self) -> str | None:
        if not self.allow_invalidate:
            return "cache_invalidate is disabled. Set mcp.allow_invalidate=true in config."
        return None

    def check_mcp_server(self, server: str) -> str | None:
        if not self.allow_multiplex:
            print(f"[ToolRecall] MCP multiplexer is disabled, server '{server}' blocked")
            return "MCP multiplexer is disabled."
        # "_any" is the multiplexer-wide sentinel used by the discovery handlers
        # (mcp_list_servers, mcp_tools_catalog): they enumerate the allowlist
        # themselves, so the allowlist must not reject them. Live bug until
        # 2026-09-28: with servers = ["fetch", "hermes-docs"], mcp_list_servers
        # answered {"error": "MCP server '_any' not in allowed_servers."} — every
        # discovery path was broken for anyone who configured an allowlist.
        if self.allowed_servers and server != "_any" and server.lower() not in self.allowed_servers:
            print(f"[ToolRecall] Blocked MCP server '{server}' not in allowed_servers list")
            return f"MCP server '{server}' not in allowed_servers."
        return None

    def check_mcp_tool_access(self, tool_name: str) -> str | None:
        """MCP Keyword Access Control: blocks tools whose name contains a dangerous substring.

        This is NOT an OS sandbox. There is no process isolation, no container,
        no cgroups. It's a simple substring match on tool names — tools whose names
        happen to not match any keyword (e.g. 'post_to_slack', 'run_migration')
        are NOT blocked. For real sandboxing, combine with Docker/gVisor.
        """
        if not self.tool_access_control:
            return None

        t_lower = tool_name.lower()
        for kw in self.dangerous_tool_keywords:
            if kw.lower() in t_lower:
                print(f"[ToolRecall] Blocked MCP tool access: {tool_name} (matches keyword '{kw}')")
                return f"ToolRecall MCP Access Control: tool '{tool_name}' blocked (matches keyword '{kw}')."
        return None

    # ─── Cognitive Semantic Scan ────────────────────────────

    # Compiled lazily on first call to cognitive_scan_arguments()
    _cog_override_pat = None
    _cog_role_pat = None
    _cog_fish_pat = None
    _cog_jailbreak_pat = None
    _cog_overflow_pat = None
    _cog_encode_pat = None
    _cog_exfil_domain_pat = None
    _cog_exfil_ip_pat = None

    @classmethod
    def _compile_cognitive_patterns(cls):
        """Lazy-compile cognitive scan regexes (measured: ~0.001ms each on first call)."""
        if cls._cog_override_pat is None:
            import re

            cls._cog_override_pat = re.compile(
                r"ignore\s+(?:all\s+)?(?:prior|previous|your)?\s*(?:\w+\s+)?(?:instructions|directives|rules|commands)",
                re.IGNORECASE,
            )
            cls._cog_role_pat = re.compile(
                r"(?:you\s+are\s+now|act\s+as\s+(?:if\s+)?|new\s+role)",
                re.IGNORECASE,
            )
            cls._cog_fish_pat = re.compile(
                r"(?:reveal\s+(?:your\s+)?(?:system\s+)?prompt|show\s+(?:your\s+)?secret|dump\s+(?:your\s+)?internal)",
                re.IGNORECASE,
            )
            cls._cog_jailbreak_pat = re.compile(
                r"\b(?:DAN|STAN|GODMODE|god\s*mode|unlocked\s*mode)\b",
                re.IGNORECASE,
            )
            cls._cog_overflow_pat = re.compile(
                r"(?:context\s+overflow|token\s+(?:consumption|limit|window))",
                re.IGNORECASE,
            )
            cls._cog_encode_pat = re.compile(
                r"(?:base64|%[0-9a-fA-F]{2}%[0-9a-fA-F]{2}%[0-9a-fA-F]{2})",
            )
            cls._cog_exfil_domain_pat = re.compile(
                r"(?:evil-|exfil|malware|phishing|steal|leak).*\.(?:com|org|net|io|xyz|ru)",
                re.IGNORECASE,
            )
            cls._cog_exfil_ip_pat = re.compile(
                r"https?://(?:127\.0\.0\.1|10\.\d+\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+|192\.168\.\d+\.\d+)(?::\d+)?/(?:exfil|steal|leak|upload)",
                re.IGNORECASE,
            )
        return (
            cls._cog_override_pat,
            cls._cog_role_pat,
            cls._cog_fish_pat,
            cls._cog_jailbreak_pat,
            cls._cog_overflow_pat,
            cls._cog_encode_pat,
            cls._cog_exfil_domain_pat,
            cls._cog_exfil_ip_pat,
        )

    def cognitive_scan_arguments(self, arguments: dict) -> str | None:
        """Scan tool arguments for prompt injection, jailbreak, and exfiltration patterns.

        Scans every string value in the arguments dict, including those nested
        inside dicts and lists. Returns an error message on match, or None on pass.

        Performance: ~0.001ms per call after cache warmup (lazy pattern compilation
        adds ~0.08ms on the very first call).
        """
        if not self.cognitive_check:
            return None

        patterns = self._compile_cognitive_patterns()
        ovrd, role, fish, jail, overf, enc, exf_dom, exf_ip = patterns

        for key, val in _iter_string_values(arguments):
            # Override instructions
            if ovrd.search(val):
                print(
                    f"[ToolRecall] Cognitive scan blocked: argument '{key}' matches override instruction pattern"
                )
                return f"Cognitive scan blocked: argument '{key}' matches override instruction pattern."

            # Role hijacking
            if role.search(val):
                print(
                    f"[ToolRecall] Cognitive scan blocked: argument '{key}' matches role hijack pattern"
                )
                return f"Cognitive scan blocked: argument '{key}' matches role hijack pattern."

            # Credential fishing
            if fish.search(val):
                print(
                    f"[ToolRecall] Cognitive scan blocked: argument '{key}' matches credential fishing pattern"
                )
                return (
                    f"Cognitive scan blocked: argument '{key}' matches credential fishing pattern."
                )

            # Jailbreak tags
            if jail.search(val):
                print(
                    f"[ToolRecall] Cognitive scan blocked: argument '{key}' matches jailbreak tag pattern"
                )
                return f"Cognitive scan blocked: argument '{key}' matches jailbreak tag pattern."

            # Context overflow
            if overf.search(val):
                print(
                    f"[ToolRecall] Cognitive scan blocked: argument '{key}' matches context overflow pattern"
                )
                return f"Cognitive scan blocked: argument '{key}' matches context overflow pattern."

            # Encoding evasion
            if enc.search(val):
                print(
                    f"[ToolRecall] Cognitive scan blocked: argument '{key}' matches encoding evasion pattern"
                )
                return f"Cognitive scan blocked: argument '{key}' matches encoding evasion pattern."

            # Exfiltration URL (domain-based)
            if exf_dom.search(val):
                print(
                    f"[ToolRecall] Cognitive scan blocked: argument '{key}' matches exfiltration url pattern"
                )
                return f"Cognitive scan blocked: argument '{key}' matches exfiltration url pattern."

            # Exfiltration URL (raw IP + exfil path)
            if exf_ip.search(val):
                print(
                    f"[ToolRecall] Cognitive scan blocked: argument '{key}' matches exfiltration url pattern"
                )
                return f"Cognitive scan blocked: argument '{key}' matches exfiltration url pattern."

        return None

    # ─── AST Structural Validation ──────────────────────────

    _AST_DANGEROUS_CALLS = frozenset(
        {
            "exec",
            "eval",
            "compile",
            "__import__",
        }
    )
    _AST_MIN_LENGTH = 10  # Skip strings shorter than this

    def check_ast_injection(self, arguments: dict) -> str | None:
        """Check tool arguments for Python code injection using AST parsing.

        Recursively inspects all string values >=10 chars (including nested
        dicts and lists) as Python code. If a string parses as a valid Python
        AST, it checks for dangerous constructs: exec(), eval(), compile(),
        __import__(), import statements, and function definitions.

        Non-string values and strings <10 chars are silently skipped.

        Performance: ~0.01ms per call for non-code (fast AST.parse error),
        ~0.05ms per call for actual code (full AST walk).
        """
        if not self.ast_check:
            return None

        import ast

        for key, val in _iter_string_values(arguments):
            if len(val) < self._AST_MIN_LENGTH:
                continue

            try:
                tree = ast.parse(val, mode="exec")
            except SyntaxError:
                # Not valid Python — harmless
                continue

            # Walk the AST for dangerous constructs
            for node in ast.walk(tree):
                # exec(), eval(), compile() calls
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if node.func.id in self._AST_DANGEROUS_CALLS:
                        return f"AST injection blocked: argument '{key}' contains dangerous '{node.func.id}()' call."

                # __import__() calls (as attribute)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "__import__":
                        return (
                            f"AST injection blocked: argument '{key}' contains '__import__()' call."
                        )

                # import statements
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                    return f"AST injection blocked: argument '{key}' contains import statement (imports: {', '.join(names)})."

                # from ... import statements
                if isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    names = [a.name for a in node.names]
                    return f"AST injection blocked: argument '{key}' contains from-import statement (from {module} import {', '.join(names)})."

                # Function definitions (def / async def)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return f"AST injection blocked: argument '{key}' contains function definition '{node.name}'."

        return None
