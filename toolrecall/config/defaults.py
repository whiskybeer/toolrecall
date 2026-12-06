"""Config discovery paths, environment-variable map, and env overrides.

``DEFAULT_PATHS`` are merged over the packaged ``toolrecall/config.toml`` in
list order — ``./toolrecall.toml``, ``~/.config/toolrecall/toolrecall.toml``,
``/etc/toolrecall/toolrecall.toml`` — and a later file overrides an earlier
one; ``$TOOLRECALL_CONFIG`` is merged last. ``ENV_MAP`` maps each
``TOOLRECALL_*`` variable to its ``(section, key)``; ``_apply_env_overrides``
applies them after all files, coercing booleans, numbers and comma lists, so
environment variables always win. ``tests/test_docs_reference_sync.py``
requires every ``ENV_MAP`` entry to be documented in
``docs/CONFIG_REFERENCE.md``.
"""

import logging
import os
from pathlib import Path

DEFAULT_PATHS = [
    Path("toolrecall.toml"),
    Path.home() / ".config" / "toolrecall" / "toolrecall.toml",
    Path("/etc/toolrecall/toolrecall.toml"),
]

# Default cap on a single cached API response body. Kept in sync with
# cache.API_CACHE_MAX_BODY_MB (cache.py can't import from here at module load
# without a cycle, so both carry the same default and a cross-reference).
API_CACHE_MAX_BODY_MB_DEFAULT = 2.0

