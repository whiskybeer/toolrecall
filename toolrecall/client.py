"""ToolRecall Client — daemon-first with fallback to direct operations.

Architecture:
  cached_read() → daemon (UDS) → if daemon unavailable → direct SQLite

This module is the primary interface for agents and tools.
Each cached_* function tries the daemon first, then falls back to
local execution when the daemon is not running.
"""

import atexit
import os
from typing import Any

from toolrecall.transport import TransportClient, DEFAULT_PATH

# Lazy fallback imports — imported only when daemon is unavailable.
# This avoids opening a second SQLite connection that conflicts with
# the running daemon's database lock.
_direct_cache = None
_direct_docs = None


def _abs_path(path: str) -> str:
    """Resolve a caller-supplied path against THIS process's working directory.

    The daemon cannot do this for us — it opens paths against its OWN cwd, so a
    relative path was resolved to whatever the daemon happened to have and every
    caller using the same relative name shared one cache entry (reading
    NOTES.md in project B returned project A's content). Resolving here, in the
    caller's own process, is the only place the caller's cwd is known; the
    daemon rejects anything that is still relative rather than guess.
    """
    return os.path.abspath(os.path.expanduser(path))


def _get_direct_cache():
    """Lazy import toolrecall.cache for daemon-fallback operations."""
    global _direct_cache
    if _direct_cache is None:
        from toolrecall import cache as _direct_cache
    return _direct_cache


def _get_direct_docs():
    """Lazy import toolrecall.docs for daemon-fallback operations."""
    global _direct_docs
    if _direct_docs is None:
        from toolrecall import docs as _direct_docs
    return _direct_docs


# ─── Agent Identity Resolution ──────────────────────────────────


def _resolve_agent_id(agent_id: str | None = None) -> str | None:
    """Resolve agent identity: explicit param > TOOLRECALL_AGENT_ID env var.

    Returns None when neither is set (no per-agent tracking, backward compat).
    """
    if agent_id:
        return agent_id
    return os.environ.get("TOOLRECALL_AGENT_ID") or os.environ.get("TOOLRECALL_AGENT")


def _add_agent_id(payload: dict, agent_id: str | None = None) -> dict:
    """Add agent_id to a payload dict if resolved, no-op otherwise."""
    aid = _resolve_agent_id(agent_id)
    if aid:
        payload["agent_id"] = aid
    return payload


# ─── Shared Connection ───────────────────────────────────────

_client: TransportClient | None = None  # Shared transport connection

# Pre-bind DEFAULT_PATH as module attribute so _patch_transport in
# tests can overwrite it by setting client.DEFAULT_PATH.
DEFAULT_PATH = _DEFAULT_PATH = DEFAULT_PATH


def _get_client() -> TransportClient:
    """Get or create shared transport connection."""
    global _client, _DEFAULT_PATH
    if _client is None:
        _client = TransportClient(_DEFAULT_PATH)
    return _client


# Transport errors that mean "daemon can't serve this — use the fallback".
# daemon_unavailable = down; daemon_timeout = alive but busy (honesty fix
# 2026-09-06). A busy daemon should ALSO trigger the direct-read fallback:
# the caller is better served by a fresh disk read than by an error.
DAEMON_DOWN_ERRORS = ("daemon_unavailable", "daemon_timeout")


def _is_daemon_down(resp: dict) -> bool:
    return resp.get("error") in DAEMON_DOWN_ERRORS


def _check_daemon() -> bool:
    """Quick ping to check if daemon is reachable.

    Uses a dedicated TransportClient to avoid polluting the shared
    connection with health-check messages.
    """
    try:
        tc = TransportClient(_DEFAULT_PATH)
        resp = tc.send({"cmd": "ping"})
        return resp.get("pong", False)
    except Exception:
        return False


