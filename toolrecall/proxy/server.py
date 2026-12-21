"""ToolRecall forward proxy — HTTP server and request handler (``:8569``).

Agents reach it by URL redirection naming the upstream
(``OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1``,
``ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com``); no TLS interception, headers
and body pass through intact. ``run_forward_proxy`` binds the threaded server;
the daemon starts it automatically, ``toolrecall serve`` runs it standalone.

One request through ``ForwardProxyHandler._handle``:

1. ``_resolve_target`` — upstream host and path from ``X-Target-Host``,
   ``Host``, the path prefix and the API-key prefix. ``_host_allowed`` is the
   SSRF guard: only known LLM hosts plus ``[forward_proxy].extra_hosts``.
2. ``_read_body`` — the opt-in rewrites, in this order: Working Set eviction
   (``working_set_policy``), request-body dedup (``dedup_policy``), wire-prefix
   stabilisation (``prefix``), egress credential scan (``toolrecall.egress``).
   Everything after this step sees the rewritten body.
3. ``_request_policy`` — no-cache headers, sampled requests, the
   canonicalization profile (``canon``) and the cache key
   (``toolrecall.keys``).
4. Serve: streaming (SSE relayed chunk by chunk, then reconstructed and
   stored), no-cache passthrough, cache hit (replayed, also as synthetic SSE
   for streaming clients) or miss (forwarded with optional retry, 2xx stored).

Every request appends one row to the usage CSV (``usage``) with agent, model
and session attribution (``attribution``). Only 2xx responses are cached.
"""

import hashlib
import http.client
import http.server
import json
import logging
import os
import re
import sys
import time
import typing
import urllib.parse
from socketserver import ThreadingMixIn

from toolrecall import tee_settle
from toolrecall.keys import api_request_hash, content_digest
from toolrecall.proxy.attribution import extract_model_session as _extract_model_session
from toolrecall.proxy.canon import (
    _canonicalize_body,
    _canonicalize_default,
    _key_trace,
    _sse_complete,
)
from toolrecall.proxy.dedup_policy import (
    _api_cache_category,
    _bypass_sampled_enabled,
    _explicit_sampling,
    _forward_breakers,
    _is_dedup_path,
    _is_gemini_generate_path,
    _is_working_set_path,
    _maybe_dedup_body,
    _resilience_flag,
    _resilience_num,
)
from toolrecall.proxy.prefix import (
    _evaluate_prefix_bust,
    _extract_cache_read_tokens,
    _notify_context_attribution,
    _stabilize_prefix_enabled,
    _stabilize_wire_prefix,
)
from toolrecall.proxy.usage import (
    _log_proxy_usage,
    _parse_sse_usage_tail,
    _redact_path_secrets,
    _try_parse_usage,
    note_wave,
)
from toolrecall.proxy.working_set_policy import _maybe_working_set_body
from toolrecall.transport import TransportClient

log = logging.getLogger("toolrecall.proxy")

# Maximum POST body size (5 MB) — prevents OOM from malicious payloads
# or misconfigured clients sending multi-GB blobs to a localhost process.
MAX_BODY_SIZE = 5 * 1024 * 1024

# Regex to detect streaming requests in JSON body.
# Matches "stream": true with any whitespace (including none) around the colon.
# Catches canonical JSON ({"stream": true}), compact ({"stream":true}),
# and any whitespace variation providers might send.
_STREAM_RE = re.compile(rb'"stream"\s*:\s*true')


# Upstream HTTPS connection timeout. Configurable via TOOLRECALL_FORWARD_TIMEOUT
# env var (seconds). Default: 30s for normal API calls, 300s for streaming SSE.
_FORWARD_TIMEOUT = int(os.environ.get("TOOLRECALL_FORWARD_TIMEOUT", "30"))
_FORWARD_STREAM_TIMEOUT = int(os.environ.get("TOOLRECALL_FORWARD_STREAM_TIMEOUT", "300"))


# ─── Constants: known API hosts ─────────────────────────────────────────────

# Known LLM API hosts that the forward proxy routes requests for.
_BASE_FORWARD_HOSTS = frozenset(
    {
        "api.openai.com",
        "api.anthropic.com",
        "generativelanguage.googleapis.com",
        "api.deepseek.com",
        "api.x.ai",
        "api.mistral.ai",
        "api.groq.com",
        "api.together.xyz",
        "openrouter.ai",
    }
)
FORWARD_HOSTS = set(_BASE_FORWARD_HOSTS)


def _load_extra_hosts() -> set[str]:
    """User-declared trusted LLM endpoints (provider-agnostic support).

    Sources (merged):
      - `[forward_proxy] extra_hosts = ["llm.corp.example", ...]` in config
      - TOOLRECALL_FORWARD_EXTRA_HOSTS env (comma-separated)

    Keeps the SSRF allowlist default-deny: only hosts the USER named are
    forwarded to — a custom OpenAI-compatible gateway (Azure, LiteLLM,
    vLLM, Ollama) is reachable only after the operator declares it.
    """
    extra: set[str] = set()
    try:
        from toolrecall.config import load_config

        # NOTE: Config.get(*keys, default=) — passing a dict as a positional
        # "key" raises TypeError unhashable (found by the config-path test).
        section = load_config().get("forward_proxy", default={})
        configured = section.get("extra_hosts", []) if isinstance(section, dict) else []
        if isinstance(configured, list):
            for h in configured:
                if isinstance(h, str) and h.strip():
                    extra.add(h.strip().lower().rstrip("."))
    except Exception:
        pass  # config unavailable (tests/embedding) — hardcoded list still applies
    env_val = os.environ.get("TOOLRECALL_FORWARD_EXTRA_HOSTS", "")
    for h in env_val.split(","):
        h = h.strip().lower().rstrip(".")
        if h:
            extra.add(h)
    # normalize: bare host or host:port — allowlist check strips the port
    return {h.split(":", 1)[0] for h in extra}


FORWARD_HOSTS |= _load_extra_hosts()


def _is_loopback_host(host: str) -> bool:
    """True for localhost / 127.x / ::1, with or without a port or IPv6 brackets."""
    h = host.strip().lower()
    if h.startswith("["):
        h = h[1:].split("]", 1)[0]
    elif h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h in ("localhost", "::1") or h.startswith("127.")


URL_TARGET_PREFIX = "/t/"


def _split_url_target(path: str) -> tuple[str | None, str]:
    """Upstream named in the URL: ``/t/<host[:port]>/<rest>`` -> (host, "/<rest>").

    This is how agents that cannot send custom headers name their upstream: the
    target goes into the base URL they already configure, e.g.
    ``ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com``. Returns
    (None, path) when the path carries no target and ("", path) when the target
    is malformed (refused locally).
    """
    if not path.startswith(URL_TARGET_PREFIX):
        return None, path
    host, _, rest = path[len(URL_TARGET_PREFIX) :].partition("/")
    if "?" in host:
        host, _, query = host.partition("?")
        rest = rest + "?" + query
    if not host or not _SSRF_SAFE_HOST.fullmatch(host):
        return "", path
    return host, "/" + rest


def _implicit_routing_enabled() -> bool:
    """Legacy SDK-redirect guessing (path / API-key prefix -> cloud host). Default OFF.

    Without it, a request that does not name its upstream via X-Target-Host is
    answered locally (400) and no outbound connection is opened. Guessing sent
    local-model traffic to api.openai.com because local servers speak the
    OpenAI-compatible paths. Opt in with ``[forward_proxy] implicit_routing =
    true`` or TOOLRECALL_FORWARD_IMPLICIT_ROUTING=1.
    """
    env = os.environ.get("TOOLRECALL_FORWARD_IMPLICIT_ROUTING", "").strip().lower()
    if env:
        return env in ("1", "true", "yes", "on")
    try:
        from toolrecall.config import load_config

        section = load_config().get("forward_proxy", default={})
        return isinstance(section, dict) and section.get("implicit_routing") is True
    except Exception:
        return False


def _host_allowed(host: str) -> bool:
    """SSRF guard — only known, trusted LLM API hosts may be forwarded to.

    target_host is derived from caller-controlled headers (Host /
    X-Target-Host), so every outbound connection must be checked against this
    allowlist first. This prevents using the localhost proxy as a relay to
    cloud-metadata endpoints or internal services (py/full-ssrf).

    When ``TOOLRECALL_FORWARD_ONLY_HOSTS`` is set (comma-separated hosts),
    forwarding is strictly restricted to that list and all default cloud
    ``FORWARD_HOSTS`` are denied — useful for air-gapped / local-only runs.
    """
    bare = host.split(":", 1)[0].lower().rstrip(".")
    only = os.environ.get("TOOLRECALL_FORWARD_ONLY_HOSTS", "").strip()
    if only:
        allowed = {
            h.strip().split(":", 1)[0].lower().rstrip(".") for h in only.split(",") if h.strip()
        }
        return bare in allowed
    return bare in FORWARD_HOSTS


# Sink-level SSRF barrier (CodeQL py/full-ssrf): the _host_allowed() helper
# above is runtime-sufficient but invisible to the query's dataflow. A
# re.fullmatch against this pattern IS a modeled sanitizer: a host passing it
# is proven to be a bare host token (hostname / IPv4 / IPv6 literal, optional
# :port, brackets allowed) — never a scheme, userinfo, path, or query, since
# '/', '@', '?' and whitespace cannot appear. Runtime authorization stays
# with _host_allowed(); this is the sink-level structural proof.
# Accepts: api.openai.com, localhost, 127.0.0.1, ::1, [::1]:8080, host:8080.
# Rejects: "http://x", "x/y", "x@y", "x y", "x?y", "". Case-insensitive by
# design: Host headers preserve caller case while _host_allowed() lowercases.
_SSRF_SAFE_HOST = re.compile(r"[a-zA-Z0-9._\[\]:-]+")