ENV_MAP = {
    "TOOLRECALL_CACHE_DB": ("paths", "cache_db"),
    "TOOLRECALL_KNOWLEDGE_DB": ("paths", "knowledge_db"),
    "TOOLRECALL_SKILL_DIRS": ("paths", "skill_dirs"),
    "TOOLRECALL_DATA_DIR": ("paths", "data_dir"),
    "TOOLRECALL_FILE_TTL": ("cache", "file_ttl"),
    "TOOLRECALL_MAX_FILE_MB": ("cache", "max_file_mb"),
    "TOOLRECALL_TERMINAL_TTL": ("cache", "terminal_default_ttl"),
    "TOOLRECALL_SCAN_DIRS": ("sources", "scan_dirs"),
    "TOOLRECALL_NGINX_DOMAIN": ("nginx", "domain"),
    "TOOLRECALL_MCP_ALLOWED_PATHS": ("mcp", "allowed_paths"),
    "TOOLRECALL_MCP_ALLOW_TERMINAL": ("mcp", "allow_terminal"),
    "TOOLRECALL_MCP_ALLOW_INVALIDATE": ("mcp", "allow_invalidate"),
    "TOOLRECALL_MCP_REQUIRE_VALIDATOR": ("mcp", "require_validator"),
    "TOOLRECALL_MCP_EMIT_CONTEXT_HINTS": ("mcp", "emit_context_hints"),
    "TOOLRECALL_MCP_MULTIPLEX_ENABLED": ("mcp_multiplex", "enabled"),
    "TOOLRECALL_MCP_MULTIPLEX_GATEWAY": ("mcp_multiplex", "gateway"),
    "TOOLRECALL_MCP_MULTIPLEX_GATEWAY_EXCLUDE": ("mcp_multiplex", "gateway_exclude"),
    "TOOLRECALL_MCP_MULTIPLEX_GATEWAY_EXCLUDE_TOOLS": (
        "mcp_multiplex",
        "gateway_exclude_tools",
    ),
    "TOOLRECALL_MCP_MULTIPLEX_SERVERS": ("mcp_multiplex", "servers"),
    "TOOLRECALL_MCP_MULTIPLEX_TRANSPARENT_CACHE": ("mcp_multiplex", "transparent_cache"),
    "TOOLRECALL_MCP_MULTIPLEX_FETCH_REVALIDATE": ("mcp_multiplex", "fetch_revalidate"),
    "TOOLRECALL_MCP_MULTIPLEX_SCOPED_ENV": ("mcp_multiplex", "scoped_env"),
    "TOOLRECALL_MCP_MULTIPLEX_DEFAULT_TTL": ("mcp_multiplex", "default_ttl"),
    "TOOLRECALL_STORAGE_BACKEND": ("storage", "backend"),
    "TOOLRECALL_LIBSQL_DB_PATH": ("storage", "libsql_db"),
    "TOOLRECALL_SYNC_ENABLED": ("storage", "sync_enabled"),
    "TOOLRECALL_SYNC_URL": ("storage", "sync_url"),
    "TOOLRECALL_SYNC_TOKEN": ("storage", "sync_token"),
    "TOOLRECALL_SYNC_INTERVAL": ("storage", "sync_interval"),
    "TOOLRECALL_TURSO_API_BASE": ("storage", "turso_api_base"),
    "TOOLRECALL_HASH_ALGORITHM": ("cache", "hash_algorithm"),
    "TOOLRECALL_LOG_SHELL_FALLBACK": ("cache", "log_shell_fallback"),
    "TOOLRECALL_NORM_ENABLED": ("norm", "enabled"),
    "TOOLRECALL_UPDATE_CHECK": ("update", "enabled"),
    "TOOLRECALL_NORM_SORT_LISTS": ("norm", "sort_lists"),
    "TOOLRECALL_NORM_STRIP_STRINGS": ("norm", "strip_strings"),
    "TOOLRECALL_SHIM_EXCLUDE_PREFIXES": ("shim", "exclude_prefixes"),
    "TOOLRECALL_SHIM_TAG_SOURCE": ("shim", "tag_source"),
    "TOOLRECALL_SHIM_STUB_TTL": ("shim", "stub_ttl"),
    "TOOLRECALL_SHIM_STUB_MAX_CONSECUTIVE": ("shim", "stub_max_consecutive"),
    "TOOLRECALL_TRACKER_IGNORE_PREFIXES": ("tracker", "ignore_read_prefixes"),
    "TOOLRECALL_TRACKER_PERSIST_TTL": ("tracker", "persist_ttl"),
    "TOOLRECALL_RECALL_ENABLED": ("recall", "enabled"),
    "TOOLRECALL_RECALL_TTL": ("recall", "ttl"),
    "TOOLRECALL_SPILL_ENABLED": ("spill", "enabled"),
    "TOOLRECALL_SPILL_COMPACT": ("spill", "compact"),
    "TOOLRECALL_SPILL_MAX_BYTES": ("spill", "max_bytes"),
    "TOOLRECALL_SPILL_TTL": ("spill", "ttl"),
    "TOOLRECALL_SPILL_FILE_DIR": ("spill", "file_dir"),
    "TOOLRECALL_DOCS_INDEX_TTL": ("docs", "index_ttl"),
    # Knowledge-index compaction (see toolrecall.docs _maybe_compact_index)
    "TOOLRECALL_DOCS_COMPACT": ("docs", "compact"),
    "TOOLRECALL_DOCS_COMPACT_RATIO": ("docs", "compact_ratio"),
    "TOOLRECALL_DOCS_COMPACT_MIN_FTS_MB": ("docs", "compact_min_fts_mb"),
    "TOOLRECALL_DOCS_COMPACT_VACUUM": ("docs", "compact_vacuum"),
    # TTL policy: stale-while-revalidate + adaptive TTL (see toolrecall.ttl_policy)
    "TOOLRECALL_STALE_WHILE_REVALIDATE": ("cache", "stale_while_revalidate"),
    "TOOLRECALL_ADAPTIVE_TTL": ("cache", "adaptive_ttl"),
    "TOOLRECALL_ADAPTIVE_FACTOR": ("cache", "adaptive_factor"),
    "TOOLRECALL_ADAPTIVE_MAX_TTL": ("cache", "adaptive_max_ttl"),
    # Fuzzy TTL classification + canonical command keys (see normalizer.py)
    "TOOLRECALL_FUZZY_TTL_MATCH": ("cache", "fuzzy_ttl_match"),
    "TOOLRECALL_FUZZY_THRESHOLD": ("cache", "fuzzy_threshold"),
    "TOOLRECALL_CANONICAL_COMMANDS": ("norm", "canonical_commands"),
    # Resilience: coalescing / retry / circuit breaker (see resilience.py)
    "TOOLRECALL_RESILIENCE_COALESCING": ("resilience", "coalescing"),
    "TOOLRECALL_COALESCING_WINDOW": ("resilience", "coalescing_window"),
    "TOOLRECALL_RETRY": ("resilience", "retry"),
    "TOOLRECALL_RETRY_MAX_ATTEMPTS": ("resilience", "retry_max_attempts"),
    "TOOLRECALL_RETRY_BACKOFF_BASE": ("resilience", "retry_backoff_base"),
    "TOOLRECALL_CIRCUIT_BREAKER": ("resilience", "circuit_breaker"),
    "TOOLRECALL_CB_FAILURE_THRESHOLD": ("resilience", "cb_failure_threshold"),
    "TOOLRECALL_CB_WINDOW": ("resilience", "cb_window"),
    "TOOLRECALL_CB_OPEN_SECONDS": ("resilience", "cb_open_seconds"),
    # Shared network daemon (A6): opt-in TCP listener with HMAC auth.
    # All defaults OFF/loopback — see [network] in config.toml.
    "TOOLRECALL_NETWORK_ENABLED": ("network", "enabled"),
    "TOOLRECALL_NETWORK_BIND": ("network", "bind"),
    "TOOLRECALL_NETWORK_PORT": ("network", "port"),
    "TOOLRECALL_NETWORK_TOKEN": ("network", "token"),
    "TOOLRECALL_NETWORK_TLS": ("network", "tls"),
    "TOOLRECALL_NETWORK_ALLOW_PUBLIC": ("network", "allow_public"),
    "TOOLRECALL_NETWORK_TLS_CERT": ("network", "tls_cert"),
    "TOOLRECALL_NETWORK_TLS_KEY": ("network", "tls_key"),
    # Forward-proxy request-body dedup (opt-in — proxy.py _maybe_dedup_body).
    # Default OFF. Note: working-set eviction (next entry) DOES rewrite
    # OpenAI/OpenRouter request bodies by default; dedup itself stays opt-in.
    "TOOLRECALL_FORWARD_DEDUP": ("forward_proxy", "dedup"),
    # Forward-proxy reversible working-set eviction (default ON for OpenAI/OpenRouter;
    # opt-out via working_set = false).
    "TOOLRECALL_FORWARD_WORKING_SET": ("forward_proxy", "working_set"),
    # Opt-in forward-proxy working-set eviction for Anthropic/Claude (default OFF).
    "TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC": ("forward_proxy", "working_set_anthropic"),
    # Legacy guess of the cloud host from path / key prefix when no X-Target-Host (default OFF).
    "TOOLRECALL_FORWARD_IMPLICIT_ROUTING": ("forward_proxy", "implicit_routing"),
    # Opt-in forward-proxy working-set eviction for native Gemini (default OFF).
    "TOOLRECALL_FORWARD_WORKING_SET_GEMINI": ("forward_proxy", "working_set_gemini"),
    # Forward-proxy default canonicalization profile (proxy.py
    # _canonicalize_default). '' = header opt-in only; e.g. "hermes" applies
    # the profile to headerless requests (session-wide default).
    "TOOLRECALL_CANONICALIZE_DEFAULT": ("forward_proxy", "canonicalize_default"),
    # Forward-proxy bypass cache for sampled requests (explicit temperature > 0).
    # Default OFF: cache all byte-identical requests transparently.
    "TOOLRECALL_FORWARD_BYPASS_SAMPLED": ("forward_proxy", "bypass_sampled"),
    # Wire prefix stabilization across historical proxy turns (default ON).
    "TOOLRECALL_STABILIZE_PREFIX": ("forward_proxy", "stabilize_prefix"),
    # Opt-in outbound credential egress guard (off|warn|redact|block, default off).
    "TOOLRECALL_EGRESS_MODE": ("security", "egress_mode"),
    "TOOLRECALL_EGRESS_ALLOW_RULES": ("security", "egress_allow_rules"),
    # Incremental / delta reads and cross-agent failure ledger (default ON).
    "TOOLRECALL_INCREMENTAL_READS": ("cache", "incremental_reads"),
    "TOOLRECALL_INCREMENTAL_PATHS": ("cache", "incremental_paths"),
    "TOOLRECALL_INCREMENTAL_MIN_BYTES": ("cache", "incremental_min_bytes"),
    "TOOLRECALL_DELTA_READS": ("cache", "delta_reads"),
    "TOOLRECALL_DELTA_MIN_SAVING_RATIO": ("cache", "delta_min_saving_ratio"),
    "TOOLRECALL_FAILURE_LEDGER": ("cache", "failure_ledger"),
    "TOOLRECALL_POST_COMPACTION_WINDOW": ("tracker", "post_compaction_window"),
    # SecurityGate symlink policy (path_utils Layer B, F1): lexical
    # in-allowed-dir symlinks permitted (default false — strict
    # realpath-only containment; true opts INTO Layer-B rescue).
    "TOOLRECALL_ALLOW_SYMLINK_ESCAPES": ("security", "allow_symlink_escapes"),
}


