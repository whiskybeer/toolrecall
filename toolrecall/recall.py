"""Recall tier — persist non-reproducible content out-of-band, restore on demand.

This is the complementary mechanism for the one content class ToolRecall
cannot serve losslessly today: content that lacks a deterministic re-fetch
key (web / API / ephemeral output). Such content currently *must* stay in
the agent's live context because re-fetching yields different bytes.

The recall tier lets the agent:
  1. ``recall.store(...)`` → persists the raw content out-of-band and returns
     a deterministic ``node_id`` (a tiny pointer to leave in context),
  2. ``recall.get(node_id)`` → restores the raw bytes on demand.

Everything reproducible (file / terminal / api / mcp / browser, keyed) keeps
the existing lossless byte-identical semantics — the lossy tier fires only
for the non-reproducible tail.

Zero runtime deps: pure stdlib + SQLite via ``toolrecall._db``.
"""

from __future__ import annotations

import time
from typing import Any

from toolrecall._db import _db, _hash
from toolrecall.cache import _estimate_tokens

# Content classes with a stable re-fetch key are reproducible: re-fetching
# yields identical bytes, so the existing deterministic cache already covers
# them. Everything else is non-reproducible and needs the recall tier.
_REPRODUCIBLE_KINDS = frozenset({"file", "terminal", "script", "code", "api", "mcp", "browser"})


def reproducible(content_type: str, key: str) -> bool:
    """True if content can be deterministically re-fetched (byte-identical).

    A content type is reproducible only if it is a known keyed kind AND it
    carries a stable key (path / command hash / request hash). Reproducible
    content stays in the lossless cache; non-reproducible content is the
    recall tier's target.
    """
    if content_type not in _REPRODUCIBLE_KINDS:
        return False
    return bool(key)


def node_id(fingerprint: str) -> str:
    """Deterministic id derived from the fingerprint (not an RNG).

    Idempotent: re-storing the same fingerprint yields the same node_id, so
    a block persisted twice dedups to a single row.
    """
    return _hash(str(fingerprint))


def store(
    *,
    fingerprint: str,
    content: str,
    content_type: str,
    reproducible: bool,
    summary: str = "",
    ttl: float = 0,
) -> str:
    """Persist a content block out-of-band and return its node_id pointer.

    Args:
        fingerprint: stable key identifying the block (drives node_id dedup).
        content: raw bytes to persist.
        content_type: one of file|terminal|script|code|api|mcp|browser|web|other.
        reproducible: whether this block is deterministically re-fetchable.
        summary: optional short semantic pointer left with the entry.
        ttl: seconds until expiry (0 = never expire — default).

    Returns:
        The node_id to store in-context; later passed to :func:`get`.
    """
    nid = node_id(fingerprint)
    tokens = _estimate_tokens(content)
    now = time.time()
    expires_at = (now + ttl) if ttl and ttl > 0 else None
    with _db() as conn:
        conn.execute(
            "INSERT INTO recall_cache (node_id, fingerprint, content, content_type, "
            "reproducible, summary, tokens, cached_at, expires_at) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(node_id) DO UPDATE SET "
            "content=excluded.content, summary=excluded.summary, "
            "tokens=excluded.tokens, cached_at=excluded.cached_at, "
            "expires_at=excluded.expires_at",
            (
                nid,
                fingerprint,
                content,
                content_type,
                1 if reproducible else 0,
                summary,
                tokens,
                now,
                expires_at,
            ),
        )
    return nid


def _slice_by_query(
    lines: list[str],
    query: str,
    *,
    context_lines: int,
    max_chars: int,
) -> dict[str, Any]:
    """Return matching line hunks (with +/- context lines) capped at ``max_chars``."""
    total_lines = len(lines)
    needle = query.lower()
    matched_indices = [idx for idx, line in enumerate(lines) if needle in line.lower()]
    matched_lines = [idx + 1 for idx in matched_indices]
    if not matched_indices:
        return {
            "content": "",
            "total_lines": total_lines,
            "matched_lines": [],
            "truncated": False,
            "query": query,
        }

    ctx = max(0, int(context_lines))
    ranges: list[list[int]] = []
    for idx in matched_indices:
        lo = max(0, idx - ctx)
        hi = min(total_lines - 1, idx + ctx)
        if ranges and lo <= ranges[-1][1] + 1:
            ranges[-1][1] = max(ranges[-1][1], hi)
        else:
            ranges.append([lo, hi])

    out_lines: list[str] = []
    used_chars = 0
    truncated = False
    cap = max(1, int(max_chars))

    for r_idx, (lo, hi) in enumerate(ranges):
        if r_idx > 0:
            sep = "--"
            added = len(sep) + (1 if out_lines else 0)
            if used_chars + added > cap:
                truncated = True
                break
            out_lines.append(sep)
            used_chars += added
        for line_idx in range(lo, hi + 1):
            formatted = f"{line_idx + 1}| {lines[line_idx]}"
            added = len(formatted) + (1 if out_lines else 0)
            if used_chars + added > cap:
                if not out_lines:
                    out_lines.append(formatted[:cap])
                truncated = True
                break
            out_lines.append(formatted)
            used_chars += added
        if truncated:
            break

    return {
        "content": "\n".join(out_lines),
        "total_lines": total_lines,
        "matched_lines": matched_lines,
        "truncated": truncated,
        "query": query,
    }