def _probe_socket_alive(socket_path: str) -> bool:
    """True if a live daemon answers on ``socket_path`` right now.

    Used by run_daemon() before rebinding: a socket file on disk can be a
    live listener (another daemon copy) or a stale leftover from a crash.
    Only an actual successful ping counts as alive — a stale file or a
    connect-refused/ECONNREFUSED path is safe to rebind. Deliberately
    creates its own TransportClient so it never touches shared state.
    """
    try:
        tc = TransportClient(socket_path)
        resp = tc.send({"cmd": "ping"})
        return resp.get("pong", False)
    except Exception:
        return False


# ─── Core API ─────────────────────────────────────────────────


def send_cmd(payload: dict) -> dict:
    """Send one raw daemon command. Never raises.

    Used by the shim's batched local-hit counter flush: accounting must never
    be able to fail the caller's read, and a daemon that predates the command
    answers with an error the caller simply drops.
    """
    try:
        return _get_client().send(payload)
    except Exception as exc:
        return {"error": str(exc)}


def mcp_call(
    server: str,
    tool: str,
    arguments: dict | None = None,
    bypass_cache: bool = False,
    agent_id: str | None = None,
) -> dict:
    """Call a tool on a multiplexed MCP server via the daemon.

    Requires the ToolRecall daemon to be running with MCP Multiplexer enabled.
    Returns the tool call result (cached or fresh).

    Args:
        server: MCP server name (e.g. "github", "time", "fetch")
        tool: Tool name on that server
        arguments: Tool arguments dict
        bypass_cache: If True, skip cache and force a fresh call
        agent_id: Optional agent identity for per-agent stats tracking
    """
    client = _get_client()
    payload: dict[str, Any] = {
        "cmd": "mcp_call",
        "server": server,
        "tool": tool,
        "arguments": arguments or {},
    }
    _add_agent_id(payload, agent_id)
    if bypass_cache:
        payload["ttl"] = 0

    resp = client.send(payload)
    if "error" in resp and resp["error"] == "MCP multiplexer is disabled.":
        return {"error": "MCP multiplexer is not enabled in ToolRecall config."}
    return resp


def mcp_list_servers() -> dict:
    """List available multiplexed MCP servers and their tools.

    Returns dict with "result" containing a list of server info dicts.
    Each server info includes name, running status, and tool names.
    """
    client = _get_client()
    payload = {"cmd": "mcp_list_servers"}
    resp = client.send(payload)
    return resp


def _fallback_path_denied(path: str) -> dict | None:
    """Error dict when the daemon-less fallback may not touch *path*, else None.

    Applies the SecurityGate's rule: ONLY paths under ``mcp.allowed_paths`` are
    readable, and an empty list means nothing is (default-deny). The old
    fallback skipped the check when the list was empty, i.e. it failed OPEN
    exactly where the daemon fails closed.
    """
    from toolrecall.config import load_config
    from toolrecall.path_utils import check_path_allowed

    cfg = load_config()
    if not check_path_allowed(
        path,
        cfg.mcp_allowed_paths,
        getattr(cfg, "mcp_allow_symlink_escapes", False),
    ):
        return {"error": "Path not allowed: access denied (daemon unavailable)"}
    return None


