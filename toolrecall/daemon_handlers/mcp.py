"""Daemon RPC handlers for the MCP multiplexer and the MCP cache.

``_handle_mcp_call`` is the path every multiplexed tool call takes (``mcp_call``
and gateway ``mcp__<server>__<tool>`` tools): security checks (tool access
control, cognitive and AST injection checks), the egress guard on the
arguments, a cache lookup for cacheable tools, the call through
``toolrecall.mcp.multiplexer``, then storage of successful answers only —
errors are never cached. The ``fetch`` server's results can be revalidated
with ``If-None-Match`` instead of refetched.

Also: ``mcp_list_servers``, ``mcp_tools_catalog`` (gateway tool list, read
from the persisted catalog, never by starting servers), and the generic
key-value cache commands ``mcp_check`` / ``mcp_store`` / ``mcp_serve`` (the
last serves only validator-bearing rows from the shared namespace).
"""

import json
from typing import TYPE_CHECKING, Any

from toolrecall.caching.mcp import (
    _mcp_request_key,
    _heal_poisoned_mcp_row as _heal_poisoned_mcp_row,
    cached_mcp_check as _cache_mcp_check,
    cached_mcp_serve as _cache_mcp_serve,
    cached_mcp_store as _cache_mcp_store,
    invalidate_mcp_server as _cache_invalidate_mcp_server,
    mcp_tool_is_cacheable as _mcp_tool_is_cacheable,
    revalidate_mcp_entry as _revalidate_mcp_entry,
)
from toolrecall.security import SecurityGate
from toolrecall.telemetry.local_metrics import record_security_event
from toolrecall.telemetry.stats import _record as _cache_record


def _fetch_revalidate_once(url: str, etag: str) -> dict | None:
    from toolrecall.daemon import _fetch_revalidate_once as _fn

    return _fn(url, etag)


def _record_tool_failure_best_effort(tool: str, args: dict, err: str) -> None:
    from toolrecall.daemon import _record_tool_failure_best_effort as _fn

    _fn(tool, args, err)


def _record_mcp_security_block(req: dict, err: str, server: str, tool: str = "") -> None:
    """Record an MCP SecurityGate block event without storing tool arguments."""
    record_security_event(
        rule=SecurityGate.classify_error(err),
        action="block",
        agent_id=str(req.get("agent_id") or req.get("client") or ""),
        surface="mcp_call",
        target=f"{server}/{tool}" if tool else server,
    )