# Path-based routing: maps distinctive path prefixes to API hosts.
# Legacy guess, only with [forward_proxy] implicit_routing = true, when the SDK sends
# Host: localhost and no /t/<host> or X-Target-Host names the upstream.
# Ordered by specificity — more specific paths checked first.
# /v1beta and /v1alpha (Google) must be checked before /v1 to avoid matching /v1/... wrongly.
PATH_ROUTES: list[tuple[str, str]] = [
    ("generativelanguage.googleapis.com", "/v1beta"),
    ("generativelanguage.googleapis.com", "/v1alpha"),
    ("api.anthropic.com", "/v1/messages"),
    ("api.anthropic.com", "/v1/complete"),
    ("api.openai.com", "/v1/chat/completions"),
    ("api.openai.com", "/v1/embeddings"),
    ("api.openai.com", "/v1/models"),
    ("api.openai.com", "/v1/images"),
    ("api.openai.com", "/v1/audio"),
    ("api.openai.com", "/v1/moderations"),
    ("api.openai.com", "/v1/files"),
    ("api.openai.com", "/v1/fine_tuning"),
    ("api.openai.com", "/v1/assistants"),
    ("api.openai.com", "/v1/threads"),
    ("api.openai.com", "/v1/vector_stores"),
    ("api.openai.com", "/v1/batches"),
    ("api.openai.com", "/v1/organization"),
    ("api.openai.com", "/v1/projects"),
    ("api.openai.com", "/v1/realtime"),
    ("api.openai.com", "/v1/responses"),
    ("api.deepseek.com", "/v1/chat/completions"),
    ("api.deepseek.com", "/v1/models"),
    ("api.deepseek.com", "/v1/user"),
    ("api.deepseek.com", "/v1/dashboard"),
    ("api.x.ai", "/v1/chat/completions"),
    ("api.x.ai", "/v1/embeddings"),
    ("api.x.ai", "/v1/models"),
    ("api.mistral.ai", "/v1/chat/completions"),
    ("api.mistral.ai", "/v1/embeddings"),
    ("api.mistral.ai", "/v1/models"),
    ("api.mistral.ai", "/v1/fim"),
    ("api.mistral.ai", "/v1/agents"),
    ("api.mistral.ai", "/v1/files"),
    ("api.groq.com", "/v1/chat/completions"),
    ("api.groq.com", "/v1/embeddings"),
    ("api.groq.com", "/v1/models"),
    ("api.groq.com", "/v1/audio"),
    ("api.together.xyz", "/v1/chat/completions"),
    ("api.together.xyz", "/v1/embeddings"),
    ("api.together.xyz", "/v1/models"),
    ("api.together.xyz", "/v1/images"),
    ("api.together.xyz", "/v1/files"),
    ("openrouter.ai", "/v1/chat/completions"),
    ("openrouter.ai", "/v1/models"),
    # Fallback /v1 for any provider not listed above (e.g. custom endpoints)
    ("api.openai.com", "/v1"),
    ("api.anthropic.com", "/v1"),
    ("api.deepseek.com", "/v1"),
    ("api.x.ai", "/v1"),
    ("api.mistral.ai", "/v1"),
    ("api.groq.com", "/v1"),
    ("api.together.xyz", "/v1"),
    ("openrouter.ai", "/v1"),
]


def _resolve_request_agent(headers) -> str:
    """Caller identity for this request, or ``''`` when it declared none.

    Precedence is header → env → nothing, and it is defined ONCE because two
    call sites depend on it: the per-agent dedup ledger (which must not merge
    two agents' stubs of the same tool) and the ``agent_id`` stamped onto
    daemon commands. They drifting apart would silently split attribution.

    Explicitly not authenticated metadata — see docs/AGENT_TRACKING.md.
    """
    return (
        ((headers.get("X-ToolRecall-Agent") or "").strip())
        or os.environ.get("TOOLRECALL_AGENT_ID")
        or os.environ.get("TOOLRECALL_AGENT")
        or ""
    )


def _resolve_run_id(headers) -> str | None:
    """Caller-declared run/session id, or ``None``.

    One definition, two consumers (the per-request policy's ``run_id`` and the
    working-set decision record) — a drift between them would silently split
    per-session accounting.
    """
    return (
        (headers.get("X-ToolRecall-Run-Id") or headers.get("X-ToolRecall-Run") or "").strip()
        or (os.environ.get("TOOLRECALL_RUN_ID") or "").strip()
        or None
    )


class _RequestPolicy(typing.NamedTuple):
    """How ForwardProxyHandler treats one request, and its cache key."""

    no_cache: bool  # skip lookup AND store (opt-out header or sampled)
    sampled: bool  # explicit temperature > 0 with bypass_sampled active
    canonical_profile: str  # "" = byte-hashed
    agent_id: str
    run_id: str | None
    hash_body: bytes  # canonicalized body the key is computed from
    body_hash: str
    request_hash: str


_AUTH_HEADER_NAMES = (
    "authorization",
    "x-api-key",
    "api-key",
    "x-goog-api-key",
    "cookie",
)
_AUTH_QUERY_KEYS = frozenset(
    {"key", "api_key", "apikey", "token", "access_token", "auth", "secret"}
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:key|api_key|apikey|token|access_token|auth|secret)=)[^&\s]+"
)
_STATEFUL_API_SEGMENTS = frozenset(
    {
        "batches",
        "files",
        "uploads",
        "assistants",
        "threads",
        "runs",
        "fine_tuning",
        "operations",
        "jobs",
        "moderations",
        "realtime",
    }
)


def _auth_scope(headers, path: str) -> str:
    """One-way SHA-256 scope isolating api_cache keys by caller credentials."""
    parts: list[str] = []
    if headers:
        for name in _AUTH_HEADER_NAMES:
            val = headers.get(name)
            if isinstance(val, str) and val.strip():
                parts.append(f"h:{name}={val.strip()}")
    if path and "?" in path:
        try:
            qs = urllib.parse.urlsplit(path).query
            for k, v in sorted(urllib.parse.parse_qsl(qs, keep_blank_values=True)):
                if k.lower() in _AUTH_QUERY_KEYS and v:
                    parts.append(f"q:{k.lower()}={v}")
        except ValueError:
            parts.append("q:malformed")
    payload = "\x00".join(parts) if parts else "anonymous"
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()


def _is_gemini_streaming(path: str) -> bool:
    """True when URL signals Gemini SSE streaming (:streamGenerateContent or alt=sse)."""
    raw_path = (path or "").split("?", 1)[0].lower()
    if ":streamgeneratecontent" in raw_path:
        return True
    if "?" in (path or ""):
        try:
            qs = urllib.parse.urlsplit(path).query
            for k, v in urllib.parse.parse_qsl(qs, keep_blank_values=True):
                if k.lower() == "alt" and v.lower() == "sse":
                    return True
        except ValueError:
            return False
    return False


def _is_cacheable_api_request(method: str, path: str) -> bool:
    """True only for non-mutating, stateless, non-streaming API requests."""
    if (method or "").upper() in ("PUT", "DELETE", "PATCH"):
        return False
    if _is_gemini_streaming(path):
        return False
    raw_path = (path or "").split("?", 1)[0].lower()
    segs = {s for s in raw_path.split("/") if s}
    if segs & _STATEFUL_API_SEGMENTS:
        return False
    return True


def _is_replayable_2xx(cached: dict) -> bool:
    """A cache row that may be served: present and 2xx."""
    return bool(cached.get("cached") and 200 <= cached.get("status", 200) < 300)