def cached_read(
    path: str,
    source: str = "agent_tool",
    agent_id: str | None = None,
    timeout: float | None = None,
) -> dict:
    """Read file via daemon (UDS) or direct SQLite.

    Daemon-first: sends path to the running daemon over Unix Domain Socket.
    Fallback respects allowed_paths by loading the config and checking
    against the same SecurityGate rules the daemon would apply.

    Args:
        path: File path to read.
        source: "agent_tool" for agent-initiated reads, "shim" for
                infrastructure/interception reads. Controls whether
                tokens count toward tokens_saved_to_llm.
        agent_id: Optional agent identity for per-agent stats tracking.
        timeout: Socket budget in seconds. ``None`` keeps the 5 s admin
                default; the shim passes its own short read-path budget
                because this call runs inside the caller's ``open()``.
                A daemon timeout tags the returned dict with
                ``_daemon_timeout`` so the caller can trip its breaker.
    """
    path = _abs_path(path)
    client = _get_client()
    payload = {"cmd": "cached_read", "path": path, "source": source}
    _add_agent_id(payload, agent_id)
    resp = client.send(payload, timeout=timeout) if timeout is not None else client.send(payload)
    if not _is_daemon_down(resp):
        return resp  # Success or real error from Daemon
    timed_out = resp.get("error") == "daemon_timeout"
    # Fallback: check allowed_paths ourselves, then read directly
    denied = _fallback_path_denied(path)
    if denied:
        # The daemon still timed out even though this path may not be read
        # here. Dropping the marker made the shim's read budget and circuit
        # breaker blind for every non-allowlisted path: each such read paid
        # the full socket budget and the breaker never opened.
        if timed_out:
            denied = dict(denied, _daemon_timeout=True)
        return denied
    direct = _get_direct_cache().cached_read(path, source=source, agent_id=agent_id)
    if timed_out and isinstance(direct, dict):
        direct = dict(direct)
        direct["_daemon_timeout"] = True
    return direct


def cached_shell_exec(command: str, agent_id: str | None = None) -> dict:
    """Execute a wrapped shell command, stripping infrastructure, caching the inner command.

    Agent-agnostic: detects common shell wrappers (source, cd, eval, printf markers, exit)
    from any agent (Hermes, Codex, Claude Code, etc.), strips them, and routes the real
    command through cached_terminal with allowlist security.

    Falls back to direct cached_terminal when daemon is unavailable.

    Args:
        command: Shell command string (may include agent wrapper noise).
        agent_id: Optional agent identity for per-agent stats tracking.
    """
    client = _get_client()
    payload = {"cmd": "cached_shell_exec", "command": command, "cwd": os.getcwd()}
    _add_agent_id(payload, agent_id)
    resp = client.send(payload)
    if not _is_daemon_down(resp):
        return resp
    # SECURITY: fail-closed on daemon unavailable — terminal/shell_exec is a
    # gated operation that requires the daemon's SecurityGate.
    return {
        "error": "daemon_unavailable: cached_shell_exec requires the daemon. Restart with 'toolrecall daemon'."
    }


def cached_terminal(command: str, ttl: int | None = None, agent_id: str | None = None) -> dict:
    """Run command via daemon or direct SQLite.

    Sends command to daemon for execution caching with optional TTL.
    Falls back to local execution with same TTL logic when daemon is down.

    Args:
        command: Terminal command to execute/cache.
        ttl: Cache TTL in seconds. 0 = bypass cache.
        agent_id: Optional agent identity for per-agent stats tracking.
    """
    client = _get_client()
    payload: dict[str, Any] = {
        "cmd": "cached_terminal",
        "command": command,
        "cwd": os.getcwd(),
    }
    _add_agent_id(payload, agent_id)
    if ttl is not None:
        payload["ttl"] = ttl
    resp = client.send(payload)
    if not _is_daemon_down(resp):
        return resp
    # SECURITY: fail-closed on daemon unavailable — terminal is a gated
    # operation that requires the daemon's SecurityGate. Without the
    # daemon, we cannot enforce allow_terminal or allowed_terminal_commands.
    # The user must restart the daemon to use this feature.
    return {
        "error": "daemon_unavailable: cached_terminal requires the daemon. Restart with 'toolrecall daemon'."
    }


def cached_skill(name: str, agent_id: str | None = None) -> dict:
    """View skill via daemon or direct SQLite.

    Loads skill content through the daemon's file cache.
    Falls back to direct SQLite lookup when daemon is unavailable.

    Args:
        name: Skill name.
        agent_id: Optional agent identity for per-agent stats tracking.
    """
    client = _get_client()
    payload = {"cmd": "cached_skill", "name": name}
    _add_agent_id(payload, agent_id)
    resp = client.send(payload)
    if not _is_daemon_down(resp):
        return resp
    return _get_direct_cache().cached_skill(name, agent_id=agent_id)


