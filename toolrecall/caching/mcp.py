"""MCP tool-result caching — keys, freshness and validation.

- **Key** — ``_mcp_request_key``: server, tool and RFC 8785 (JCS) canonical
  arguments, so argument order, whitespace and number spelling cannot split
  the cache. The one place keys are derived.
- **What is cacheable** — ``mcp_tool_is_cacheable``: the server's
  ``readOnlyHint`` / ``destructiveHint`` annotations decide when present;
  otherwise a write verb in the tool name makes it uncacheable. A mutating
  tool with neither an annotation nor a write verb is still cached (known
  residual risk).
- **Storage** — ``cached_mcp_check`` / ``cached_mcp_store`` / ``cached_mcp``
  (check → fetch → store), TTL from ``[mcp_multiplex].default_ttl`` or per
  server.
- **Validation** — rows can carry an HTTP ``ETag``. ``revalidate_mcp_entry``
  asks the origin with ``If-None-Match`` when a row expires and
  ``refresh_mcp_etag`` extends it on ``304``. ``cached_mcp_serve`` (the shared
  tier) serves only rows that carry a validator; with
  ``[mcp].require_validator`` every row without one counts as a miss, because
  TTL-only freshness returned wrong answers on mutating sources.
- **Repair** — ``_heal_poisoned_mcp_row`` deletes a row that stored an error
  instead of an answer; ``invalidate_mcp_url`` / ``invalidate_mcp_server``
  drop rows explicitly.

Policy and measurements: ``docs/MCP_CACHE_POLICY.md``.
"""

import logging
import re
import sqlite3
import time
import warnings
from typing import Callable

from toolrecall.engine.db import _hash
from toolrecall.engine import db as _engine_db
from toolrecall.engine.pipeline import classify_and_touch_row, resolve_adaptive_ttl
from toolrecall.telemetry.stats import (
    _estimate_tokens,
    _record,
    _record_tokens_read_from_disk,
)

log = logging.getLogger("toolrecall.cache")

# ─── MCP CACHE (SQLite, TTL-based) ─────────────────────────

MCP_DEFAULT_TTL = _engine_db.config.get("mcp", "default_ttl", default=60)


def _mcp_request_key(server: str, tool: str, arguments: dict | None, scope: str = "local") -> str:
    """Canonical MCP cache key derivation — the ONE place that knows how.

    Honors ``[norm] enabled`` (semantic normalization) exactly as the
    transparent cache does. cached_mcp_check and get_mcp_etag both route
    through this so etag validation addresses the same row the check
    reads — never re-derive this formula at a call site.

    ``scope`` selects the namespace. ``"local"`` (default) is the
    historical key space and must stay byte-identical to previous
    releases — existing rows keep hitting. Any other value (e.g.
    ``"shared"``) prefixes the preimage, so a locally cached row and a
    shared row of the SAME server/tool/args can never collide: a shared
    row can never be served as if it were a private one, and vice versa.
    """
    import json as _json

    if _engine_db.config.get("norm", "enabled", default=False) and arguments:
        from toolrecall.normalizer import normalize_tool_args

        args_json = normalize_tool_args(arguments)
    else:
        args_json = _json.dumps(arguments, sort_keys=True) if arguments else "{}"
    preimage = f"{server}://{tool}?{args_json}"
    if scope and scope != "local":
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", scope):
            raise ValueError(f"invalid mcp cache scope: {scope!r}")
        preimage = f"{scope}:{preimage}"
    return _hash(preimage)


def _require_validator() -> bool:
    """True when un-validatable MCP rows must not be served (default: False).

    Implements the Phase C policy finding: a cache row with no validator can
    never be revalidated, so serving it is a guess about freshness. Measured
    on a mutating origin (240 shared requests, 3 agents): clock-based serving
    delivered ~29% wrong results; validate-before-serve delivered 0%.
    """
    return bool(_engine_db.config.get("mcp", "require_validator", default=False))


