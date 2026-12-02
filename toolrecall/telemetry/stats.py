"""Cache accounting: hit/miss counters, token tallies, access log, agent stats.

Every cache layer calls ``_record(category, hit, …)``; it updates the
``cache_stats`` counters, appends one ``access_log`` row and, when an agent
identity is known, ``agent_cache_stats``. ``get_stats()`` builds the report
behind ``toolrecall status`` / ``stats`` / MCP ``cache_status``.

Two token measures that must not be confused (see ``get_stats``):

- ``io_tokens_saved`` — content served from cache instead of disk or a
  subprocess. A latency/I-O number: the content may still reach the model.
- ``tokens_saved_to_llm`` — content that never entered a model's context
  (only reads tagged ``source="agent_tool"`` and wire-verified stubs). The
  savings number.

History is moved, never deleted: ``reset_stats`` and the access-log caps
bank rows into ``cache_stats_banked`` / ``access_log_banked`` so lifetime
totals and ``toolrecall trend`` survive resets. ``_prune_access_log`` keeps
the newest ``[cache].access_log_keep`` work rows and money-tier rows for
``access_log_money_keep_days``.

Also here: ``record_tool_call`` / ``tool_usage_counts`` (``toolrecall
tool-usage``), ``record_local_hits`` (shim hits served without the daemon),
and ``_estimate_tokens`` (≈2 chars/token for code, ≈4 for prose).
"""

import logging
import os
import time
import warnings
from datetime import datetime
from typing import Any

from toolrecall.engine.db import _ensure_db_integrity, _hash, config
from toolrecall.engine import db as _engine_db
from toolrecall.engine.lru import (
    MAX_MEMORY_MB,
    _bump_file_hits,
    _file_cache,
    _skill_cache,
    _skill_cache_lock,
)

log = logging.getLogger("toolrecall.cache")

# Agent-facing tools whose calls are counted. Deliberately excludes the
# file/shim commands: their volume is a different question, and mixing them in
# would hide the answer to "does anyone use the knowledge base / MCP surface".
TOOL_USAGE_TRACKED = frozenset(
    ("docs_search", "docs_get_page", "mcp_call", "mcp_list_servers", "cache_status")
)


def record_tool_call(tool: str, ok: bool = True) -> None:
    """Count one agent-facing tool call (and its outcome).

    Why the daemon and not the bridge: the daemon sees every call exactly once,
    with no second DB writer and no extra round trip per tool call.

    Failures are counted as failures rather than skipped: a tool that is called
    and always errors must not look the same as a tool nobody calls.

    Never raises — but never silent either. A counter write that cannot land is
    logged, because "the counter is broken" and "nobody uses the tool" must not
    look identical; that confusion is exactly what let this surface sit
    unmeasured (2026-09-30: docs_search had been advertised for months and had
    never been called once).
    """
    if tool not in TOOL_USAGE_TRACKED:
        return
    try:
        now = time.time()
        with _engine_db._db() as conn:
            conn.execute(
                "INSERT INTO tool_usage (tool, calls, errors, first_at, last_at)"
                " VALUES (?, 1, ?, ?, ?)"
                " ON CONFLICT(tool) DO UPDATE SET"
                "   calls  = calls + 1,"
                "   errors = errors + excluded.errors,"
                "   last_at = excluded.last_at",
                (tool, 0 if ok else 1, now, now),
            )
    except Exception as e:
        log.warning("tool usage counter write failed for %s: %s", tool, e)


def tool_usage_counts() -> list[dict]:
    """Per-tool call counts, most-called first; empty list when unreadable."""
    try:
        with _engine_db._db() as conn:
            rows = conn.execute(
                "SELECT tool, calls, errors, first_at, last_at FROM tool_usage"
                " ORDER BY calls DESC, tool"
            ).fetchall()
    except Exception as e:
        log.warning("tool usage counter read failed: %s", e)
        return []
    return [
        {
            "tool": r[0],
            "calls": int(r[1] or 0),
            "errors": int(r[2] or 0),
            "first_at": r[3],
            "last_at": r[4],
        }
        for r in rows
    ]


# Access-log retention. The prune used to run on EVERY read with a path, as
# `DELETE ... WHERE id NOT IN (SELECT id FROM access_log ORDER BY cached_at DESC
# LIMIT 50000)` — that subquery sorts the whole 50k-row table per read (measured
# 45.3 ms for the subquery alone, 86.4 ms per read on a 1.1 GB live DB), which
# made a cache HIT as expensive as a cold read. It now runs at most once per
# interval and prunes by primary key (no sort). id order == insertion order ==
# cached_at order, so the newest N rows are kept exactly as before.
_LAST_ACCESS_PRUNE = 0.0
_ACCESS_PRUNE_INTERVAL = 60.0  # seconds between prunes
_ACCESS_LOG_KEEP = 50000  # rows to retain (work rows)
_ACCESS_LOG_MONEY_KEEP_DAYS = 30  # money-tier rows: time horizon, never the row cap
# The wire-verified money tier — the same set the daemon handler validates
# (daemon_handlers/cache.py). A row cap sized for file reads must not evict
# savings evidence: these are ~10-200 events/day, while file reads run at
# thousands/minute on a busy DB (2026-11-29: 51,340 rows = 26 minutes).
_MONEY_CATEGORIES = ("mcp_dedup", "mcp_delta", "incremental_reads", "spill")
_MONEY_SQL = ", ".join(f"'{c}'" for c in _MONEY_CATEGORIES)
# Work the prune may do per call. The prune runs on the caller's thread (a cache
# read must never stall behind bookkeeping), so the drop is chunked: measured
# ~25 ms per 2,000 banked+dropped rows on a 50k window (bank 7 ms/1k + delete
# 2.2 ms/1k). Under sustained extreme read volume the window can therefore sit
# ABOVE access_log_keep — reported honestly via get_stats()["access_log"] and
# logged as a warning, never hidden.
_ACCESS_PRUNE_MAX_ROWS = 2000
_LAST_PRUNE_LAG_WARN = 0.0


