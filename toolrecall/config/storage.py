"""``Config`` properties for paths, the storage backend, recall/spill and cache
size limits.

- ``[paths]`` — ``cache_db``, ``knowledge_db``, ``skill_dirs``,
  ``agent_home``, ``data_dir`` (agent-home detection via ``home_dirs``).
- ``[storage]`` — ``backend`` (``sqlite`` | ``libsql`` | ``libsql-sync``),
  ``libsql_db``, Turso sync (``sync_enabled``, ``sync_url``, ``sync_token``,
  ``sync_interval``, ``turso_api_base``).
- ``[recall]`` — ``enabled``, ``ttl``; ``[spill]`` — ``enabled``,
  ``max_bytes``, ``ttl``, ``compact``, ``tools``, ``exclude_tools``,
  ``file_dir``.
- ``[cache]`` limits — ``file_ttl``, ``max_file_mb``,
  ``api_cache_max_body_mb``, ``terminal_default_ttl``.
"""

import os
from typing import TYPE_CHECKING, Any

from toolrecall.config.defaults import API_CACHE_MAX_BODY_MB_DEFAULT


class StorageConfigMixin:
    """Path, storage backend, Recall, and cache-limit properties for ``Config``."""

    if TYPE_CHECKING:

        def get(self, *keys: Any, default: Any = None) -> Any: ...

    @property
    def cache_db(self) -> str:
        return self.get("paths", "cache_db", default="~/.toolrecall/cache.db")

    @property
    def knowledge_db(self) -> str:
        return self.get("paths", "knowledge_db", default="~/.toolrecall/knowledge.db")

    @property
    def agent_home(self) -> str:
        """Resolve the agent home directory.

        Priority:
          1. AGENT_HOME env var
          2. TOOLRECALL_AGENT_HOME env var
          3. config [paths].agent_home setting
          4. ~/.hermes (backward compat, generic fallback)

        Agents should set AGENT_HOME so ToolRecall finds skills,
        configs, and memories correctly.
        """
        from toolrecall.home_dirs import agent_home_default, agent_home_from_env

        env = agent_home_from_env()
        if env:
            return env
        cfg = self.get("paths", "agent_home", default=None)
        if cfg:
            return os.path.expanduser(cfg)
        return agent_home_default()

    @property
    def data_dir(self) -> str:
        """Where ToolRecall keeps its own state (cursors, metrics, health files).

        Priority:
          1. TOOLRECALL_DATA_DIR env var
          2. config [paths].data_dir setting
          3. ~/.toolrecall

        Consumers: the shim's default exclude list (these files are rewritten by
        ToolRecall's own cron scripts and never cache-hit) and any new tool that
        needs a product-owned scratch/state location.
        """
        from toolrecall.home_dirs import data_dir_default, data_dir_from_env

        env = data_dir_from_env()
        if env:
            return env
        cfg = self.get("paths", "data_dir", default=None)
        if cfg:
            return os.path.expanduser(cfg)
        return data_dir_default()

    @property
    def skill_dirs(self) -> list:
        """Directories to search for skills.

        Priority:
          1. TOOLRECALL_SKILL_DIRS env var (comma-separated)
          2. config [paths].skill_dirs
          3. agent_home/skills (default)

        Returns list of expanded, absolute paths.
        """
        raw = self.get("paths", "skill_dirs", default=None)
        if raw:
            if isinstance(raw, list):
                return [os.path.expanduser(p) for p in raw]
            if isinstance(raw, str):
                return [os.path.expanduser(p) for p in raw.split(",")]
        # Default: agent_home/skills
        return [os.path.join(self.agent_home, "skills")]

    # ─── Storage Configuration ────────────────────────

    @property
    def storage_backend(self) -> str:
        """Storage backend for caching. Default: 'sqlite'. Future: 'redis', 'postgres'."""
        val = self.get("storage", "backend", default="sqlite")
        return str(val).lower() if val else "sqlite"

    @property
    def libsql_db_path(self) -> str:
        """Path to libSQL database file. Defaults to a separate file from sqlite3 cache.db."""
        val = self.get("storage", "libsql_db", default=None)
        if val:
            return os.path.expanduser(val)
        # Separate file so switching back to sqlite3 doesn't corrupt cache
        base = os.path.dirname(os.path.expanduser(self.cache_db))
        return os.path.join(base, "cache-libsql.db")

    @property
    def libsql_sync_url(self) -> str | None:
        """Turso sync URL for libSQL embedded replica (optional)."""
        val = self.get("storage", "sync_url", default=None)
        return val.strip() if val else None

    @property
    def libsql_sync_token(self) -> str | None:
        """Turso auth token for libSQL sync (optional)."""
        val = self.get("storage", "sync_token", default=None)
        return val.strip() if val else None

    @property
    def libsql_sync_interval(self) -> int:
        """Seconds between libSQL sync rounds. 0 = disabled. Default: 60."""
        return int(self.get("storage", "sync_interval", default=60))

    @property
    def libsql_sync_enabled(self) -> bool:
        """Master switch for Turso Cloud sync. Default: False (opt-in).

        Sync replicates the entire cache (file contents, terminal output,
        MCP responses) to Turso Cloud, so it must be explicitly enabled --
        having sync_url/sync_token configured is NOT enough.
        Env override: TOOLRECALL_SYNC_ENABLED=true
        """
        val = self.get("storage", "sync_enabled", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    @property
    def recall_enabled(self) -> bool:
        """Enable the recall tier (lossless-recoverable eviction).

        Opt-in, default OFF — absent/present-but-false is disabled. Env
        override: TOOLRECALL_RECALL_ENABLED=true
        """
        val = self.get("recall", "enabled", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    @property
    def recall_ttl(self) -> float:
        """Seconds until a recalled block expires (0 = never expire).

        Default 0 (never expire) — preserves current behavior until the
        tier is enabled and a TTL is set. Env override: TOOLRECALL_RECALL_TTL
        """
        val = self.get("recall", "ttl", default=0)
        try:
            return float(val or 0)
        except (TypeError, ValueError):
            return 0.0

    @property
    def spill_enabled(self) -> bool:
        """Enable spill-at-write-time output blobs (opt-in, default OFF).

        Env override: TOOLRECALL_SPILL_ENABLED=true
        """
        val = self.get("spill", "enabled", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    @property
    def spill_compact(self) -> bool:
        """Prefer ``toolrecall.compact`` semantic summaries inside spilled previews.

        Env override: TOOLRECALL_SPILL_COMPACT=true
        """
        val = self.get("spill", "compact", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    @property
    def spill_max_bytes(self) -> int:
        """Byte threshold above which tool outputs spill to ``recall_cache`` (min 512)."""
        val = self.get("spill", "max_bytes", default=4096)
        if isinstance(val, bool) or val is None:
            return 4096
        try:
            return max(512, int(val))
        except (TypeError, ValueError):
            return 4096

    @property
    def spill_ttl(self) -> float:
        """Seconds before spilled blobs expire (default 86400; 0 = never)."""
        val = self.get("spill", "ttl", default=86400.0)
        if isinstance(val, bool) or val is None:
            return 86400.0
        try:
            return max(0.0, float(val))
        except (TypeError, ValueError):
            return 86400.0

    @property
    def spill_tools(self) -> frozenset[str] | None:
        """Optional tool allowlist overriding ``spill.DEFAULT_SPILL_TOOLS``."""
        val = self.get("spill", "tools", default=None)
        if isinstance(val, (list, tuple, set, frozenset)):
            return frozenset(str(x).strip() for x in val if str(x).strip())
        return None

    @property
    def spill_exclude_tools(self) -> frozenset[str]:
        """Additional tool names excluded from spilling."""
        val = self.get("spill", "exclude_tools", default=None)
        if isinstance(val, (list, tuple, set, frozenset)):
            return frozenset(str(x).strip() for x in val if str(x).strip())
        return frozenset()

    @property
    def spill_file_dir(self) -> str | None:
        """Optional directory where spilled full outputs are also saved as readable files."""
        val = self.get("spill", "file_dir", default=None)
        if not val or not isinstance(val, str) or not val.strip():
            return None
        return os.path.expanduser(val.strip())

    @property
    def turso_api_base(self) -> str:
        """Turso Platform API base URL. Customizable for self-hosted/proxy.
        Default: https://api.turso.tech
        """
        val = self.get("storage", "turso_api_base", default=None)
        # strip + rstrip("/"): a trailing slash in config would otherwise
        # produce "https://base//v1/..." URLs; empty string falls back too.
        return val.strip().rstrip("/") if val and val.strip() else "https://api.turso.tech"

    @property
    def file_ttl(self) -> int:
        return self.get("cache", "file_ttl", default=-1)

    @property
    def max_file_mb(self) -> float:
        """Maximum file size the cache layer will read/cache, in MB.

        Default: 5 MB (~1.2M tokens). Rationale:
          - A 5MB text file already exceeds every mainstream context window,
            so content beyond it can never be *consumed* by the model — a
            cache "hit" on it would book savings that were never real context
            avoided, inflating reported metrics.
          - Giant rows re-inserted per turn were a diagnosed driver of
            cache-db slowdowns; the cap keeps transcripts/log-sized files
            out of SQLite while honest large-file caching happens below it.

        Configured via [cache].max_file_mb in toolrecall.toml or the
        TOOLRECALL_MAX_FILE_MB env var. Raise deliberately (e.g. for
        large-file benchmark arms), never as a blanket default change.
        """
        raw = self.get("cache", "max_file_mb", default=5)
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return 5.0
        # Reject nonsense (0/negative disables caching entirely; absurd
        # values would OOM) — fall back to the documented default.
        if val <= 0 or val > 2048:
            return 5.0
        return val

    @property
    def api_cache_max_body_mb(self) -> float:
        """Maximum API response body the forward proxy will store, in MB.

        Default: 2 MB. The proxy tees *billed* LLM responses into api_cache; a
        body above this is skipped whole, never truncated — a truncated body
        would be replayed as a hit and hand the caller a corrupt response.

        Two separate problems, two separate levers: this cap bounds what one
        row can add, while the GC purge in cache.garbage_collect reclaims rows
        that expired (measured on the live DB: 12,281 of 12,385 rows were
        expired and held 1,103 MB of a 1,190 MB file, because api_cache was
        missing from the GC's table list; reclaiming them left an 86 MB DB).

        Configured via [cache].api_cache_max_body_mb; raise deliberately, never
        as a blanket default change.
        """
        raw = self.get("cache", "api_cache_max_body_mb", default=API_CACHE_MAX_BODY_MB_DEFAULT)
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return API_CACHE_MAX_BODY_MB_DEFAULT
        # Reject nonsense (<=0 disables API caching entirely; absurd values
        # would let one row blow up the DB) — fall back to the documented default.
        if val <= 0 or val > 1024:
            return API_CACHE_MAX_BODY_MB_DEFAULT
        return val

    @property
    def terminal_default_ttl(self) -> int:
        return self.get("cache", "terminal_default_ttl", default=300)