# Verb tokens that mark a tool as having side effects. Matched against the tool
# name split on non-alphanumerics and camelCase boundaries, so "create_issue",
# "createIssue" and "issues.create" all classify as writes.
_MCP_WRITE_VERBS = frozenset(
    {
        "add",
        "append",
        "approve",
        "archive",
        "assign",
        "cancel",
        "close",
        "comment",
        "commit",
        "create",
        "delete",
        "deploy",
        "disable",
        "dismiss",
        "edit",
        "enable",
        "exec",
        "execute",
        "fork",
        "insert",
        "invite",
        "kill",
        "label",
        "lock",
        "merge",
        "move",
        "navigate",
        "patch",
        "post",
        "publish",
        "push",
        "put",
        "rename",
        "reopen",
        "remove",
        "replace",
        "reset",
        "restart",
        "revert",
        "run",
        "send",
        "set",
        "start",
        "stop",
        "submit",
        "sync",
        "trigger",
        "unlock",
        "update",
        "upload",
        "upsert",
        "write",
    }
)

# A leading read verb settles it: "get_commit", "list_labels" and
# "read_query" contain write-looking nouns but only read.
_MCP_READ_VERBS = frozenset(
    {
        "get",
        "list",
        "search",
        "read",
        "find",
        "fetch",
        "query",
        "describe",
        "show",
        "view",
        "lookup",
        "count",
        "resolve",
        "convert",
        "diff",
        "inspect",
    }
)


def mcp_tool_is_cacheable(tool: str, annotations: dict | None = None) -> bool:
    """True when an MCP tool's result may be served from cache.

    Caching a side-effecting tool is a correctness bug, not a missed saving:
    a repeated ``create_issue`` inside the TTL would return the stored reply
    and never reach the server. The server's own annotations win when present
    (``readOnlyHint`` decides either way; ``destructiveHint`` blocks caching);
    otherwise a leading read verb marks the tool cacheable and any write verb
    in the name marks it uncacheable. Names with neither stay cacheable —
    the pre-existing behaviour, which preserves caching for servers whose
    tools are read-only but named opaquely (e.g. ``docs_search``).

    Residual risk (documented, not hidden): a mutating tool whose name carries
    no write verb AND which the server does not annotate is still classified
    cacheable. A write served from cache is possible in that case, which is
    why the daemon also invalidates a server's cached reads whenever a
    non-cacheable tool is called (see DaemonServer._handle_mcp_call).
    """
    if annotations:
        hint = annotations.get("readOnlyHint")
        if hint is not None:
            return bool(hint)
        if annotations.get("destructiveHint"):
            return False
    import re as _re

    words = _re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", tool or "").lower()
    tokens = [t for t in _re.split(r"[^a-z0-9]+", words) if t]
    if tokens and tokens[0] in _MCP_READ_VERBS:
        return True
    return not (set(tokens) & _MCP_WRITE_VERBS)


