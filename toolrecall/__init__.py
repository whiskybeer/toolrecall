"""ToolRecall — deterministic execution layer for LLM agent tools.

One local daemon caches and replays tool calls and LLM requests, trims context
that need not be resent, pools MCP servers and enforces a filesystem and
terminal policy. Agents reach it through the forward proxy (``proxy``), the MCP
bridge (``mcp_bridge``), the ``.pth`` shim (``shim``) or the Python client
(``client``); the daemon itself is ``daemon``.

Layering, enforced by ``tests/test_architecture_boundaries.py``: ``keys``
(pure key derivation) → ``engine`` (storage) → ``telemetry`` → ``caching``
(domain caches) → runtime shells (``daemon``, ``proxy``, ``cli``,
``mcp_bridge``); ``config`` and ``security`` sit beside them, ``extras`` on top.

Importing this package is cheap: the cache functions listed in ``__all__`` are
loaded lazily on first attribute access. Docs: ``docs/README.md``.
"""

# lazy imports — avoid loading cache (and its DB connection) at import time.
# This prevents SQLite lock conflicts when both daemon and client open the DB.
# Each submodule is imported on first access via __getattr__.

__version__ = "0.8.28"


def __getattr__(name):
    """Lazy import on attribute access."""
    if name in (
        "cached_read",
        "cached_skill",
        "cached_terminal",
        "cached_run",
        "cached_exec",
        "cached_write",
        "cached_patch",
        "invalidate_all",
        "invalidate_file",
        "invalidate_api_cache",
        "forget_run",
        "refresh_file",
        "cached_mcp_check",
        "cached_mcp_store",
        "cached_mcp",
        "get_stats",
    ):
        from toolrecall import cache as _mod

        return getattr(_mod, name)
    if name in ("docs_search", "docs_get_page"):
        from toolrecall import docs as _docs_mod

        return getattr(_docs_mod, name)
    if name == "Config":
        from toolrecall.config import Config

        return Config
    if name == "cli_main":
        from toolrecall.cli import main

        return main
    if name in ("normalize_json", "normalize_tool_args", "normalize_command"):
        from toolrecall.normalizer import (
            normalize_json as _nj,
            normalize_tool_args as _nta,
            normalize_command as _nc,
        )  # noqa: F401 — lazy attr dispatch

        _alias_map = {
            "normalize_json": _nj,
            "normalize_tool_args": _nta,
            "normalize_command": _nc,
        }
        return _alias_map[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "cached_read",
    "cached_skill",
    "cached_terminal",
    "cached_run",
    "cached_exec",
    "cached_write",
    "cached_patch",
    "cached_mcp_check",
    "cached_mcp_store",
    "cached_mcp",
    "docs_search",
    "docs_get_page",
    "invalidate_all",
    "invalidate_file",
    "invalidate_api_cache",
    "forget_run",
    "refresh_file",
    "get_stats",
    "Config",
    "cli_main",
]