def cached_write(path: str, content: str, agent_id: str | None = None) -> dict:
    """Write file via daemon or fail closed.

    Uses daemon's diff-check to skip writes when file content is unchanged.
    When daemon is unavailable, returns an error (fail-closed) — the daemon
    is the single source of truth for the path allowlist.

    Args:
        path: File path to write.
        content: Content to write.
        agent_id: Optional agent identity for per-agent stats tracking.
    """
    path = _abs_path(path)
    client = _get_client()
    payload = {"cmd": "cached_write", "path": path, "content": content}
    _add_agent_id(payload, agent_id)
    resp = client.send(payload)
    if not _is_daemon_down(resp):
        return resp
    # SECURITY: fail-closed on daemon unavailable — write is a gated
    # operation that requires the daemon's SecurityGate. Without the
    # daemon, we cannot enforce the path allowlist.
    # The user must restart the daemon to use this feature.
    return {
        "error": "daemon_unavailable: cached_write requires the daemon. Restart with 'toolrecall daemon'."
    }


def cached_patch(path: str, old_string: str, new_string: str, agent_id: str | None = None) -> dict:
    """Apply patch via daemon or fail closed.

    Uses daemon's diff engine for idempotent patching.
    When daemon is unavailable, returns an error (fail-closed) — the daemon
    is the single source of truth for the path allowlist.

    Args:
        path: File path to patch.
        old_string: String to find.
        new_string: String to replace with.
        agent_id: Optional agent identity for per-agent stats tracking.
    """
    path = _abs_path(path)
    client = _get_client()
    payload = {
        "cmd": "cached_patch",
        "path": path,
        "old_string": old_string,
        "new_string": new_string,
    }
    _add_agent_id(payload, agent_id)
    resp = client.send(payload)
    if not _is_daemon_down(resp):
        return resp
    # SECURITY: fail-closed on daemon unavailable — patch is a gated
    # operation that requires the daemon's SecurityGate. Without the
    # daemon, we cannot enforce the path allowlist.
    # The user must restart the daemon to use this feature.
    return {
        "error": "daemon_unavailable: cached_patch requires the daemon. Restart with 'toolrecall daemon'."
    }


def docs_search(query: str, source: str | None = None) -> str:
    """Search knowledge base via daemon or direct SQLite.

    Daemon-first search over indexed docs.
    Falls back to direct SQLite when daemon is not running.
    """
    client = _get_client()
    payload = {"cmd": "docs_search", "query": query}
    if source:
        payload["source"] = source
    resp = client.send(payload)
    if not _is_daemon_down(resp):
        return resp.get("result", str(resp))
    return _get_direct_docs().docs_search(query, source=source)


def docs_get_page(path: str, source: str = "") -> str:
    """Get indexed page via daemon or direct SQLite.

    Retrieves a specific page from the daemon's docs index.
    Falls back to direct SQLite when daemon is unavailable.
    """
    client = _get_client()
    resp = client.send({"cmd": "docs_get_page", "source": source, "path": path})
    if not _is_daemon_down(resp):
        return resp.get("result", str(resp))
    return _get_direct_docs().docs_get_page(path, source)


def cache_status() -> str:
    """Get cache stats via daemon or direct SQLite.

    Daemon-first: returns structured cache stats from the running daemon.
    Falls back to building a local status report when daemon is unavailable.
    """
    client = _get_client()
    resp = client.send({"cmd": "cache_status"})
    if not _is_daemon_down(resp):
        return resp.get("result", str(resp))
    stats = _get_direct_cache().get_stats()
    lines = ["ToolRecall Cache Status", "=" * 40]
    for k, v in stats.items():
        if isinstance(v, dict):
            lines.append(f"\n{k}:")
            for sk, sv in v.items():
                lines.append(f"  {sk}: {sv}")
        else:
            lines.append(f"{k}: {v}")
    return "\n".join(lines)


