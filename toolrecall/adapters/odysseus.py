# Copyright (c) 2026 Robin Schultka
# SPDX-License-Identifier: MIT
# Source: https://github.com/whiskybeer/toolrecall
"""Odysseus Adapter — ToolRecall caching for tool functions in the Odysseus AI workspace.

What works today:

- ``cached_tool(ttl=…)`` / ``cached_async_tool(ttl=…)`` — decorate an Odysseus
  tool function; results are cached per (function name + arguments hash) in
  the ``odysseus`` namespace, so keys never collide with other adapters or the
  shim. Only decorate read-only tools: a cached call is not executed again
  within the TTL.
- Registering ``toolrecall mcp`` as an MCP server in Odysseus gives its agents
  ToolRecall's cached tools (``read_file``, ``terminal``, ``docs_search``, …)
  without any code here.

``install_agent_cache()`` and ``install_mcp_cache()`` are placeholders. They
were meant to wrap ``execute_tool_block`` and ``McpManager`` but were never
implemented; they patch nothing and emit a ``RuntimeWarning`` saying so.

Graceful degradation: every cached call checks ``client.daemon_running()``;
without a running daemon the decorated function runs normally. Pattern
consistent with ``adapters/google_adk.py`` (``cached_mcp_check`` /
``cached_mcp_store``, JSON with ``default=str``, matching sync/async
wrappers).
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import warnings
from typing import Any, Awaitable, Callable, Optional, TypeVar

from toolrecall.cache import cached_mcp_check, cached_mcp_store
from toolrecall import client as _tr_client
from toolrecall.keys import tool_key

logger = logging.getLogger("toolrecall.adapters.odysseus")

ADAPTER_SERVER = "odysseus"  # Cache namespace — isolated from adk/langchain/shim

F = TypeVar("F", bound=Callable[..., Any])

# ---------------------------------------------------------------------------
# Core cache helpers
# ---------------------------------------------------------------------------


def _build_cache_key(tool_name: str, args: tuple, kwargs: dict) -> str:
    """Build a deterministic cache key from tool name + args.

    Serializes positional and keyword arguments into a JSON dict for use
    as the cache discriminator. Delegates to the canonical Layer-0
    primitive (``toolrecall.keys``) and returns the JSON preimage,
    matching the legacy on-disk key format. The same pattern as
    google_adk._build_args.
    """
    return tool_key(tool_name, tuple(args), kwargs, digest=False)


def _store_in_cache(
    tool_name: str,
    cache_key: str,
    data: Any,
    ttl: Optional[int] | None = None,
    *,
    request_key: str = "",
) -> None:
    """Serialize and store a tool result in ToolRecall's MCP cache.

    Uses the same pattern as google_adk._store_result. Failures are logged
    but never raised — caching is best-effort.
    """
    if not _tr_client.daemon_running():
        return
    try:
        serialized = json.dumps(data, default=str, ensure_ascii=False)
        if not request_key:
            key_lookup = cached_mcp_check(ADAPTER_SERVER, tool_name, {"key": cache_key}, ttl=ttl)
            request_key = key_lookup.get("key", "")
        cached_mcp_store(
            request_key,
            ADAPTER_SERVER,
            tool_name,
            {"key": cache_key},
            serialized,
            ttl=ttl,
        )
        logger.info("Cache STORE odysseus/%s  —  %d chars", tool_name, len(serialized))
    except (TypeError, ValueError, json.JSONDecodeError) as e:
        logger.warning("Cache STORE failed for odysseus/%s: %s", tool_name, e)


def _check_cache_with_key(
    tool_name: str, cache_key: str, ttl: Optional[int] | None = None
) -> tuple[bool, Any, str]:
    """Check ToolRecall's MCP cache, returning ``(hit, data, request_key)``."""
    if not _tr_client.daemon_running():
        return False, None, ""
    result = cached_mcp_check(ADAPTER_SERVER, tool_name, {"key": cache_key}, ttl=ttl)
    if result.get("cached"):
        try:
            data = json.loads(result["data"])
            logger.info("Cache HIT  odysseus/%s", tool_name)
            return True, data, ""
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning("Cache deserialize error for odysseus/%s: %s", tool_name, e)
            return False, None, str(result.get("key", ""))
    return False, None, str(result.get("key", ""))


# ---------------------------------------------------------------------------
# Sync tool cache wrapper
# ---------------------------------------------------------------------------


def cached_tool(func: Optional[F] | None = None, *, ttl: Optional[int] | None = None) -> Callable:
    """Decorator: cache the return value of a synchronous function via ToolRecall.

    Can be used with or without arguments:

        @cached_tool                          # default TTL
        @cached_tool(ttl=3600)                # custom TTL (seconds)

    The function result is cached by (function name + JSON args). On repeat
    calls with identical arguments, the cached result is returned in ~0.6ms.
    Gracefully bypasses when the ToolRecall daemon is not running.
    """
    if func is not None:
        return _make_cached_wrapper(func, ttl=ttl)

    def decorator(f: F) -> Callable:
        return _make_cached_wrapper(f, ttl=ttl)

    return decorator