def _estimate_tokens(text: str) -> int:
    """Estimate LLM token count: code-heavy ~2 char/token, English ~4.
    Weighted average ~3 char/token — better than len//4 for agent content.
    """
    if not text:
        return 0
    return max(1, len(text) // 3)


def _upsert_agent_stats(
    conn,
    agent_id: str,
    category: str,
    hit: bool,
    tokens_saved: int,
    context_tokens: int,
    tokens_read: int,
) -> None:
    """Upsert per-agent cache stats inside an existing DB transaction.

    Args:
        conn: Active DB connection (must be within a _engine_db._db() context).
        agent_id: Agent identity string.
        category: Cache category (e.g. 'file_cache', 'terminal_cache').
        hit: True if cache hit, False if miss.
        tokens_saved: Tokens saved on cache hit (disk-read avoidance).
        context_tokens: Context tokens saved on cache hit.
        tokens_read: Tokens read from disk on cache miss.
    """
    mid_saved = tokens_saved if hit else 0
    mid_context = context_tokens if hit else 0
    mid_miss = 0 if hit else 1
    mid_hit = 1 if hit else 0
    mid_tokens_read = tokens_read
    now = time.time()
    conn.execute(
        """
        INSERT INTO agent_cache_stats (
            agent_id, category, hits, misses,
            tokens_read_from_disk, tokens_saved, context_tokens_saved, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(agent_id, category) DO UPDATE SET
            hits = hits + ?,
            misses = misses + ?,
            tokens_read_from_disk = tokens_read_from_disk + ?,
            tokens_saved = tokens_saved + ?,
            context_tokens_saved = context_tokens_saved + ?,
            updated_at = ?
        """,
        (
            agent_id,
            category,
            mid_hit,
            mid_miss,
            mid_tokens_read,
            mid_saved,
            mid_context,
            now,
            mid_hit,
            mid_miss,
            mid_tokens_read,
            mid_saved,
            mid_context,
            now,
        ),
    )


def _record(
    category,
    hit: bool,
    tokens_read: int = 0,
    path: str = "",
    io_tokens_saved: int = 0,
    context_tokens: int = 0,
    client: str = "",
    tokens_not_sent_measured: int = 0,
    agent_id: str | None = None,
    tokens_saved: int = 0,
    source: str | None = None,
):
    """Track cache statistics + access log.

    - hit=True:  increments hit counter and io_tokens_saved
    - hit=False: increments miss counter
    - tokens_read: (only on disk-read miss) records how many tokens
      were read from disk. NOT set on cache hits.
    - path: optional file path for access logging
    - io_tokens_saved: (only on cache hit) records how many tokens were
      served from cache without disk I/O (disk-read avoidance)
    - context_tokens: (only on cache hit, agent-tool reads) records how
      many tokens were served from cache that would have been sent to
      the LLM context. This is a subset of io_tokens_saved — only counts
      reads that originate from agent tools (read_file, skill_view),
      not internal infrastructure reads (config, cron, cwd files).
    - agent_id: optional agent identity for per-agent stats tracking.
      When provided, also upserts agent_cache_stats.
    - tokens_saved: back-compat synonym for io_tokens_saved.

    Also triggers periodic DB integrity checks.
    """
    if tokens_saved and not io_tokens_saved:
        io_tokens_saved = tokens_saved

    _ensure_db_integrity()
    try:
        with _engine_db._db() as conn:
            if tokens_not_sent_measured:
                # MEASURED context savings (bridge dedup stubs): wire-level
                # verified — the content was REPLACED by a stub, so these
                # tokens provably never reached the LLM. Separate category
                # so the estimate tiers can never contaminate it.
                spill_inc = 1 if (category == "spill" and not hit) else 0
                conn.execute(
                    """
                    INSERT INTO cache_stats (category, hits, misses, tokens_not_sent_measured, updated_at)
                    VALUES (?, 0, ?, ?, ?)
                    ON CONFLICT(category) DO UPDATE SET
                        misses = misses + ?,
                        tokens_not_sent_measured = tokens_not_sent_measured + ?,
                        updated_at = ?
                """,
                    (
                        category,
                        spill_inc,
                        tokens_not_sent_measured,
                        time.time(),
                        spill_inc,
                        tokens_not_sent_measured,
                        time.time(),
                    ),
                )
            elif hit:
                conn.execute(
                    """
                    INSERT INTO cache_stats (category, hits, misses, tokens_read_from_disk, io_tokens_saved, tokens_saved_to_llm, updated_at)
                    VALUES (?, 1, 0, 0, ?, ?, ?)
                    ON CONFLICT(category) DO UPDATE SET
                        hits = hits + 1,
                        io_tokens_saved = io_tokens_saved + ?,
                        tokens_saved_to_llm = tokens_saved_to_llm + ?,
                        updated_at = ?
                """,
                    (
                        category,
                        io_tokens_saved,
                        context_tokens,
                        time.time(),
                        io_tokens_saved,
                        context_tokens,
                        time.time(),
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO cache_stats (category, hits, misses, tokens_read_from_disk, updated_at)
                    VALUES (?, 0, 1, 0, ?)
                    ON CONFLICT(category) DO UPDATE SET
                        misses = misses + 1,
                        updated_at = ?
                """,
                    (category, time.time(), time.time()),
                )
            if tokens_read:
                conn.execute(
                    """
                    INSERT INTO cache_stats (category, hits, misses, tokens_read_from_disk, updated_at)
                    VALUES (?, 0, 0, ?, ?)
                    ON CONFLICT(category) DO UPDATE SET
                        tokens_read_from_disk = tokens_read_from_disk + ?,
                        updated_at = ?
                """,
                    (category, tokens_read, time.time(), tokens_read, time.time()),
                )

            # Per-agent stats (optional — explicit param or TOOLRECALL_AGENT_ID env var)
            resolved_agent_id = (
                agent_id
                or os.environ.get("TOOLRECALL_AGENT_ID")
                or os.environ.get("TOOLRECALL_AGENT")
            )
            if resolved_agent_id and (not tokens_not_sent_measured or category == "spill"):
                _upsert_agent_stats(
                    conn,
                    agent_id=resolved_agent_id,
                    category=category,
                    hit=hit,
                    tokens_saved=io_tokens_saved,
                    context_tokens=context_tokens,
                    tokens_read=tokens_read,
                )

            # Access log — only record entries with a meaningful path
            # (skip noise like terminal, mcp, api, browser cache hits without paths)
            if path:
                conn.execute(
                    """
                    INSERT INTO access_log (category, path, hit, tokens, cached_at, client, agent_id, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        category,
                        path,
                        1 if hit else 0,
                        # Stub events (tokens_not_sent_measured) are miss-row
                        # entries whose token count must NOT touch the
                        # disk-read counter — surface them in access_log for
                        # per-day trend only.
                        (io_tokens_saved or tokens_not_sent_measured)
                        if hit
                        else (tokens_read if tokens_read else tokens_not_sent_measured),
                        time.time(),
                        client,
                        resolved_agent_id,
                        source or None,
                    ),
                )
                # Access-log prune: at most once per interval. Banks what it
                # drops into access_log_banked (MOVE, never destroy — see
                # _prune_access_log), so per-day history outlives the window.
                global _LAST_ACCESS_PRUNE
                _prune_now = time.time()
                if _prune_now - _LAST_ACCESS_PRUNE >= _ACCESS_PRUNE_INTERVAL:
                    _LAST_ACCESS_PRUNE = _prune_now
                    _prune_access_log(conn)
    except Exception as e:
        warnings.warn(f"ToolRecall: failed to record stats: {e}")


def _record_tokens_read_from_disk(
    category: str,
    tokens: int,
    is_new_file: bool = True,
    uncacheable: bool = False,
    agent_id: str | None = None,
):
    """Record tokens read from disk.

    Args:
        category: Cache category name
        tokens: Estimated token count of the content
        is_new_file: True = content was never in cache or mtime changed
                      (counts toward tokens_read_from_disk).
                      False = content was in SQLite but not in-memory
                      (don't double-count — already counted on first read).
        uncacheable: True = ttl=0/never-cache read. These go to the separate
                      tokens_read_uncacheable bucket — NO cache could ever
                      have served them, so counting them in the cacheable
                      denominator produced bogus savings ratios (the
                      2026-09 "2%" artifact).
        agent_id: Optional agent identity for per-agent stats tracking.
    """
    if tokens <= 0:
        return
    target_col = "tokens_read_uncacheable" if uncacheable else "tokens_read_from_disk"
    try:
        with _engine_db._db() as conn:
            if is_new_file:
                conn.execute(
                    f"""
                    INSERT INTO cache_stats (category, hits, misses, {target_col})
                    VALUES (?, 0, 0, ?)
                    ON CONFLICT(category) DO UPDATE SET
                        {target_col} = {target_col} + ?,
                        updated_at = ?
                """,
                    (category, tokens, tokens, time.time()),
                )
                resolved_agent_id = (
                    agent_id
                    or os.environ.get("TOOLRECALL_AGENT_ID")
                    or os.environ.get("TOOLRECALL_AGENT")
                )
                if resolved_agent_id and not uncacheable:
                    conn.execute(
                        """
                        INSERT INTO agent_cache_stats (
                            agent_id, category, hits, misses, tokens_read_from_disk,
                            tokens_saved, context_tokens_saved, updated_at
                        )
                        VALUES (?, ?, 0, 0, ?, 0, 0, ?)
                        ON CONFLICT(agent_id, category) DO UPDATE SET
                            tokens_read_from_disk = tokens_read_from_disk + ?,
                            updated_at = ?
                        """,
                        (resolved_agent_id, category, tokens, time.time(), tokens, time.time()),
                    )
            else:
                conn.execute(
                    f"""
                    INSERT INTO cache_stats (category, hits, misses, {target_col})
                    VALUES (?, 0, 0, 0)
                    ON CONFLICT(category) DO UPDATE SET updated_at = ?
                """,
                    (category, time.time()),
                )
    except Exception as e:
        warnings.warn(f"ToolRecall: failed to record tokens read from disk: {e}")


def record_local_hits(entries) -> int:
    """Record a batch of shim LOCAL-hit serves (W2 T4).

    A local hit is a real cache serve that never reached the daemon — the
    whole point of the in-process fast path. Without this the hit counters
    would lose exactly the reads the fast path optimised: the savings story
    would silently shrink as the cache got faster, which is the "stats must
    not go blind" failure the design rejected.

    Deliberately mirrors the ``file_cache`` hit path one-for-one: same
    category, same io_tokens_saved, context_tokens only for agent_tool
    reads, same per-file hit bump. The shim cannot call ``_record`` itself
    (that would be one IPC per read and defeat the fast path), so it queues
    entries and flushes them in batches.

    Best-effort by contract: a malformed entry is skipped, never raised —
    accounting must not be able to break a file read.
    """
    if not isinstance(entries, (list, tuple)):
        return 0
    counted = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or "")
        if not path:
            continue
        try:
            tokens = int(entry.get("tokens") or 0)
        except (TypeError, ValueError):
            tokens = 0
        source = str(entry.get("source") or "")
        try:
            _record(
                "file_cache",
                hit=True,
                path=path,
                io_tokens_saved=tokens,
                context_tokens=tokens if source == "agent_tool" else 0,
                client=str(entry.get("client") or ""),
                agent_id=entry.get("agent_id"),
                source=source or None,
            )
        except Exception:
            # A counter must never fail a read; keep draining the batch so one
            # bad path cannot strand the rest.
            continue
        try:
            _bump_file_hits(_hash(path))
        except Exception:
            # Hit counters are diagnostics, not the read path: never fail the
            # drain. But a silently zeroed metric reads as "no hits", so log
            # it — the swallow audit freezes `pass`-only handlers, not this.
            log.debug("file-hits bump failed for %s", path, exc_info=True)
        counted += 1
    return counted


def get_stats() -> dict:
    """Get cache statistics with honest token accounting.

    ``tokens_served_from_cache`` (née ``io_tokens_saved``) is the real
    cumulative accumulator — each cache hit records the estimated token
    count of the content served, so this is the actual number of tokens
    served from cache instead of being re-read from disk.

    ``cached_content_tokens`` shows the estimated token size of ALL unique
    content in the file_cache (byte sum / 4 chars-per-token heuristic) —
    a measure of cache capacity, NOT savings.

    ``tokens_served_from_cache_cumulative`` preserves the raw DB
    accumulator for debugging. ``tokens_served_from_cache_adjusted``
    (file_cache only) re-counts based on SQLite re-reads only, excluding
    the first unavoidable disk read per file — mirrors
    bench/cache_honest.py logic.
    ``tokens_not_sent_to_llm`` tracks only agent-tool-initiated reads
    (tagged with source="agent_tool") — tokens that never entered the LLM
    context. It IS the same number as ``tokens_saved_to_llm``.

    Canonical names (2026-09-26 rename) — the DB column and the JSON key are
    now the same word, and the two savings concepts are cleanly split:
      ``io_tokens_saved``     — IO offload: tokens served from the cache
        instead of being re-read from disk / re-fetched (latency metric).
      ``tokens_saved_to_llm`` — tokens that never entered the LLM context
        (the cost/savings metric).
    Older spellings remain as back-compat aliases: ``tokens_served_from_cache``
    / ``tokens_not_read_from_disk`` (= io_tokens_saved) and
    ``tokens_not_sent_to_llm`` (= tokens_saved_to_llm). The ambiguous
    ``context_tokens_saved`` / ``tokens_saved`` names are gone (DB migration
    renames the columns in place).
    """
    stats: dict[str, Any] = {}
    try:
        with _engine_db._db() as conn:
            # Lifetime view: the GC banks the four counters it resets for idle
            # categories (cache_stats_banked), so a total a user cares about
            # cannot be destroyed by housekeeping. Table check instead of
            # try/except: a missing table on a pre-migration DB is expected,
            # and a swallowed exception here would hide real read errors.
            banked: dict[str, tuple] = {}
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cache_stats_banked'"
            ).fetchone():
                bank_cols = {r[1] for r in conn.execute("PRAGMA table_info(cache_stats_banked)")}
                # "0" keeps this readable on a bank table from an older build
                # that has no ctx column yet (the migration adds it, but a
                # read-only or not-yet-migrated DB must not break the view).
                _ctx_col = "tokens_saved_to_llm" if "tokens_saved_to_llm" in bank_cols else "0"
                # Same guard for the two axes reset_stats() also moves. Kept as
                # trailing SELECT columns on purpose: the first seven tuple
                # slots (hits, misses, read, io, ctx, banked_at, bank_count)
                # must keep their meaning for the lifetime_* fields below.
                _unc_col = (
                    "tokens_read_uncacheable" if "tokens_read_uncacheable" in bank_cols else "0"
                )
                _meas_col = (
                    "tokens_not_sent_measured" if "tokens_not_sent_measured" in bank_cols else "0"
                )
                banked = {
                    r[0]: (r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9])
                    for r in conn.execute(
                        "SELECT category, hits, misses, tokens_read_from_disk,"
                        " io_tokens_saved, " + _ctx_col + ","
                        " banked_at, bank_count,"
                        " " + _unc_col + ", " + _meas_col + " FROM cache_stats_banked"
                    )
                }
            for row in conn.execute("SELECT * FROM cache_stats"):
                total = row["hits"] + row["misses"]
                b = banked.get(row["category"], (0, 0, 0, 0, 0, None, 0, 0, 0))
                measured = (
                    row["tokens_not_sent_measured"]
                    if "tokens_not_sent_measured" in row.keys()
                    else 0
                )
                lifetime_hits = row["hits"] + b[0]
                lifetime_misses = row["misses"] + b[1]
                lifetime_total = lifetime_hits + lifetime_misses
                stats[row["category"]] = {
                    "hits": row["hits"],
                    "misses": row["misses"],
                    "tokens_served_from_disk": row["tokens_read_from_disk"],
                    # Names describe WHAT HAPPENED TO THE TOKENS, not what
                    # the cache did internally:
                    #   tokens_served_from_cache — tokens served from the
                    #     cache instead of from disk (latency/IO metric).
                    #   tokens_served_from_disk  — tokens actually read
                    #     from disk on cacheable misses (miss denominator).
                    #   tokens_read_uncacheable  — ttl=0 reads; NO cache
                    #     could serve them, kept OUT of the miss denominator
                    #     (the 2026-09 "2% savings" artifact).
                    #   tokens_not_sent_to_llm   — tokens that never entered
                    #     the LLM context (actual cost/savings metric; only
                    #     agent-tool reads can drop content from context).
                    "tokens_read_uncacheable": row["tokens_read_uncacheable"]
                    if "tokens_read_uncacheable" in row.keys()
                    else 0,
                    "tokens_served_from_cache": row["io_tokens_saved"],
                    "tokens_served_from_cache_cumulative": row["io_tokens_saved"],
                    # Canonical names (2026-09-26): same word in DB and JSON.
                    "io_tokens_saved": row["io_tokens_saved"],
                    "tokens_saved_to_llm": row["tokens_saved_to_llm"],
                    "tokens_not_sent_to_llm": row["tokens_saved_to_llm"],
                    # Lifetime = live + banked. The live columns are what
                    # happened since the last GC reset; these are what happened
                    # ever. Both are honest; a reader who wants "total" reads
                    # these, and never has to wonder whether housekeeping
                    # silently dropped a number (it did, until 2026-10-03).
                    "lifetime_hits": row["hits"] + b[0],
                    "lifetime_misses": row["misses"] + b[1],
                    "lifetime_tokens_read_from_disk": row["tokens_read_from_disk"] + b[2],
                    "lifetime_io_tokens_saved": row["io_tokens_saved"] + b[3],
                    "banked_io_tokens_saved": b[3],
                    # Same banking guarantee for the ctx axis. It used to be
                    # reset without being banked, so the lifetime view could
                    # report MORE context savings than IO offload — impossible,
                    # since ctx savings are a subset of IO offload.
                    "lifetime_tokens_saved_to_llm": row["tokens_saved_to_llm"] + b[4],
                    "banked_tokens_saved_to_llm": b[4],
                    "banked_at": b[5],
                    "bank_count": b[6],
                    # The two axes reset_stats() moves but the GC leaves alone:
                    # without a lifetime field a reset would drop them from the
                    # report entirely (the measured axis is the only wire-level
                    # verified savings number there is).
                    "lifetime_tokens_read_uncacheable": (
                        (
                            row["tokens_read_uncacheable"]
                            if "tokens_read_uncacheable" in row.keys()
                            else 0
                        )
                        + b[7]
                    ),
                    "lifetime_tokens_not_sent_measured": measured + b[8],
                    "banked_tokens_not_sent_measured": b[8],
                    # MEASURED tier — wire-verified (bridge replaced the
                    # content with a stub). Never an estimate; independent
                    # of any checkpoint/hint state.
                    "tokens_not_sent_measured": measured,
                    # Back-compat aliases (v0.10.x → v0.11+).
                    "tokens_read_from_disk": row["tokens_read_from_disk"],
                    "tokens_not_read_from_disk": row["io_tokens_saved"],
                    "tokens_not_read_from_disk_cumulative": row["io_tokens_saved"],
                    # tokens_saved_to_llm is emitted with the canonical block above.
                    "updated_at": row["updated_at"],
                    # An empty window observed NOTHING — "0%" would claim a
                    # measured all-miss rate that never happened (a fresh
                    # reset reads 0% next to a lifetime 96%, which is exactly
                    # the confusion this avoids). "-" matches the TUI, which
                    # has rendered an empty window as "-" all along.
                    "hit_rate": f"{row['hits'] / total * 100:.0f}%" if total > 0 else "-",
                    "lifetime_hit_rate": (
                        f"{lifetime_hits / lifetime_total * 100:.0f}%"
                        if lifetime_total > 0
                        else "-"
                    ),
                }
                if row["category"] == "file_cache":
                    total_bytes = conn.execute(
                        "SELECT COALESCE(SUM(size), 0) FROM file_cache"
                    ).fetchone()[0]
                    stats[row["category"]]["cached_content_tokens"] = total_bytes // 4
                    stats[row["category"]]["unique_files"] = conn.execute(
                        "SELECT COUNT(*) FROM file_cache"
                    ).fetchone()[0]
                    # Adjusted tokens_served_from_cache: net savings after subtracting unavoidable
                    # first-read disk I/O. This is the honest signal — how many tokens
                    # the cache actually served beyond the one mandatory read per file.
                    # Mirrors bench/cache_honest.py philosophy.
                    raw_saved = stats[row["category"]].get("tokens_served_from_cache", 0)
                    disk_read = stats[row["category"]].get("tokens_served_from_disk", 0)
                    stats[row["category"]]["tokens_served_from_cache_adjusted"] = max(
                        0, raw_saved - disk_read
                    )
                    # Back-compat alias
                    stats[row["category"]]["tokens_not_read_from_disk_adjusted"] = stats[
                        row["category"]
                    ]["tokens_served_from_cache_adjusted"]
                if row["category"] == "llm_passthrough":
                    stats[row["category"]]["non_replayable_by_design"] = True
                    stats[row["category"]]["denominator_note"] = (
                        "POST chat/completions & messages (non-replayable conversational turns)"
                    )
                elif row["category"] == "file_cache_internal":
                    stats[row["category"]]["non_replayable_by_design"] = True
                    stats[row["category"]]["denominator_note"] = (
                        "Non-agent / shim ttl=0 serve-through reads (not LLM-bound)"
                    )
                if row["category"] in ("llm_passthrough", "file_cache_internal"):
                    stats[row["category"]]["savings_scope"] = "non_replayable_passthrough"
                elif row["category"] in _MONEY_CATEGORIES:
                    stats[row["category"]]["measured_tier"] = True
                    stats[row["category"]]["savings_scope"] = "llm_wire_verified"
                elif row["category"] == "api_cache":
                    stats[row["category"]]["savings_scope"] = "llm_replay_and_io"
                else:
                    stats[row["category"]]["savings_scope"] = "local_io"
            for t in [
                "file_cache",
                "skill_cache",
                "terminal_cache",
                "script_cache",
                "code_cache",
                "mcp_cache",
                "browser_cache",
            ]:
                r = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()
                stats[f"{t}_entries"] = r[0]
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite stats failed: {e}")

    # Zero tokens_saved_to_llm when the agent can't drop content.
    # The DB still holds the cumulative value, but reporting it as
    # "saved" is misleading when emit_context_hints is off.
    # Load config once — re-parsing TOML every call is wasteful.
    try:
        from toolrecall.config import load_config as _load_config

        _cfg = _load_config()
        _hints_on = _cfg.mcp_emit_context_hints
    except Exception:
        _hints_on = True  # safe default — don't zero if config broken
    if not _hints_on:
        for _cat in stats:
            if isinstance(stats[_cat], dict):
                for _key in (
                    "tokens_not_sent_to_llm",
                    "tokens_saved_to_llm",
                    "lifetime_tokens_saved_to_llm",
                    "banked_tokens_saved_to_llm",
                ):
                    if _key in stats[_cat]:
                        stats[_cat][_key] = 0

    stats["memory_file_entries"] = len(_file_cache)
    stats["memory_used_mb"] = round(_file_cache.memory_bytes() / (1024 * 1024), 2)
    stats["memory_max_mb"] = MAX_MEMORY_MB
    with _skill_cache_lock:
        stats["memory_skill_entries"] = len(_skill_cache)

    # Recent access log (last 20 entries)
    try:
        with _engine_db._db() as conn:
            rows = conn.execute(
                "SELECT category, path, hit, tokens, cached_at "
                "FROM access_log ORDER BY cached_at DESC LIMIT 20"
            ).fetchall()
            stats["recent"] = [
                {
                    "category": r["category"],
                    "path": r["path"],
                    "hit": bool(r["hit"]),
                    "tokens": r["tokens"],
                    "since_status": f"{time.time() - r['cached_at']:.1f}s",
                    "cached_at": datetime.fromtimestamp(r["cached_at"]).isoformat(),
                }
                for r in rows
            ]
    except Exception:
        stats["recent"] = []

    # Storage backend info — delegated so cache.py stays backend-agnostic
    try:
        from toolrecall.storage import stats_info

        stats.update(stats_info(config))
    except Exception:
        stats["storage_backend"] = "unknown"
        stats["sync_enabled"] = False
        stats["sync_url"] = None
        stats["sync_interval"] = None

    # Access-log window coverage — the fact a consumer needs to refuse a false
    # zero. `window_start_ts` past the start of a day means that day's rows were
    # pruned: report "unmeasurable", not "0 saved". Money-tier coverage is
    # reported separately because those rows are capped by TIME, not by the row
    # count (see _prune_access_log).
    _cov_keep = int(_ACCESS_LOG_KEEP)
    _cov_money_days = float(_ACCESS_LOG_MONEY_KEEP_DAYS)
    try:
        _cov_keep = int(_engine_db.config.get("cache", "access_log_keep", default=_ACCESS_LOG_KEEP))
        _cov_money_days = float(
            _engine_db.config.get(
                "cache", "access_log_money_keep_days", default=_ACCESS_LOG_MONEY_KEEP_DAYS
            )
        )
        with _engine_db._db() as conn:
            lo, hi, n = conn.execute(
                "SELECT MIN(cached_at), MAX(cached_at), COUNT(*) FROM access_log"
            ).fetchone()
            mlo, mn = conn.execute(
                f"SELECT MIN(cached_at), COUNT(*) FROM access_log WHERE category IN ({_MONEY_SQL})"
            ).fetchone()
            banked_days = 0
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='access_log_banked'"
            ).fetchone():
                banked_days = conn.execute(
                    "SELECT COUNT(DISTINCT day) FROM access_log_banked"
                ).fetchone()[0]
        stats["access_log"] = {
            "rows": int(n or 0),
            "window_start_ts": float(lo) if lo else None,
            "window_end_ts": float(hi) if hi else None,
            "money_rows": int(mn or 0),
            "money_window_start_ts": float(mlo) if mlo else None,
            "keep": _cov_keep,
            "money_keep_days": _cov_money_days,
            "banked_days": int(banked_days or 0),
        }
    except Exception as e:
        warnings.warn(f"ToolRecall: access_log coverage query failed: {e}")
        stats["access_log"] = {
            "rows": 0,
            "window_start_ts": None,
            "window_end_ts": None,
            "money_rows": 0,
            "money_window_start_ts": None,
            "keep": _cov_keep,
            "money_keep_days": _cov_money_days,
            "banked_days": 0,
        }

    stats["metric_tiers"] = {
        "local_io": "io_tokens_saved (disk/subprocess I/O avoided; NOT LLM prompt savings)",
        "llm_estimate": (
            "tokens_saved_to_llm / tokens_not_sent_to_llm "
            "(agent_tool cache hits; still enters LLM context unless stubbed or dropped)"
        ),
        "llm_wire_verified": (
            "tokens_not_sent_measured (stubs, deltas, incremental tails, spills) "
            "and proxy_usage.csv / Working-Set waves"
        ),
    }

    from toolrecall.telemetry.local_metrics import (
        _empty_mcp_health,
        _empty_security_summary,
        cache_internals_snapshot,
        mcp_health_summary,
        security_events_summary,
    )

    try:
        stats["cache_internals"] = cache_internals_snapshot()
    except Exception as e:
        log.debug("cache_internals_snapshot failed: %s", e)
        stats["cache_internals"] = {"available": False, "lru": {}, "swr": {}, "db_lock": {}}
    try:
        stats["security_events"] = security_events_summary(days=1.0)
    except Exception as e:
        log.debug("security_events_summary failed: %s", e)
        stats["security_events"] = _empty_security_summary(1.0)
    try:
        stats["mcp_health"] = mcp_health_summary()
    except Exception as e:
        log.debug("mcp_health_summary failed: %s", e)
        stats["mcp_health"] = _empty_mcp_health()

    return stats


