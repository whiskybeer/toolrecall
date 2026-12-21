"""Daemon RPC handlers for the Context Tracker (``toolrecall.context_tracker``).

Checkpoint lifecycle — ``context_set_checkpoint``, ``context_get_dirty``
(dirty vs clean files since the checkpoint), ``context_get_hint`` (the short
drop hint the MCP bridge appends to tool results), ``context_get_stale``
(files read and later overwritten), ``context_get_stats``, ``context_reset``.
``context_arm`` starts tracking from transport activity, so agents that never
call ``set_checkpoint`` are still measured.

Compaction and attribution — ``context_compacted`` records that a harness
compacted its transcript and builds a handoff manifest
(``context_get_manifest``, metadata only); ``context_get_anchors`` and
``context_attribute_turn`` let the forward proxy attribute a turn's tokens and
cost to the tracked files it carried. User docs: ``docs/CONTEXT_TRACKER.md``.
"""

from typing import TYPE_CHECKING, Any

from toolrecall._db import _is_sensitive_path
from toolrecall.config import load_config
from toolrecall.context_tracker import (
    MAX_HINT_PATHS as _MAX_HINT_PATHS,
    sanitize_path_for_hint as _sanitize_path_for_hint,
)


class ContextHandlersMixin:
    """Context Tracker RPC handlers mixed into ``DaemonServer``."""

    if TYPE_CHECKING:
        cfg: Any
        _context: Any
        _compaction_lock: Any
        _compaction_epoch: int

    def _handle_context_set_checkpoint(self, req: dict) -> dict:
        """Set a checkpoint — mark current state as clean.

        Args in request:
            name (str, optional): human-readable label

        Returns:
            {"checkpoint": int, "name": str, "dirty_before": int}
        """
        name = req.get("name", "")
        return self._context.set_checkpoint(name=name)

    def _handle_context_arm(self, req: dict) -> dict:
        """Arm the context flow from transport activity, not agent etiquette.

        Any transport that can identify an agent session calls this on its
        first request (MCP bridge: first tool call; forward proxy: first chat
        request). ``armed`` is the flag the TUI/healthcheck read to tell
        "agent-driven flow, nothing dropped yet" from "daemon restarted, no
        agent ever drove it"; before this command it could only be set by an
        agent voluntarily calling ``context_set_checkpoint``, which is why the
        live box sat at agent_armed=false for 61 days.

        No banking, no checkpoint counter movement — pure state. See
        ``ContextTracker.arm``.
        """
        source = str(req.get("source") or req.get("agent_id") or "")
        return self._context.arm(source=source)

    def _handle_context_get_dirty(self, req: dict) -> dict:
        """Get dirty and clean files since a checkpoint.

        Args in request:
            checkpoint (int, optional): Checkpoint ID. None = current.

        Returns:
            {dirty: [...], clean: [...], checkpoint: int, ...,
             _agent_hint: str}
        """
        checkpoint = req.get("checkpoint")
        result = self._context.get_dirty(checkpoint=checkpoint)
        result["_agent_hint"] = self._format_context_hint(result)
        return result

    def _handle_context_get_hint(self, req: dict) -> dict:
        """Get a context hint without fetching the full dirty/clean list.

        Returns:
            {hint: str, has_dirty: bool, has_clean: bool}
        """
        result = self._context.get_dirty()
        hint = self._format_context_hint(result)
        return {
            "hint": hint,
            "has_dirty": bool(result.get("dirty")),
            "has_clean": bool(result.get("clean")),
        }

    def _format_context_hint(self, result: dict) -> str:
        """Format a context management hint from dirty/clean data."""
        dirty = [
            safe_p
            for p in result.get("dirty", [])
            if p
            and not _is_sensitive_path(str(p))
            and (safe_p := _sanitize_path_for_hint(str(p))) is not None
        ][:_MAX_HINT_PATHS]
        clean = [
            safe_p
            for p in result.get("clean", [])
            if p
            and not _is_sensitive_path(str(p))
            and (safe_p := _sanitize_path_for_hint(str(p))) is not None
        ][:_MAX_HINT_PATHS]
        if not dirty and not clean:
            return ""
        lines = []
        if clean:
            lines.append("🧹 Drop these clean files from context (re-read from cache if needed):")
            for p in clean:
                lines.append(f"  - {p}")
        if dirty:
            lines.append("📝 Keep dirty files (you edited them):")
            for p in dirty:
                lines.append(f"  - {p}")
        cost_ranking = result.get("cost_ranking")
        if not isinstance(cost_ranking, list) and getattr(self, "_context", None) is not None:
            if hasattr(self._context, "get_cost_ranking"):
                cost_ranking = self._context.get_cost_ranking()
        if isinstance(cost_ranking, list):
            top_clean = [
                e
                for e in cost_ranking
                if e.get("status") == "clean"
                and (
                    float(e.get("billed_cost_usd", 0.0) or 0.0) > 0.0
                    or int(e.get("billed_tokens", 0) or 0) > 0
                )
            ][:3]
            if top_clean:
                cost_lines = []
                for entry in top_clean:
                    safe_p = _sanitize_path_for_hint(str(entry.get("path", "")))
                    if not safe_p:
                        continue
                    cost_val = float(entry.get("billed_cost_usd", 0.0) or 0.0)
                    tok_val = int(entry.get("billed_tokens", 0) or 0)
                    cost_lines.append(f"  - {safe_p} (${cost_val:.4f}, ~{tok_val:,} tok)")
                if cost_lines:
                    lines.append("💰 Top clean context cost attribution:")
                    lines.extend(cost_lines)
        return "\n".join(lines)

    def _handle_context_get_stale(self, req: dict) -> dict:
        """Files read and later overwritten — provably stale in context.

        Provider-agnostic: returns file paths. The caller decides how to
        act on them (Anthropic context editing, harness compaction,
        manual eviction, or nothing at all).

        Returns:
            {stale: [...], paths: [...], total_stale: int,
             est_reclaimable_tokens: int, _agent_hint: str}
        """
        result = self._context.get_stale()
        result["_agent_hint"] = self._format_stale_hint(result)
        return result

    def _format_stale_hint(self, result: dict) -> str:
        """Format an eviction hint from stale-file data.

        Paths are sanitized and capped: this string is injected into an
        agent's context, and filenames are attacker-influenceable.
        """
        entries = result.get("stale", [])
        if not entries:
            return ""
        safe = [(_sanitize_path_for_hint(e["path"]), e) for e in entries]
        safe = [(p, e) for p, e in safe if p]
        if not safe:
            return ""
        tokens = result.get("est_reclaimable_tokens", 0)
        lines = [
            "♻️  These files changed on disk after you read them. "
            "The copies in your context are out of date — "
            f"evict or re-read them (~{tokens:,} tokens):"
        ]
        for path, e in safe[:_MAX_HINT_PATHS]:
            lines.append(f"  - {path} (~{e['est_tokens']:,} tok)")
        if len(safe) > _MAX_HINT_PATHS:
            lines.append(f"  ... and {len(safe) - _MAX_HINT_PATHS} more")
        return "\n".join(lines)

    def _handle_context_get_stats(self, req: dict) -> dict:
        """Full status of the context tracker.

        Returns:
            {dirty: [...], clean: [...], checkpoint: int, total_read: int, ...}
        """
        return self._context.get_stats()

    def _handle_context_reset(self, req: dict) -> dict:
        """Clear all checkpoints and dirty state.

        Returns:
            {reset: True, checkpoint: 0}
        """
        return self._context.reset()

    def _handle_context_compacted(self, req: dict) -> dict:
        """Record that a harness compacted its transcript (see __init__).

        Bumps the epoch; every bridge that reads it afterwards drops its
        session-scoped stub/diff state and re-sends full content once. Called
        by a harness PreCompact hook (`toolrecall context compacted`) or by
        the MCP tool `context_compacted`. Idempotent per call: N compactions
        are N new epochs, which is exactly what the bridges want.

        Returns:
            {compacted: True, compaction_epoch: N}
        """
        with self._compaction_lock:
            self._compaction_epoch += 1
            epoch = self._compaction_epoch
        manifest_info: dict = {}
        ctx = getattr(self, "_context", None)
        if ctx is not None and hasattr(ctx, "on_compacted"):
            cfg = getattr(self, "cfg", None) or load_config()
            try:
                window = int(cfg.get("tracker", "post_compaction_window", default=10))
            except (TypeError, ValueError):
                window = 10
            manifest_info = ctx.on_compacted(window_reads=window)
        return {
            "compacted": True,
            "compaction_epoch": epoch,
            "compaction_count": manifest_info.get("compaction_count", epoch),
            "manifest_files": manifest_info.get("total_files", 0),
        }

    def _handle_context_get_manifest(self, req: dict) -> dict:
        """Return the last compaction handoff manifest (metadata only, no content)."""
        ctx = getattr(self, "_context", None)
        if ctx is None or not hasattr(ctx, "get_manifest"):
            return {"compaction_count": 0, "manifest": [], "total_files": 0, "total_tokens": 0}
        return ctx.get_manifest()

    def _handle_context_get_anchors(self, req: dict) -> dict:
        """Return midpoint wire anchors for active non-sensitive read-set paths."""
        ctx = getattr(self, "_context", None)
        if ctx is None or not hasattr(ctx, "get_active_anchors"):
            return {"anchors": {}}
        return {"anchors": ctx.get_active_anchors()}

    def _handle_context_attribute_turn(self, req: dict) -> dict:
        """Attribute a proxy LLM turn's tokens/cost to wire-verified context files."""
        ctx = getattr(self, "_context", None)
        if ctx is None or not hasattr(ctx, "attribute_turn"):
            return {
                "matched_files": 0,
                "paths": [],
                "attributed_tokens": 0,
                "attributed_cost_usd": 0.0,
            }
        return ctx.attribute_turn(
            body_text=req.get("body_text", ""),
            prompt_tokens=int(req.get("prompt_tokens", 0) or 0),
            cache_read_tokens=int(req.get("cache_read_tokens", 0) or 0),
            cost_usd=float(req.get("cost_usd", 0.0) or 0.0),
            matched_paths=req.get("matched_paths"),
        )
