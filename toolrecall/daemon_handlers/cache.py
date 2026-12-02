"""Daemon RPC handlers for the cache layers (mixed into ``DaemonServer``).

Each ``_handle_<cmd>`` receives one decoded request from the transport and
calls the matching ``toolrecall.caching`` function. Reads, writes, patches and
terminal commands pass the security gate first (path allowlist, terminal
policy, per-client policy for remote callers); ``refresh_file`` needs no gate
because it only re-reads what was already allowed. Failed tool calls are
recorded in the failure ledger (best effort).

Commands: ``read``, ``write``, ``patch``, ``skill``, ``terminal``,
``shell_exec``, ``refresh_file``, ``invalidate``, ``status``, the
``browser_*`` and ``api_*`` cache commands, ``api_forget`` (run-scoped
forgetting), ``work_store`` / ``work_lookup`` (work ledger), and the
accounting inputs ``dedup_tokens`` (bridge stubs) and ``local_hits`` (shim).
"""

from typing import TYPE_CHECKING, Any

from toolrecall.caching.api import (
    cached_api_check as _cache_api_check,
    cached_api_store as _cache_api_store,
    forget_run as _cache_forget_run,
    invalidate_api_cache,
)
from toolrecall.caching.browser import (
    cached_browser_check as _cache_browser_check,
    cached_browser_store as _cache_browser_store,
)
from toolrecall.caching.files import (
    cached_patch as _cache_patch,
    cached_read as _cache_read,
    cached_skill as _cache_skill,
    cached_write as _cache_write,
)
from toolrecall.caching.terminal import cached_terminal as _cache_terminal
from toolrecall.caching.work_ledger import (
    work_lookup as _work_lookup,
    work_store as _work_store,
)
from toolrecall.engine.gc import invalidate_all
from toolrecall.security import SecurityGate
from toolrecall.telemetry.local_metrics import (
    cache_internals_snapshot,
    record_security_event,
)
from toolrecall.telemetry.stats import record_stub_decline as _record_stub_decline
from toolrecall.telemetry.stats import (
    _record as _cache_record,
    get_stats,
    record_local_hits as _cache_record_local_hits,
)


def _record_tool_failure_best_effort(tool: str, args: dict, err: str) -> None:
    from toolrecall.daemon import _record_tool_failure_best_effort as _fn

    _fn(tool, args, err)


def _record_security_block(req: dict, err: str, surface: str, target: str) -> None:
    """Record a SecurityGate block event without exposing payloads or command args."""
    record_security_event(
        rule=SecurityGate.classify_error(err),
        action="block",
        agent_id=str(req.get("agent_id") or req.get("client") or ""),
        surface=surface,
        target=target,
    )


def _cmd_executable(cmd: Any) -> str:
    text = str(cmd or "").strip()
    return text.split()[0][:64] if text else ""


