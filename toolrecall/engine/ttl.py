"""Shared TTL helpers for the cache layers.

- ``_max_file_bytes`` — largest file the file cache stores
  (``[cache].max_file_mb``, default 5).
- ``_swr_window`` — stale-while-revalidate window: an expired entry may be
  served while one background refresh runs (``[cache]
  .stale_while_revalidate``, default 0 = off).
- ``_adaptive_cfg`` / ``_next_ttl`` — adaptive TTL: when an entry is stored
  again, its TTL grows with its hit streak (``adaptive_factor`` per step, up to
  ``adaptive_max_ttl``), so frequently reused output lives longer
  (``[cache].adaptive_ttl``, default off).

Per-path file TTL rules live in ``toolrecall.ttl_policy``.
"""

import os

from toolrecall.engine import db as _engine_db

_POSIX_MODE = os.name != "nt"
BROWSER_CACHE_TTL = 86400  # 24 hours


def _max_file_bytes() -> int:
    """File-cache size cap in bytes, from [cache].max_file_mb (default 5).

    Reads the module-level ``config`` on every call, so a test that replaces
    ``cache.config`` takes effect at once — but that object is built once at
    import: a config-file or environment change needs a process restart.
    Rationale for the 5MB default lives on the config
    property (Config.max_file_mb): a 5MB text file already exceeds every
    mainstream context window, so caching beyond it would book savings that
    were never real context avoided.
    """
    try:
        mb = float(_engine_db.config.get("cache", "max_file_mb", default=5))
    except (TypeError, ValueError):
        mb = 5.0
    if mb <= 0 or mb > 2048:
        mb = 5.0
    return int(mb * 1024 * 1024)


def _swr_window() -> int:
    """Stale-while-revalidate window in seconds (0 = off, the default)."""
    try:
        return int(_engine_db.config.get("cache", "stale_while_revalidate", default=0) or 0)
    except (TypeError, ValueError):
        return 0


def _adaptive_cfg() -> tuple[bool, float, float]:
    """Return (adaptive_ttl, adaptive_factor, adaptive_max_ttl) from _engine_db.config."""
    enabled = bool(_engine_db.config.get("cache", "adaptive_ttl", default=False))

    def _num(key: str, default: float) -> float:
        try:
            return float(_engine_db.config.get("cache", key, default=default))
        except (TypeError, ValueError):
            return default

    return enabled, _num("adaptive_factor", 2.0), _num("adaptive_max_ttl", 86400)


def _next_ttl(base_ttl: int, row) -> int:
    """Effective TTL for a re-store: adaptive stretch by hit streak, else base."""
    adaptive, factor, cap = _adaptive_cfg()
    if not adaptive or row is None:
        return base_ttl
    from toolrecall.ttl_policy import adaptive_ttl

    streak = row["hit_streak"] if "hit_streak" in row.keys() else 0
    return int(adaptive_ttl(base_ttl, streak, factor, cap))