def cache_invalidate(scope: str = "agent") -> str:
    """Invalidate cache via daemon or direct SQLite.

    Daemon-first: sends invalidation command to the running daemon.
    Falls back to direct SQLite invalidation when daemon is unavailable.

    scope="agent" (default) clears the agent caches only — api_cache
    (billed LLM responses) is deliberately untouched. scope="api" is the
    explicit opt-in that also wipes api_cache and reports its row count.
    """
    client = _get_client()
    resp = client.send({"cmd": "cache_invalidate", "scope": scope})
    if not _is_daemon_down(resp):
        return resp.get("result", "Cache invalidated via daemon")
    _get_direct_cache().invalidate_all()
    if scope == "api":
        rows = _get_direct_cache().invalidate_api_cache()
        return f"Cache invalidated (direct, scope=api): {rows} api_cache entries"
    return "Cache invalidated (direct, agent caches — api_cache untouched)"


def forget_run(target: str) -> dict:
    """Evict cached API responses and scenario entries for a run or trace path.

    Daemon-first: sends cached_api_forget command to running daemon.
    Falls back to direct SQLite eviction when daemon is unavailable.
    """
    client = _get_client()
    resp = client.send({"cmd": "cached_api_forget", "run": target})
    if not _is_daemon_down(resp) and isinstance(resp, dict) and "forgotten" in resp:
        return resp
    return _get_direct_cache().forget_run(target)


def refresh_file(path: str) -> dict:
    """Invalidate and re-read a single file via Daemon or direct SQLite.

    Always returns a fresh result (cached: False).
    Respects the path allowlist when going through the daemon.
    """
    path = _abs_path(path)
    client = _get_client()
    resp = client.send({"cmd": "cache_refresh_file", "path": path})
    if not _is_daemon_down(resp):
        return resp
    denied = _fallback_path_denied(path)
    if denied:
        return denied
    return _get_direct_cache().refresh_file(path)


def work_store(key: str, metrics: dict, eval_time: float = 0.0, ttl: float = 0.0) -> dict:
    """Record one PAID evaluation of a work unit (identity: ``keys.work_key``).

    Daemon-first; falls back to a direct SQLite write so a memo can still be
    recorded while the daemon is restarting. Returns ``{"stored": bool, ...}`` —
    False means the unit was already known (its result is never overwritten).
    """
    client = _get_client()
    resp = client.send(
        {
            "cmd": "work_store",
            "key": key,
            "metrics": metrics,
            "eval_time": eval_time,
            "ttl": ttl,
        }
    )
    if not _is_daemon_down(resp):
        return resp.get("result", resp)
    stored = _get_direct_cache().work_store(key, metrics, eval_time=eval_time, ttl=ttl)
    return {"stored": stored, "key": key}


def work_lookup(key: str) -> dict | None:
    """Recall a work unit's recorded result, or None when the unit is unknown.

    Returns ``{"metrics", "eval_time", "attempts", "age_s"}`` on a hit — the
    caller decides whether to reuse it or pay again (see the reuse policy).
    """
    client = _get_client()
    resp = client.send({"cmd": "work_lookup", "key": key})
    if not _is_daemon_down(resp):
        return resp.get("result")
    return _get_direct_cache().work_lookup(key)


# ─── Connection Check ─────────────────────────────────────


def daemon_running() -> bool:
    """Check if the ToolRecall daemon is currently running."""
    return _check_daemon()


# ─── Set transport path (for testing / custom setups) ──────


def set_socket_path(path: str):
    """Override the default transport path (UDS file or tcp://host:port).

    Updates the transport module's DEFAULT_PATH and forces a reconnect
    on the next cached_* call.
    """
    global _client, _DEFAULT_PATH, DEFAULT_PATH
    import toolrecall.transport as _tp

    _tp.DEFAULT_PATH = path
    # Also update the local reference imported at top of client.py
    _reimport_default_path()
    DEFAULT_PATH = _DEFAULT_PATH
    _client = None  # Force reconnect


