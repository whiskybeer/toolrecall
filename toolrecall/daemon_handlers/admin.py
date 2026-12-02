"""Daemon RPC handlers: lifecycle, knowledge DB, recall, failures, egress, updates.

- Lifecycle — ``ping``, ``shutdown`` (removes PID and socket, then exits),
  ``restart`` (starts a new daemon, then exits).
- Recall tier — ``recall_store`` / ``recall_get`` / ``recall_stats``, and
  ``spill_output``, which stores an oversized tool output and returns a
  bounded preview with a ``recall_get`` pointer.
- Knowledge DB — ``docs_search`` / ``docs_get_page``.
- Failure ledger — ``failures_search`` / ``failures_resolve``.
- ``egress_event`` — the forward proxy reports egress-guard matches here so
  they are counted with the other categories.
- ``update_pending_hint`` — the once-per-version update notice shown to agents.
"""

import os
import signal
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from toolrecall.cache import _record as _cache_record
from toolrecall.docs import docs_get_page as _docs_get_page, docs_search as _docs_search
from toolrecall.keys import content_digest
from toolrecall.telemetry.local_metrics import record_security_event
from toolrecall.transport import PROTOCOL_VERSION


class AdminHandlersMixin:
    """Lifecycle, docs, recall, failure-ledger, egress, and updater RPCs for ``DaemonServer``."""

    if TYPE_CHECKING:
        cfg: Any
        security: Any
        multiplexer: Any
        _context: Any

    def _handle_ping(self, req: dict) -> dict:
        ctx = self._context.get_stats()
        # Config fingerprint — compare this across process restarts
        config_hash = (
            str(self.security.allowed_paths)
            + str(self.security.allow_terminal)
            + str(self.security.allowed_terminal_commands)
            + str(self.security.allow_invalidate)
            + str(self.security.allow_multiplex)
            + str(self.cfg.mcp_emit_context_hints)
            + str(self.cfg.mcp_client_hint_policy)
        )
        config_hash = content_digest(config_hash, truncate=16)
        return {
            "pong": True,
            "pid": os.getpid(),
            "protocol_version": PROTOCOL_VERSION,
            "config_hash": config_hash,
            "allowed_paths": self.security.allowed_paths,
            "allow_terminal": self.security.allow_terminal,
            "allow_invalidate": self.security.allow_invalidate,
            "multiplex_enabled": self.security.allow_multiplex,
            "emit_context_hints": self.cfg.mcp_emit_context_hints,
            "client_hint_policy": self.cfg.mcp_client_hint_policy,
            "recall_enabled": self.cfg.recall_enabled,
            "spill_enabled": self.cfg.spill_enabled is True,
            "spill_compact": self.cfg.spill_compact is True,
            "spill_file_dir": self.cfg.spill_file_dir
            if isinstance(self.cfg.spill_file_dir, str)
            else "",
            "failure_ledger_enabled": bool(self.cfg.get("cache", "failure_ledger", default=True)),
            "multiplex_servers": list(self.multiplexer._sessions.keys()),
            "gateway": bool(self.cfg.mcp_multiplex_gateway),
            "context_tracker": {
                "checkpoint": ctx.get("checkpoint", 0),
                "dirty": ctx.get("total_dirty", 0),
                "clean": ctx.get("total_clean", 0),
                "total_read": ctx.get("total_read", 0),
                "ctx_dropped_tokens": ctx.get("ctx_dropped_tokens_total", 0),
                "agent_armed": ctx.get("agent_armed", False),
            },
        }

    def _handle_shutdown(self) -> None:
        """Graceful shutdown: clean PID, socket, then exit."""
        from toolrecall import daemon as _daemon_mod

        # Clean up PID file — only if this daemon owns the production socket.
        # A hermetic daemon never wrote it; deleting the production daemon's
        # PID file on its way out is the same defect in reverse.
        if _daemon_mod._should_manage_pid_file(
            getattr(self, "socket_path", None)
        ) and os.path.exists(_daemon_mod.PID_FILE):
            try:
                os.remove(_daemon_mod.PID_FILE)
            except Exception:
                pass
        # Clean up socket
        if hasattr(self, "socket_path") and self.socket_path:
            try:
                os.unlink(self.socket_path)
            except Exception:
                pass
        # Stop multiplexer
        if hasattr(self, "multiplexer"):
            try:
                self.multiplexer.shutdown()
            except Exception:
                pass
        # Exit in a thread-safe way
        threading.Thread(target=self._do_exit, daemon=True).start()

    def _do_exit(self) -> None:
        # Use os.kill(SIGTERM) instead of sys.exit(0) or os._exit(0).
        # sys.exit(0) in a daemon thread only kills the thread (SystemExit
        # is caught by the thread runner), leaving the process as a zombie.
        # os._exit(0) skips finally blocks, atexit handlers, and __del__,
        # leaving MCP subprocesses running and SQLite WAL uncommitted.
        # os.kill(SIGTERM) triggers the registered signal handler which
        # sets _running = False and calls stop() in the main thread,
        # doing proper cleanup (multiplexer, socket, PID file).
        time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGTERM)

    def _handle_restart(self, req: dict) -> dict:
        """Restart: spawn a new daemon, then shut down."""
        foreground = req.get("foreground", False)
        # Spawn new daemon process
        python = sys.executable
        args = [python, "-m", "toolrecall", "daemon"]
        if foreground:
            args.append("--foreground")
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        # Clean up and exit
        self._handle_shutdown()
        return {"result": "Restarting"}

    def _handle_recall_store(self, req: dict) -> dict:
        """Persist a non-reproducible content block; return a node_id pointer."""
        if not self.cfg.recall_enabled:
            return {"error": "recall tier disabled (enable [recall].enabled)"}
        fingerprint = req.get("fingerprint", "")
        content = req.get("content", "")
        if not fingerprint or not content:
            return {"error": "Missing 'fingerprint' or 'content'"}
        from toolrecall import recall

        nid = recall.store(
            fingerprint=fingerprint,
            content=content,
            content_type=req.get("content_type", "other"),
            reproducible=bool(req.get("reproducible")),
            summary=req.get("summary", ""),
            ttl=self.cfg.recall_ttl,
        )
        # Accounting: store = a disk-write miss for the recall sink.
        _cache_record("recall", hit=False, tokens_read=max(1, len(content) // 3))
        return {"node_id": nid}

    def _handle_recall_get(self, req: dict) -> dict:
        """Restore a persisted block by node_id (full, sliced, or query-filtered)."""
        # Explicit True check avoids treating an unconfigured MagicMock attribute as enabled.
        if not (self.cfg.recall_enabled or self.cfg.spill_enabled is True):
            return {"error": "recall tier disabled (enable [recall].enabled or [spill].enabled)"}
        node_id_ = req.get("node_id", "")
        if not node_id_:
            return {"error": "Missing 'node_id'"}

        def _opt_int(key: str) -> int | None:
            val = req.get(key)
            if val is None:
                return None
            if isinstance(val, bool):
                raise ValueError(f"Invalid '{key}'")
            return int(val)

        try:
            start_line = _opt_int("start_line")
            end_line = _opt_int("end_line")
        except (TypeError, ValueError):
            return {"error": "Invalid 'start_line' or 'end_line'"}

        raw_query = req.get("query")
        query = str(raw_query) if raw_query is not None and raw_query != "" else None

        from toolrecall import recall

        entry = recall.get(
            node_id_,
            start_line=start_line,
            end_line=end_line,
            query=query,
        )
        if entry is not None:
            # Accounting: a get hit = tokens served from the recall sink
            # (IO avoidance, not guaranteed LLM-context elimination on its own).
            tokens = int(entry.get("tokens") or 0)
            _cache_record("recall", hit=True, io_tokens_saved=tokens, context_tokens=0)
        return {"entry": entry}

    def _handle_spill_output(self, req: dict) -> dict:
        """Spill an oversized tool output to ``recall_cache`` and return a bounded preview."""
        if self.cfg.spill_enabled is not True:
            return {
                "spilled": False,
                "disabled": True,
                "reason": "spill disabled (enable [spill].enabled)",
            }
        content = req.get("content", "")
        tool_name = str(req.get("tool_name") or "terminal")
        agent_id = req.get("agent_id")
        raw_max = req.get("max_bytes")
        if raw_max is not None and not isinstance(raw_max, bool):
            try:
                max_bytes = max(512, int(raw_max))
            except (TypeError, ValueError):
                max_bytes = self.cfg.spill_max_bytes
        else:
            max_bytes = self.cfg.spill_max_bytes

        from toolrecall import spill

        allowed = (
            self.cfg.spill_tools if self.cfg.spill_tools is not None else spill.DEFAULT_SPILL_TOOLS
        )
        cfg_file_dir = self.cfg.spill_file_dir if isinstance(self.cfg.spill_file_dir, str) else None
        res = spill.spill_payload(
            content,
            tool_name=tool_name,
            max_bytes=max_bytes,
            ttl=self.cfg.spill_ttl,
            allowed_tools=allowed,
            exclude_tools=self.cfg.spill_exclude_tools,
            compact_mode=self.cfg.spill_compact is True,
            command=str(req.get("command") or ""),
            file_path=str(req.get("file_path") or ""),
            # Config only: a request-supplied directory let any socket client
            # make the daemon create directories and write files outside
            # mcp.allowed_paths. No caller sent one.
            file_dir=cfg_file_dir,
        )
        if res.get("spilled"):
            _cache_record(
                "spill",
                hit=False,
                tokens_not_sent_measured=int(res["saved_tokens"]),
                path=tool_name,
                agent_id=agent_id,
            )
        return res

    def _handle_recall_stats(self, req: dict) -> dict:
        """Return recall-cache aggregate totals."""
        if not self.cfg.recall_enabled:
            return {"error": "recall tier disabled (enable [recall].enabled)"}
        from toolrecall import recall

        return recall.stats()

    def _handle_docs_search(self, req: dict) -> dict:
        query = req.get("query", "")
        if not query:
            return {"error": "Missing 'query'"}
        source = req.get("source")
        result = _docs_search(query, source=source)
        return {"result": result}

    def _handle_docs_get_page(self, req: dict) -> dict:
        source = req.get("source", "")
        path = req.get("path", "")
        if not source or not path:
            return {"error": "Missing 'source' or 'path'"}
        result = _docs_get_page(path, source)
        return {"result": result}

    def _handle_update_pending_hint(self, req: dict) -> dict:
        """Agent-facing update notice (once per version).

        Backs the bridge's tool-result hint channel: with
        [update] auto_apply = false (the default), the CLI's stdout notice
        never reaches agent-driven users — tool output does. The daemon
        consults the updater state file (latest_seen, refreshed by the CLI
        hook OR the daemon's own periodic refresher) and marks the version
        notified so a long-lived session doesn't repeat it.

        Never runs a network check here — the request path stays offline.
        """
        try:
            from toolrecall import updater

            hint = updater.pending_update_hint()
            if hint:
                updater.mark_update_notified(updater._load_state().get("latest_seen") or "")
            return {"hint": hint}
        except Exception:  # noqa: BLE001 — a notice must never break a tool call
            return {"hint": ""}

    def _handle_failures_search(self, req: dict) -> dict:
        """Search recurring normalized failure signatures in the failure ledger."""
        from toolrecall.failures import search_failures

        return {
            "failures": search_failures(
                query=str(req.get("query", "")),
                tool=str(req.get("tool", "")),
                limit=int(req.get("limit", 10) or 10),
            )
        }

    def _handle_failures_resolve(self, req: dict) -> dict:
        """Record a known resolution on a failure signature hash."""
        from toolrecall.failures import resolve_failure

        sig = str(req.get("signature_hash", ""))
        resolution = str(req.get("resolution", ""))
        if not sig:
            return {"error": "Missing 'signature_hash'"}
        return {"resolved": resolve_failure(sig, resolution)}

    def _handle_egress_event(self, req: dict) -> dict:
        """Record an outbound egress guard detection/block event in cache_stats."""
        rules = req.get("rules") or []
        if isinstance(rules, (list, tuple)):
            rule_path = ",".join(str(r) for r in rules if r)
        else:
            rule_path = str(rules or "")
        path = rule_path or str(req.get("host", "egress"))
        _cache_record("egress_guard", hit=bool(req.get("blocked", False)), path=path)
        record_security_event(
            rule="egress_guard",
            action=("block" if req.get("blocked") else str(req.get("mode") or "warn")),
            agent_id=str(req.get("agent_id") or ""),
            surface="proxy_egress",
            target=path,
        )
        return {"ok": True}