class CacheHandlersMixin:
    """Cache RPC handlers mixed into ``DaemonServer``."""

    if TYPE_CHECKING:
        cfg: Any
        security: Any
        _context: Any
        logger: Any

    def _handle_read(self, req: dict) -> dict:
        path = req.get("path", "")
        if not path:
            return {"error": "Missing 'path'"}
        # Per-agent policy (A4): agent-specific allowed_paths when set.
        # A6: `_remote=True` marks a TCP-authenticated request — policy
        # comes from [network.clients] only.
        err = self.security.check_read_path_for(
            path, req.get("client"), remote=bool(req.get("_remote"))
        )
        if err:
            _record_security_block(req, err, "cached_read", path)
            return {"error": err}
        bypass = req.get("bypass_cache", False)
        if bypass:
            from toolrecall.cache import invalidate_file

            invalidate_file(path, ns=req.get("_ns", ""))
        # If source is "agent_tool", pass it through so context tokens are tracked
        source = req.get("source", "")
        agent_id = req.get("agent_id") or req.get("client")
        result = _cache_read(
            path,
            source=source,
            ns=req.get("_ns", ""),
            client=req.get("client", ""),
            agent_id=agent_id,
        )
        if result and not result.get("error"):
            # Echo the source tag back: the shim's stub gate needs to know
            # whether THIS read was agent-visible (2026-09-18 live incident —
            # a stub served to the gateway's own config re-read corrupted
            # its YAML parse; the shim must only stub agent_tool reads).
            result["source"] = source
            # Context-tracker gate (2026-09-12): track ONLY agent-tool reads.
            # The shim tags infra reads "shim" (its size/binary/library gates),
            # and gateway processes (cron scripts, TUI, healthcheck, the Hermes
            # gateway's own caches — models_dev_cache.json alone is 1.15M tok)
            # funnel through the shim into cached_read. Tracking those
            # poisoned the tracker's clean set: the "ctx dropped" number was
            # 70% infra files that are never in any LLM context. Mirrors the
            # tokens_saved_to_llm rule — only agent-tool reads can drop
            # content from context.
            if source == "agent_tool":
                ctx = getattr(self, "_context", None)
                if ctx is not None:
                    try:
                        ctx.mark_read(path, content=result.get("content"))
                    except TypeError:
                        ctx.mark_read(path)
                    if (
                        hasattr(ctx, "consume_post_compaction_window")
                        and ctx.consume_post_compaction_window()
                    ):
                        _cache_record(
                            "post_compaction",
                            hit=bool(result.get("cached")),
                            path=path,
                            agent_id=agent_id,
                        )
            # Stamp the compaction epoch: the bridge drops its session stub/diff
            # state when this differs from the value it last saw (see __init__).
            # getattr, not self._compaction_epoch: this is auxiliary signalling
            # and must never turn a file read into an error. Handlers are also
            # driven from partially-built servers (tests construct one via
            # __new__), where an AttributeError here would fail the read itself
            # — the same "a counter must never break a tool call" rule that
            # _count_measured follows.
            result["compaction_epoch"] = getattr(self, "_compaction_epoch", 0)
        return result

    def _handle_shell_exec(self, req: dict) -> dict:
        """Route a wrapped shell command through the same terminal security gate.

        Mirrors _handle_terminal: the wrapper-stripped inner command is checked
        against the SecurityGate (allow_terminal + allowed_terminal_commands
        regex allowlist) BEFORE execution. Prevents the cached_shell_exec path
        from bypassing the terminal policy that cached_terminal enforces.
        """
        command = req.get("command", "")
        if not command:
            return {"error": "Missing 'command'"}
        from toolrecall.cache import _strip_shell_wrapper

        inner = _strip_shell_wrapper(command) or command
        # Per-agent policy (A4): same gate as _handle_terminal; A6 remote flag
        err = self.security.check_terminal_for(
            inner, req.get("client"), remote=bool(req.get("_remote"))
        )
        if err:
            _record_security_block(req, err, "cached_shell_exec", _cmd_executable(inner))
            return {"error": err}
        from toolrecall.cache import cached_shell_exec

        result = cached_shell_exec(command, cwd=req.get("cwd"))
        # Record mcp_cache stats when request originates from MCP bridge.
        # Identity is threaded through: the bridge stamps agent_id on every
        # request, and dropping it here is what made MCP rows unattributable.
        if req.get("mcp_origin"):
            _cache_record(
                "mcp_cache",
                hit=result.get("cached", False),
                path=inner,
                agent_id=req.get("agent_id") or req.get("client"),
            )
        return result

    def _handle_terminal(self, req: dict) -> dict:
        command = req.get("command", "")
        # Per-agent policy (A4): the MCP bridge stamps "client" (clientInfo.name)
        # onto every request; direct UDS callers without it get global policy.
        # A6: `_remote=True` marks a TCP-authenticated request — policy comes
        # from [network.clients] only.
        client = req.get("client")
        err = self.security.check_terminal_for(command, client, remote=bool(req.get("_remote")))
        if err:
            _record_security_block(req, err, "cached_terminal", _cmd_executable(command))
            return {"error": err}
        if not command:
            return {"error": "Missing 'command'"}
        agent_id = req.get("agent_id") or client
        ttl = req.get("ttl")
        # Pass the client-reported cwd through so the terminal cache key is
        # directory-scoped. The daemon never fabricates its own cwd — it may
        # run as a service with a different working directory than the caller.
        result = _cache_terminal(command, ttl=ttl, cwd=req.get("cwd"), agent_id=agent_id)
        # Record mcp_cache stats when request originates from MCP bridge
        if req.get("mcp_origin"):
            _cache_record(
                "mcp_cache",
                hit=result.get("cached", False),
                path=command,
                agent_id=agent_id,
            )
        # Compaction epoch (see __init__): same signal as the read path, so a
        # terminal-only turn cannot miss a compaction. Defensive read for the
        # same reason as the read stamp.
        if isinstance(result, dict) and not result.get("error"):
            result["compaction_epoch"] = getattr(self, "_compaction_epoch", 0)
        return result

    def _handle_skill(self, req: dict) -> dict:
        name = req.get("name", "")
        if not name:
            return {"error": "Missing 'name'"}
        agent_id = req.get("agent_id") or req.get("client")
        return _cache_skill(name, agent_id=agent_id)

    def _handle_write(self, req: dict) -> dict:
        path = req.get("path", "")
        content = req.get("content", "")
        if not path:
            return {"error": "Missing 'path'"}
        if content is None:
            return {"error": "Missing 'content'"}
        # A6-1 fix: remote callers resolve write access from [network.clients]
        # ONLY (same gate as reads) — the global [mcp] allowlist never applies
        # remotely, so a default-deny remote token cannot write anywhere.
        err = self.security.check_read_path_for(
            path, req.get("client"), remote=bool(req.get("_remote"))
        )
        if err:
            _record_security_block(req, err, "cached_write", path)
            return {"error": err}
        result = _cache_write(path, content, ns=req.get("_ns", ""), client=req.get("client", ""))
        # Track write as dirty for context tracker
        if result and not result.get("error"):
            self._context.mark_dirty(path)
        # Record mcp_cache stats when request originates from MCP bridge
        if req.get("mcp_origin"):
            _cache_record(
                "mcp_cache",
                hit=result.get("unchanged", False),
                path=path,
                agent_id=req.get("agent_id") or req.get("client"),
            )
        return result

    def _handle_patch(self, req: dict) -> dict:
        path = req.get("path", "")
        old_string = req.get("old_string", "")
        new_string = req.get("new_string", "")
        if not path:
            return {"error": "Missing 'path'"}
        if not old_string:
            return {"error": "Missing 'old_string'"}
        # A6-1 fix: same remote-aware gate as write (see above).
        err = self.security.check_read_path_for(
            path, req.get("client"), remote=bool(req.get("_remote"))
        )
        if err:
            _record_security_block(req, err, "cached_patch", path)
            return {"error": err}
        result = _cache_patch(
            path,
            old_string,
            new_string,
            ns=req.get("_ns", ""),
            client=req.get("client", ""),
        )
        # Track patch as dirty for context tracker
        if result and not result.get("error"):
            self._context.mark_dirty(path)
        # Record mcp_cache stats when request originates from MCP bridge
        if req.get("mcp_origin"):
            _cache_record(
                "mcp_cache",
                hit=result.get("unchanged", False),
                path=path,
                agent_id=req.get("agent_id") or req.get("client"),
            )
        return result

    def _handle_status(self, req: dict) -> dict:
        stats = get_stats()
        return {"result": stats}

    def _handle_cache_internals(self, req: dict) -> dict:
        return {"result": cache_internals_snapshot()}

    def _handle_dedup_tokens(self, req: dict) -> dict:
        """Count MEASURED not-sent tokens from bridge dedup stubs.

        The bridge calls this when it replaced file/terminal content with a
        stub — at that moment the tokens provably never reach the LLM. This
        is the only wire-verified CONTEXT-tier number; it lands in
        cache_stats under its own category ('mcp_dedup') so estimate tiers
        can never contaminate it, and in access_log for the per-day trend.
        """
        tokens = req.get("tokens", 0)
        path = req.get("path", "")
        category = req.get("category", "mcp_dedup")
        if category not in ("mcp_dedup", "mcp_delta", "incremental_reads"):
            category = "mcp_dedup"
        try:
            tokens = int(tokens)
        except (TypeError, ValueError):
            tokens = 0
        if tokens > 0:
            _cache_record(
                category,
                hit=True,
                path=path,
                tokens_not_sent_measured=tokens,
                client=str(req.get("client") or ""),
                agent_id=req.get("agent_id") or req.get("client"),
            )
        return {"ok": True, "counted": tokens, "category": category}

    def _handle_stub_declined(self, req: dict) -> dict:
        """Count repeat reads served in full, per rail — the funnel's loss side.

        Batched by the surface (shim flushes every N / T s, bridge per read).
        Accounting only: no path is touched, so no security gate is needed, and
        a malformed entry is skipped rather than failing the batch.
        """
        entries = req.get("entries") or []
        if not isinstance(entries, list):
            return {"error": "stub_declined: 'entries' must be a list"}
        counted = 0
        for entry in entries[:1000]:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path") or ""
            reason = str(entry.get("reason") or "unknown")[:40]
            try:
                tokens = int(entry.get("tokens") or 0)
            except (TypeError, ValueError):
                continue
            if not path or tokens <= 0:
                continue
            _record_stub_decline(
                path, reason, tokens, agent_id=req.get("agent_id") or entry.get("agent_id")
            )
            counted += 1
        return {"ok": True, "counted": counted}

    def _handle_local_hits(self, req: dict) -> dict:
        """Count shim LOCAL-hit serves in one batch (W2 T4).

        The fast path answers warm reads in-process, so the daemon never sees
        those hits. The shim flushes a batch of entries every 32 hits / 2 s
        and at exit; this handler records them through the SAME file_cache
        accounting a remote hit would use, so a faster cache cannot make the
        numbers smaller.

        Unknown-batch tolerance: entries are validated in
        ``cache.record_local_hits``, and a bad entry is skipped rather than
        failing the batch — this is accounting, not a tool call.
        """
        entries = req.get("entries") or []
        if not isinstance(entries, list):
            return {"error": "local_hits: 'entries' must be a list"}
        try:
            counted = _cache_record_local_hits(entries)
        except Exception as e:  # pragma: no cover - defensive
            return {"error": f"local_hits failed: {e}"}
        return {"ok": True, "counted": counted}

    def _handle_work_store(self, req: dict) -> dict:
        """Record one PAID evaluation of a work unit (identity: keys.work_key).

        Fail-closed on a malformed request: an empty key or a non-dict metrics
        payload is refused, never coerced. The reuse POLICY stays with the
        caller — the daemon only stores the result and counts attempts.

        The key is caller-supplied and trusted only as a memo *address*, never
        as an authorization claim (§2 Zero-trust): whoever calls this can only
        pollute its own memo lookups, and the row carries no path or privilege.
        """
        key = req.get("key")
        if not isinstance(key, str) or not key.strip():
            return {"error": "Missing or empty 'key'"}
        metrics = req.get("metrics")
        if not isinstance(metrics, dict):
            return {"error": "'metrics' must be an object"}
        try:
            created = _work_store(
                key,
                metrics,
                eval_time=float(req.get("eval_time") or 0.0),
                ttl=float(req.get("ttl") or 0.0),
            )
        except (TypeError, ValueError) as e:
            return {"error": str(e)}
        return {"result": {"stored": created, "key": key}}

    def _handle_work_lookup(self, req: dict) -> dict:
        """Read a work unit's recorded result — ``null`` when the unit is unknown."""
        key = req.get("key")
        if not isinstance(key, str) or not key.strip():
            return {"error": "Missing or empty 'key'"}
        try:
            record = _work_lookup(key)
        except (TypeError, ValueError) as e:
            return {"error": str(e)}
        return {"result": record}

    def _handle_invalidate(self, req: dict) -> dict:
        err = self.security.check_invalidate()
        if err:
            _record_security_block(
                req, err, "cache_invalidate", str(req.get("scope", "agent"))
            )
            return {"error": err}
        scope = req.get("scope", "agent")
        if scope not in ("agent", "api"):
            return {"error": f"unknown scope: {scope!r} (expected 'agent' or 'api')"}
        if scope == "api":
            # Opt-in wipe of billed LLM responses — the agent caches are
            # cleared too, so callers get the full table sweep they asked
            # for, with api row counts reported (money-tier visibility).
            invalidate_all()
            api_rows = invalidate_api_cache()
            return {
                "result": (
                    f"All ToolRecall caches cleared (scope=api): agent caches + "
                    f"{api_rows} api_cache entries"
                ),
                "api_entries_cleared": api_rows,
            }
        invalidate_all()
        return {
            "result": (
                "All ToolRecall agent caches cleared (api_cache untouched — "
                "resend with scope=api to include it)"
            )
        }

    def _handle_refresh_file(self, req: dict) -> dict:
        """Invalidate and re-read a single file. Safe — no security gate needed.
        Only re-reads from disk, does not destroy other cache entries.
        Returns same shape as _handle_read().
        """
        # Delegate to _handle_read bypass — it handles invalidation + fresh read
        # through the daemon's own cache path, avoiding SQLite lock contention.
        req["bypass_cache"] = True
        return self._handle_read(req)

    def _handle_browser_check(self, req: dict) -> dict:
        """Check if browser page content is cached.

        Args:
            cache_key (str): e.g. ``browser:page:https_example_com:snapshot``
        """
        cache_key = req.get("cache_key", req.get("key", ""))
        if not cache_key:
            return {"error": "Missing 'cache_key' parameter"}
        return _cache_browser_check(cache_key)

    def _handle_browser_store(self, req: dict) -> dict:
        """Store browser page content in cache.

        Args:
            cache_key (str): unique key
            content (str): page content
            url (str): original URL
            content_type (str): ``html``, ``text``, or ``snapshot``
            title (str, optional): page title
            content_hash (str, optional): for change detection
        """
        cache_key = req.get("cache_key", req.get("key", ""))
        content = req.get("content", "")
        if not cache_key:
            return {"error": "Missing 'cache_key' parameter"}
        return _cache_browser_store(
            cache_key=cache_key,
            content=content,
            url=req.get("url", ""),
            content_type=req.get("content_type", req.get("contentType", "snapshot")),
            title=req.get("title", ""),
            content_hash=req.get("content_hash", ""),
        )

    # ─── API Cache IPCs ────────────────────────────────────

    def _handle_api_check(self, req: dict) -> dict:
        """Check if an API response is cached by request hash."""
        request_hash = req.get("request_hash", req.get("key", ""))
        if not request_hash:
            return {"error": "Missing 'request_hash' parameter"}
        agent_id = req.get("agent_id") or req.get("client")
        category = str(req.get("category") or "api_cache")
        return _cache_api_check(request_hash, agent_id=agent_id, category=category)

    def _handle_api_store(self, req: dict) -> dict:
        """Store an API response in cache."""
        request_hash = req.get("request_hash", req.get("key", ""))
        if not request_hash:
            return {"error": "Missing 'request_hash' parameter"}
        return _cache_api_store(
            request_hash=request_hash,
            method=req.get("method", "POST"),
            host=req.get("host", ""),
            path=req.get("path", ""),
            request_body_hash=req.get("request_body_hash", ""),
            response_status=req.get("response_status", 200),
            response_headers=req.get("response_headers", {}),
            response_body=req.get("response_body", ""),
            ttl=req.get("ttl", None),
            run_id=req.get("run_id", None),
        )

    def _handle_api_forget(self, req: dict) -> dict:
        """Evict cached API responses and scenario entries for a run or trace path."""
        target = req.get("run", req.get("target", ""))
        if not target:
            return {"error": "Missing 'run' parameter"}
        return _cache_forget_run(str(target).strip())

    # ─── Context Tracker IPCs ───────────────────────────────