class ForwardProxyHandler(http.server.BaseHTTPRequestHandler):
    """Forward proxy handler that caches API responses via ToolRecall daemon.

        Receives requests pointed at this proxy via OPENAI_BASE_URL / ANTHROPIC_BASE_URL
        or by setting any SDK's base URL to http://localhost:8569.
        Matches the Host header against FORWARD_HOSTS, hashes the request
        body, checks the api_cache, and either returns cached responses
        or forwards to the real API and caches the result.

    No MITM needed — works by URL redirection, preserving
    all original headers (Authorization, Content-Type) and body intact.
    """

    def __init__(self, *args, **kwargs):
        self._client = TransportClient()
        super().__init__(*args, **kwargs)

    # ── Generic dispatch ────────────────────────────────

    def _handle(self, method: str):
        """Handle any HTTP method (GET, POST, etc.) via forwarding proxy.

        Phases, each its own method:
          1. ``_resolve_target`` — upstream host/path from X-Target-Host, Host,
             path prefix and the Authorization key prefix (SSRF-checked here);
          2. ``_read_body`` — read, dedup, prefix-stabilize, egress-scan;
          3. ``_request_policy`` — no-cache / sampled / canonical profile and
             the cache key;
          4. serve: ``_serve_streaming`` | ``_serve_no_cache`` |
             ``_serve_cache_hit`` | ``_serve_miss``.
        """
        # Per-request state. Handler objects live per CONNECTION; under HTTP/1.0
        # (the default here) that is one request, but reset explicitly so a
        # keep-alive connection can never carry one request's counts into the next.
        self._request_dedup_tokens = 0
        self._request_dedup_by_tool: dict = {}
        self._run_id: str | None = None
        self._req_start = time.perf_counter()
        self._overhead_ms = 0.0
        self._upstream_ms = 0.0
        self._ttft_ms = 0.0
        self._status_code = 0
        self._retries = 0

        target_host, target_path = self._resolve_target()
        target_scheme = "https"

        if not target_host:
            log.warning(
                "Refused request without an explicit upstream (%s %s): nothing forwarded",
                method,
                target_path,
            )
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"error":"No upstream named. Put it in the base URL: '
                b"ANTHROPIC_BASE_URL=http://127.0.0.1:8569/t/api.anthropic.com, "
                b"OPENAI_BASE_URL=http://127.0.0.1:8569/t/api.openai.com/v1 "
                b"(local server: /t/127.0.0.1:8080/v1), or send X-Target-Host. "
                b'ToolRecall does not guess a provider unless [forward_proxy] implicit_routing = true."}'
            )
            return
        if self._targets_self(target_host):
            log.warning("Refused request whose upstream is this proxy itself (%s)", target_host)
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"error":"The upstream named is this proxy itself; name the real provider."}'
            )
            return

        # SECURITY (py/full-ssrf): target_host is built from caller-controlled
        # headers (Host / X-Target-Host). Enforce the FORWARD_HOSTS allowlist
        # BEFORE any outbound connection so a caller can't use this localhost
        # proxy as an SSRF relay to cloud-metadata or internal services.
        if not _host_allowed(target_host):
            log.warning("Blocked SSRF attempt — non-allowlisted target host %r", target_host)
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"error":"Forbidden: non-allowlisted target host. '
                b"Custom endpoint? Add it to [forward_proxy] extra_hosts in toolrecall.toml "
                b'(or TOOLRECALL_FORWARD_EXTRA_HOSTS) and restart the daemon."}'
            )
            return

        body_bytes = self._read_body(method, target_path, target_host=target_host)
        if body_bytes is None:
            return  # already answered (413 / egress block)
        # Detect streaming requests (body flag or Gemini SSE endpoint)
        is_streaming = bool(body_bytes and _STREAM_RE.search(body_bytes)) or _is_gemini_streaming(
            target_path
        )

        p = self._request_policy(method, target_host, target_path, body_bytes)

        if is_streaming:
            self._serve_streaming(method, target_host, target_path, target_scheme, body_bytes, p)
        elif p.no_cache:
            self._serve_no_cache(method, target_host, target_path, target_scheme, body_bytes, p)
        elif not self._serve_cache_hit(method, target_host, target_path, body_bytes, p):
            self._serve_miss(method, target_host, target_path, target_scheme, body_bytes, p)

    # ── _handle phases ──────────────────────────────────

    def _targets_self(self, target_host: str) -> bool:
        """True when the named upstream is this proxy's own loopback port (a loop)."""
        if not _is_loopback_host(target_host):
            return False
        port = target_host.rsplit("]", 1)[-1].rpartition(":")[2] if ":" in target_host else ""
        try:
            addr = self.server.server_address
            if not isinstance(addr, tuple) or len(addr) < 2:
                return False
            own = int(addr[1])
        except Exception:  # noqa: BLE001 - handler built without a server (tests)
            return False
        return port.isdigit() and int(port) == own

    def _resolve_target(self) -> tuple[str, str]:
        """Upstream (host, path) for this request.

        Resolves the real target host from:
          0. ``/t/<host>`` prefix of the URL path (the base URL names the upstream) — final
          1. X-Target-Host header (explicit override, for SDK usage) — final
          2. Host header (works with curl -H "Host: api.openai.com")
          3. Path-based routing: /v1/chat/completions -> api.openai.com
          4. Authorization header override: API key prefix tells us the real provider

        Steps 3-4 (guessing a cloud host) run only with implicit routing opted in
        (see ``_implicit_routing_enabled``); otherwise an unnamed target resolves to
        ``""`` and the request is refused locally, before any connection.

        Steps 3-4 only apply when no X-Target-Host was sent. An explicit
        X-Target-Host pointing at a loopback server (a local llama.cpp / vLLM /
        Ollama endpoint, e.g. ``127.0.0.1:8080``) must never be re-routed by path
        to a cloud provider: that silently sent local-model traffic, prompts and
        the local API key to api.openai.com.
        """
        explicit_target = (self.headers.get("X-Target-Host") or "").strip()
        target_path = self.path
        url_target, url_path = _split_url_target(self.path)
        if url_target is not None:
            if not url_target or (
                explicit_target and explicit_target.lower() != url_target.lower()
            ):
                return "", target_path  # malformed, or URL and header disagree: refuse
            explicit_target, target_path = url_target, url_path
        target_host = explicit_target or self.headers.get("Host", "")
        if target_host is None:
            target_host = ""

        # Path-based routing fallback: when Host is localhost (SDK redirect),
        # infer the real API host from the path prefix — never when the caller
        # named the target explicitly via X-Target-Host.
        implicit = not explicit_target and (not target_host or _is_loopback_host(target_host))
        if implicit and not _implicit_routing_enabled():
            # No upstream named: never guess one. _handle answers 400 locally.
            return "", target_path
        if implicit:
            for known_host, path_prefix in PATH_ROUTES:
                if target_path.startswith(path_prefix):
                    target_host = known_host
                    break

            clean_target_path = (target_path or "").split("?", 1)[0]
            if _is_gemini_generate_path(target_path) or clean_target_path.endswith(":countTokens"):
                target_host = "generativelanguage.googleapis.com"

            # Header-based routing: API key prefix tells us the real provider.
            # This overrides path-based routing for any path — essential for
            # providers that reuse OpenAI-compatible paths (OpenRouter, xAI, etc.)
            auth = self.headers.get("Authorization", "")
            goog_key = self.headers.get("x-goog-api-key", "")
            if auth.startswith("Bearer sk-or-"):
                target_host = "openrouter.ai"
            elif auth.startswith("Bearer sk-ant-"):
                target_host = "api.anthropic.com"
            elif auth.startswith("Bearer xai-"):
                target_host = "api.x.ai"
            elif goog_key and not auth.startswith("Bearer "):
                target_host = "generativelanguage.googleapis.com"
            # Legacy Anthropic tiebreaker for x-api-key / anthropic-version headers
            elif target_host == "api.openai.com" and target_path in (
                "/v1/models",
                "/v1/embeddings",
                "/v1/files",
            ):
                anthro_key = self.headers.get("x-api-key", "")
                anthro_version = self.headers.get("anthropic-version", "")
                if anthro_version or (anthro_key and not auth.startswith("Bearer ")):
                    target_host = "api.anthropic.com"

        # Path rewrite: OpenRouter API lives under /api/v1, not /v1
        if target_host == "openrouter.ai" and target_path.startswith("/v1"):
            target_path = "/api" + target_path
        return target_host, target_path

    def _read_body(self, method: str, target_path: str, target_host: str = "") -> bytes | None:
        """Read the request body and apply the opt-in rewrites.

        Returns the bytes the provider will receive, or None when a response
        was already sent (413 too large, 400 egress block).
        """
        body_bytes = b""
        content_length = int(self.headers.get("Content-Length", 0))
        if content_length <= 0:
            return body_bytes
        if content_length > MAX_BODY_SIZE:
            self.send_response(413)
            self.end_headers()
            self.wfile.write(b'{"error":"Request too large"}')
            return None
        body_bytes = self.rfile.read(content_length)

        _t_ovh = time.perf_counter()
        try:
            # ── Lossless working-set eviction ([forward_proxy] working_set, default ON for OpenAI/OpenRouter; Anthropic opt-in via working_set_anthropic = true; opt-out via working_set = false or X-ToolRecall-No-Working-Set: 1) ──
            if (
                method == "POST"
                and body_bytes
                and _is_working_set_path(target_path)
                and (self.headers.get("X-ToolRecall-No-Working-Set") or "").strip()
                not in ("1", "true", "yes")
            ):
                body_bytes, _ws_stats = _maybe_working_set_body(
                    body_bytes,
                    target_path,
                    agent_id=_resolve_request_agent(self.headers),
                    run_id=_resolve_run_id(self.headers),
                    upstream_host=target_host,
                )
                # Arm a measurement: the provider's prompt on this response minus the
                # previous one is the real size of the eviction (the decision record
                # only has the chars/4 estimate). Closed by _log_proxy_usage.
                if _ws_stats and int(_ws_stats.get("saved_tokens") or 0) > 0:
                    note_wave(
                        str(_ws_stats.get("session") or ""),
                        int(_ws_stats.get("saved_tokens") or 0),
                        int(_ws_stats.get("tail_tokens") or 0),
                    )

            # ── Request-body dedup ([forward_proxy] dedup, default OFF) ─────
            # Rewrites duplicate large text blocks in chat-completions and
            # messages bodies (keep-first; see _is_dedup_path). Runs BEFORE
            # streaming detection and the cache key: streaming detection,
            # canonicalization, hashing, forwarding and the stream tee all see
            # the same body the provider will receive. Per-request opt-out:
            # X-ToolRecall-No-Dedup (benchmark baseline arms use this).
            profile_hint = (
                self.headers.get("X-ToolRecall-Canonicalize") or ""
            ).strip().lower() or _canonicalize_default()
            if (
                method == "POST"
                and body_bytes
                and _is_dedup_path(target_path)
                and (self.headers.get("X-ToolRecall-No-Dedup") or "").strip()
                not in ("1", "true", "yes")
            ):
                body_bytes, _dedup_stats = _maybe_dedup_body(body_bytes, profile=profile_hint)
                # Wire-verified not-sent for THIS request (chars//4, same
                # estimator as the dedup log line). Threaded to the usage
                # row so every billed request carries its own Y.
                _dedup_tokens = int(_dedup_stats["chars_saved"]) // 4 if _dedup_stats else 0
                self._request_dedup_tokens = _dedup_tokens
                if _dedup_stats and _dedup_tokens:
                    # Defer recording until we know the request is NOT served as an
                    # api_cache HIT, so cached replays never double-count dedup_stats.
                    self._request_dedup_by_tool = dict(_dedup_stats.get("by_tool") or {})

            # ── P4.2 Opt-in wire prefix stabilization ─────────────────────────
            if (
                method == "POST"
                and body_bytes
                and _is_dedup_path(target_path)
                and _stabilize_prefix_enabled(self.headers)
            ):
                body_bytes, _chars_stab = _stabilize_wire_prefix(profile_hint, body_bytes)

            # ── P6 Egress Guard hook ──────────────────────────────────────────
            if method in ("POST", "PUT", "PATCH") and body_bytes:
                from toolrecall.egress import egress_mode_from_config, scan_egress

                egress_mode, allow_rules = egress_mode_from_config()
                if egress_mode != "off":
                    egress_res = scan_egress(body_bytes, mode=egress_mode, allow_rules=allow_rules)
                    matches = egress_res.get("matches", [])
                    allowed = egress_res.get("allowed", True)
                    if matches:
                        try:
                            self._client.send(
                                {
                                    "cmd": "egress_event",
                                    "blocked": not allowed,
                                    "rules": [m["rule"] for m in matches],
                                    "mode": egress_mode,
                                    "agent_id": _resolve_request_agent(self.headers),
                                }
                            )
                        except Exception as e:
                            log.debug("egress event notify failed: %s", e)
                    if not allowed:
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        err_payload = json.dumps(
                            {
                                "error": "Blocked by ToolRecall egress guard",
                                "rules": [m["rule"] for m in matches],
                            }
                        ).encode("utf-8")
                        self.send_header("Content-Length", str(len(err_payload)))
                        self.end_headers()
                        self.wfile.write(err_payload)
                        return None
                    if egress_mode == "redact" and matches:
                        body_bytes = egress_res["redacted_payload"]
        finally:
            self._overhead_ms = (
                getattr(self, "_overhead_ms", 0.0) + (time.perf_counter() - _t_ovh) * 1000.0
            )
        return body_bytes

    def _request_policy(
        self, method: str, target_host: str, target_path: str, body_bytes: bytes
    ) -> "_RequestPolicy":
        """Cache policy and cache key for this request (sets ``self._run_id``).

        Canonicalization (X-ToolRecall-Canonicalize: <profile>): agent harnesses
        inject per-request volatile fields (run UUIDs, timestamps, ephemeral env
        state) into message content. Byte-hashing then yields a different key
        for semantically identical requests — measured live against Warp's
        server-side harness (2026-09-03): two identical tasks differed in 4
        places, hit rate 0%. Canonicalization strips/replaces those fields
        BEFORE hashing so replay fires for identical semantics. The upstream
        provider still receives the ORIGINAL body — only the cache key is
        canonicalized. Canonical replays serve the cached response for a body
        that differs at the stripped positions only; correctness rests on those
        positions being genuinely non-semantic.
        """
        # Opt-out header: X-ToolRecall-No-Cache skips BOTH the HIT lookup and
        # the store. Baseline arms in benchmarks use this to bill every pass.
        # (Evaluated BEFORE the canonicalize_default fallback below, which
        # must not apply the default profile to no-cache requests.)
        no_cache = (self.headers.get("X-ToolRecall-No-Cache") or "").strip() in (
            "1",
            "true",
            "yes",
        )
        # Sampled requests (explicit temperature > 0) can bypass the cache if configured
        # or requested via header. Default is OFF (transparent caching).
        bypass_sampled_active = _bypass_sampled_enabled() or (
            (self.headers.get("X-ToolRecall-Bypass-Sampled") or "").strip() in ("1", "true", "yes")
        )
        cache_sampled_opt_in = (self.headers.get("X-ToolRecall-Cache-Sampled") or "").strip() in (
            "1",
            "true",
            "yes",
        )

        agent_id = _resolve_request_agent(self.headers)

        run_id = _resolve_run_id(self.headers)
        self._run_id = run_id  # read by the stream tee in _forward_streaming

        sampled = (
            method == "POST"
            and bypass_sampled_active
            and not cache_sampled_opt_in
            and _explicit_sampling(body_bytes)
        )
        cacheable = _is_cacheable_api_request(method, target_path)
        if sampled or not cacheable:
            no_cache = True

        canonical_profile = (self.headers.get("X-ToolRecall-Canonicalize") or "").strip().lower()
        if not canonical_profile and not no_cache:
            # Session-wide default (e.g. [forward_proxy] canonicalize_default
            # = "hermes"): apply the configured profile to headerless requests.
            # Explicit header wins; no-cache requests stay byte-hashed.
            canonical_profile = _canonicalize_default()
        if sampled or not cacheable:
            canonical_profile = ""  # no stream cache either
        ignore_git = (
            self.headers.get("X-ToolRecall-Ignore-Git-Context")
            or self.headers.get("X-ToolRecall-Ignore-Git")
            or ""
        ).strip().lower() in ("1", "true", "yes") or os.environ.get(
            "TOOLRECALL_IGNORE_GIT_CONTEXT", ""
        ).strip().lower() in ("1", "true", "yes")
        _t_ovh = time.perf_counter()
        hash_body = body_bytes
        if canonical_profile and body_bytes:
            canonical = _canonicalize_body(canonical_profile, body_bytes, ignore_git=ignore_git)
            if canonical is not None:
                hash_body = canonical
            else:
                canonical_profile = ""

        # Build cache key: hash(method + host + path + body + auth_scope)
        auth_scope = _auth_scope(self.headers, target_path)
        policy = _RequestPolicy(
            no_cache=no_cache,
            sampled=sampled,
            canonical_profile=canonical_profile,
            agent_id=agent_id,
            run_id=run_id,
            hash_body=hash_body,
            body_hash=content_digest(hash_body),
            request_hash=api_request_hash(
                method, target_host, target_path, hash_body, auth_scope=auth_scope
            ),
        )
        self._overhead_ms = (
            getattr(self, "_overhead_ms", 0.0) + (time.perf_counter() - _t_ovh) * 1000.0
        )
        return policy

    def _flush_dedup_stats(self, agent_id: str) -> None:
        by_tool = getattr(self, "_request_dedup_by_tool", None)
        if not by_tool:
            return
        from toolrecall import dedup_stats

        dedup_stats.record(by_tool, agent_id=agent_id)
        self._request_dedup_by_tool = {}

    def _api_check_cmd(self, method: str, target_path: str, p: "_RequestPolicy") -> dict:
        cmd = {
            "cmd": "cached_api_check",
            "request_hash": p.request_hash,
            "category": _api_cache_category(method, target_path),
        }
        if p.agent_id:
            cmd["agent_id"] = p.agent_id
        return cmd

    def _record_usage(
        self,
        kind: str,
        method: str,
        target_host: str,
        target_path: str,
        body_bytes: bytes,
        p: "_RequestPolicy",
        usage: dict,
        *,
        response_body=None,
        prompt_tokens: int | None = None,
    ) -> None:
        """Usage CSV row (+ prefix-bust fingerprint) and context-cost attribution.

        One place for the tail every outcome shares; ``response_body`` is the
        body the usage row parses (omitted for non-2xx MISS), ``prompt_tokens``
        the replay's prompt size when the body carries none.
        """
        crt = _extract_cache_read_tokens(usage)
        p_hash, bust_tokens = _evaluate_prefix_bust(
            body_bytes, profile=p.canonical_profile, cache_read_tokens=crt
        )
        body_model, body_session = _extract_model_session(body_bytes, target_path)
        _now = time.perf_counter()
        _req_start = getattr(self, "_req_start", _now)
        _log_proxy_usage(
            kind,
            target_host,
            target_path,
            p.request_hash,
            "" if response_body is None else response_body,
            prompt_tokens_override=prompt_tokens or 0,
            usage=usage or None,
            dedup_tokens=getattr(self, "_request_dedup_tokens", 0),
            prefix_hash=p_hash,
            cache_bust_tokens=bust_tokens,
            agent_id=p.agent_id,
            model=body_model,
            session=p.run_id or body_session,
            duration_ms=(_now - _req_start) * 1000.0,
            upstream_ms=float(getattr(self, "_upstream_ms", 0.0)),
            ttft_ms=float(getattr(self, "_ttft_ms", 0.0)),
            overhead_ms=float(getattr(self, "_overhead_ms", 0.0)),
            status_code=int(getattr(self, "_status_code", 0)),
            retries=int(getattr(self, "_retries", 0)),
        )
        self._maybe_notify_attribution(
            method, target_path, body_bytes, usage=usage, prompt_tokens=prompt_tokens or 0
        )

    def _replay_stream_hit(
        self,
        cached: dict,
        method: str,
        target_host: str,
        target_path: str,
        body_bytes: bytes,
        p: "_RequestPolicy",
    ) -> bool:
        """Serve a cached 2xx as synthesized SSE. True when the replay was written."""
        if not _is_replayable_2xx(cached):
            return False
        n = self._replay_stream_from_cache(cached, target_host, target_path, p.request_hash)
        if n is None:
            return False
        self._upstream_ms = 0.0
        self._ttft_ms = 0.0
        self._retries = 0
        self._status_code = int(cached.get("status", 200))
        raw_cached_body = cached.get("body", "")
        usage = _try_parse_usage(raw_cached_body) or _parse_sse_usage_tail(raw_cached_body)
        self._record_usage(
            "HIT", method, target_host, target_path, body_bytes, p, usage, prompt_tokens=n
        )
        return True

    def _serve_streaming(
        self,
        method: str,
        target_host: str,
        target_path: str,
        target_scheme: str,
        body_bytes: bytes,
        p: "_RequestPolicy",
    ) -> None:
        # Stream cache (canonical profiles): streaming requests normally
        # bypass the cache, but Warp's harness ALWAYS streams — so without
        # this the api_cache is dead behind Warp (measured 2026-09-03:
        # 0% hits despite canonical keys matching). For canonical-profile
        # requests we (a) serve cache HITs as synthesized SSE and
        # (b) tee MISS streams into a non-stream cache entry.
        if p.canonical_profile:
            check_cmd = self._api_check_cmd(method, target_path, p)
            _t_ipc = time.perf_counter()
            cached = self._client.send(check_cmd)
            self._overhead_ms = (
                getattr(self, "_overhead_ms", 0.0) + (time.perf_counter() - _t_ipc) * 1000.0
            )
            _key_trace(
                p.canonical_profile,
                p.request_hash,
                p.hash_body,
                _is_replayable_2xx(cached),
                run_id=p.run_id,
            )
            if self._replay_stream_hit(cached, method, target_host, target_path, body_bytes, p):
                return
            # MISS (or replay failed). Two sub-cases:
            #  - another thread is tee-storing THIS hash right now →
            #    wait for its commit and re-check (closes the store
            #    race: r2 fired right after r1's stream end);
            #  - genuinely absent → go live.
            if tee_settle.wait_settled(p.request_hash):
                _t_ipc = time.perf_counter()
                cached = self._client.send(check_cmd)
                self._overhead_ms = (
                    getattr(self, "_overhead_ms", 0.0) + (time.perf_counter() - _t_ipc) * 1000.0
                )
                if self._replay_stream_hit(cached, method, target_host, target_path, body_bytes, p):
                    return
            # still a MISS → live streaming, which will tee the response.

        self._flush_dedup_stats(p.agent_id)
        log.info(
            "STREAM: %s %s%s — %s",
            method,
            target_host,
            _redact_path_secrets(target_path),
            "cache miss, tee-to-cache" if p.canonical_profile else "bypassing cache",
        )
        self._forward_streaming(
            method,
            target_host,
            target_path,
            target_scheme,
            body_bytes,
            canonical_profile=p.canonical_profile,
            request_hash=p.request_hash,
            body_for_tee=body_bytes,
            dedup_tokens=self._request_dedup_tokens,
        )

    def _serve_no_cache(
        self,
        method: str,
        target_host: str,
        target_path: str,
        target_scheme: str,
        body_bytes: bytes,
        p: "_RequestPolicy",
    ) -> None:
        self._flush_dedup_stats(p.agent_id)
        log.info(
            "NO-CACHE: %s %s%s — %s, forwarding directly",
            method,
            target_host,
            _redact_path_secrets(target_path),
            "temperature > 0 (bypass_sampled)"
            if p.sampled
            else (
                "non-cacheable method/endpoint"
                if not _is_cacheable_api_request(method, target_path)
                else "opt-out header"
            ),
        )
        _t_fwd = time.perf_counter()
        resp_status, resp_headers, resp_body = self._forward(
            method,
            target_host,
            target_path,
            target_scheme,
            body_bytes,
        )
        self._upstream_ms = (time.perf_counter() - _t_fwd) * 1000.0
        self._status_code = int(resp_status or 0)
        resp_usage = _try_parse_usage(
            resp_body.decode("utf-8", "replace") if isinstance(resp_body, bytes) else resp_body
        )
        self._record_usage(
            "STREAM",  # counted as cache-ineligible, like streaming
            method,
            target_host,
            target_path,
            body_bytes,
            p,
            resp_usage,
            response_body=resp_body.decode("utf-8", "replace"),
        )
        resp_body_bytes = resp_body if isinstance(resp_body, bytes) else resp_body.encode("utf-8")
        self.send_response(resp_status)
        self.send_header("Content-Length", str(len(resp_body_bytes)))
        for k, v in resp_headers:
            if k.lower() not in ("transfer-encoding", "content-encoding"):
                self.send_header(k, v)
        self.send_header("X-ToolRecall-Cache", "NOCACHE")
        self.end_headers()
        self.wfile.write(resp_body_bytes)

    def _serve_cache_hit(
        self,
        method: str,
        target_host: str,
        target_path: str,
        body_bytes: bytes,
        p: "_RequestPolicy",
    ) -> bool:
        """Replay a cached 2xx response. True when the HIT was written."""
        _t_ipc = time.perf_counter()
        cached = self._client.send(self._api_check_cmd(method, target_path, p))
        self._overhead_ms = (
            getattr(self, "_overhead_ms", 0.0) + (time.perf_counter() - _t_ipc) * 1000.0
        )
        if p.canonical_profile:
            _key_trace(
                p.canonical_profile,
                p.request_hash,
                p.hash_body,
                _is_replayable_2xx(cached),
                run_id=p.run_id,
            )
        if not cached.get("cached"):
            return False
        status = cached.get("status", 200)
        # Don't replay non-2xx responses even if cached
        if status < 200 or status >= 300:
            log.warning(
                "Skipping cached non-2xx response (status %d) for %s %s%s",
                status,
                method,
                target_host,
                _redact_path_secrets(target_path),
            )
            return False
        self._upstream_ms = 0.0
        self._ttft_ms = 0.0
        self._retries = 0
        self._status_code = int(cached.get("status", 200))
        log.info(
            "API CACHE HIT: %s %s%s (hash=%s, saved ~%s tokens)",
            method,
            target_host,
            _redact_path_secrets(target_path),
            p.request_hash[:12],
            cached.get("tokens_not_read_from_disk", "?"),
        )
        self.send_response(status)
        for hdr_key, hdr_val in cached.get("headers", {}).items():
            # connection is OUR framing decision — a stored upstream
            # "Connection: keep-alive" makes HTTP/1.0 clients mis-frame
            # the replayed body (truncation/hang on socket reuse).
            if hdr_key.lower() not in (
                "transfer-encoding",
                "content-encoding",
                "connection",
            ):
                self.send_header(hdr_key, hdr_val)
        self.send_header("X-ToolRecall-Cache", "HIT")
        cached_body = cached["body"]
        cached_body_bytes = (
            cached_body.encode("utf-8") if isinstance(cached_body, str) else cached_body
        )
        # Content-Length MUST be set explicitly on HIT replays: the
        # cached header dict may lack it (or carry a stale value), and
        # a close-delimited/keep-alive response with no length makes
        # HTTP/1.1 clients (e.g. the Warp edge relay) block waiting for
        # the declared body until their read timeout fires.
        # MUST count BYTES, not str chars — multibyte UTF-8 in model
        # output makes len(str) < len(utf-8 bytes), which truncates
        # the client-side read and corrupts the replayed JSON.
        self.send_header("Content-Length", str(len(cached_body_bytes)))
        self.end_headers()
        self.wfile.write(cached_body_bytes)
        # Log usage — the cached body still contains the original usage field
        self._record_usage(
            "HIT",
            method,
            target_host,
            target_path,
            body_bytes,
            p,
            _try_parse_usage(cached_body),
            response_body=cached_body,
        )
        return True

    def _serve_miss(
        self,
        method: str,
        target_host: str,
        target_path: str,
        target_scheme: str,
        body_bytes: bytes,
        p: "_RequestPolicy",
    ) -> None:
        """Forward to the real API, store a 2xx, relay the response."""
        self._flush_dedup_stats(p.agent_id)
        safe_path = _redact_path_secrets(target_path)
        log.info("API CACHE MISS: %s %s%s — forwarding...", method, target_host, safe_path)
        _t_fwd = time.perf_counter()
        resp_status, resp_headers, resp_body = self._forward(
            method,
            target_host,
            target_path,
            target_scheme,
            body_bytes,
        )
        self._upstream_ms = (time.perf_counter() - _t_fwd) * 1000.0
        self._status_code = int(resp_status or 0)
        log.info(
            "API FORWARD DONE: %s %s%s status=%d dur=%.0fms bytes=%d",
            method,
            target_host,
            safe_path,
            resp_status,
            (time.perf_counter() - _t_fwd) * 1000,
            len(resp_body) if resp_body else 0,
        )

        # Decode response body as str for cache storage (TEXT) and usage parsing
        body_str = (
            resp_body.decode("utf-8", errors="replace")
            if isinstance(resp_body, bytes)
            else (resp_body or "")
        )

        # Store in cache — only cache 2xx responses
        if 200 <= resp_status < 300:
            # Convert headers list[tuple] to dict for JSON transport
            headers_dict = {}
            for k, v in resp_headers:
                if k.lower() not in headers_dict:
                    headers_dict[k] = v  # first wins (preserves Content-Type etc.)
            # Strip content-encoding — we stripped Accept-Encoding from the
            # outgoing request, so the upstream response is uncompressed.
            headers_dict.pop("Content-Encoding", None)
            headers_dict.pop("content-encoding", None)
            headers_dict.pop("Connection", None)
            headers_dict.pop("connection", None)
            store_cmd = {
                "cmd": "cached_api_store",
                "request_hash": p.request_hash,
                "method": method,
                "host": target_host,
                "path": safe_path,
                "request_body_hash": p.body_hash,
                "response_status": resp_status,
                "response_headers": headers_dict,
                "response_body": body_str,
                "ttl": int(os.environ.get("TOOLRECALL_API_TTL", "300")),
            }
            if p.run_id:
                store_cmd["run_id"] = p.run_id
            self._client.send(store_cmd)

        # Respond with Content-Length (body is flat from .read())
        resp_body_bytes = resp_body if isinstance(resp_body, bytes) else resp_body.encode("utf-8")
        self.send_response(resp_status)
        self.send_header("Content-Length", str(len(resp_body_bytes)))
        for k, v in resp_headers:
            if k.lower() not in ("transfer-encoding", "content-encoding"):
                self.send_header(k, v)
        self.send_header("X-ToolRecall-Cache", "MISS")
        self.end_headers()
        self.wfile.write(resp_body_bytes)

        # Log usage from the live response body (non-2xx rows carry no body)
        self._record_usage(
            "MISS",
            method,
            target_host,
            target_path,
            body_bytes,
            p,
            _try_parse_usage(body_str),
            response_body=body_str if 200 <= resp_status < 300 else None,
        )

    def _maybe_notify_attribution(
        self,
        method: str,
        target_path: str,
        body_bytes: bytes,
        usage: dict | None = None,
        prompt_tokens: int = 0,
    ) -> None:
        if method != "POST" or not _is_working_set_path(target_path) or not body_bytes:
            return
        usage = usage or {}
        pt = prompt_tokens if prompt_tokens > 0 else (usage.get("prompt_tokens", 0) or 0)
        if pt <= 0:
            pt = max(1, len(body_bytes) // 4)
        crt = _extract_cache_read_tokens(usage)
        try:
            cost = float(usage.get("cost") or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
        _notify_context_attribution(
            getattr(self, "_client", None),
            body_bytes,
            prompt_tokens=pt,
            cache_read_tokens=crt,
            cost_usd=cost,
        )

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_PATCH(self):
        self._handle("PATCH")

    def _forward(self, method: str, host: str, path: str, scheme: str, body: bytes) -> tuple:
        """Forward request to the real API server.

        Returns (status_code, list_of_headers, body_bytes).

        Resilience (opt-in via [resilience]): retry with jittered backoff on
        connection errors and 429/502/503/504 — ONLY while no response body
        has been consumed (billing/idempotency guard) — and a per-host
        circuit breaker that fast-fails 503 when the upstream is down.
        """
        # Defense-in-depth SSRF guard at the connection sink (py/full-ssrf):
        # never open a connection to a non-allowlisted host even if this
        # method is reached from a path that skipped the _handle gate.
        if not _host_allowed(host):
            log.warning("Blocked forward to non-allowlisted host %r (SSRF guard)", host)
            return (
                403,
                [("Content-Type", "application/json")],
                json.dumps(
                    {
                        "error": "Forbidden: non-allowlisted target host",
                    }
                ).encode(),
            )

        from toolrecall.resilience import CircuitBreaker, CircuitBreakerOpen

        breaker = None
        if _resilience_flag("circuit_breaker"):
            breaker = _forward_breakers.get(host)
            if breaker is None:
                breaker = CircuitBreaker(
                    failure_threshold=int(_resilience_num("cb_failure_threshold", 5)),
                    window=float(_resilience_num("cb_window", 60)),
                    open_seconds=float(_resilience_num("cb_open_seconds", 30)),
                )
                _forward_breakers[host] = breaker
            log.debug("CB active for %s: state=%s", host, breaker.state)

        do_retry = _resilience_flag("retry")
        max_attempts = int(_resilience_num("retry_max_attempts", 3))
        backoff_base = _resilience_num("retry_backoff_base", 0.25)

        def _attempt() -> tuple:
            return self._forward_once(method, host, path, scheme, body)

        class _UpstreamFailure(Exception):
            """Signal for breaker.call(): the attempt ended in a 429/5xx."""

            def __init__(self, status: int, headers: list, resp_body: bytes):
                super().__init__(f"upstream status {status}")
                self.status = status
                self.headers = headers
                self.resp_body = resp_body

        def _guarded() -> tuple:
            try:
                status, headers, resp_body = self._forward_with_retry(
                    _attempt, do_retry, max_attempts, backoff_base
                )
            except _UpstreamFailure:
                raise
            # Outcome-based breaker accounting: 429/5xx responses are
            # failures even though they return normally. Raising inside
            # call() routes them through the breaker's except-path (the
            # success path would clear the failure history).
            if breaker is not None and status in (429, 500, 502, 503, 504):
                raise _UpstreamFailure(status, headers, resp_body)
            return status, headers, resp_body

        try:
            if breaker is not None:
                try:
                    return breaker.call(_guarded)
                except _UpstreamFailure as e:
                    return e.status, e.headers, e.resp_body
            return self._forward_with_retry(_attempt, do_retry, max_attempts, backoff_base)
        except CircuitBreakerOpen as e:
            log.warning(
                "Circuit breaker OPEN for %s — fast-fail (retry after %.0fs)", host, e.retry_after
            )
            return (
                503,
                [("Content-Type", "application/json"), ("Retry-After", str(int(e.retry_after)))],
                json.dumps(
                    {
                        "error": {
                            "code": "circuit_open",
                            "host": host,
                            "retry_after": int(e.retry_after),
                        }
                    }
                ).encode(),
            )

    def _forward_with_retry(
        self, attempt, do_retry: bool, max_attempts: int, backoff_base: float
    ) -> tuple:
        """Run ``attempt`` with optional retry on connection errors / retryable 5xx.

        NEVER retries once a response body has been successfully read
        (the request may have been billed); only transport-level failures
        and pre-body status codes qualify.
        """

        last: tuple | None = None
        for n in range(1, max_attempts + 1 if do_retry else 2):
            self._retries = n - 1
            try:
                status, headers, resp_body = attempt()
            except Exception:
                if n < (max_attempts if do_retry else 1):
                    if backoff_base > 0:
                        import random
                        import time

                        time.sleep(backoff_base * (2 ** (n - 1)) + random.uniform(0, backoff_base))
                    continue
                raise
            if status in (429, 502, 503, 504) and n < (max_attempts if do_retry else 1):
                # Retry-After honored (bounded by max_attempts anyway)
                last = (status, headers, resp_body)
                if backoff_base > 0:
                    import random
                    import time

                    ra = 0.0
                    for k, v in headers:
                        if k.lower() == "retry-after":
                            try:
                                ra = float(v)
                            except ValueError:
                                ra = 0.0
                    time.sleep(
                        min(ra, 5.0)
                        if ra
                        else backoff_base * (2 ** (n - 1)) + random.uniform(0, backoff_base)
                    )
                continue
            return status, headers, resp_body
        return last  # type: ignore[return-value]

    def _forward_once(self, method: str, host: str, path: str, scheme: str, body: bytes) -> tuple:
        """Single forward attempt: connect, send, read. No retry logic."""
        # SECURITY: Never fall back to plaintext HTTP for known API hosts.
        # Loopback targets (localhost, 127.0.0.1, ::1) always use HTTP since
        # the daemon proxy speaks HTTP on its local port.
        is_loopback = host.split(":")[0] in ("localhost", "127.0.0.1", "::1")
        # Sink-level SSRF barrier (CodeQL py/full-ssrf) — see _SSRF_SAFE_HOST.
        if not _SSRF_SAFE_HOST.fullmatch(host):
            log.warning("Blocked forward to non-conformant host %r (SSRF sink guard)", host)
            return (
                403,
                [("Content-Type", "application/json")],
                json.dumps({"error": "Forbidden: non-allowlisted target host"}).encode(),
            )
        try:
            if is_loopback:
                conn = http.client.HTTPConnection(
                    host, timeout=max(_FORWARD_TIMEOUT, _FORWARD_STREAM_TIMEOUT)
                )
            else:
                # Forwarding upstream is this module's job. No context argument = the
                # stdlib default context: certificate and hostname verification ON.
                conn = http.client.HTTPSConnection(  # nosemgrep: httpsconnection-detected
                    host, timeout=_FORWARD_TIMEOUT
                )
        except Exception as e:
            log.error("Cannot establish HTTPS connection to %s: %s", host, e)
            return (
                502,
                [("Content-Type", "application/json")],
                json.dumps(
                    {
                        "error": f"HTTPS connection failed: {e}",
                    }
                ).encode("utf-8"),
            )

        # Copy headers, dropping the ones we shouldn't forward
        headers = {}
        skip_headers = {
            "host",
            "connection",
            "proxy-connection",
            "transfer-encoding",
            "content-length",
            "accept-encoding",
        }
        for k, v in self.headers.items():
            if k.lower() not in skip_headers:
                headers[k] = v

        try:
            conn.request(method, path, body=body or None, headers=headers)
            resp = conn.getresponse()
            resp_body = resp.read()
            resp_headers = resp.getheaders()
            conn.close()
            return resp.status, resp_headers, resp_body
        except Exception as e:
            log.error(
                "Forward failed for %s %s%s: %s",
                method,
                host,
                _redact_path_secrets(path),
                e,
            )
            return (
                502,
                [("Content-Type", "application/json")],
                json.dumps(
                    {
                        "error": f"Forward failed: {e}",
                    }
                ).encode("utf-8"),
            )

    def _forward_streaming(
        self,
        method: str,
        host: str,
        path: str,
        scheme: str,
        body: bytes,
        canonical_profile: str | None = None,
        request_hash: str | None = None,
        body_for_tee: bytes | None = None,
        dedup_tokens: int = 0,
    ):
        """Forward request and relay response as chunked/streaming.

        With canonical_profile set (opt-in via X-ToolRecall-Canonicalize),
        the SSE response is additionally TEE'd into a non-stream cache entry
        under request_hash, so future identical requests replay as cache
        HITs (stream-cache, Warp live-test 2026-09-03).

        Without canonicalization, behavior is unchanged: pure chunked relay,
        usage log entry with cache_status=STREAM.
        """
        # SSRF guard — never open a streaming connection to a non-allowlisted host.
        if not _host_allowed(host):
            log.warning("Blocked streaming forward to non-allowlisted host %r (SSRF guard)", host)
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"Forbidden: non-allowlisted target host"}')
            return
        # Sink-level SSRF barrier (CodeQL py/full-ssrf) — see _SSRF_SAFE_HOST.
        if not _SSRF_SAFE_HOST.fullmatch(host):
            log.warning(
                "Blocked streaming forward to non-conformant host %r (SSRF sink guard)", host
            )
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"Forbidden: non-allowlisted target host"}')
            return

        import http.client

        is_loopback = host.split(":")[0] in ("localhost", "127.0.0.1", "::1")
        try:
            if is_loopback:
                conn = http.client.HTTPConnection(host, timeout=_FORWARD_STREAM_TIMEOUT)
            else:
                # Forwarding upstream is this module's job. No context argument = the
                # stdlib default context: certificate and hostname verification ON.
                conn = http.client.HTTPSConnection(  # nosemgrep: httpsconnection-detected
                    host, timeout=_FORWARD_STREAM_TIMEOUT
                )
        except Exception as e:
            log.error(
                "Cannot establish %s connection to %s: %s",
                "HTTP" if is_loopback else "HTTPS",
                host,
                e,
            )
            self._status_code = 502
            self._upstream_ms = 0.0
            self._ttft_ms = 0.0
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": f"HTTPS connection failed: {e}"}).encode())
            body_model, body_session = _extract_model_session(body or b"")
            _now = time.perf_counter()
            _req_start = getattr(self, "_req_start", _now)
            _log_proxy_usage(
                "STREAM",
                host,
                path,
                request_hash or "",
                prompt_tokens_override=max(1, len(body) // 4) if body else 0,
                dedup_tokens=dedup_tokens,
                agent_id=_resolve_request_agent(self.headers),
                model=body_model,
                session=_resolve_run_id(self.headers) or body_session,
                duration_ms=(_now - _req_start) * 1000.0,
                upstream_ms=0.0,
                ttft_ms=0.0,
                overhead_ms=float(getattr(self, "_overhead_ms", 0.0)),
                status_code=502,
                retries=0,
            )
            return

        # Register the in-flight tee BEFORE forwarding so concurrent r2 waits
        # for r1's store rather than launching a duplicate upstream call.
        tee_registered = False
        if canonical_profile and request_hash:
            tee_settle.register(request_hash)
            tee_registered = True

        headers = {}
        # accept-encoding too: the relay drops Content-Encoding below, so a
        # compressed upstream stream would reach the client undecodable.
        skip_headers = {
            "host",
            "connection",
            "proxy-connection",
            "transfer-encoding",
            "content-length",
            "accept-encoding",
        }
        for k, v in self.headers.items():
            if k.lower() not in skip_headers:
                headers[k] = v
        # Last bytes of the relayed stream, for post-stream usage parsing.
        # Bound before the try so the usage-log block after `except` can
        # always reference it (empty → estimate fallback path).
        usage_head = b""
        usage_tail = b""
        self._ttft_ms = 0.0
        self._status_code = 0
        self._upstream_ms = 0.0
        first_chunk_seen = False
        _t_up = time.perf_counter()
        stream_status: int | None = None

        try:
            conn.request(method, path, body=body or None, headers=headers)
            resp = conn.getresponse()
            self._status_code = int(resp.status)
            stream_status = resp.status

            # Relay status line
            self.send_response(resp.status)

            # Relay headers, dropping transfer-encoding (we'll use chunked)
            for k, v in resp.getheaders():
                if k.lower() not in (
                    "transfer-encoding",
                    "content-encoding",
                    "content-length",
                    "connection",
                ):
                    self.send_header(k, v)
            self.send_header("X-ToolRecall-Cache", "STREAM")
            self.send_header("X-ToolRecall-Stream", "passthrough")
            self.end_headers()

            # Relay body chunk by chunk — SSE lines or raw bytes.
            # With canonical_profile: tee chunks for later cache store.
            tee_buf: list[bytes] = []
            # Usage-tail capture: providers that honor stream_options.include_usage
            # (OpenAI-compatible: OpenRouter, DeepSeek, OpenAI, ...) emit ONE final
            # SSE chunk carrying the real usage block. Buffer a small sliding tail
            # so we can parse it after the relay — billed truth replaces the old
            # len(body)//4 prompt estimate and the always-0 completion column.
            usage_tail = b""
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                if not first_chunk_seen:
                    self._ttft_ms = (time.perf_counter() - _t_up) * 1000.0
                    first_chunk_seen = True
                self.wfile.write(chunk)
                self.wfile.flush()
                if canonical_profile:
                    tee_buf.append(chunk)
                if len(usage_head) < 8192:
                    usage_head = (usage_head + chunk)[:8192]
                usage_tail = (usage_tail + chunk)[-8192:]

            conn.close()

            # Tee → reconstruct non-stream response → store under canonical hash
            if canonical_profile and tee_buf and request_hash:
                self._store_stream_tee(
                    tee_buf,
                    request_hash,
                    body_for_tee or b"",
                    host,
                    path,
                )
        except Exception as e:
            log.error(
                "Streaming forward failed for %s %s%s: %s",
                method,
                host,
                _redact_path_secrets(path),
                e,
            )
            if getattr(self, "_status_code", 0) < 400:
                self._status_code = 599
            try:
                self.wfile.write(b"\n\n[ToolRecall streaming error]\n")
            except Exception:
                pass
        finally:
            self._upstream_ms = (time.perf_counter() - _t_up) * 1000.0
            # Settle on EVERY exit path (stored, discarded-truncated, relay
            # error) — a leaked registration would stall racing duplicates
            # until the 10s stale sweep.
            if tee_registered and request_hash:
                tee_settle.settle(request_hash)

        if stream_status is None or not (200 <= stream_status < 300):
            log.info(
                "STREAM: %s %s%s failed (status=%s) — skipping billed usage log",
                method,
                host,
                path,
                stream_status,
            )
            return

        # Log STREAM usage. Billed truth when the provider emitted a final
        # usage chunk (OpenAI-compatible include_usage); otherwise fall back
        # to the len(body)//4 request-size estimate (completion stays 0).
        stream_body_hash = content_digest(body) if body else ""
        pt_est = max(1, len(body) // 4) if body else 0
        usage = _parse_sse_usage_tail(usage_head + b"\n" + usage_tail)
        log.info(
            "STREAM: %s %s%s (body=%d bytes, %s)",
            method,
            host,
            _redact_path_secrets(path),
            len(body or b""),
            (
                f"billed p={usage.get('prompt_tokens') or usage.get('input_tokens', 0)} c={usage.get('completion_tokens') or usage.get('output_tokens', 0)}"
                if usage
                else f"~{pt_est} est prompt tokens, no usage chunk"
            ),
        )
        crt = _extract_cache_read_tokens(usage)
        p_hash, bust_tokens = _evaluate_prefix_bust(
            body or b"", profile=canonical_profile or "", cache_read_tokens=crt
        )
        body_model, body_session = _extract_model_session(body or b"", path)
        _now = time.perf_counter()
        _req_start = getattr(self, "_req_start", _now)
        _log_proxy_usage(
            "STREAM",
            host,
            path,
            request_hash=request_hash or stream_body_hash,
            usage=usage,
            # Estimate fallback: when the provider sent no usage chunk, keep
            # the historical len(body)//4 prompt approximation so the row
            # still carries a nonzero magnitude.
            prompt_tokens_override=pt_est if not usage else 0,
            dedup_tokens=dedup_tokens,
            prefix_hash=p_hash,
            cache_bust_tokens=bust_tokens,
            agent_id=_resolve_request_agent(self.headers),
            model=body_model,
            session=_resolve_run_id(self.headers) or body_session,
            duration_ms=(_now - _req_start) * 1000.0,
            upstream_ms=float(getattr(self, "_upstream_ms", 0.0)),
            ttft_ms=float(getattr(self, "_ttft_ms", 0.0)),
            overhead_ms=float(getattr(self, "_overhead_ms", 0.0)),
            status_code=int(getattr(self, "_status_code", 0)),
            retries=int(getattr(self, "_retries", 0)),
        )
        self._maybe_notify_attribution(
            method, path, body or b"", usage=usage, prompt_tokens=pt_est if not usage else 0
        )

    def _replay_stream_from_cache(
        self, cached: dict, host: str, path: str, request_hash: str | None = None
    ) -> int | None:
        """Serve a cache HIT for a streaming request as RAW SSE passthrough.

        The tee stored the live provider's SSE stream verbatim; replaying it
        byte-for-byte is shape-exact by construction — the client sees
        exactly what a live call delivered (chunk fragmentation, content:null
        deltas, tool_call fragments, provider comments, native_finish_reason).

        Returns prompt tokens saved (from the stored SSE's usage block), or
        None if the cached body isn't replayable (caller falls back to live).
        Never raises.
        """
        try:
            raw = cached.get("body", "")
            if not isinstance(raw, str) or "data:" not in raw:
                return None
            if not _sse_complete(raw):
                log.warning("STREAM REPLAY: refusing truncated cached stream (no end marker)")
                return None
            # usage extraction for the usage log
            prompt_tokens = 0
            for line in raw.splitlines():
                line = line.strip()
                if line.startswith("data:") and line != "data: [DONE]":
                    payload = line[5:].strip()
                    if not payload or payload == "[DONE]":
                        continue
                    try:
                        obj = json.loads(payload)
                        if not isinstance(obj, dict):
                            continue
                        u = obj.get("usage") or (obj.get("message") or {}).get("usage")
                        if isinstance(u, dict) and u.get("prompt_tokens"):
                            prompt_tokens = int(u["prompt_tokens"])
                        elif isinstance(u, dict) and obj.get("type") == "message_start":
                            # Anthropic: prompt = input + cache read + cache write
                            prompt_tokens = (
                                int(u.get("input_tokens") or 0)
                                + int(u.get("cache_read_input_tokens") or 0)
                                + int(u.get("cache_creation_input_tokens") or 0)
                            )
                        else:
                            gm = obj.get("usageMetadata")
                            if isinstance(gm, dict) and gm.get("promptTokenCount"):
                                prompt_tokens = int(gm["promptTokenCount"])
                    except json.JSONDecodeError:
                        continue
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-ToolRecall-Cache", "HIT")
            self.send_header("X-ToolRecall-Stream", "replay")
            self.end_headers()
            self.wfile.write(raw.encode("utf-8") if isinstance(raw, str) else raw)
            self.wfile.flush()
            return prompt_tokens
        except Exception:
            return None

    def _store_stream_tee(
        self,
        tee_buf: list,
        request_hash: str,
        request_body: bytes,
        host: str,
        path: str,
    ) -> None:
        """Reconstruct a non-stream response from SSE chunks and store it.

        Best-effort: any parse/store failure is logged and swallowed — the
        client already has its streamed response.
        """
        try:
            raw = b"".join(tee_buf).decode("utf-8", "replace")
            content_parts: list = []
            tool_calls_acc: list = []
            usage = {}
            finish_reason = None
            resp_id = None
            model = None
            for line in raw.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                resp_id = obj.get("id") or resp_id
                model = obj.get("model") or model
                # Anthropic Messages SSE: typed events instead of choices[].
                etype = obj.get("type")
                if etype == "error":
                    log.warning("STREAM TEE: discarding stream with an error event")
                    return
                if etype == "content_block_start":
                    block = obj.get("content_block") or {}
                    if block.get("type") == "tool_use":
                        tool_calls_acc.append(block)
                elif etype == "content_block_delta":
                    delta = obj.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        content_parts.append(delta["text"])
                u = obj.get("usage") or obj.get("usageMetadata")
                if u:
                    usage = u  # noqa: F841  (kept for parity with non-stream path)
                for ch in obj.get("choices") or []:
                    delta = ch.get("delta") or {}
                    if delta.get("content"):
                        content_parts.append(delta["content"])
                    if delta.get("tool_calls"):
                        # Streaming tool_calls arrive as index-keyed fragments
                        # (id/function.name in the first, function.arguments
                        # concatenated across deltas). Accumulate them — a
                        # tool-call turn is the norm for agent harnesses.
                        for tc in delta["tool_calls"]:
                            idx = tc.get("index", 0)
                            while len(tool_calls_acc) <= idx:
                                tool_calls_acc.append(
                                    {
                                        "id": "",
                                        "type": "function",
                                        "function": {"name": "", "arguments": ""},
                                    }
                                )
                            acc = tool_calls_acc[idx]
                            if tc.get("id"):
                                acc["id"] = tc["id"]
                            if tc.get("type"):
                                acc["type"] = tc["type"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                acc["function"]["name"] = fn["name"]
                            if fn.get("arguments"):
                                acc["function"]["arguments"] += fn["arguments"]
                    if ch.get("finish_reason"):
                        finish_reason = ch["finish_reason"]  # noqa: F841 (stream summary)
                for cand in obj.get("candidates") or []:
                    if not isinstance(cand, dict):
                        continue
                    cand_content = cand.get("content") or {}
                    for part in cand_content.get("parts") or []:
                        if not isinstance(part, dict) or part.get("thought"):
                            continue
                        if part.get("text"):
                            content_parts.append(part["text"])
                        if isinstance(part.get("functionCall"), dict):
                            tool_calls_acc.append(part["functionCall"])
                    if cand.get("finishReason"):
                        finish_reason = cand["finishReason"]  # noqa: F841 (stream summary)

            # Store the RAW SSE stream verbatim. Replaying the captured live
            # stream byte-for-byte is shape-exact by construction — a
            # synthesized chunk structure (measured live, Warp sessions
            # 2026-09-03/04) risks dropping fields the harness client's
            # assembler expects (role-anchoring, content:null deltas,
            # tool_call fragments). The stored body IS the stream.
            if not _sse_complete(raw):
                log.warning(
                    "STREAM TEE: discarding truncated stream (%d bytes, no end marker)",
                    len(raw),
                )
                return
            # Empty-stream guard (measured 2026-09-12, prod proxy): a
            # degenerate but well-formed stream — reasoning tokens only, no
            # content, no tool_calls (observed live: z-ai/glm-flash, 5×
            # ct=0 HIT burst on one hash) — poisons its canonical entry:
            # every harness retry replays the same useless stream instead
            # of going live. Store only streams that carried client-visible
            # output (content or tool_calls). Provider reasoning deltas
            # (z-ai/DeepSeek-style `reasoning_content`) deliberately do NOT
            # count: replaying them renders nothing user-visible, so a
            # reasoning-only entry is poison, not a cache win. Discarded
            # streams let the retry reach the provider fresh.
            if not (content_parts or tool_calls_acc):
                log.warning(
                    "STREAM TEE: discarding empty stream (%d bytes, "
                    "no content/tool_call deltas — reasoning-only streams "
                    "are not cacheable output)",
                    len(raw),
                )
                return
            body = raw
            store_cmd = {
                "cmd": "cached_api_store",
                "request_hash": request_hash,
                "method": "POST",
                "host": host,
                "path": _redact_path_secrets(path),
                "request_body_hash": content_digest(request_body) if request_body else "",
                "response_status": 200,
                "response_headers": {"Content-Type": "application/json"},
                "response_body": body,
                "ttl": int(os.environ.get("TOOLRECALL_API_TTL", "300")),
            }
            if getattr(self, "_run_id", None):
                store_cmd["run_id"] = self._run_id
            resp = self._client.send(store_cmd)
            if isinstance(resp, dict) and resp.get("error"):
                # Fail-open, but say so: logging "stored" here hid a dead
                # daemon behind a stream cache that never filled.
                log.warning("STREAM TEE: store failed (%s) — nothing cached", resp.get("error"))
                return
            log.info(
                "STREAM TEE: stored %d bytes under canonical hash %s…",
                len(body),
                request_hash[:12],
            )
        except Exception as e:
            log.warning("Stream tee/store failed (non-fatal): %s", e)

    def log_message(self, format, *args):
        msg = (format % args) if args else str(format)
        log.debug("ForwardProxy: %s", _QUERY_SECRET_RE.sub(r"\1REDACTED", msg))


class ThreadedHTTPServer(ThreadingMixIn, http.server.HTTPServer):
    """Threaded HTTP server — handles requests in parallel threads.
    One streaming request no longer blocks all other proxy traffic.
    """

    allow_reuse_address = True
    daemon_threads = True
    # socketserver's default listen backlog is 5: a burst of more connections
    # (parallel agents starting together) leaves the extras waiting ~1 s for a
    # SYN retransmit before they are even accepted.
    request_queue_size = 128


def _bind_proxy_server(bind: str, port: int, handler_cls):
    """Bind the proxy socket, retrying briefly while the port is held.

    A daemon restart races the previous process's socket teardown: the old
    listener can still hold the port for a few seconds. Giving up on that
    race left the daemon running with NO proxy at all (observed 2026-09-10
    18:22 — ``Port 8569 already in use`` then ``return``; the port was free
    moments later but nothing was listening, so every LLM call through the
    proxy failed with APIConnectionError and nothing surfaced the cause).

    Returns the bound server, or None after the attempts are exhausted
    (the caller logs the degraded state loudly — no silent give-up).
    """
    import errno
    import time

    attempts = max(1, int(os.environ.get("TOOLRECALL_FORWARD_BIND_ATTEMPTS", "10")))
    delay = max(0.0, float(os.environ.get("TOOLRECALL_FORWARD_BIND_DELAY", "1.5")))
    for attempt in range(1, attempts + 1):
        try:
            return ThreadedHTTPServer((bind, port), handler_cls)
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
            if attempt == attempts:
                log.error(
                    "Port %d still in use after %d attempts (%.1fs) — forward proxy "
                    "NOT started; LLM traffic routed through :%d will fail until the "
                    "next daemon start finds the port free",
                    port,
                    attempts,
                    delay * (attempts - 1),
                    port,
                )
                return None
            log.warning(
                "Port %d in use (attempt %d/%d) — retrying in %.1fs "
                "(a restarting daemon usually releases it)",
                port,
                attempt,
                attempts,
                delay,
            )
            time.sleep(delay)
    return None


def run_forward_proxy(
    bind: str = "127.0.0.1",
    port: int | None = None,
    *,
    keep_retrying: bool = False,
    stop_event=None,
):
    """Start the ToolRecall forward proxy (caching API responses).

    Port priority:
      1. --port CLI argument
      2. TOOLRECALL_FORWARD_PORT env var
      3. 8569 (default)

    When ``keep_retrying=True`` (embedded daemon mode), if the port is still
    held after ``_bind_proxy_server`` exhausts its initial burst, keep
    retrying every 5s until it binds or ``stop_event`` is set — never silently
    leave the daemon running permanently without a forward proxy.

    Binds to localhost only (safe default). No network exposure.
    On cache hit, returns the cached response directly — no API call, no token cost.
    """
    import time
    from toolrecall.config import load_config
    from toolrecall.logging_setup import setup_from_config

    setup_from_config(load_config())  # payload-free rotating log; honours [log]
    if port is None:
        port = int(os.environ.get("TOOLRECALL_FORWARD_PORT", "8569"))
    server = _bind_proxy_server(bind, port, ForwardProxyHandler)
    while server is None and keep_retrying:
        if stop_event is not None and stop_event.is_set():
            return
        time.sleep(5.0)
        if stop_event is not None and stop_event.is_set():
            return
        server = _bind_proxy_server(bind, port, ForwardProxyHandler)
    if server is None:
        return  # already logged loudly by _bind_proxy_server
    actual_port = server.server_port

    log.info("ToolRecall Forward Proxy running on http://%s:%d", bind, actual_port)
    print(f"Forward proxy: http://{bind}:{actual_port}")
    sys.stdout.flush()

    # Check daemon
    client = TransportClient()
    ping = client.send({"cmd": "ping"})
    if ping.get("error") == "daemon_unavailable":
        log.warning("ToolRecall daemon not running! Start with: toolrecall daemon &")
        log.info("Forward proxy started — will cache when daemon becomes available")
    else:
        log.info("Connected to ToolRecall daemon")

    log.info("Forwarding for %d known API hosts:", len(FORWARD_HOSTS))
    for h in sorted(FORWARD_HOSTS):
        log.info("  o %s", h)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down.")
