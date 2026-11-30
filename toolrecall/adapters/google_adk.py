# Copyright (c) 2026 Robin Schultka
# SPDX-License-Identifier: MIT
# Source: https://github.com/whiskybeer/toolrecall
"""
Google ADK Adapter — @cached_tool decorator for ADK @tool functions.
Requires: google-adk (optional dependency — install via pip install google-adk)

The Python shim already caches file reads (open()) at the interpreter level.
This adapter fills the gap: ADK @tool functions that make API calls, search
queries, or database lookups — code the shim can't see.

Usage:
    # Requires: pip install google-adk
    from toolrecall.adapters import google_adk
    from google.adk.tools.function_tool import FunctionTool

    @FunctionTool
    @google_adk.cached_tool(ttl=300)
    def search_web(query: str) -> str:
        # This runs only on cache miss
        return external_api_call(query)

Correctness rules (a wrong cache hit is a bug, not a missed saving):

* **Key** = ``<module>.<qualname>`` + the *bound* arguments (defaults applied, so
  ``f("a")``, ``f(q="a")`` and ``f("a", limit=<default>)`` share one entry).
  Two tools called ``search`` in different modules never collide. An ADK
  context parameter (``ToolContext`` / ``tool_context``) is injected by ADK
  per invocation and is *not* part of the key.
* **State replay** — if the tool writes to ``tool_context.state``, the writes
  are recorded on a miss and re-applied on a hit, so a cache hit behaves like
  the real call. Tools that *read* ``tool_context.state`` to compute their
  result must not be cached (state is not in the key) — pass ``read_only=False``.
* **Writes are never cached.** Cacheability comes from the same classifier the
  daemon uses for MCP tools (``mcp_tool_is_cacheable``: ``apply_fix`` /
  ``create_issue`` are not cacheable, ``get_*`` / ``search_*`` are). A
  non-cacheable tool always runs, and afterwards drops every cached ``adk``
  entry, so a later read cannot return pre-write data. Override with
  ``read_only=True`` / ``False`` when the name misleads.
* **Scopes** — a write drops every cached entry in *its own scope*; tools
  without ``scope=`` share one default scope (safe, but an unrelated remote
  lookup is evicted too). Put independent lookups in their own scope
  (``scope="tracker"``) and they survive writes elsewhere; a write never
  touches another scope, so give reads and the writes that affect them the
  same scope.
* **Fidelity** — only results that survive a JSON round trip unchanged are
  stored (str, int, float, bool, None, list/dict with str keys). Tuples,
  dataclasses, bytes, non-str dict keys are returned live and not cached, so a
  hit never has a different type from a miss. Arguments that are not
  JSON-serializable bypass the cache for that call.
"""

import asyncio
import copy
import functools
import inspect
import json
import logging
import re
import time

from toolrecall import client as _tr_client
from toolrecall.cache import cached_mcp_check, cached_mcp_store
from toolrecall.caching.mcp import (
    _MCP_READ_VERBS,
    invalidate_mcp_server,
    mcp_tool_is_cacheable,
)

logger = logging.getLogger("toolrecall.adapters.google_adk")

ADAPTER_SERVER = "adk"  # Cache namespace for ADK tool calls

# Parameters ADK injects per invocation (never model-supplied, never keyed).
_CONTEXT_MARKERS = ("ToolContext", "CallbackContext", "InvocationContext", "ReadonlyContext")
_CONTEXT_PARAM_NAME = "tool_context"
# The daemon's MCP classifier treats a name with no known write verb as cacheable
# (it also invalidates on writes, so that is tolerable there). An ADK tool is
# decorated explicitly, so be stricter: these verbs mark a tool as a write even
# though the shared set lacks them. read_only=True overrides.
_ADK_EXTRA_WRITE_VERBS = frozenset(
    {
        "add", "append", "apply", "change", "charge", "clear", "destroy", "drop",
        "fix", "install", "mark", "modify", "notify", "pay", "save", "schedule",
        "store", "transfer", "uninstall",
    }
)  # fmt: skip
_DAEMON_MEMO_TTL_S = 2.0
_daemon_memo: dict = {"key": None, "ts": 0.0, "up": False}


