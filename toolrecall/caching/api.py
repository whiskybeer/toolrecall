"""Forward-proxy response cache (``api_cache``) and run-scoped forgetting.

- ``cached_api_check`` / ``cached_api_store`` — the table behind proxy replay:
  rows keyed by the proxy's request key (``toolrecall.keys``), holding the
  provider's response. Only 2xx responses are stored; bodies above
  ``[cache].api_cache_max_body_mb`` are skipped whole, never truncated.
- ``forget_run(target)`` — remove what one run cached, so a failed CI run is
  not replayed: by run id (``X-ToolRecall-Run-Id`` / ``TOOLRECALL_RUN_ID``), by
  a key-trace directory or file (only inside ``[mcp].allowed_paths``), or by a
  ``toolrecall replay record`` scenario name. CLI: ``toolrecall replay forget``.
- ``invalidate_api_cache`` / ``invalidate_api_host`` — clear everything, or
  one upstream host.
"""

import logging
import os
import time
import warnings

from toolrecall.engine.db import _recover_database
from toolrecall.engine import db as _engine_db
from toolrecall.engine.pipeline import (
    check_body_size_cap,
    classify_and_touch_row,
    resolve_adaptive_ttl,
)
from toolrecall.telemetry.stats import (
    _estimate_tokens,
    _record,
    _record_tokens_read_from_disk,
)

log = logging.getLogger("toolrecall.cache")

# ─── API CACHE (forward-proxy responses, keyed by request hash) ─────

API_CACHE_TTL = 300  # 5 minutes default for API responses

# Bodies larger than this are NOT stored (see _engine_db.config.api_cache_max_body_mb):
# a truncated body could be replayed as a hit and hand the caller a corrupt
# response, so oversize bodies are skipped whole rather than shortened.
API_CACHE_MAX_BODY_MB = 2.0


def cached_api_check(
    request_hash: str, agent_id: str | None = None, category: str = "api_cache"
) -> dict:
    """Check if an API response is cached by request hash.

    Args:
        request_hash: SHA256 hash of ``method:host:path:body``
        agent_id: Optional agent identity for per-agent stats tracking.
        category: Cache stats category ('api_cache' or 'llm_passthrough').

    Returns:
        ``{"cached": True, "status": 200, "headers": {...}, "body": "..."}`` on hit,
        ``{"cached": False}`` on miss.
    """

    cat = category if category in ("api_cache", "llm_passthrough") else "api_cache"
    try:
        with _engine_db._db() as conn:
            now = time.time()
            row = conn.execute(
                "SELECT response_status, response_headers, response_body, expires_at, hit_streak "
                "FROM api_cache WHERE request_hash = ?",
                (request_hash,),
            ).fetchone()
            if row is not None:
                from toolrecall import ttl_policy

                tier = classify_and_touch_row(
                    conn,
                    table="api_cache",
                    key_col="request_hash",
                    key_val=request_hash,
                    expires_at=row["expires_at"],
                    now=now,
                    bump_hits_on_stale=True,
                )
                import json as _json

                headers = _json.loads(row["response_headers"]) if row["response_headers"] else {}
                io_tokens_saved = _estimate_tokens(row["response_body"])
                if tier == ttl_policy.SWR_FRESH:
                    # io_tokens_saved was computed but never passed (2026-09-21):
                    # api_cache showed 122 hits with io_tokens_saved=0, hiding a
                    # whole-call saving — the strongest one there is, since the
                    # model is not called at all.
                    _record(cat, True, io_tokens_saved=io_tokens_saved, agent_id=agent_id)
                    return {
                        "cached": True,
                        "status": row["response_status"],
                        "headers": headers,
                        "body": row["response_body"],
                        "tokens_not_read_from_disk": io_tokens_saved,
                    }
                if tier == ttl_policy.SWR_SERVE_STALE:
                    # SWR serve-stale ONLY. An LLM completion is never
                    # auto-replayed in the background (cost + non-idempotent
                    # billing); the next non-stale pass refreshes the row.
                    _record(cat, True, io_tokens_saved=io_tokens_saved, agent_id=agent_id)
                    return {
                        "cached": True,
                        "status": row["response_status"],
                        "headers": headers,
                        "body": row["response_body"],
                        "tokens_not_read_from_disk": io_tokens_saved,
                        "stale": True,
                    }
                # tier == "expired" → fall through to miss
    except Exception as e:
        msg = str(e)
        if "malformed" in msg:
            warnings.warn(f"ToolRecall: api_cache check failed — DB corruption detected: {e}")
            _recover_database(_engine_db.config.cache_db)
        else:
            warnings.warn(f"ToolRecall: api_cache check failed: {e}")

    _record(cat, False, agent_id=agent_id)
    return {"cached": False}