def cached_mcp_serve(
    server: str | None = None,
    tool: str | None = None,
    arguments: dict | None = None,
    scope: str = "shared",
    key: str | None = None,
) -> dict:
    """Read-only shared-tier lookup — serves ONLY validator-bearing rows.

    Never writes. Returns ``{"served": True, data, etag, key, age_s}`` when a
    shared row exists AND carries a validator; otherwise
    ``{"served": False, "reason": "miss" | "unvalidated", "key"}``.

    Address the row either by ``key`` (exact row key, e.g. rows written
    through the generic IPC key-value facade) or by ``server``/``tool``/
    ``arguments`` (derived with ``scope``).

    Rationale (Phase C, 2026-09-20): a caller that receives a row without an
    ETag cannot check it against the origin, so the only remaining freshness
    policy is the clock — which delivered ~29% wrong results on a mutating
    origin, including success<->error inversions. Refusing loudly keeps the
    unsafe path unreachable by construction; the caller falls back to its own
    execution, which is always correct.
    """
    if key is not None:
        request_hash = key
    elif server is not None and tool is not None:
        request_hash = _mcp_request_key(server, tool, arguments, scope=scope)
    else:
        return {"served": False, "reason": "bad_request", "key": ""}
    try:
        with _engine_db._db() as conn:
            row = conn.execute(
                "SELECT data, etag, cached_at, expires_at FROM mcp_cache WHERE request_hash = ?",
                (request_hash,),
            ).fetchone()
    except Exception as e:
        warnings.warn(f"ToolRecall: MCP shared serve failed: {e}")
        return {"served": False, "reason": "error", "key": request_hash}

    if row is None:
        return {"served": False, "reason": "miss", "key": request_hash}
    if not row["etag"]:
        # loud, not silent: the caller must know it got nothing and why
        return {"served": False, "reason": "unvalidated", "key": request_hash}
    return {
        "served": True,
        "data": row["data"],
        "etag": row["etag"],
        "key": request_hash,
        "age_s": max(0.0, time.time() - row["cached_at"]),
        "expired": row["expires_at"] <= time.time(),
    }


def cached_mcp_check(
    server: str,
    tool: str,
    arguments: dict | None = None,
    ttl: int | None = None,
    scope: str = "local",
) -> dict:
    """Check if an MCP tool call result is cached.

    Returns cached data on hit, or a miss indicator with the cache key.
    The caller makes the real MCP call on miss, then calls cached_mcp_store().

    Set ttl=0 to bypass the cache entirely.

    ``scope`` selects the namespace (default ``"local"``, unchanged key space).

    When ``[mcp] require_validator`` is on, a row with no ETag is reported as
    a miss with ``reason="unvalidated"`` instead of being served — a row that
    cannot be revalidated must not be delivered on a clock guess.
    """
    import json as _json

    # ttl=0 means bypass cache
    if ttl is not None and ttl <= 0:
        # Synthetic path: MCP has no filesystem path, but the daily series reads
        # access_log by path — without one, MCP traffic stayed invisible there
        # (0 rows) while cache_stats counted it. `mcp:<server>/<tool>` is
        # stable, greppable, and passes the infra filter (no /.hermes/).
        _record("mcp_cache", hit=False, path=f"mcp:{server}/{tool}")
        args_json = _json.dumps(arguments, sort_keys=True) if arguments else "{}"
        request_str = f"{server}://{tool}?{args_json}"
        request_hash = _hash(request_str)
        return {
            "cached": False,
            "key": request_hash,
            "bypassed": True,
            "server": server,
            "tool": tool,
        }

    ttl = ttl if ttl is not None else MCP_DEFAULT_TTL

    # Normalize MCP arguments for cache key when enabled
    request_hash = _mcp_request_key(server, tool, arguments, scope=scope)
    now = time.time()

    try:
        with _engine_db._db() as conn:
            row = conn.execute(
                "SELECT data, expires_at, hit_streak, cached_at, etag FROM mcp_cache WHERE request_hash = ?",
                (request_hash,),
            ).fetchone()
            if row is not None:
                if not row["etag"] and _require_validator():
                    # loud refusal: this row can never be revalidated, so
                    # serving it would be a clock-based guess about freshness
                    _record("mcp_cache", hit=False, path=f"mcp:{server}/{tool}")
                    return {
                        "cached": False,
                        "key": request_hash,
                        "server": server,
                        "tool": tool,
                        "reason": "unvalidated",
                    }
                from toolrecall import ttl_policy

                tier = classify_and_touch_row(
                    conn,
                    table="mcp_cache",
                    key_col="request_hash",
                    key_val=request_hash,
                    expires_at=row["expires_at"],
                    now=now,
                    bump_hits_on_stale=False,
                )
                # The cached response body is what the server would have
                # produced — replaying it skips the subprocess round-trip
                # entirely. Estimate the avoided IO as tokens (same rule as
                # api_cache: bytes/3 on the stored body).
                io_tokens_saved = _estimate_tokens(row["data"])
                if tier == ttl_policy.SWR_FRESH:
                    # io_tokens_saved was computed but never passed (2026-09-24):
                    # mcp_cache showed 12 hits with io_tokens_saved=0, so the
                    # TUI IO-offload column read 0 despite real replays —
                    # same class as the api_cache fix. A cached MCP replay
                    # skips the subprocess round-trip entirely: the response
                    # body is what the server would have produced.
                    _record(
                        "mcp_cache",
                        hit=True,
                        io_tokens_saved=io_tokens_saved,
                        path=f"mcp:{server}/{tool}",
                    )
                    return {
                        "cached": True,
                        "data": row["data"],
                        "server": server,
                        "tool": tool,
                        "age_s": max(0.0, now - row["cached_at"]),
                        "etag": row["etag"],
                        "key": request_hash,
                    }
                if tier == ttl_policy.SWR_SERVE_STALE:
                    # SWR: serve stale; revalidation is the CALLER's job
                    # (check has no fetch capability — cached_mcp() handles
                    # it via fetch_fn; daemon-routed callers re-invoke).
                    _record(
                        "mcp_cache",
                        hit=True,
                        io_tokens_saved=io_tokens_saved,
                        path=f"mcp:{server}/{tool}",
                    )
                    return {
                        "cached": True,
                        "data": row["data"],
                        "server": server,
                        "tool": tool,
                        "stale": True,
                        "key": request_hash,
                        "age_s": max(0.0, now - row["cached_at"]),
                        "etag": row["etag"],
                    }
                # tier == "expired" → fall through to miss
    except Exception as e:
        warnings.warn(f"ToolRecall: MCP cache read failed: {e}")

    _record("mcp_cache", False)
    return {"cached": False, "key": request_hash, "server": server, "tool": tool}