def cached_tool(
    func=None, *, ttl: int | None = None, read_only: bool | None = None, scope: str | None = None
):
    """Decorator: cache ADK @tool function results via ToolRecall.

    Can be used with or without arguments:
        @cached_tool                         # default TTL, cacheability from name
        @cached_tool(ttl=300)                # custom TTL in seconds
        @cached_tool(read_only=True)         # force caching (name misleads)
        @cached_tool(read_only=False)        # never cache; run, then drop the
                                             # cached entries of its scope (a write)
        @cached_tool(scope="tracker")        # invalidation domain (default: all ``adk``)

    Args:
        func: The ADK @tool function to wrap (when used without parens).
        ttl: Cache TTL in seconds. None = use daemon default.
        read_only: None = infer from the function name (same classifier the
            daemon applies to MCP tools). True/False overrides it.
        scope: Invalidation domain. A write tool only drops cached entries of
            its own scope. None = the shared default scope.

    Returns:
        Wrapped function with transparent caching.
    """
    if func is not None:
        return _make_cached(func, ttl=ttl, read_only=read_only, scope=scope)

    def decorator(f):
        return _make_cached(f, ttl=ttl, read_only=read_only, scope=scope)

    return decorator


class _Call:
    """One tool invocation's cache plan."""

    __slots__ = ("tool_name", "arguments", "ctx", "key", "hit", "value")

    def __init__(self, tool_name, arguments, ctx):
        self.tool_name = tool_name
        self.arguments = arguments
        self.ctx = ctx
        self.key = ""
        self.hit = False
        self.value = None


def _make_cached(
    func, *, ttl: int | None = None, read_only: bool | None = None, scope: str | None = None
):
    """Internal: wrap a function with cache check + store."""
    short_name = func.__name__
    tool_name = f"{getattr(func, '__module__', '')}.{getattr(func, '__qualname__', short_name)}"
    server = ADAPTER_SERVER if scope is None else f"{ADAPTER_SERVER}:{scope}"
    cacheable = _infer_cacheable(short_name) if read_only is None else bool(read_only)
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        sig = None
    ctx_name = _context_param(sig) if sig else None
    if not cacheable:
        logger.debug("adk/%s is not cacheable — runs live, invalidates adk cache", tool_name)

    def begin(args, kwargs) -> _Call | None:
        """Plan the call; None = run live without touching the cache."""
        if sig is None or not _daemon_up():
            return None
        try:
            bound = sig.bind(*args, **kwargs)
        except TypeError:
            return None  # let the real call raise the real error
        bound.apply_defaults()
        arguments = dict(bound.arguments)
        ctx = arguments.pop(ctx_name, None) if ctx_name else None
        try:
            json.dumps(arguments, sort_keys=True)
        except (TypeError, ValueError):
            logger.debug("adk/%s: arguments not JSON-serializable — bypassing cache", tool_name)
            return None
        call = _Call(tool_name, arguments, ctx)
        result = cached_mcp_check(server, tool_name, arguments, ttl=ttl)
        call.key = result.get("key", "")
        if result.get("cached"):
            envelope = _load_envelope(result.get("data"))
            if envelope is not None:
                _replay_state(ctx, envelope.get("s"))
                call.hit, call.value = True, envelope["v"]
                logger.info("Cache HIT  adk/%s  —  %s", short_name, _summarize_args(arguments))
        return call

    def finish(call: _Call, data, state_before):
        _store_result(call, server, data, state_before, ttl)

    @functools.wraps(func)
    def sync_wrapper(*args, **kwargs):
        if not cacheable:
            try:
                return func(*args, **kwargs)
            finally:
                _drop_namespace(server)
        call = begin(args, kwargs)
        if call is None:
            return func(*args, **kwargs)
        if call.hit:
            return call.value
        logger.info("Cache MISS adk/%s  —  executing live", short_name)
        before = _state_snapshot(call.ctx)
        data = func(*args, **kwargs)
        finish(call, data, before)
        return data

    @functools.wraps(func)
    async def async_wrapper(*args, **kwargs):
        if not cacheable:
            try:
                return await func(*args, **kwargs)
            finally:
                _drop_namespace(server)
        call = begin(args, kwargs)
        if call is None:
            return await func(*args, **kwargs)
        if call.hit:
            return call.value
        logger.info("Cache MISS adk/%s  —  executing live", short_name)
        before = _state_snapshot(call.ctx)
        data = await func(*args, **kwargs)
        finish(call, data, before)
        return data

    return async_wrapper if asyncio.iscoroutinefunction(func) else sync_wrapper