def cached_api_store(
    request_hash: str,
    method: str,
    host: str,
    path: str,
    request_body_hash: str,
    response_status: int,
    response_headers: dict,
    response_body: str,
    ttl: int | None = None,
    run_id: str | None = None,
) -> dict:
    """Store an API response in the cache.

    Args:
        request_hash: SHA256 of ``method:host:path:body``
        method: HTTP method
        host: upstream host (e.g. ``api.openai.com``)
        path: request path (e.g. ``/v1/chat/completions``)
        request_body_hash: SHA256 of just the body (for debugging)
        response_status: HTTP status code
        response_headers: response headers dict
        response_body: response body string
        ttl: TTL in seconds (default: API_CACHE_TTL = 300)

    Returns:
        ``{"stored": True}`` on success
    """
    import json as _json

    ttl = ttl if ttl is not None else API_CACHE_TTL
    now = time.time()

    # Skip oversize bodies outright (never truncate — a truncated body would be
    # served as a hit and would be a corrupt response to the caller).
    # Callers pass both str and bytes bodies, so size the raw payload as-is.
    try:
        max_bytes = int(
            float(
                _engine_db.config.get(
                    "cache", "api_cache_max_body_mb", default=API_CACHE_MAX_BODY_MB
                )
            )
            * 1048576
        )
    except (TypeError, ValueError):
        max_bytes = int(API_CACHE_MAX_BODY_MB * 1048576)
    too_large, n_bytes = check_body_size_cap(response_body, max_bytes)
    if too_large:
        return {
            "stored": False,
            "reason": "body_too_large",
            "bytes": n_bytes,
            "max_bytes": max_bytes,
        }

    try:
        with _engine_db._db() as conn:
            # Adaptive TTL: stretch by the existing row's hit streak when the
            # fresh response is unchanged from the cached one.
            eff_ttl = resolve_adaptive_ttl(
                conn,
                table="api_cache",
                key_col="request_hash",
                key_val=request_hash,
                content_col="response_body",
                new_content=response_body,
                base_ttl=ttl,
            )
            conn.execute(
                """INSERT OR REPLACE INTO api_cache
                   (request_hash, method, host, path, request_body_hash,
                    request_body_preview, response_status, response_headers,
                    response_body, cached_at, expires_at, hit_streak)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    request_hash,
                    method,
                    host,
                    path,
                    request_body_hash,
                    response_body[:200],
                    response_status,
                    _json.dumps(response_headers),
                    response_body,
                    now,
                    now + eff_ttl,
                    0,
                ),
            )
            if run_id:
                conn.execute(
                    """INSERT OR REPLACE INTO api_cache_runs
                       (run_id, request_hash, cached_at)
                       VALUES (?, ?, ?)""",
                    (str(run_id).strip(), request_hash, now),
                )
        _record_tokens_read_from_disk("api_cache", _estimate_tokens(response_body))
        return {"stored": True}
    except Exception as e:
        warnings.warn(f"ToolRecall: api_cache store failed: {e}")
        return {"stored": False, "error": str(e)}


def _is_plain_trace_name(target: str) -> bool:
    """True when target is a bare run/scenario name, never a path.

    Guards the ``~/.toolrecall/traces/<target>/trace.jsonl`` join: a target
    carrying a separator or ``..`` must not walk out of the trace root
    (CodeQL py/path-injection).
    """
    if not target or target in (".", ".."):
        return False
    return not any(sep and sep in target for sep in (os.sep, os.altsep, "/", "\\"))


def _trace_root() -> str:
    """Resolved root directory holding recorded key traces."""
    return os.path.realpath(os.path.expanduser("~/.toolrecall/traces"))


def _resolve_trace_file(target: str) -> str | None:
    """Resolve ``<trace_root>/<target>/trace.jsonl``, proving containment first.

    Three gates, in order:

    1. ``_is_plain_trace_name`` — no separator, not ``.``/``..``, not empty.
    2. ``os.path.realpath`` — collapses ``..`` and resolves symlinks.
    3. ``startswith(root + os.sep)`` on the resolved path — the result must
       live under the trace root, so a symlink inside the root that points
       elsewhere is rejected too.

    The checks sit next to the join, and the containment test is written as a
    ``startswith`` prefix check on the ``realpath`` output on purpose: that is
    the only shape CodeQL's py/path-injection query models as a safe access
    check (see ``StartswithCall`` in the Python stdlib model), so a regression
    here gets flagged instead of silently trusted. Returns ``None`` when the
    target is not a bare name or escapes the root.
    """
    if not _is_plain_trace_name(target):
        return None
    root = _trace_root()
    candidate = os.path.realpath(os.path.join(root, target, "trace.jsonl"))
    if not candidate.startswith(root + os.sep):
        return None
    return candidate


def _resolve_allowed_trace_path(target: str) -> str | None:
    """Resolve a caller-supplied trace path, proving it is allowed first.

    ``forget_run`` accepts a run id, a scenario name or a path to a recorded
    ``trace.jsonl``. Only the last form touches the filesystem, so it passes
    through ``check_path_allowed`` — the SecurityGate's own rule (realpath
    containment inside ``mcp.allowed_paths``, default-deny on an empty list,
    opt-in symlink escapes) — and then an explicit ``realpath`` +
    ``startswith`` containment test against the matching allowlist root, which
    is the shape CodeQL's py/path-injection query models as a safe access
    check. Returns ``None`` when the value is not a readable trace file, so a
    path outside the allowlist is treated like any other non-path target
    instead of being opened.
    """
    from toolrecall.config import load_config
    from toolrecall.path_utils import check_path_allowed

    if not target:
        return None
    try:
        cfg = load_config()
    except Exception:
        return None
    allowed = list(cfg.mcp_allowed_paths or [])
    if not check_path_allowed(target, allowed, getattr(cfg, "mcp_allow_symlink_escapes", False)):
        return None

    roots = [os.path.realpath(os.path.expanduser(p)) for p in allowed]
    if not roots:
        return None
    # Pick the allowlist root that contains the request, then build the
    # candidate FROM that root: realpath(join(root, relpath(request))), and
    # assert containment with a plain ``startswith(root + os.sep)``.
    #
    # The shape matters. CodeQL's py/path-injection query models exactly this
    # (single ``root`` variable, realpath-built candidate, ``startswith``
    # guard — see ``_resolve_trace_file`` above, which is never flagged). The
    # equivalent ``any(candidate.startswith(r + os.sep) for r in roots)`` is
    # NOT recognised as a sanitizer, so the isdir/isfile sinks below were
    # re-reported as open alerts even though the runtime check was the same.
    lexical = os.path.realpath(os.path.expanduser(target))
    root = None
    for allowed_root in roots:
        if lexical == allowed_root or lexical.startswith(allowed_root + os.sep):
            root = allowed_root
            break
    if root is None:
        return None
    candidate = os.path.realpath(os.path.join(root, os.path.relpath(lexical, root)))
    if candidate == root:
        # The allowlist root itself was requested: a recorded trace lives one
        # level in, so build the candidate from the root (never from the input).
        candidate = os.path.realpath(os.path.join(root, "trace.jsonl"))
    if not candidate.startswith(root + os.sep):
        return None
    if os.path.isdir(candidate):
        candidate = os.path.realpath(os.path.join(candidate, "trace.jsonl"))
        if not candidate.startswith(root + os.sep):
            return None
    if not os.path.isfile(candidate):
        return None
    return candidate


def forget_run(target: str) -> dict:
    """Evict cached API responses and scenario records created during a run.

    Target can be:
      1. A run_id string (e.g. from TOOLRECALL_RUN_ID or X-ToolRecall-Run-Id)
      2. A path to a key-trace directory containing trace.jsonl, or a trace file
         — honoured only when the path lives in ``mcp.allowed_paths``, the same
         rule the SecurityGate applies to reads; anything else is ignored
      3. A scenario name from `toolrecall replay record`

    Returns:
        dict: {"target": target, "forgotten": count, "scenario_deleted": bool}
    """
    import json as _json
    import os

    hashes = set()
    scenario_deleted = False

    # 1. Target may name a recorded trace directory or its trace.jsonl file.
    #    Callers also pass run ids and scenario names, so a filesystem path is
    #    honoured only after `_resolve_allowed_trace_path` proves it lives in
    #    `mcp.allowed_paths` — an un-allowlisted path is treated as a non-path
    #    target instead of being opened (CodeQL py/path-injection).
    trace_file = _resolve_allowed_trace_path(target)
    if trace_file is not None:
        try:
            with open(trace_file, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = _json.loads(line)
                        if isinstance(d, dict) and d.get("request_hash"):
                            hashes.add(d["request_hash"])
                    except Exception:
                        continue
        except FileNotFoundError:
            pass

    try:
        with _engine_db._db() as conn:
            # 2. Look up in api_cache_runs table
            rows = conn.execute(
                "SELECT request_hash FROM api_cache_runs WHERE run_id = ?",
                (target,),
            ).fetchall()
            for r in rows:
                hashes.add(r["request_hash"])

            # 3. Check if target is a scenario in replay_scenarios
            try:
                scen_rows = conn.execute(
                    "SELECT COUNT(*) as c FROM replay_scenarios WHERE scenario_name = ?",
                    (target,),
                ).fetchone()
                if scen_rows and scen_rows["c"] > 0:
                    conn.execute("DELETE FROM replay_scenarios WHERE scenario_name = ?", (target,))
                    scenario_deleted = True
            except Exception:
                scenario_deleted = False

            # 4. Check if trace exists at default path ~/.toolrecall/traces/<target>/trace.jsonl
            #    Bare names only: a path-like target is handled by branch 1 and
            #    must never be joined into the trace root. `_resolve_trace_file`
            #    hands back a path only after proving containment.
            default_trace = _resolve_trace_file(target)
            if default_trace is not None and os.path.exists(default_trace):
                try:
                    with open(default_trace, "r", encoding="utf-8") as fh:
                        for line in fh:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                d = _json.loads(line)
                                if isinstance(d, dict) and d.get("request_hash"):
                                    hashes.add(d["request_hash"])
                            except Exception:
                                continue
                except FileNotFoundError:
                    pass

            deleted = 0
            if hashes:
                hash_list = list(hashes)
                batch_size = 500
                for i in range(0, len(hash_list), batch_size):
                    batch = hash_list[i : i + batch_size]
                    placeholders = ",".join("?" for _ in batch)
                    cur = conn.execute(
                        f"DELETE FROM api_cache WHERE request_hash IN ({placeholders})",
                        batch,
                    )
                    deleted += cur.rowcount
                    conn.execute(
                        f"DELETE FROM api_cache_runs WHERE request_hash IN ({placeholders})",
                        batch,
                    )

            # Clean up target from api_cache_runs
            conn.execute("DELETE FROM api_cache_runs WHERE run_id = ?", (target,))

            return {
                "target": target,
                "forgotten": deleted,
                "scenario_deleted": scenario_deleted,
            }
    except Exception as e:
        warnings.warn(f"ToolRecall: forget_run failed: {e}")
        return {"target": target, "forgotten": 0, "error": str(e)}


def invalidate_api_cache() -> int:
    """Explicitly clear the whole api_cache table (billed LLM responses).

    NOT part of invalidate_all() by design — see its docstring. Returns
    the number of deleted rows.
    """
    try:
        with _engine_db._db() as conn:
            return conn.execute("DELETE FROM api_cache").rowcount
    except Exception as e:
        warnings.warn(f"ToolRecall: api_cache invalidate failed: {e}")
        return 0


def invalidate_api_host(host: str) -> int:
    """Invalidate all cached entries for an API host.

    Returns number of deleted rows.
    """
    try:
        with _engine_db._db() as conn:
            deleted = conn.execute("DELETE FROM api_cache WHERE host = ?", (host,)).rowcount
            return deleted
    except Exception as e:
        warnings.warn(f"ToolRecall: api_cache invalidate failed: {e}")
        return 0