def _apply_env_overrides(config: dict) -> dict:
    # Track which keys expect booleans (need explicit string→bool coercion)
    _BOOL_KEYS = frozenset(
        {
            "allow_terminal",
            "allow_invalidate",
            "allow_public",
            "bypass_sampled",
            "emit_context_hints",
            "enabled",
            "fetch_revalidate",
            "gateway",
            "log_shell_fallback",
            "scoped_env",
            "require_validator",
            "retry",
            "tag_source",
            "tls",
            "transparent_cache",
            "cognitive_check_enabled",
            "ast_check_enabled",
            "tool_access_control",
            "sort_lists",
            "strip_strings",
            "sync_enabled",
            "adaptive_ttl",
            "fuzzy_ttl_match",
            "canonical_commands",
            "coalescing",
            "circuit_breaker",
            "dedup",
            "working_set",
            "working_set_anthropic",
            "implicit_routing",
            "working_set_gemini",
            "allow_symlink_escapes",
            "compact",
            "compact_vacuum",
            "incremental_reads",
            "delta_reads",
            "failure_ledger",
            "stabilize_prefix",
        }
    )
    # Float-typed keys (fail-soft override): an unparseable env value must
    # NOT replace a valid config-file value with a raw string (which the
    # property would then reject down to its default). 2026-09-18: invalid
    # TOOLRECALL_SHIM_STUB_TTL masked a valid [shim].stub_ttl=123 with the
    # 300 default — invalid env now falls back to CONFIG per the documented
    # contract, and only to the default when the config lacks the key too.
    _FLOAT_KEYS = frozenset(
        {
            "stub_ttl",
            "persist_ttl",
            "compact_ratio",
            "compact_min_fts_mb",
            "delta_min_saving_ratio",
            "ttl",
        }
    )
    # List-typed keys: an env value without a comma is still a one-element
    # list, not a bare string. Without this branch a single-value override
    # was stored as str, and the property's isinstance(raw, list) silently
    # dropped it back to defaults (TOOLRECALL_TRACKER_IGNORE_PREFIXES bug:
    # "/nonexistent/" never reached the tracker).
    _LIST_KEYS = frozenset(
        {
            "skill_dirs",
            "scan_dirs",
            "allowed_paths",
            "servers",
            "gateway_exclude",
            "gateway_exclude_tools",
            "exclude_prefixes",
            "ignore_read_prefixes",
            "incremental_paths",
            "egress_allow_rules",
        }
    )
    for env_key, (section, key) in ENV_MAP.items():
        val = os.environ.get(env_key)
        if val is None:
            continue
        if section not in config:
            config[section] = {}
        # Explicit bool coercion for boolean-typed keys
        if key in _BOOL_KEYS:
            lower = val.strip().lower()
            if lower in ("true", "1", "yes"):
                config[section][key] = True
            elif lower in ("false", "0", "no"):
                config[section][key] = False
            else:
                pass  # Leave default — invalid bool value
            continue
        if key in _FLOAT_KEYS:
            try:
                config[section][key] = float(val)
            except (ValueError, TypeError):
                logging.getLogger("toolrecall.config").debug(
                    "%s=%r is not a number — keeping config value", env_key, val
                )
            continue
        if key in _LIST_KEYS:
            if "," in val:
                config[section][key] = [v.strip() for v in val.split(",") if v.strip()]
            else:
                config[section][key] = [val]
            continue
        try:
            config[section][key] = int(val)
            continue
        except (ValueError, TypeError):
            pass
        if key == "allowed_paths" and isinstance(val, str):
            # allowed_paths is always a list — split by comma or wrap as single item
            if "," in val:
                config[section][key] = [v.strip() for v in val.split(",") if v.strip()]
            else:
                config[section][key] = [val]
        elif "," in val:
            config[section][key] = [v.strip() for v in val.split(",") if v.strip()]
        else:
            config[section][key] = val
    return config
