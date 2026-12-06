"""ToolRecall — Modular Configuration system.

Loads toolrecall.toml from (in order of priority):
1. Environment variables (TOOLRECALL_*)
2. Current working directory (toolrecall.toml)
3. ~/.config/toolrecall/toolrecall.toml
4. /etc/toolrecall/toolrecall.toml
5. Package default (toolrecall/config.toml)

Subsystem property groups live in:
  - ``toolrecall.config.defaults`` (DEFAULT_PATHS, ENV_MAP, _apply_env_overrides)
  - ``toolrecall.config.storage``  (StorageConfigMixin: paths, SQLite/libSQL, cache caps)
  - ``toolrecall.config.network``  (NetworkConfigMixin: A6 TCP/TLS/token policies)
  - ``toolrecall.config.mcp``      (McpConfigMixin: security gate + multiplexer settings)
  - ``toolrecall.config.runtime``  (RuntimeConfigMixin: norm, shim, tracker, updater)
"""

import os
import sys
import copy
from pathlib import Path
from threading import RLock
from typing import Any

# tomllib is Python 3.11+ stdlib; fall back to tomli (3.7+) for older Pythons
if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # pip install tomli (backport)

from toolrecall.config.defaults import (  # noqa: F401
    API_CACHE_MAX_BODY_MB_DEFAULT,
    DEFAULT_PATHS,
    ENV_MAP,
    _apply_env_overrides,
)
from toolrecall.config.mcp import McpConfigMixin  # noqa: F401
from toolrecall.config.network import NetworkConfigMixin  # noqa: F401
from toolrecall.config.runtime import RuntimeConfigMixin  # noqa: F401
from toolrecall.config.storage import StorageConfigMixin  # noqa: F401
from toolrecall.config.views import (  # noqa: F401
    McpMultiplexConfigView,
    SecurityConfigView,
    TrackerConfigView,
)
from toolrecall.mcp_registry import resolve_server as _resolve_mcp_server  # noqa: F401

#: Non-zero while a Config is reading TOML. The in-process shim consults it so
#: reads performed by the tool's own loader stay source="shim" (dependency),
#: never "agent_tool" (model context) — see shim._is_config_load_read.
_LOAD_DEPTH = 0

#: Parsed-TOML memo, keyed by path → ((mtime_ns, size, inode), parsed dict).
#: ``load_config()`` is not a once-per-process call in practice: ``_db()``
#: reloads it when ``TOOLRECALL_CACHE_DB`` changes, so a test suite that pins a
#: fresh DB per test re-reads and re-parses the same unchanged files once or
#: twice per test (~7 ms each, measured). Parsing is the expensive part; the
#: merge/env-override/path-expansion below stay uncached because they are
#: per-call semantics.
_TOML_CACHE: dict[str, tuple[tuple[int, int, int], dict]] = {}
_TOML_CACHE_LOCK = RLock()
_TOML_CACHE_MAX = 64


def _parse_toml_cached(p: Path) -> dict:
    """Parse a TOML file, memoised on its (mtime_ns, size, inode).

    Returns a fresh deep copy: ``_deep_merge`` and ``_expand_paths`` mutate
    their input in place, so handing out the cached object would corrupt the
    entry for every later load. OSError propagates — callers already turn a
    broken config file into a loud fail-open warning, and swallowing the error
    here would silently pick package defaults instead.
    """
    st = p.stat()
    key = (st.st_mtime_ns, st.st_size, st.st_ino)
    name = str(p)
    with _TOML_CACHE_LOCK:
        hit = _TOML_CACHE.get(name)
    if hit is not None and hit[0] == key:
        return copy.deepcopy(hit[1])
    with open(p, "rb") as f:
        parsed = tomllib.load(f)
    with _TOML_CACHE_LOCK:
        if len(_TOML_CACHE) >= _TOML_CACHE_MAX:
            _TOML_CACHE.clear()
        _TOML_CACHE[name] = (key, parsed)
    return copy.deepcopy(parsed)


