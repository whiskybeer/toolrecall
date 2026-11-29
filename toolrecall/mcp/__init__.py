"""ToolRecall MCP multiplexer and session management subsystem."""

from toolrecall.mcp.multiplexer import (  # noqa: F401
    MCPClientSession,
    MCPMultiplexer,
    _LIVE_MCP_SESSIONS,
    _LIVE_MCP_SESSIONS_LOCK,
    _MCP_MAX_LINE,
    _MCP_RESPONSE_TIMEOUT,
    _SCOPED_BASE_ENV,
    _SCOPED_PROXY_ENV,
    _SECRETISH,
    _drain_mcp_stderr,
    _scoped_keeps,
    _server_env_passthrough,
    build_child_env,
    shutdown_all_mcp_sessions,
)

__all__ = [
    "MCPClientSession",
    "MCPMultiplexer",
    "build_child_env",
    "shutdown_all_mcp_sessions",
]