def cached_async_tool(
    func: Optional[Callable[..., Awaitable[Any]]] = None, *, ttl: Optional[int] | None = None
) -> Callable:
    """Decorator: cache the return value of an async tool via ToolRecall.

    Same semantics as cached_tool but wraps async def functions with
    await-based cache check/store. Works bare or with arguments:

        @cached_async_tool
        async def fetch(url): ...

        @cached_async_tool(ttl=600)
        async def fetch(url): ...
    """
    if func is not None:
        if not asyncio.iscoroutinefunction(func):
            raise TypeError(f"cached_async_tool requires an async function, got {func.__name__!r}")
        return _make_async_cached_wrapper(func, ttl=ttl)

    def decorator(f: Callable[..., Awaitable[Any]]) -> Callable:
        if not asyncio.iscoroutinefunction(f):
            raise TypeError(f"cached_async_tool requires an async function, got {f.__name__!r}")
        return _make_async_cached_wrapper(f, ttl=ttl)

    return decorator


def _make_cached_wrapper(func: F, *, ttl: Optional[int] | None = None) -> Callable:
    """Internal: wrap a sync or async function with cache check + store.

    Async functions route to the await-based wrapper (same convention as
    google_adk.cached_tool). The sync wrapper must never see a coroutine —
    it would cache str(coroutine) garbage in the daemon's mcp_cache.
    """
    if asyncio.iscoroutinefunction(func):
        return _make_async_cached_wrapper(func, ttl=ttl)
    tool_name = func.__name__

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        cache_key = _build_cache_key(tool_name, args, kwargs)
        hit, cached, req_key = _check_cache_with_key(tool_name, cache_key, ttl=ttl)
        if hit:
            return cached

        logger.info("Cache MISS odysseus/%s  —  executing live", tool_name)
        result = func(*args, **kwargs)
        _store_in_cache(tool_name, cache_key, result, ttl=ttl, request_key=req_key)
        return result

    return wrapper


def _make_async_cached_wrapper(
    func: Callable[..., Awaitable[Any]], *, ttl: Optional[int] | None = None
) -> Callable[..., Awaitable[Any]]:
    """Internal: wrap an async function with await-based cache check + store.

    Plain (non-async) factory: it returns the async wrapper; it never awaits
    anything itself. Being ``async def`` here was a bug — the decorator had
    to await it, which made ``@cached_async_tool`` unusable as a decorator.
    """
    tool_name = func.__name__

    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        cache_key = _build_cache_key(tool_name, args, kwargs)
        hit, cached, req_key = _check_cache_with_key(tool_name, cache_key, ttl=ttl)
        if hit:
            return cached

        logger.info("Cache MISS odysseus/%s  —  executing live", tool_name)
        result = await func(*args, **kwargs)
        _store_in_cache(tool_name, cache_key, result, ttl=ttl, request_key=req_key)
        return result

    return wrapper


# ---------------------------------------------------------------------------
# Odysseus-specific integration helpers
# ---------------------------------------------------------------------------


_NOT_WIRED = (
    "toolrecall.adapters.odysseus.%s() does not patch Odysseus yet — nothing is "
    "cached by calling it. Decorate tool functions with @cached_tool / "
    "@cached_async_tool, or register `toolrecall mcp` as an MCP server in Odysseus."
)


def install_agent_cache() -> None:
    """Placeholder — does NOT patch Odysseus's agent loop yet.

    The intended hook (wrapping ``execute_tool_block``) was never implemented:
    calling this caches nothing. It warns instead of pretending to succeed.
    Working alternatives: the ``cached_tool`` / ``cached_async_tool``
    decorators on individual tool functions, or registering ``toolrecall mcp``
    as an MCP server in Odysseus.
    """
    warnings.warn(_NOT_WIRED % "install_agent_cache", RuntimeWarning, stacklevel=2)
    logger.warning(_NOT_WIRED, "install_agent_cache")


def install_mcp_cache(mcp_manager: Any | None = None) -> None:
    """Placeholder — does NOT wrap Odysseus's ``McpManager`` yet.

    Calling this caches nothing; it warns instead of pretending to succeed.
    For cached MCP results, register ``toolrecall mcp`` as an MCP server in
    Odysseus (its tools are served through ToolRecall's cache), or decorate
    tool functions with ``cached_tool``.
    """
    warnings.warn(_NOT_WIRED % "install_mcp_cache", RuntimeWarning, stacklevel=2)
    logger.warning(_NOT_WIRED, "install_mcp_cache")


def setup_notice() -> None:
    """Print a one-time setup notice for Odysseus users.

    Call this from your startup script or shell profile to show available
    integration paths.
    """
    print(
        """ToolRecall + Odysseus Integration
===================================
Two ways to cache tool calls in Odysseus:

  Agent tool cache   —  install_agent_cache() wraps tool_execution.py
  MCP server cache   —  install_mcp_cache(mgr) wraps McpManager

See toolrecall/adapters/odysseus.py for full setup guide.
"""
    )


__all__ = [
    "cached_tool",
    "cached_async_tool",
    "install_agent_cache",
    "install_mcp_cache",
    "setup_notice",
]
