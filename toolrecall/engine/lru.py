"""In-memory LRU caches — the first lookup tier in front of SQLite.

``LRUCache`` is a thread-safe ordered dict that tracks the byte size of what
it holds and evicts least-recently-used entries past its budget
(``[cache].max_memory_mb`` for files). The module-level instances (files,
skills, …) are shared by the ``caching`` facades. ``_bump_file_hits`` counts a
RAM hit on the persisted ``file_cache`` row so hit counts survive restarts.
"""

import warnings
from collections import OrderedDict
from threading import Lock

from toolrecall.engine import db as _engine_db

# ─── In-memory file cache with LRU ──────────────────────────

MAX_MEMORY_MB = _engine_db.config.get(
    "cache", "max_memory_mb", default=20
)  # Default 20 MB (∼model context window)
MAX_MEMORY_BYTES = MAX_MEMORY_MB * 1024 * 1024


class LRUCache:
    """Thread-safe LRU dict with byte-size tracking."""

    def __init__(self, max_bytes: int):
        self._data: OrderedDict[str, dict] = OrderedDict()
        self._lock = Lock()
        self._current_bytes = 0
        self._max_bytes = max_bytes
        self._evictions = 0
        self._evicted_bytes = 0
        self._hits = 0
        self._misses = 0

    def get(self, key: str):
        with self._lock:
            if key not in self._data:
                self._misses += 1
                return None
            self._hits += 1
            self._data.move_to_end(key)  # LRU: mark as recently used
            return self._data[key]

    def put(self, key: str, value: dict):
        size = len(value.get("content", ""))
        with self._lock:
            # If key exists, subtract old size first
            if key in self._data:
                old = self._data[key]
                self._current_bytes -= len(old.get("content", ""))
            # Evict until under limit
            while self._current_bytes + size > self._max_bytes and len(self._data) > 0:
                oldest_key, oldest_val = self._data.popitem(last=False)
                evicted_len = len(oldest_val.get("content", ""))
                self._current_bytes -= evicted_len
                self._evictions += 1
                self._evicted_bytes += evicted_len
            self._data[key] = value
            self._data.move_to_end(key)
            self._current_bytes += size

    def remove(self, key: str):
        with self._lock:
            if key in self._data:
                self._current_bytes -= len(self._data[key].get("content", ""))
                del self._data[key]

    def clear(self):
        with self._lock:
            self._data.clear()
            self._current_bytes = 0

    def __len__(self):
        with self._lock:
            return len(self._data)

    def memory_bytes(self):
        with self._lock:
            return self._current_bytes

    def stats(self) -> dict:
        """Return LRU occupancy, capacity, hit/miss, and eviction counters."""
        with self._lock:
            return {
                "entries": len(self._data),
                "memory_bytes": int(self._current_bytes),
                "memory_mb": round(self._current_bytes / 1048576, 2),
                "max_bytes": int(self._max_bytes),
                "max_mb": round(self._max_bytes / 1048576, 2),
                "utilization_pct": (
                    round(100.0 * self._current_bytes / self._max_bytes, 1)
                    if self._max_bytes > 0
                    else 0.0
                ),
                "evictions": int(self._evictions),
                "evicted_bytes": int(self._evicted_bytes),
                "ram_hits": int(self._hits),
                "ram_misses": int(self._misses),
            }

    def reset_stats(self) -> None:
        """Zero LRU hit, miss, and eviction counters."""
        with self._lock:
            self._evictions = 0
            self._evicted_bytes = 0
            self._hits = 0
            self._misses = 0


_file_cache: LRUCache = LRUCache(MAX_MEMORY_BYTES)


_skill_cache: dict[str, dict] = {}
_skill_cache_lock = Lock()


def _bump_file_hits(path_hash: str | None) -> None:
    """Count one cache serve on the persisted file_cache row.

    The column is what per-file honesty tooling reads (bench/cache_honest.py
    classifies ``hits == 1`` as "read from disk once" vs ``hits > 1`` as
    "re-served"), so it must move — before 2026-10-27 it was stored at 1 and
    never touched again, which made every re-read invisible. Sibling caches
    (terminal/mcp/api) maintain theirs the same way.

    Same-transaction note: callers invoke this right after ``_record()``, so
    the write joins the transaction that already logged the hit — one extra
    UPDATE, no extra commit. Best-effort: a failed bump must not fail the read.
    """
    if not path_hash:
        return
    try:
        with _engine_db._db() as conn:
            conn.execute(
                "UPDATE file_cache SET hits = hits + 1 WHERE path_hash = ?",
                (path_hash,),
            )
    except Exception as e:
        warnings.warn(f"ToolRecall: file hit-counter update failed: {e}")