# ---- helpers ---------------------------------------------------------------


def _infer_cacheable(name: str) -> bool:
    """Daemon classifier + ADK extras. A leading read verb (get_, list_ …) wins."""
    if not mcp_tool_is_cacheable(name):
        return False
    tokens = [
        t
        for t in re.split(r"[^a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower())
        if t
    ]
    return not (
        tokens and tokens[0] not in _MCP_READ_VERBS and set(tokens) & _ADK_EXTRA_WRITE_VERBS
    )


def _daemon_up() -> bool:
    """daemon_running() is a socket round trip (~0.6 ms) — memoize briefly."""
    key = (getattr(_tr_client, "_DEFAULT_PATH", None), _tr_client.daemon_running)
    now = time.monotonic()
    if _daemon_memo["key"] != key or now - _daemon_memo["ts"] > _DAEMON_MEMO_TTL_S:
        _daemon_memo.update(key=key, ts=now, up=bool(_tr_client.daemon_running()))
    return _daemon_memo["up"]


def _context_param(sig: inspect.Signature) -> str | None:
    """Name of the ADK-injected context parameter, if the tool has one."""
    for name, param in sig.parameters.items():
        annotation = str(param.annotation)
        if name == _CONTEXT_PARAM_NAME or any(m in annotation for m in _CONTEXT_MARKERS):
            return name
    return None


def _drop_namespace(server: str):
    """A non-cacheable (write) tool ran: cached ``adk`` reads may be stale."""
    if _daemon_up():
        invalidate_mcp_server(server)


def _load_envelope(raw) -> dict | None:
    try:
        envelope = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return envelope if isinstance(envelope, dict) and "v" in envelope else None


def _state_snapshot(ctx) -> dict | None:
    state = getattr(ctx, "state", None)
    if state is None:
        return None
    try:
        return copy.deepcopy(dict(state.to_dict()))
    except Exception:
        return None


def _state_delta(ctx, before: dict | None) -> dict | None:
    """State keys the tool added/changed. None = unknowable → do not cache."""
    if before is None:
        return {} if getattr(ctx, "state", None) is None else None
    after = _state_snapshot(ctx)
    if after is None:
        return None
    return {k: v for k, v in after.items() if k not in before or before[k] != v}


def _replay_state(ctx, delta):
    if not delta or ctx is None:
        return
    state = getattr(ctx, "state", None)
    if state is None:
        return
    for k, v in delta.items():
        state[k] = v


def _roundtrips(value) -> str | None:
    """JSON text of ``value`` iff loading it back gives an equal value."""
    try:
        text = json.dumps(value, ensure_ascii=False)
        return text if json.loads(text) == value else None
    except (TypeError, ValueError):
        return None


def _store_result(call: _Call, server: str, data, state_before, ttl):
    """Store ``{"v": result, "s": state delta}`` — only if it replays faithfully."""
    delta = _state_delta(call.ctx, state_before)
    envelope = None
    if delta is not None and _roundtrips(delta) is not None:
        envelope = _roundtrips({"v": data, "s": delta})
    if envelope is None:
        logger.warning(
            "adk/%s: result or state delta does not survive a JSON round trip (%s) — not cached",
            call.tool_name,
            type(data).__name__,
        )
        return
    cached_mcp_store(call.key, server, call.tool_name, call.arguments, envelope, ttl=ttl)
    logger.info("Cache STORE adk/%s  —  %d chars", call.tool_name, len(envelope))


def _summarize_args(arguments: dict) -> str:
    """Short human-readable arg summary for log messages."""
    parts = []
    for k, v in list(arguments.items())[:3]:
        s = str(v)
        if len(s) > 40:
            s = s[:37] + "..."
        parts.append(f"{k}={s}")
    return ", ".join(parts)
