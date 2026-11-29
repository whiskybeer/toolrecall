"""ToolRecall Config Views — narrow per-subsystem facades over ``Config``.

Each view exposes only the configuration attributes required by a single
subsystem (SecurityGate, MCPMultiplexer, ContextTracker) so components do not
implicitly couple to the full ``Config`` surface.
"""

from typing import Any


class _BaseConfigView:
    """Shared base for narrow delegating config views."""

    def __init__(self, cfg: Any):
        self._cfg = cfg

    @classmethod
    def from_config(cls, cfg: Any):
        """Return *cfg* if already an instance of this view, else wrap it."""
        if isinstance(cfg, cls):
            return cfg
        return cls(cfg)


class SecurityConfigView(_BaseConfigView):
    """Narrow config surface consumed by ``SecurityGate``."""

    @property
    def mcp_allowed_paths(self):
        return self._cfg.mcp_allowed_paths

    @property
    def mcp_allow_terminal(self):
        return self._cfg.mcp_allow_terminal

    @property
    def mcp_allowed_terminal_commands(self):
        return self._cfg.mcp_allowed_terminal_commands

    @property
    def mcp_allow_invalidate(self):
        return self._cfg.mcp_allow_invalidate

    @property
    def mcp_multiplex_enabled(self):
        return self._cfg.mcp_multiplex_enabled

    @property
    def mcp_multiplex_servers(self):
        return self._cfg.mcp_multiplex_servers

    @property
    def mcp_tool_access_control(self):
        return self._cfg.mcp_tool_access_control

    @property
    def mcp_allow_symlink_escapes(self):
        return getattr(self._cfg, "mcp_allow_symlink_escapes", False)

    @property
    def mcp_dangerous_tool_keywords(self):
        return self._cfg.mcp_dangerous_tool_keywords

    @property
    def mcp_cognitive_check_enabled(self):
        return self._cfg.mcp_cognitive_check_enabled

    @property
    def mcp_ast_check_enabled(self):
        return self._cfg.mcp_ast_check_enabled

    def mcp_client_policy(self, *args, **kwargs):
        return self._cfg.mcp_client_policy(*args, **kwargs)

    @property
    def network_clients(self):
        return getattr(self._cfg, "network_clients", {})


class McpMultiplexConfigView(_BaseConfigView):
    """Narrow config surface consumed by ``MCPMultiplexer`` and MCP RPC handlers."""

    @property
    def mcp_multiplex_enabled(self):
        return self._cfg.mcp_multiplex_enabled

    @property
    def mcp_multiplex_idle_minutes(self):
        return self._cfg.mcp_multiplex_idle_minutes

    @property
    def mcp_multiplex_servers(self):
        return self._cfg.mcp_multiplex_servers

    @property
    def mcp_multiplex_servers_config(self):
        return self._cfg.mcp_multiplex_servers_config

    @property
    def mcp_multiplex_gateway(self):
        return self._cfg.mcp_multiplex_gateway

    @property
    def mcp_multiplex_gateway_exclude(self):
        return self._cfg.mcp_multiplex_gateway_exclude

    @property
    def mcp_multiplex_gateway_exclude_tools(self):
        return self._cfg.mcp_multiplex_gateway_exclude_tools

    @property
    def mcp_multiplex_scoped_env(self):
        return getattr(self._cfg, "mcp_multiplex_scoped_env", False)

    @property
    def mcp_multiplex_transparent_cache(self):
        return getattr(self._cfg, "mcp_multiplex_transparent_cache", False)

    @property
    def mcp_multiplex_default_ttl(self):
        return getattr(self._cfg, "mcp_multiplex_default_ttl", 60)

    @property
    def mcp_multiplex_fetch_revalidate(self):
        return getattr(self._cfg, "mcp_multiplex_fetch_revalidate", False)

    @property
    def cache_db(self):
        return self._cfg.cache_db

    @property
    def data_dir(self):
        return getattr(self._cfg, "data_dir", None)

    def get(self, section: str, key: str, default=None):
        getter = getattr(self._cfg, "get", None)
        if callable(getter):
            return getter(section, key, default=default)
        return default


class TrackerConfigView(_BaseConfigView):
    """Narrow config surface consumed by ``ContextTracker``."""

    @property
    def tracker_ignore_read_prefixes(self):
        return self._cfg.tracker_ignore_read_prefixes

    @property
    def tracker_persist_ttl(self):
        return self._cfg.tracker_persist_ttl