class Config(StorageConfigMixin, NetworkConfigMixin, McpConfigMixin, RuntimeConfigMixin):
    """ToolRecall configuration — load once, access via attributes.

    Priority (higher wins):
        env vars > CWD config > ~/.config > /etc > package default
    """

    def __init__(self, path: str | None = None):
        global _LOAD_DEPTH
        # Mark the window in which Config reads TOML so the in-process shim can
        # tell a dependency read from an agent tool result. Without it a
        # short-lived process that merely imports toolrecall (report scripts,
        # tests, benched CLIs) re-reads the package defaults through the shim,
        # inherits the agent env marker, and gets stubbed + counted as avoided
        # prompt tokens — bytes no model ever saw. See shim._is_config_load_read.
        _LOAD_DEPTH += 1
        try:
            self._data = self._load(path)
        finally:
            _LOAD_DEPTH -= 1
        self._expand_paths()
        # Wire [norm] into the normalizer's module defaults (B1): the keys
        # were plumbed (ENV_MAP, schema, norm_* properties) but no consumer
        # ever read the properties, so env/TOML overrides never changed how
        # cache keys were normalized. Config is loaded once per process, so
        # a single call here covers daemon, CLI, adapters and replay. Lazy
        # import: config.py must not import its consumers at module level.
        from toolrecall.normalizer import apply_config

        apply_config(self)

    def _load(self, path: str | None = None) -> dict:
        pkg_default = Path(__file__).parent.parent / "config.toml"
        try:
            config = _parse_toml_cached(pkg_default)
        except Exception:
            config = {}

        if path:
            paths = [Path(path)]
        else:
            # TOOLRECALL_CONFIG: explicit config-file override (same var the
            # daemon/cli docs reference). Appended LAST so it wins over the
            # default discovery paths (cwd > ~/.config > /etc > env-cfg);
            # an explicit `path` arg still wins over everything.
            paths = list(DEFAULT_PATHS)
            env_cfg = os.environ.get("TOOLRECALL_CONFIG")
            if env_cfg:
                paths.append(Path(env_cfg))

        for p in paths:
            if p.exists():
                try:
                    user = _parse_toml_cached(p)
                    self._warn_unknown_keys(config, user, str(p))
                    self._deep_merge(config, user)
                except Exception as e:
                    # Fail-open load failure (review 2026-09): a malformed
                    # config degrades to PACKAGE DEFAULTS — for a file that
                    # also carries [mcp] allowed_paths and [network] tokens,
                    # that flips security posture silently. Make the
                    # degradation impossible to miss.
                    import warnings

                    warnings.warn(
                        f"ToolRecall: CONFIG IGNORED — could not load {p}: "
                        f"{type(e).__name__}: {e}. Running on package "
                        f"defaults; [mcp] allowed_paths, [network] tokens "
                        f"and every other setting from this file are NOT "
                        f"active. Fix or remove the file.",
                        stacklevel=2,
                    )

        config = _apply_env_overrides(config)
        return config

    # Valid sections and their keys — union of the package default
    # config.toml and every config.get()/self.get() key the code reads.
    # Anything else in a user config is almost always a typo (e.g.
    # "allowed_path" vs "allowed_paths") that used to be silently ignored —
    # the daemon then ran with the default-deny default and the user had no
    # idea why. Dotted sub-tables (cache.terminal_ttls, mcp.clients,
    # sources.memory) are freeform: their sub-keys are user-defined names.
    _KNOWN: dict[str, frozenset[str]] = {
        "paths": frozenset({"cache_db", "knowledge_db", "skill_dirs", "agent_home", "data_dir"}),
        "cache": frozenset(
            {
                "file_ttl",
                "file_ttls",
                "skill_ttl",
                "terminal_default_ttl",
                "terminal_ttls",
                "log_shell_fallback",
                "hash_algorithm",
                "max_memory_mb",
                "adaptive_ttl",
                "adaptive_factor",
                "adaptive_max_ttl",
                "stale_while_revalidate",
                "fuzzy_ttl_match",
                "fuzzy_threshold",
                "max_file_mb",
                "access_log_keep",
                "access_log_money_keep_days",
                "access_log_prune_interval",
                "api_cache_max_body_mb",
                "vacuum_min_free_mb",
                "incremental_reads",
                "incremental_paths",
                "incremental_min_bytes",
                "delta_reads",
                "delta_min_saving_ratio",
                "failure_ledger",
            }
        ),
        "norm": frozenset({"enabled", "sort_lists", "strip_strings", "canonical_commands"}),
        "resilience": frozenset(
            {
                "coalescing",
                "coalescing_window",
                "retry",
                "retry_max_attempts",
                "retry_backoff_base",
                "circuit_breaker",
                "cb_failure_threshold",
                "cb_window",
                "cb_open_seconds",
            }
        ),
        "shim": frozenset(
            {"exclude_prefixes", "tag_source", "stub_ttl", "stub_max_consecutive", "required_venvs"}
        ),
        "mcp": frozenset(
            {
                "allowed_paths",
                "allow_terminal",
                "allow_invalidate",
                "allowed_terminal_commands",
                "emit_context_hints",
                "require_validator",
                "clients",
                "tool_access_control",
                "dangerous_tool_keywords",
            }
        ),
        "mcp_multiplex": frozenset(
            {
                "enabled",
                "gateway",
                "gateway_exclude",
                "gateway_exclude_tools",
                "servers",
                "servers_config",
                "transparent_cache",
                "default_ttl",
                "idle_minutes",
                "fetch_revalidate",
                "scoped_env",
            }
        ),
        "security": frozenset(
            {
                "cognitive_check_enabled",
                "ast_check_enabled",
                "dangerous_tool_keywords",
                "tool_access_control",
                "allow_symlink_escapes",
                "egress_mode",
                "egress_allow_rules",
            }
        ),
        "tracker": frozenset({"ignore_read_prefixes", "persist_ttl", "post_compaction_window"}),
        "storage": frozenset(
            {
                "backend",
                "db_path",
                "libsql_db",
                "sync_enabled",
                "sync_url",
                "sync_token",
                "sync_interval",
                "turso_api_base",
            }
        ),
        "recall": frozenset({"enabled", "ttl", "summarizer"}),
        "spill": frozenset(
            {"enabled", "compact", "max_bytes", "ttl", "tools", "exclude_tools", "file_dir"}
        ),
        # Shared network daemon (A6). network.clients is a freeform
        # sub-table: its keys are agent names mapped to [mcp.clients]
        # policy entries (A4 machinery), validated there.
        "network": frozenset(
            {
                "enabled",
                "bind",
                "port",
                "token",
                "tls",
                "tls_cert",
                "tls_key",
                "allow_public",
                "clients",
            }
        ),
        "docs": frozenset(
            {"index_ttl", "compact", "compact_ratio", "compact_min_fts_mb", "compact_vacuum"}
        ),
        # "knowledge" is read verbatim by docs.py (_index_config_sources on
        # [[sources.knowledge]], documented in docs/KNOWLEDGE_DB.md) and was
        # missing from this list — so a user following the docs got a FALSE
        # "unknown key (key ignored)", and under -W error that escalated into
        # the whole config being discarded (2026-09-28).
        "sources": frozenset(
            {
                "scan_dirs",
                "scan_extensions",
                "scan_ignore",
                "max_file_kb",
                "memory",
                "knowledge",
                "remote",
            }
        ),
        "nginx": frozenset({"domain", "site_name", "ssl", "ssl_cert", "ssl_key", "github"}),
        # Emitted by toml_serializer.DEFAULT_CONFIG; port currently comes from
        # TOOLRECALL_FORWARD_PORT env (kept known so the section doesn't warn).
        "forward_proxy": frozenset(
            {
                "port",
                "extra_hosts",
                "dedup",
                "working_set",
                "working_set_anthropic",
                "working_set_gemini",
                "canonicalize_default",
                "bypass_sampled",
                "stabilize_prefix",
            }
        ),
        "update": frozenset({"enabled", "check_interval_hours", "index_url", "auto_apply"}),
        # Rotating payload-free log (logging_setup.setup_from_config); env wins.
        "log": frozenset({"file", "level", "max_days"}),
    }
    # Sub-tables whose keys are user-defined names (per-client policies,
    # per-server configs, per-command TTL patterns) — never validated.
    _FREEFORM_KEYS: frozenset[str] = frozenset(
        {"terminal_ttls", "clients", "servers_config", "memory"}
    )
    # Per-ENTRY field schemas for freeform sub-tables whose entries are
    # consumed by code (review 2026-09): the parent section's key list is
    # the WRONG schema for entry fields — [network.clients."id"] token/
    # allowed_paths/private_writes and [mcp_multiplex.servers_config."srv"]
    # command/args are read verbatim by the daemon/multiplexer yet were
    # false-positived as "unknown key (key ignored)" against the parent's
    # keys. Keyed "<section>.<freeform>". Freeform tables absent here
    # (terminal_ttls: scalar values; sources.memory: user-defined store
    # names, schemaless today) get no entry-level validation.
    _FREEFORM_ENTRY_KEYS: dict[str, frozenset[str]] = {
        "network.clients": frozenset(
            {
                "token",
                "allowed_paths",
                "allow_terminal",
                "allowed_terminal_commands",
                "private_writes",
            }
        ),
        "mcp.clients": frozenset(
            {
                "emit_context_hints",
                "allowed_paths",
                "allow_terminal",
                "allowed_terminal_commands",
            }
        ),
        "mcp_multiplex.servers_config": frozenset({"command", "args", "env", "ttl"}),
    }

    def _warn_unknown_keys(self, known: dict, user: dict, source: str) -> None:
        """Warn when a user config defines sections/keys the schema doesn't know.

        Unknown sections are always reported. Within known sections, unknown
        keys are reported except in freeform sub-tables (per-client policies,
        per-server configs, terminal TTL patterns) where sub-keys are
        user-defined names. Typos then fail loudly instead of silently
        falling back to restrictive defaults.

        Every emission here is ADVISORY and can never abort the load. This
        method is called from INSIDE the try/except that discards the whole
        config on any exception, and under ``warnings.simplefilter("error")``
        (tests, ``-W error``, some CI) a plain ``warn()`` raises — so a config
        typo escalated into "CONFIG IGNORED": the entire file dropped,
        including ``[mcp] allowed_paths`` and ``[network] tokens``, leaving the
        instance silently on package defaults (2026-09-28). A diagnostic must
        not be able to do that.
        """
        import warnings

        def _advisory(msg: str) -> None:
            # Emitted under an explicit filter: catch_warnings means the
            # caller's error escalation cannot turn a config typo into a fatal
            # load, and it needs NO except-pass swallow to achieve that (the
            # swallow audit forbids silent ones). "default" keeps the
            # once-per-location dedup a plain warn() would have had — the
            # diagnostic still reaches the user, it just cannot abort the load.
            with warnings.catch_warnings():
                warnings.simplefilter("default")
                warnings.warn(msg)

        for section, sec_val in user.items():
            valid_keys = self._KNOWN.get(section)
            if valid_keys is None:
                _advisory(
                    f"ToolRecall: unknown config section [{section}] in {source} — "
                    f"typo? Known sections: {sorted(self._KNOWN)}"
                )
                continue
            if not isinstance(sec_val, dict):
                continue
            for key, key_val in sec_val.items():
                if key in valid_keys or key in self._FREEFORM_KEYS:
                    # Freeform sub-table: validate its ENTRIES' fields against
                    # the entry schema (NOT the parent section's key list —
                    # e.g. [network.clients."id"] token/allowed_paths are read
                    # verbatim by the daemon but are not [network] keys), so
                    # a typo'd entry field still fails loudly instead of
                    # silently falling back to restrictive defaults.
                    if key in self._FREEFORM_KEYS and isinstance(key_val, dict) and key_val:
                        entry_keys = self._FREEFORM_ENTRY_KEYS.get(f"{section}.{key}")
                        if entry_keys is not None:
                            for entry in key_val.values():
                                if not isinstance(entry, dict):
                                    continue
                                for sub in entry:
                                    if sub not in entry_keys:
                                        _advisory(
                                            f"ToolRecall: unknown key [{section}.{key}.*] {sub} "
                                            f"in {source} — typo? (field ignored)"
                                        )
                    continue
                _advisory(
                    f"ToolRecall: unknown config key [{section}] {key} in {source} — "
                    f"typo? (key ignored, default in effect)"
                )

    def _deep_merge(self, base: dict, override: dict):
        for key, val in override.items():
            if key in base and isinstance(base[key], dict) and isinstance(val, dict):
                self._deep_merge(base[key], val)
            else:
                base[key] = val

    def _expand_paths(self):
        def expand(val):
            if isinstance(val, str):
                return os.path.expandvars(os.path.expanduser(val))
            return val

        for section in self._data.values():
            if isinstance(section, dict):
                for key, val in section.items():
                    if isinstance(val, str):
                        section[key] = expand(val)
                    elif isinstance(val, dict):
                        for k, v in val.items():
                            if isinstance(v, str):
                                val[k] = expand(v)

    def get(self, *keys, default=None):
        val: Any = self._data
        for k in keys:
            if isinstance(val, dict):
                val = val.get(k)
                if val is None:
                    return default
            else:
                return default
        return val if val is not None else default

    @property
    def security_view(self) -> SecurityConfigView:
        return SecurityConfigView(self)

    @property
    def mcp_multiplex_view(self) -> McpMultiplexConfigView:
        return McpMultiplexConfigView(self)

    @property
    def tracker_view(self) -> TrackerConfigView:
        return TrackerConfigView(self)


# ─── save_config / load_config ────────────────────────


def save_config(path: str, config: Config) -> bool:
    """Write a Config instance back to a TOML file.

    Uses the built-in TOML serializer — no external dependencies needed.

    Args:
        path: Output path (e.g. '~/.config/toolrecall/toolrecall.toml')
        config: Config instance to serialize.

    Returns True on success, False on failure.
    """
    from toolrecall.toml_serializer import dump

    path = os.path.expanduser(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, "w") as f:
            dump(config._data, f, comment="ToolRecall Configuration")
        return True
    except Exception:
        return False


def load_config(path: str | None = None) -> Config:
    """Load ToolRecall configuration. Returns a fresh Config instance each call.

    Unlike the previous singleton pattern, this always creates a new Config
    so that TOOLRECALL_* environment variables set after the first import
    are respected. Callers that want caching should store the result.
    """
    return Config(path)