def cached_mcp_store(
    request_hash: str,
    server: str,
    tool: str,
    arguments: dict,
    data: str,
    ttl: int | None = None,
    etag: str | None = None,
):
    """Store an MCP tool call result for future cache hits.

    ``etag``: optional HTTP validator (If-None-Match target) captured from
    the live response. Enables conditional revalidation on later refresh
    (get_mcp_etag → fetch_revalidate); NULL stores an un-validated row.
    """
    import json as _json

    ttl = ttl if ttl is not None else MCP_DEFAULT_TTL
    now = time.time()
    args_json = _json.dumps(arguments, sort_keys=True) if arguments else "{}"
    # Adaptive TTL: stretch by the existing row's hit streak (unchanged data
    # keeps the streak; a re-store resets it to 0).
    eff_ttl = ttl
    try:
        with _engine_db._db() as conn:
            eff_ttl = resolve_adaptive_ttl(
                conn,
                table="mcp_cache",
                key_col="request_hash",
                key_val=request_hash,
                content_col="data",
                new_content=data,
                base_ttl=ttl,
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO mcp_cache
                (request_hash, mcp_server, mcp_tool, arguments, data, cached_at, expires_at, hit_streak, etag)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (request_hash, server, tool, args_json, data, now, now + eff_ttl, 0, etag),
            )
    except Exception as e:
        warnings.warn(f"ToolRecall: MCP cache store failed: {e}")

    _record_tokens_read_from_disk("mcp_cache", _estimate_tokens(data))


def get_mcp_etag(server: str, tool: str, arguments: dict, scope: str = "local") -> str | None:
    """Return the stored HTTP ETag for an mcp_cache row (None if absent).

    Key derivation is shared with cached_mcp_check (via _mcp_request_key),
    so validation always addresses the row the transparent cache reads —
    including ``[norm]`` normalization when enabled. ``scope`` must match the
    namespace the row was stored in.
    """
    request_hash = _mcp_request_key(server, tool, arguments, scope=scope)
    try:
        with _engine_db._db() as conn:
            row = conn.execute(
                "SELECT etag FROM mcp_cache WHERE request_hash = ?", (request_hash,)
            ).fetchone()
            return row["etag"] if row and row["etag"] else None
    except Exception as e:
        warnings.warn(f"ToolRecall: MCP etag read failed: {e}")
        return None