def get_agent_stats(agent_id: str | None = None) -> list[dict]:
    """Query per-agent cache stats from agent_cache_stats.

    Args:
        agent_id: Optional filter — return only this agent's rows.
                  When None, returns all agents.

    Returns:
        List of dicts with keys: agent_id, category, hits, misses,
        tokens_read_from_disk, tokens_saved, context_tokens_saved, updated_at.
        Empty list when no agent stats have been recorded.
    """
    try:
        with _engine_db._db() as conn:
            if agent_id:
                rows = conn.execute(
                    "SELECT * FROM agent_cache_stats WHERE agent_id = ? ORDER BY category",
                    (agent_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM agent_cache_stats ORDER BY agent_id, category"
                ).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        warnings.warn(f"ToolRecall: failed to query agent stats: {e}")
        return []


#: Every cache_stats column that accumulates over the window. reset_stats()
#: moves all of them into cache_stats_banked before zeroing the live row.
#: This is deliberately a superset of what garbage_collect() banks: the GC
#: resets only its idle-category columns and must leave the measured
#: bridge-stub axis and the uncacheable-read denominator alone (zeroing those
#: would blank the only wire-level verified savings headline), while a
#: user-requested reset zeroes the whole row.
_BANKED_COUNTERS = (
    "hits",
    "misses",
    "tokens_read_from_disk",
    "io_tokens_saved",
    "tokens_saved_to_llm",
    "tokens_read_uncacheable",
    "tokens_not_sent_measured",
)


def _ensure_cache_stats_banked(conn) -> set:
    """Create the bank table; add any counter column an older build lacks.

    Self-sufficient on a pre-migration DB: a missing table or a table created
    before a column existed must never abort the caller (same guard style as
    the GC's inline version). Returns the column set present afterwards.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cache_stats_banked ("
        " category TEXT PRIMARY KEY,"
        " hits INTEGER NOT NULL DEFAULT 0,"
        " misses INTEGER NOT NULL DEFAULT 0,"
        " tokens_read_from_disk INTEGER NOT NULL DEFAULT 0,"
        " io_tokens_saved INTEGER NOT NULL DEFAULT 0,"
        " tokens_saved_to_llm INTEGER NOT NULL DEFAULT 0,"
        " tokens_read_uncacheable INTEGER NOT NULL DEFAULT 0,"
        " tokens_not_sent_measured INTEGER NOT NULL DEFAULT 0,"
        " banked_at REAL,"
        " bank_count INTEGER NOT NULL DEFAULT 0)"
    )
    have = {r[1] for r in conn.execute("PRAGMA table_info(cache_stats_banked)")}
    for col in _BANKED_COUNTERS:
        if col not in have:
            conn.execute(
                f"ALTER TABLE cache_stats_banked ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0"
            )
            have.add(col)
    return have


def _bank_and_zero_cache_stats(conn, now: float) -> list:
    """Move every cache_stats counter into the bank, then zero the live row.

    The move SUMS rather than overwrites: a category already banked by an
    earlier reset or by the GC must accumulate, not lose the earlier total
    (bank_count records how often it moved). Returns the moved categories.
    """
    _ensure_cache_stats_banked(conn)
    cols = ", ".join(_BANKED_COUNTERS)
    placeholders = ", ".join(["?"] * len(_BANKED_COUNTERS))
    rows = conn.execute(f"SELECT category, {cols} FROM cache_stats").fetchall()
    for row in rows:
        conn.execute(
            f"INSERT INTO cache_stats_banked (category, {cols}, banked_at, bank_count)"
            f" VALUES (?, {placeholders}, ?, 1)"
            " ON CONFLICT(category) DO UPDATE SET "
            + ", ".join(f"{c} = {c} + excluded.{c}" for c in _BANKED_COUNTERS)
            + ", banked_at = excluded.banked_at, bank_count = bank_count + 1",
            (*row, now),
        )
    if rows:
        conn.execute(
            "UPDATE cache_stats SET "
            + ", ".join(f"{c} = 0" for c in _BANKED_COUNTERS)
            + ", updated_at = ?",
            (now,),
        )
    return [r[0] for r in rows]


def _bank_access_log_range(conn, predicate: str = "1=1", params: tuple = ()) -> int:
    """Move the access_log rows matching ``predicate`` into access_log_banked.

    The durable counterpart to the live window: per day/category/path counts
    keep every read and hit counted at a fraction of the rows — a MOVE, not a
    discard. Two callers: ``reset_stats()`` (predicate ``1=1``: the whole
    window) and ``_prune_access_log()`` (the rows the cap/horizon would drop).

    ``predicate`` is SQL over access_log built from literals + placeholders
    only; no caller passes user input. Returns the number of rows moved.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS access_log_banked ("
        " day TEXT NOT NULL,"
        " category TEXT NOT NULL,"
        " path TEXT NOT NULL DEFAULT '',"
        " reads INTEGER NOT NULL DEFAULT 0,"
        " hits INTEGER NOT NULL DEFAULT 0,"
        " misses INTEGER NOT NULL DEFAULT 0,"
        " tokens INTEGER NOT NULL DEFAULT 0,"
        " banked_at REAL,"
        " bank_count INTEGER NOT NULL DEFAULT 0,"
        " PRIMARY KEY (day, category, path))"
    )
    # INSERT ... SELECT with ON CONFLICT needs a WHERE clause: without one
    # SQLite parses the ON as a join condition and reports a syntax error.
    conn.execute(
        f"""
        INSERT INTO access_log_banked
            (day, category, path, reads, hits, misses, tokens, banked_at, bank_count)
        SELECT date(cached_at, 'unixepoch'),
               category,
               coalesce(path, ''),
               COUNT(*),
               SUM(hit),
               SUM(1 - hit),
               SUM(coalesce(tokens, 0)),
               ?,
               1
        FROM access_log
        WHERE {predicate}
        GROUP BY 1, 2, 3
        ON CONFLICT(day, category, path) DO UPDATE SET
            reads = reads + excluded.reads,
            hits = hits + excluded.hits,
            misses = misses + excluded.misses,
            tokens = tokens + excluded.tokens,
            banked_at = excluded.banked_at,
            bank_count = bank_count + 1
        """,
        (time.time(), *params),
    )
    cur = conn.execute(f"DELETE FROM access_log WHERE {predicate}", params)
    return int(cur.rowcount or 0)


def record_stub_decline(path: str, reason: str, tokens: int, agent_id: str | None = None) -> None:
    """Log one repeat read that was served in FULL (funnel loss side).

    Deliberately NOT routed through :func:`_record`: a decline is not a cache
    hit, a miss, a disk read or a stub, and folding it into ``cache_stats``
    would inflate exactly the counters the savings claims are built on. The
    row exists so the funnel can name the rail that withheld a stub —
    ``stub_declined`` category, ``client`` = ``decline:<reason>``.

    Reasons (stable names, see ``stub_core._fresh_reason``):
    ``first_send`` (this process had no copy yet — the honest first read),
    ``stale:ttl`` / ``stale:calls`` / ``stale:tokens`` (harness-horizon rails),
    ``armor`` (consecutive cap), ``rewrite`` (changed too much to diff),
    ``floor`` (below the byte floor), ``nokey``, ``disabled``.
    """
    if not path or tokens <= 0:
        return
    _ensure_db_integrity()
    try:
        with _engine_db._db() as conn:
            conn.execute(
                """
                INSERT INTO access_log (category, path, hit, tokens, cached_at, client, agent_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "stub_declined",
                    path,
                    0,
                    int(tokens),
                    time.time(),
                    f"decline:{reason}",
                    agent_id or None,
                ),
            )
    except Exception as e:  # noqa: BLE001 — reporting must never break a read
        warnings.warn(f"ToolRecall: failed to record stub decline: {e}")
        return
    # Pruning is opportunistic and separate: a prune failure must never undo a
    # row that is already committed (same ordering as _record's own gate).
    try:
        global _LAST_ACCESS_PRUNE
        now = time.time()
        if now - _LAST_ACCESS_PRUNE >= _ACCESS_PRUNE_INTERVAL:
            _LAST_ACCESS_PRUNE = now
            with _engine_db._db() as conn:
                _prune_access_log(conn)
    except Exception:  # noqa: BLE001
        pass


def _prune_access_log(conn) -> None:
    """Count-cap the work window and time-cap the money tier — banking both.

    Two rules, both "MOVE, never destroy" (see ``_bank_access_log_range``):

    1. Work rows (every category EXCEPT the money tier): keep the newest
       ``[cache] access_log_keep`` rows; everything below the cutoff id is
       banked into ``access_log_banked``, then deleted. The cutoff is derived
       from the window's own max(id) (O(1), no sort) and applied with a
       category filter, so interleaved money rows are never caught by it.
    2. Money-tier rows (mcp_dedup/mcp_delta/incremental_reads): NOT subject to
       the row cap — they are banked and dropped only once older than
       ``[cache] access_log_money_keep_days``. Without this the cap evicted
       per-day savings evidence within minutes on a busy DB (2026-11-29:
       51,340 rows = 26 minutes of swe-bench reads), so every consumer that
       prices a stub against a request silently read an empty history.
    """
    keep = int(_engine_db.config.get("cache", "access_log_keep", default=_ACCESS_LOG_KEEP))
    money_days = float(
        _engine_db.config.get(
            "cache", "access_log_money_keep_days", default=_ACCESS_LOG_MONEY_KEEP_DAYS
        )
    )

    max_row = conn.execute("SELECT MAX(id) FROM access_log").fetchone()
    if max_row and max_row[0] is not None and int(max_row[0]) > keep:
        min_work_row = conn.execute(
            f"SELECT id FROM access_log WHERE category NOT IN ({_MONEY_SQL}) ORDER BY id ASC LIMIT 1"
        ).fetchone()
        max_work_row = conn.execute(
            f"SELECT id FROM access_log WHERE category NOT IN ({_MONEY_SQL}) ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if min_work_row is not None and max_work_row is not None:
            min_work_id = int(min_work_row[0])
            max_work_id = int(max_work_row[0])
            target_cutoff = max_work_id - keep
            if target_cutoff >= min_work_id:
                cutoff = min(target_cutoff, min_work_id + _ACCESS_PRUNE_MAX_ROWS - 1)
                _bank_access_log_range(
                    conn, f"id <= ? AND category NOT IN ({_MONEY_SQL})", (cutoff,)
                )
                if target_cutoff > cutoff:
                    global _LAST_PRUNE_LAG_WARN
                    now = time.time()
                    if now - _LAST_PRUNE_LAG_WARN >= 600.0:
                        _LAST_PRUNE_LAG_WARN = now
                        log.warning(
                            "access_log prune is behind: %d rows over the %d-row window;"
                            " dropping at most %d rows per %ss interval (per-day history is"
                            " still banked, the live window is just longer)",
                            target_cutoff - min_work_id + 1,
                            keep,
                            _ACCESS_PRUNE_MAX_ROWS,
                            _ACCESS_PRUNE_INTERVAL,
                        )

    horizon = time.time() - money_days * 86400.0
    _bank_access_log_range(conn, f"category IN ({_MONEY_SQL}) AND cached_at < ?", (horizon,))


def _bank_access_log(conn) -> int:
    """Compact the whole access_log window into access_log_banked; drop the rows.

    Called by ``reset_stats()``: a reset used to DELETE this table, which
    silently destroyed the trend window — `toolrecall trend` aggregates
    access_log at query time and has no other source (see trend.py). Per
    day/category/path counts keep every read and hit counted at a fraction of
    the rows — a MOVE, not a discard.
    Returns the number of (day, category) buckets now on record.
    """
    _bank_access_log_range(conn, "1=1")
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM access_log_banked GROUP BY day, category)"
        ).fetchone()[0]
        or 0
    )


def reset_stats():
    """Reset the statistics *window* without destroying any history.

    MOVE, never destroy. Two silent wipes (2026-09-08/09) destroyed lifetime
    counters and the access_log trend window before anyone noticed, and the
    trend command has no other source — a reset blanked it silently. So:

      1. every cache_stats counter is moved into cache_stats_banked and the
         live row is zeroed: the window reads 0, the lifetime total
         (get_stats lifetime_*) still carries everything;
      2. the access_log window is compacted into access_log_banked before the
         raw rows go, so `toolrecall trend` still reaches back past a reset.

    Cache *entries* were never touched by this function and still aren't.

    AUDIT: every move is logged with the calling module — the 2026-09-10 wipe
    storm (17 resets in 5h) was attributable only by timestamp correlation.
    This must never happen silently again.
    """
    import traceback

    try:
        with _engine_db._db() as conn:
            window_rows = conn.execute("SELECT COUNT(*) FROM access_log").fetchone()[0]
            moved = _bank_and_zero_cache_stats(conn, time.time())
            buckets = _bank_access_log(conn)
        # Caller forensics: the 2026-09-10 wipe storm (17 resets in 5h) was
        # attributable only by timestamp correlation — the audit line named no
        # caller. Frame list is path/line/function only (payload-free, no
        # source text): enough to name the offending test/script immediately.
        caller_frames = " <- ".join(
            f"{fr.filename}:{fr.lineno}:{fr.name}" for fr in traceback.extract_stack()[-7:-1]
        )
        log.warning(
            "reset_stats: moved %d cache_stats row(s) into cache_stats_banked"
            " and compacted %d access_log row(s) into %d banked (day, category)"
            " bucket(s) — no lifetime total destroyed | caller should be an"
            " explicit user action | caller stack: %s",
            len(moved),
            window_rows,
            buckets,
            caller_frames,
        )
    except Exception as e:
        warnings.warn(f"ToolRecall: reset_stats failed: {e}")