def _reimport_default_path():
    """Re-read DEFAULT_PATH from transport module into this module's namespace.

    Used by set_socket_path() to ensure _get_client() uses the updated path.
    """
    import toolrecall.transport

    global _DEFAULT_PATH
    _DEFAULT_PATH = toolrecall.transport.DEFAULT_PATH


# ─── Context Tracker API ────────────────────────────────


def context_set_checkpoint(name: str = "") -> dict:
    """Set a checkpoint — mark current state as clean.

    The agent calls this after reading all necessary files for a task phase.
    Everything read before this point is "clean" and safe to drop.
    Files written/patched after this point will be tracked as "dirty".

    Args:
        name: Optional human-readable label for the checkpoint.

    Returns:
        {"checkpoint": int, "name": str, "dirty_before": int}
    """
    client = _get_client()
    payload = {"cmd": "context_set_checkpoint", "name": name}
    resp = client.send(payload)
    return resp


def context_get_dirty(checkpoint: int | None = None) -> dict:
    """Get dirty and clean files since a checkpoint.

    Dirty = files that were written/patched since the checkpoint.
    Clean = files that were read but NOT written since the checkpoint.
    The agent should KEEP dirty files and may DROP clean ones.

    Args:
        checkpoint: Checkpoint ID to diff against. None = use current.

    Returns:
        {
            "dirty": ["/abs/path", ...],
            "clean": ["/abs/path", ...],
            "checkpoint": int,
            "total_dirty": int,
            "total_clean": int,
        }
    """
    client = _get_client()
    payload: dict[str, Any] = {"cmd": "context_get_dirty"}
    if checkpoint is not None:
        payload["checkpoint"] = checkpoint
    resp = client.send(payload)
    return resp


def context_get_stale() -> dict:
    """Files read and later overwritten — provably stale in context.

    The content of these files as it sits in the agent's conversation
    history no longer matches disk. Unlike context_get_dirty()'s
    "clean" list (an optimisation — that content is still correct),
    evicting these is a correctness fix.

    Provider-agnostic: returns paths. Feed them to Anthropic's
    context editing, your harness's compaction step, or your own
    eviction logic.

    Returns:
        {
            "stale": [{"path", "read_seq", "write_seq",
                       "size", "est_tokens", "mtime"}, ...],
            "paths": ["/abs/path", ...],
            "total_stale": int,
            "est_reclaimable_tokens": int,
            "checkpoint": int,
            "seq": int,
        }
    """
    client = _get_client()
    payload = {"cmd": "context_get_stale"}
    resp = client.send(payload)
    return resp


def context_get_stats() -> dict:
    """Full status of the context tracker.

    Returns:
        {
            "dirty": [...],
            "clean": [...],
            "checkpoint": int,
            "total_dirty": int,
            "total_clean": int,
            "total_read": int,
        }
    """
    client = _get_client()
    payload = {"cmd": "context_get_stats"}
    resp = client.send(payload)
    return resp


def context_reset() -> dict:
    """Clear all checkpoints and dirty state.

    After reset, the tracker behaves as if freshly initialized.
    Call context_set_checkpoint() again before starting work.

    Returns:
        {"reset": True, "checkpoint": 0}
    """
    client = _get_client()
    payload = {"cmd": "context_reset"}
    resp = client.send(payload)
    return resp


def context_compacted() -> dict:
    """Report that the harness compacted its transcript.

    Bumps the daemon's compaction epoch, which every MCP bridge picks up on
    its next tool response: content this session believed the agent still
    holds (stubs/diffs) is dropped, so the next read re-sends the whole file
    instead of referencing a tool result the compaction removed. Wire this
    into a harness compaction hook (e.g. Hermes/Claude Code PreCompact).

    Returns:
        {"compacted": True, "compaction_epoch": N}
    """
    client = _get_client()
    payload = {"cmd": "context_compacted"}
    resp = client.send(payload)
    return resp