def refresh_mcp_etag(request_hash: str, etag: str | None, ttl: int | None = None) -> None:
    """Bump an mcp_cache row's freshness after a 304 Not Modified response.

    Content is byte-identical (the ETag proves it) — only cached_at,
    expires_at, and the validator are refreshed; hits/hit_streak are left
    untouched (this is a revalidation, not a hit). A 200 response must NOT
    take this path — the caller stores the new body via cached_mcp_store.
    """
    now = time.time()
    eff_ttl = ttl if ttl is not None else MCP_DEFAULT_TTL
    try:
        with _engine_db._db() as conn:
            conn.execute(
                "UPDATE mcp_cache SET cached_at = ?, expires_at = ?, etag = ? WHERE request_hash = ?",
                (now, now + eff_ttl, etag, request_hash),
            )
    except Exception as e:
        warnings.warn(f"ToolRecall: MCP etag refresh failed: {e}")


def revalidate_mcp_entry(
    server: str,
    tool: str,
    arguments: dict,
    fetch_fn: Callable[[str], dict | None],
) -> dict:
    """Expired-row revalidation via HTTP validator (If-None-Match).

    Contract:
      - fetch_fn(etag) performs ONE network call; returns a dict with
        ``status`` and optionally ``revalidated`` (304 semantics) or fresh
        content. Returns None on network failure → stale row untouched.
      - 304 (fetch_fn sets revalidated=True) → refresh timestamps via
        refresh_mcp_etag; the row stays byte-identical. Saves the full
        body transfer.
      - 200 with a new etag → replace the row (new body + validator).
      - Anything else / exception → row left as-is; caller decides
        (transparent cache serves stale, adapter bypasses to live call).

    Returns a dict describing what happened: {action, rows, etag}.
    ``action`` ∈ {revalidated, replaced, failed, not_found, no_etag}.
    """
    import json as _json

    request_hash = _mcp_request_key(server, tool, arguments)
    etag = None
    row_exists = False
    try:
        with _engine_db._db() as conn:
            row = conn.execute(
                "SELECT etag FROM mcp_cache WHERE request_hash = ?", (request_hash,)
            ).fetchone()
            row_exists = row is not None
            etag = row["etag"] if row else None
    except Exception as e:
        warnings.warn(f"ToolRecall: MCP revalidate read failed: {e}")
        return {"action": "failed", "rows": 0}

    if not row_exists:
        return {"action": "not_found", "rows": 0}
    if not etag:
        # Row exists but was never validator-captured: plain refetch would
        # duplicate cached_mcp() — the caller handles that case itself.
        return {"action": "no_etag", "rows": 0}

    try:
        fresh = fetch_fn(etag)
    except Exception as e:
        warnings.warn(f"ToolRecall: MCP revalidate fetch failed: {e}")
        return {"action": "failed", "rows": 0}

    if not isinstance(fresh, dict):
        return {"action": "failed", "rows": 0}

    status = fresh.get("status")
    if fresh.get("revalidated") or status == 304:
        refresh_mcp_etag(request_hash, etag, None)
        return {"action": "revalidated", "rows": 1, "etag": etag}

    if status == 200 and "content" in fresh:
        new_etag = fresh.get("etag")
        serialized = _json.dumps(fresh, default=str, ensure_ascii=False)
        cached_mcp_store(request_hash, server, tool, arguments, serialized, ttl=None, etag=new_etag)
        return {"action": "replaced", "rows": 1, "etag": new_etag}

    return {"action": "failed", "rows": 0}


