"""Browser page cache — rendered page content keyed by a caller-chosen key.

``cached_browser_check`` / ``cached_browser_store`` back the client's
``cached_browser_*`` calls: a browser-automation tool stores the text of a
page it rendered and gets it back on the next visit within the TTL, instead
of driving the browser again. Expired rows count as misses.
"""

import time
import warnings

from toolrecall.engine import db as _engine_db
from toolrecall.engine.pipeline import check_body_size_cap
from toolrecall.engine.ttl import BROWSER_CACHE_TTL
from toolrecall.telemetry.stats import (
    _estimate_tokens,
    _record,
    _record_tokens_read_from_disk,
)

# ─── BROWSER PAGE CACHE (SQLite, key-value) ──────────────


def _browser_row_expired(cached_at: float | None, now: float) -> bool:
    """True when a browser_cache row is past its TTL.

    Used by BOTH the check and the GC so an expired page is neither served
    nor kept. Export was the bug: the constant existed but nothing read it,
    so a cached page was served for the lifetime of the DB while the table
    only ever grew. A NULL cached_at is treated as expired — the
    conservative direction is a refetch, never a stale serve.
    """
    if cached_at is None:
        return True
    return (now - cached_at) > BROWSER_CACHE_TTL


def cached_browser_check(
    cache_key: str,
) -> dict:
    """Check if browser page content is cached by key.

    Expired rows are a miss (see ``_browser_row_expired``): a browser page is
    point-in-time content, so serving one past the TTL is a stale delivery,
    not a saving.

    Args:
        cache_key: e.g. ``browser:page:https_example_com:snapshot``

    Returns:
        ``{"cached": True, "content": "...", "tokens_not_read_from_disk": N}`` on hit,
        ``{"cached": False}`` on miss.
    """
    try:
        with _engine_db._db() as conn:
            now = time.time()
            row = conn.execute(
                "SELECT content, hits, cached_at FROM browser_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is not None and not _browser_row_expired(row["cached_at"], now):
                conn.execute(
                    "UPDATE browser_cache SET hits = hits + 1 WHERE cache_key = ?",
                    (cache_key,),
                )
                # io_tokens_saved was computed but never passed (2026-09-28):
                # the TUI IO-offload column read 0 for browser hits.
                io_tokens_saved = _estimate_tokens(row["content"])
                _record("browser_cache", True, io_tokens_saved=io_tokens_saved)
                return {
                    "cached": True,
                    "content": row["content"],
                    "tokens_not_read_from_disk": io_tokens_saved,
                }
    except Exception as e:
        warnings.warn(f"ToolRecall: browser_cache check failed: {e}")

    _record("browser_cache", False)
    return {"cached": False}


def cached_browser_store(
    cache_key: str,
    content: str,
    url: str = "",
    content_type: str = "snapshot",
    title: str = "",
    content_hash: str = "",
) -> dict:
    """Store browser page content in the cache.

    Args:
        cache_key: unique cache key (e.g. ``browser:page:https_example_com:snapshot``)
        content: page content (HTML, text, or snapshot)
        url: original URL for metadata
        content_type: ``html``, ``text``, or ``snapshot``
        title: page title for metadata
        content_hash: for change detection

    Returns:
        ``{"stored": True}`` on success, ``{"stored": False, "error": "..."}`` on failure.
    """
    import time

    # Defense in depth: limit content size at the cache layer.
    # The HTTP proxy also enforces this, but UDS/MCP paths bypass the proxy.
    MAX_CONTENT_BYTES = 5 * 1024 * 1024  # 5 MB
    too_large, n_bytes = check_body_size_cap(content, MAX_CONTENT_BYTES)
    if too_large:
        return {
            "stored": False,
            "error": f"Content too large ({n_bytes} bytes, max {MAX_CONTENT_BYTES})",
        }
    try:
        with _engine_db._db() as conn:
            now = time.time()
            conn.execute(
                """INSERT OR REPLACE INTO browser_cache
                   (cache_key, url, content_type, content, title, content_hash, cached_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (cache_key, url, content_type, content, title, content_hash, now),
            )
        _record_tokens_read_from_disk("browser_cache", _estimate_tokens(content))
        return {"stored": True}
    except Exception as e:
        warnings.warn(f"ToolRecall: browser_cache store failed: {e}")
        return {"stored": False, "error": str(e)}