def context_get_manifest() -> dict:
    """Return the most recent compaction handoff manifest (metadata only)."""
    client = _get_client()
    return client.send({"cmd": "context_get_manifest"})


def context_get_anchors() -> dict:
    """Return midpoint wire anchors for active non-sensitive read-set paths."""
    client = _get_client()
    return client.send({"cmd": "context_get_anchors"})


def context_attribute_turn(
    body_text: str | bytes = "",
    prompt_tokens: int = 0,
    cache_read_tokens: int = 0,
    cost_usd: float = 0.0,
    matched_paths: list[str] | None = None,
) -> dict:
    """Attribute billed turn tokens/cost to wire-verified context files."""
    client = _get_client()
    payload: dict[str, Any] = {
        "cmd": "context_attribute_turn",
        "body_text": body_text.decode("utf-8", errors="replace")
        if isinstance(body_text, bytes)
        else body_text,
        "prompt_tokens": int(prompt_tokens),
        "cache_read_tokens": int(cache_read_tokens),
        "cost_usd": float(cost_usd),
    }
    if matched_paths is not None:
        payload["matched_paths"] = matched_paths
    return client.send(payload)


def failures_search(query: str, tool: str = "", limit: int = 10) -> dict:
    """Search recurring failure signatures in the failure ledger."""
    client = _get_client()
    return client.send({"cmd": "failures_search", "query": query, "tool": tool, "limit": limit})


def failures_resolve(signature_hash: str, resolution: str) -> dict:
    """Record a resolution on a failure signature hash."""
    client = _get_client()
    return client.send(
        {"cmd": "failures_resolve", "signature_hash": signature_hash, "resolution": resolution}
    )


def recall_store(
    *,
    fingerprint: str,
    content: str,
    content_type: str = "other",
    reproducible: bool = False,
    summary: str = "",
) -> dict:
    """Persist a block out-of-band; return the node_id pointer to keep in context.

    Client for the daemon's ``recall_store`` command. Use for non-reproducible
    content (web / API / ephemeral output) that cannot be re-fetched identically.
    """
    client = _get_client()
    payload = {
        "cmd": "recall_store",
        "fingerprint": fingerprint,
        "content": content,
        "content_type": content_type,
        "reproducible": reproducible,
        "summary": summary,
    }
    return client.send(payload)


def recall_get(
    node_id: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    query: str | None = None,
) -> dict:
    """Restore a persisted block by node_id (verbatim, sliced, or query-filtered)."""
    client = _get_client()
    payload: dict = {"cmd": "recall_get", "node_id": node_id}
    if start_line is not None:
        payload["start_line"] = start_line
    if end_line is not None:
        payload["end_line"] = end_line
    if query is not None:
        payload["query"] = query
    return client.send(payload)


def spill_output(
    content: str,
    *,
    tool_name: str = "terminal",
    max_bytes: int | None = None,
    agent_id: str | None = None,
) -> dict:
    """Persist an oversized tool output in the daemon and return a bounded preview."""
    client = _get_client()
    payload: dict = {
        "cmd": "spill_output",
        "content": content,
        "tool_name": tool_name,
    }
    if max_bytes is not None:
        payload["max_bytes"] = max_bytes
    _add_agent_id(payload, agent_id)
    return client.send(payload)


def recall_stats() -> dict:
    """Return recall-cache aggregate totals (entries + persisted tokens)."""
    client = _get_client()
    payload = {"cmd": "recall_stats"}
    return client.send(payload)


# Direct fallbacks are lazy-imported via _get_direct_cache() / _get_direct_docs().
# This avoids opening a second SQLite connection when the daemon is already running.
# The cache module (and its DB connection) is only loaded when the daemon is
# unreachable and we need to operate directly on the database.


# ─── Auto-Cleanup ──────────────────────────────────


def _cleanup():
    """Close shared transport connection on exit."""
    global _client
    if _client is not None:
        try:
            _client.close()
        except Exception:
            pass
        _client = None


atexit.register(_cleanup)
