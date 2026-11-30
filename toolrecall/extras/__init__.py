"""Optional parts that the core never imports: bundled MCP servers
(``mcp_docs``, ``mcp_fetch``, ``mcp_github``, ``mcp_seqthink``, ``mcp_time``),
the ``toolrecall top`` dashboard (``tui_top``), venv discovery and shim drift
checks (``venvs``), and the self-updater (``updater``). Modules here may use the
core; nothing under ``engine``, ``caching``, ``telemetry``, ``config``, ``proxy``,
``mcp`` or ``security`` may import them.
"""

EXTRAS_MODULES = (
    "mcp_docs",
    "mcp_fetch",
    "mcp_github",
    "mcp_seqthink",
    "mcp_time",
    "tui_top",
    "updater",
    "venvs",
)

__all__ = ["EXTRAS_MODULES"]