def _heal_poisoned_mcp_row(request_hash: str) -> None:
    """Delete a cached MCP row that holds an error, not an answer.

    Companion to the daemon's no-errors store rule (2026-09-22): rows
    written before the fix hold transient failures ("Permission denied",
    crashed subprocess) and SWR would keep serving them until expiry even
    after the fix — the next identical call would see the cached error and
    never retry. Deleting on the first error-path call converts the row
    back into an honest miss. Best-effort: a failure here must never mask
    the real result being returned to the caller.
    """
    try:
        with _engine_db._db() as conn:
            cur = conn.execute("DELETE FROM mcp_cache WHERE request_hash = ?", (request_hash,))
            if cur.rowcount:
                conn.execute(
                    """UPDATE cache_stats
                       SET hits = MAX(hits - 1, 0), updated_at = ?
                       WHERE category = 'mcp_cache' AND hits > 0""",
                    (time.time(),),
                )
    except sqlite3.OperationalError as e:
        # No table (fresh DB) is a legitimate state — nothing to heal.
        # A real failure (locked/corrupt) still deserves its warning.
        if "no such table" not in str(e):
            warnings.warn(f"ToolRecall: mcp_cache poison heal failed: {e}")
    except Exception as e:  # pragma: no cover — heal is best-effort
        warnings.warn(f"ToolRecall: mcp_cache poison clean failed: {e}")


def invalidate_mcp_url(server: str, tool: str, url_substring: str) -> int:
    """Invalidate mcp_cache rows whose stored arguments contain a substring.

    Substring match is case-insensitive against the JSON-serialized
    arguments (the URL lives inside them for fetch-style tools). Returns
    the number of rows deleted — 0 means nothing matched (the caller can
    treat that as "nothing was cached for this site").

    Substring scope keeps this safe from SQL injection (parameterized) and
    from URL-parsing edge cases (a query param IS part of the identity —
    `?page=2` SHOULD be a different row than `?page=1`).
    """
    if not url_substring:
        return 0
    pattern = f"%{url_substring.lower()}%"
    try:
        with _engine_db._db() as conn:
            cur = conn.execute(
                "DELETE FROM mcp_cache WHERE mcp_server = ? AND mcp_tool = ? AND LOWER(arguments) LIKE ?",
                (server, tool, pattern),
            )
            return cur.rowcount
    except Exception as e:
        warnings.warn(f"ToolRecall: MCP url invalidate failed: {e}")
        return 0


def invalidate_mcp_server(server: str):
    """Invalidate all cached items for a specific MCP server."""
    try:
        with _engine_db._db() as conn:
            conn.execute("DELETE FROM mcp_cache WHERE mcp_server = ?", (server,))
    except Exception as e:
        warnings.warn(f"ToolRecall: MCP server invalidate failed: {e}")


def cached_mcp(
    server: str,
    tool: str,
    arguments: dict | None = None,
    fetch_fn: Callable | None = None,
    ttl: int | None = None,
) -> dict:
    """One-shot MCP cache: check → (optional) fetch → store → return.

    Usage:
        data = cached_mcp("fetch", "fetch", {"url": "..."},
                          fetch_fn=lambda: requests.get(url).json())
    """
    import json as _json

    result = cached_mcp_check(server, tool, arguments, ttl)
    if result.get("cached"):
        if result.get("stale") and fetch_fn is not None:
            # SWR: serve the stale data but refresh synchronously via the
            # caller's fetch_fn (bounded by the fetch itself — a background
            # thread cannot outlive this one-shot call). On fetch failure the
            # stale data stands (it is already in the caller's hands).
            try:
                data = fetch_fn()
                cached_mcp_store(
                    result["key"], server, tool, arguments or {}, _json.dumps(data), ttl
                )
            except Exception as e:
                warnings.warn(f"ToolRecall: SWR revalidate (mcp) failed: {e}")
            return _json.loads(result["data"])
        return _json.loads(result["data"])
    if fetch_fn is not None:
        data = fetch_fn()
        cached_mcp_store(result["key"], server, tool, arguments or {}, _json.dumps(data), ttl)
        return data
    return result