class McpHandlersMixin:
    """MCP multiplexer and MCP-cache RPC handlers mixed into ``DaemonServer``."""

    if TYPE_CHECKING:
        security: Any
        multiplexer: Any
        logger: Any

    def _handle_mcp_call(self, req: dict) -> dict:
        """Call a tool on a multiplexed MCP server.

        Request: {"cmd": "mcp_call", "server": "github", "tool": "list_issues", "arguments": {...}}
        """
        server = req.get("server", "")
        tool = req.get("tool", "")
        arguments = req.get("arguments", {})

        err = self.security.check_mcp_server(server)
        if err:
            _record_mcp_security_block(req, err, server, tool)
            return {"error": err}

        if not server:
            return {"error": "Missing 'server'"}
        if not tool:
            return {"error": "Missing 'tool'"}

        # MCP Keyword Access Control check
        sandbox_err = self.security.check_mcp_tool_access(tool)
        if sandbox_err:
            _record_mcp_security_block(req, sandbox_err, server, tool)
            return {"error": sandbox_err}

        # ═══ Security scan: cognitive + AST injection ═══
        # Both scans are config-gated (cognitive_check_enabled, ast_check_enabled).
        # They run BEFORE the cache lookup so cached results also pass security.
        cog_err = self.security.cognitive_scan_arguments(arguments)
        if cog_err:
            print(f"[ToolRecall] Cognitive scan blocked MCP call: {server}/{tool}")
            _record_mcp_security_block(req, cog_err, server, tool)
            return {"error": cog_err}
        ast_err = self.security.check_ast_injection(arguments)
        if ast_err:
            print(f"[ToolRecall] AST injection blocked MCP call: {server}/{tool}")
            _record_mcp_security_block(req, ast_err, server, tool)
            return {"error": ast_err}

        from toolrecall.egress import egress_mode_from_config, scan_egress

        egress_mode, allow_rules = egress_mode_from_config()
        if egress_mode != "off":
            egress_res = scan_egress(
                json.dumps(arguments, default=str),
                mode=egress_mode,
                allow_rules=allow_rules,
            )
            matches = egress_res.get("matches", [])
            allowed = bool(egress_res.get("allowed", True))
            if matches:
                _cache_record(
                    "egress_guard",
                    hit=not allowed,
                    path=f"{server}/{tool}",
                )
                record_security_event(
                    rule="egress_guard",
                    action=("block" if not allowed else egress_mode),
                    agent_id=str(req.get("agent_id") or req.get("client") or ""),
                    surface="mcp_egress",
                    target=",".join(m["rule"] for m in matches),
                )
            if not allowed:
                rules = [m["rule"] for m in matches]
                return {"error": f"Egress guard blocked MCP call {server}/{tool}: matched {rules}"}
            if egress_mode == "redact" and matches:
                try:
                    redacted_obj = json.loads(str(egress_res["redacted_payload"]))
                    if isinstance(redacted_obj, dict):
                        arguments = redacted_obj
                except (json.JSONDecodeError, TypeError) as e:
                    self.logger.debug("egress arg redact json reload skipped: %s", e)

        # Cache eligibility: transparent cache ON *and* the tool is a read.
        # A side-effecting tool is never served from (or written to) the cache:
        # a repeated create_issue inside the TTL used to return the stored
        # reply and never reach the server. Classification prefers the server's
        # own readOnlyHint annotation and falls back to read/write verbs in the
        # tool name (cache.mcp_tool_is_cacheable).
        cached = {"key": f"{server}:{tool}"}  # default for type checker
        cache_enabled = self.multiplexer.cfg.mcp_multiplex_transparent_cache
        server_cfg = self.multiplexer.cfg.mcp_multiplex_servers_config.get(server, {})
        ttl = server_cfg.get("ttl", self.multiplexer.cfg.mcp_multiplex_default_ttl)
        # A per-request TTL wins over the server config. The bridge sends
        # ttl=0 for bypass_cache; the daemon used to read only the server
        # config, so "bypass" was silently ignored and a fresh read was
        # served from cache with no way for the caller to tell.
        req_ttl = req.get("ttl")
        if isinstance(req_ttl, (int, float)) and not isinstance(req_ttl, bool):
            ttl = int(req_ttl)
        cacheable = cache_enabled and self._mcp_tool_cacheable(server, tool)
        if cacheable:
            cached = _cache_mcp_check(server, tool, arguments, ttl=ttl)
            if cached.get("cached"):
                # Forward the staleness flag alongside the hit: the bridge
                # surfaces it to the client (SWR serve-stale bodies may lag
                # the source), otherwise the flag dies here.
                return {
                    "result": cached["data"],
                    "cached": True,
                    "stale": bool(cached.get("stale")),
                    # Policy TTL: the bound on how old this body may be. The
                    # bridge states it in the provenance marker — "cached" is
                    # only actionable if the client knows the staleness bound.
                    "ttl": int(ttl) if isinstance(ttl, (int, float)) else None,
                }

        # ETag revalidation (opt-in, fetch server): a cache MISS that has an
        # EXPIRED row with a stored validator → ONE conditional request
        # (If-None-Match) instead of a full refetch. 304 = content unchanged
        # → serve the old body (no body transfer). 200 → row already replaced
        # with the fresh body. Any other outcome → fall through to the
        # normal live call + store below.
        if (
            cacheable
            and cached.get("key")
            and server == "fetch"
            and tool == "fetch_url"
            and isinstance(arguments, dict)
            and self.multiplexer.cfg.mcp_multiplex_fetch_revalidate
        ):
            url = arguments.get("url", "")
            if not isinstance(url, str) or not url:
                return {
                    "result": json.dumps({"error": "fetch_revalidate: URL required"}),
                    "cached": False,
                }
            # Narrowed for the closure — mypy can't carry isinstance-narrowing
            # into the lambda below.
            revalidate_url: str = url
            outcome = _revalidate_mcp_entry(
                "fetch",
                "fetch_url",
                arguments,
                fetch_fn=lambda etag: _fetch_revalidate_once(revalidate_url, etag),
            )
            if outcome["action"] in ("revalidated", "replaced"):
                # refresh_mcp_etag / the replaced store both bumped the row
                # to fresh — read it back through the normal check path so
                # hit accounting stays consistent.
                refreshed = _cache_mcp_check(server, tool, arguments, ttl=ttl)
                if refreshed.get("cached"):
                    return {
                        "result": refreshed["data"],
                        "cached": True,
                        "revalidated": outcome["action"] == "revalidated",
                        "ttl": int(ttl) if isinstance(ttl, (int, float)) else None,
                    }
            # failed / not_found / no_etag / read-back miss → normal path

        # Call the multiplexed server
        result = self.multiplexer.call(server, tool, arguments)

        # Store in cache (only when transparent cache is enabled)
        # EXCEPT: never cache errors. A failed tool call is not an answer —
        # caching it would pin a transient failure (network blip, crashed
        # subprocess, permission error) for the whole TTL and *replay* it to
        # every identical call, converting a retryable miss into a dead key.
        # Found live 2026-09-22: a daemon-env fetch failure was stored and
        # then served from cache on the second call. Poisoned rows from
        # before this fix are healed below (delete + re-stamp stats).
        if cache_enabled:
            # Re-evaluate eligibility AFTER the call: the live call is what
            # starts a cold server, and a running server is what carries the
            # tool annotations. Without this, the first call to a write tool
            # on a cold server would be classified by name alone and stored.
            if not self._mcp_tool_cacheable(server, tool):
                # A side-effecting tool: its reply is not an answer to reuse,
                # and the call may have changed state the cache still
                # describes from before it. Drop this server's cached reads
                # (this also clears any legacy row for the tool itself, held
                # over from when writes were cached). Invalidating after a
                # FAILED write costs only a refetch — the safe direction.
                _cache_invalidate_mcp_server(server)
            elif self._mcp_result_is_error(result):
                # The poisoned row (if any) must not survive its TTL as
                # "truth". StaleWhileRevalidate would keep serving it
                # otherwise.
                _heal_poisoned_mcp_row(cached.get("key", f"{server}:{tool}"))
            else:
                import json as _json

                result_json = _json.dumps(result)
                _cache_mcp_store(
                    cached.get("key", f"{server}:{tool}"),
                    server,
                    tool,
                    arguments,
                    result_json,
                    ttl=ttl,
                )

        return {"result": result, "cached": False}

    @staticmethod
    def _mcp_result_is_error(result: object) -> bool:
        """True when a multiplexer result is an error, not an answer.

        Two shapes arrive at this boundary:
          * the multiplexer's own failure dict {"error": ...}
          * a tool's JSON-encoded {"error": ...} payload (stdlib servers
            return results as JSON strings)
        Deliberately narrow: a result that merely MENTIONS error (a body
        quoting an error message) is content, not a failure — only a
        top-level error key counts.
        """
        import json as _json

        if isinstance(result, dict) and "error" in result:
            return True
        if isinstance(result, str):
            try:
                parsed = _json.loads(result)
            except (ValueError, TypeError):
                return False
            if isinstance(parsed, dict) and "error" in parsed:
                return True
        return False

    def _mcp_tool_cacheable(self, server: str, tool: str) -> bool:
        """True when this tool's result may be cached (see _handle_mcp_call).

        Single classification point: the pre-check (may we SERVE a stored
        row?) and the post-call decision (may we STORE this reply?) must
        never disagree, or a write could still be pinned by the other path.
        Annotations come from the running server's tools/list; a cold server
        has none yet, so the call is name-classified until it has started —
        which is why the store decision re-runs this after the live call.
        """
        return _mcp_tool_is_cacheable(tool, self.multiplexer.tool_annotations(server, tool))

    def _handle_mcp_list_servers(self, req: dict) -> dict:
        """List available multiplexed MCP servers with their tools."""
        err = self.security.check_mcp_server("_any")
        if err:
            _record_mcp_security_block(req, err, "_any")
            return {"error": err}
        servers = self.multiplexer.list_servers()
        return {"result": servers}

    def _handle_mcp_tools_catalog(self, req: dict) -> dict:
        """Gateway catalog: every multiplexed server's tools (with schemas).

        Discovery metadata only. The bridge appends these to its tools/list as
        ``mcp__<server>__<tool>`` so agents can call a multiplexed tool
        directly instead of discovering it through two indirections.
        """
        err = self.security.check_mcp_server("_any")
        if err:
            _record_mcp_security_block(req, err, "_any")
            return {"error": err}
        return {"result": {"servers": self.multiplexer.catalog()}}

    # ─── MCP Cache IPCs (key-value check/store) ──────────

    def _handle_mcp_check(self, req: dict) -> dict:
        """Generic MCP cache check by key.

        Args in request:
            key (str): cache key to look up
            scope (str, optional): namespace, default "local". Pass "shared"
                to read the shared tier; the same scope must be used at
                store time or the row lands in a different key space.

        Returns cached content or miss indicator.
        """
        key = req.get("key", "")
        if not key:
            return {"error": "Missing 'key' parameter"}
        scope = req.get("scope") or "local"
        return _cache_mcp_check("_generic", "_lookup", {"key": key}, scope=scope)

    def _handle_mcp_serve(self, req: dict) -> dict:
        """Read-only, validator-gated serve from the SHARED namespace.

        Args in request:
            key (str): exact row key (generic IPC key-value facade mode)
            server (str): MCP server name (server/tool mode)
            tool (str): tool name
            arguments (dict, optional): tool arguments
            scope (str, optional): namespace, default "shared"

        The only MCP cache command reachable by remote callers. It is
        read-only (no write primitive, so cache poisoning is structurally
        impossible) and only addresses the shared namespace, so a caller can
        never read a private/local row. Rows without a validator are refused
        loudly (``reason="unvalidated"``) rather than served on a clock guess:
        Phase C measured ~29% wrong deliveries for clock-based serving vs 0%
        for validate-before-serve. Callers receive ``etag`` and are expected
        to revalidate against the origin before using ``data``.
        """
        key = req.get("key") or None
        server = req.get("server") or None
        tool = req.get("tool") or None
        if not key and not (server and tool):
            return {"error": "Provide 'key', or both 'server' and 'tool'"}
        arguments = req.get("arguments") or {}
        scope = req.get("scope") or "shared"
        if key:
            # Row keys written through the generic IPC facade live in that
            # facade's key space; re-derive it without recording a phantom hit/miss.
            key = _mcp_request_key("_generic", "_lookup", {"key": key}, scope=scope)
        return _cache_mcp_serve(server=server, tool=tool, arguments=arguments, scope=scope, key=key)

    def _handle_mcp_store(self, req: dict) -> dict:
        """Generic MCP cache store by key.

        Args in request:
            key (str): cache key
            content (str): data to store
            etag (str, optional): HTTP validator captured from the live
                response. Enables validate-before-serve: without it a row
                can never be revalidated and freshness can only be guessed
                from the clock. Measured (Phase C, 2026-09-20): clock-only
                policies delivered ~29% wrong results; validate-before-serve
                delivered 0%.
            ttl (int, optional): row TTL in seconds
            scope (str, optional): namespace, default "local". Use "shared"
                for rows that the read-only serve tier may hand to other
                agents. The scope must match at check time.
            url (str, optional): source URL
            contentType (str, optional): content type
        """
        key = req.get("key", "")
        content = req.get("content", "")
        if not key:
            return {"error": "Missing 'key' parameter"}
        etag = req.get("etag") or None
        ttl = req.get("ttl")
        scope = req.get("scope") or "local"
        # Address the row the CHECK reads: _handle_mcp_check looks up
        # cached_mcp_check("_generic", "_lookup", {"key": <sent key>}, scope=…),
        # whose row key is _mcp_request_key of the WRAPPED dict — not the raw
        # sent key. Storing under the raw key stranded every IPC store where
        # the check could never reach it (found by the 2026-09-19 daemon-in-
        # the-loop replay bench). Derivation lives in ONE place (cache.py) per
        # its contract; never re-derive this formula at a call site.
        _cache_mcp_store(
            _mcp_request_key("_generic", "_lookup", {"key": key}, scope=scope),
            "_generic",
            "_store",
            {"key": key},
            content,
            ttl=ttl if isinstance(ttl, int) else None,
            etag=etag,
        )
        return {"stored": True, "validated": etag is not None, "scope": scope}

    # ─── Browser Cache IPCs ────────────────────────────────