def slice_content(
    content: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    query: str | None = None,
    context_lines: int = 2,
    max_chars: int = 16_000,
) -> dict[str, Any]:
    """Slice or search persisted text content by 1-based line range or substring query."""
    lines = content.splitlines()
    total_lines = len(lines)
    if query:
        return _slice_by_query(lines, query, context_lines=context_lines, max_chars=max_chars)

    if total_lines == 0:
        return {
            "content": "",
            "total_lines": 0,
            "start_line": 1,
            "end_line": 0,
            "truncated": False,
        }

    start = max(1, int(start_line) if start_line is not None else 1)
    if start > total_lines:
        return {
            "content": "",
            "total_lines": total_lines,
            "start_line": start,
            "end_line": start - 1,
            "truncated": False,
        }

    raw_end = int(end_line) if end_line is not None else start + 199
    end = min(total_lines, max(start, raw_end))

    out_lines: list[str] = []
    used_chars = 0
    truncated = False
    cap = max(1, int(max_chars))

    for offset, line in enumerate(lines[start - 1 : end]):
        added = len(line) + (1 if out_lines else 0)
        if used_chars + added > cap:
            if not out_lines:
                out_lines.append(line[:cap])
            truncated = True
            break
        out_lines.append(line)
        used_chars += added

    actual_end = (start + len(out_lines) - 1) if out_lines else (start - 1)
    return {
        "content": "\n".join(out_lines),
        "total_lines": total_lines,
        "start_line": start,
        "end_line": actual_end,
        "truncated": truncated,
    }


def get(
    node_id_: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    query: str | None = None,
) -> dict | None:
    """Restore a persisted block by node_id (verbatim, sliced, or filtered by query).

    Returns a dict with ``content``, ``summary``, ``content_type``,
    ``reproducible`` and ``tokens``; None if never stored **or expired**
    (an expired row is lazily purged so stale data can never be retrieved).
    """
    with _db() as conn:
        row = conn.execute(
            "SELECT content, summary, content_type, reproducible, tokens, expires_at "
            "FROM recall_cache WHERE node_id=?",
            (node_id_,),
        ).fetchone()
    if not row:
        return None
    # Expired: treat as a miss (never return stale bytes) and purge.
    if row[5] is not None and row[5] < time.time():
        delete(node_id_)
        return None
    entry: dict[str, Any] = {
        "content": row[0],
        "summary": row[1],
        "content_type": row[2],
        "reproducible": bool(row[3]),
        "tokens": row[4],
    }
    if start_line is None and end_line is None and not query:
        return entry
    sliced = slice_content(row[0], start_line=start_line, end_line=end_line, query=query)
    entry.update(sliced)
    return entry


def delete(node_id_: str) -> int:
    """Remove a persisted block by node_id (or fingerprint). Returns rows deleted."""
    with _db() as conn:
        cur = conn.execute(
            "DELETE FROM recall_cache WHERE node_id=? OR fingerprint=?", (node_id_, node_id_)
        )
    return cur.rowcount


def clear() -> int:
    """Remove ALL recall-cache entries. Returns rows deleted."""
    with _db() as conn:
        cur = conn.execute("DELETE FROM recall_cache")
    return cur.rowcount


def purge_expired() -> int:
    """Delete every expired recall entry. Returns rows deleted."""
    with _db() as conn:
        cur = conn.execute(
            "DELETE FROM recall_cache WHERE expires_at IS NOT NULL AND expires_at < ?",
            (time.time(),),
        )
    return cur.rowcount


def stats() -> dict:
    """Aggregate recall-cache totals (entry count + persisted tokens)."""
    with _db() as conn:
        row = conn.execute("SELECT COUNT(*), COALESCE(SUM(tokens), 0) FROM recall_cache").fetchone()
    return {"total": int(row[0]), "tokens": int(row[1])}
