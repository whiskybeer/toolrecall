"""ToolRecall Forward Proxy — modularized subpackage facade.

Submodules:
  - ``toolrecall.proxy.canon``        (provider prompt canonicalizers & key tracing)
  - ``toolrecall.proxy.dedup_policy`` (request-body dedup, sampling bypass, resilience config)
  - ``toolrecall.proxy.prefix``       (prefix fingerprinting, wire stabilization, attribution)
  - ``toolrecall.proxy.usage``        (usage CSV logging, SSE usage parsing, bust summary)
  - ``toolrecall.proxy.server``       (ForwardProxyHandler, ThreadedHTTPServer, run_forward_proxy)
  - ``toolrecall.proxy.debug``        (DebugHandler, run_debug_server)

This package ``__init__`` preserves the historical ``toolrecall.proxy.*`` import
surface and forwards mutable attributes to their canonical owning submodules.
"""

import sys
import types

from toolrecall.proxy import dedup_policy as _dedup_policy
from toolrecall.proxy import prefix as _prefix
from toolrecall.proxy import server as _server
from toolrecall.proxy import usage as _usage

from toolrecall.proxy.canon import (  # noqa: F401
    _CTX_SECTION_BREAK,
    _CTX_SECTION_MARKER,
    _RE_AG_BRAIN_PATH,
    _RE_AG_CONV_ID,
    _RE_AG_SETTINGS_CHANGE,
    _RE_AG_TIME,
    _RE_CANON_CONV_STARTED,
    _RE_CANON_DURATION,
    _RE_CANON_GIT_STATUS,
    _RE_CANON_SESSION_ID,
    _RE_CANON_TIMESTAMP,
    _RE_CANON_TOOL_DEFAULT_MS,
    _RE_CANON_USER_EMAIL,
    _RE_CANON_UUID,
    _RE_CTX_SECTION,
    _RE_DANGLING_COMMA,
    _RE_INDENT_EMPTY,
    _RE_LEADING_COMMA,
    _RE_SPACE_AFTER_COLON,
    _ag_canon_message,
    _ag_canon_text,
    _ag_canon_walk,
    _canon_text,
    _canon_walk,
    _canonicalize_body,
    _canonicalize_default,
    _cc_canon_grep_results,
    _cc_canon_message,
    _cc_canon_tools,
    _cc_canon_walk,
    _cc_sort_grep_block,
    _cc_sort_lines,
    _cc_strip_cache_control,
    _collapse_named_arrays,
    _git_norm_walk,
    _hermes_canon_text,
    _hermes_canon_walk,
    _key_trace,
    _normalize_git_context,
    _sse_complete,
    _strip_ctx_section,
    _strip_env_objects,
    _strip_tagged_blocks,
)
from toolrecall.proxy.debug import (  # noqa: F401
    DebugHandler,
    run_debug_server,
)
from toolrecall.proxy.dedup_policy import (  # noqa: F401
    _DEDUP_PATH_SUFFIXES,
    _api_cache_category,
    _bypass_sampled_enabled,
    _dedup_enabled,
    _dedup_env_num,
    _explicit_sampling,
    _forward_breakers,
    _is_dedup_path,
    _is_gemini_generate_path,
    _is_gemini_stream_path,
    _is_working_set_path,
    _maybe_dedup_body,
    _resilience_flag,
    _resilience_num,
)
from toolrecall.proxy.prefix import (  # noqa: F401
    _PREFIX_CHAINS,
    _PREFIX_LOCK,
    _RE_STABILIZE_ADDITIONAL_METADATA,
    _RE_STABILIZE_CONV_STARTED,
    _RE_STABILIZE_CURRENT_TIME,
    _RE_STABILIZE_LOCAL_TIME,
    _compute_prefix_fingerprint,
    _evaluate_prefix_bust,
    _extract_cache_read_tokens,
    _notify_context_attribution,
    _stabilize_prefix_enabled,
    _stabilize_wire_prefix,
    _stabilize_wire_text,
)
from toolrecall.proxy.server import (  # noqa: F401
    FORWARD_HOSTS,
    MAX_BODY_SIZE,
    PATH_ROUTES,
    _FORWARD_STREAM_TIMEOUT,
    _FORWARD_TIMEOUT,
    _SSRF_SAFE_HOST,
    _STREAM_RE,
    ForwardProxyHandler,
    ThreadedHTTPServer,
    TransportClient,
    _RequestPolicy,
    _bind_proxy_server,
    _host_allowed,
    _is_replayable_2xx,
    _load_extra_hosts,
    log,
    run_forward_proxy,
)
from toolrecall.proxy.usage import (  # noqa: F401
    _USAGE_LOG_HEADER,
    _USAGE_LOG_LOCK,
    _USAGE_LOG_PATH,
    _csv_escape,
    _init_usage_log,
    _log_proxy_usage,
    _normalize_gemini_usage,
    _parse_sse_usage_tail,
    _try_parse_usage,
    summarize_prefix_busts,
)
from toolrecall.proxy.working_set_policy import (  # noqa: F401
    _maybe_working_set_body,
)

_FORWARDED_ATTRS: dict[str, types.ModuleType] = {
    "_USAGE_LOG_PATH": _usage,
    "_USAGE_LOG_HEADER": _usage,
    "_USAGE_LOG_LOCK": _usage,
    "log": _server,
    "ThreadedHTTPServer": _server,
    "_bind_proxy_server": _server,
    "TransportClient": _server,
    "_host_allowed": _server,
    "FORWARD_HOSTS": _server,
    "_FORWARD_TIMEOUT": _server,
    "_FORWARD_STREAM_TIMEOUT": _server,
    "_forward_breakers": _dedup_policy,
    "_PREFIX_CHAINS": _prefix,
}


class _ProxyFacadeModule(types.ModuleType):
    def __getattribute__(self, name: str):
        forwarded = super().__getattribute__("_FORWARDED_ATTRS")
        target = forwarded.get(name)
        if target is not None:
            return getattr(target, name)
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value):
        forwarded = super().__getattribute__("_FORWARDED_ATTRS")
        target = forwarded.get(name)
        if target is not None:
            setattr(target, name, value)
            return
        super().__setattr__(name, value)


# Preserve ``importlib.reload(toolrecall.proxy)`` semantics for extra hosts.
_server.FORWARD_HOSTS = set(_server._BASE_FORWARD_HOSTS) | _server._load_extra_hosts()

sys.modules[__name__].__class__ = _ProxyFacadeModule
