"""Forward-proxy policy helpers: request-body dedup, sampled requests, resilience.

- **Dedup** — ``_maybe_dedup_body`` runs ``toolrecall.dedup`` on
  ``/chat/completions`` and ``/messages`` bodies when ``[forward_proxy] dedup``
  is on (default off). The first copy of a repeated block stays byte-exact, so
  provider prompt caching is unaffected. Knobs: ``TOOLRECALL_DEDUP_MIN_CHARS``
  (800), ``TOOLRECALL_DEDUP_PROTECT_LAST`` (2, or 0 for the ``claude-code`` /
  ``antigravity`` profiles), ``TOOLRECALL_DEDUP_MEDIA``. Fail-open.
- **Sampled requests** — with ``[forward_proxy] bypass_sampled`` on, a request
  with an explicit ``temperature > 0`` is never answered from cache
  (default off: cache transparently).
- **Cache category** — dedup-capable LLM paths are accounted as
  ``llm_passthrough``, everything else as ``api_cache``.
- **Resilience** — readers for the ``[resilience]`` table (coalescing, retry,
  circuit breaker; see ``toolrecall.resilience``).
"""

import json
import logging
import os
import re

log = logging.getLogger("toolrecall.proxy")

# ─── Request-body dedup (opt-in, [forward_proxy] dedup) ─────────────────────
# Reuses the transport-neutral core from toolrecall.dedup — the same proven
# algorithm as the LiteLLM adapter (billing-verified −32.3% prompt tokens /
# −30.0% cost on SWE-bench Lite × 8 turns; that run used the chat-completions
# path — the messages path has mechanism tests, no billed run yet). Applied to
# message-carrying POST bodies — /v1/chat/completions and /v1/messages, see
# _is_dedup_path — BEFORE the cache key is computed, so identical message sets
# map to identical keys whether or not dedup stubbed anything new — dedup
# output is deterministic for identical inputs, and with protect_last=0 the
# keep-first design makes the stubbed form of turn N a strict prefix-extension
# of turn N-1's. With the DEFAULT protect_last=2 that does not hold: a
# duplicate that arrives inside the protected tail is sent in full (and cached)
# and only stubbed one turn later, which rewrites already-cached bytes and
# forces the whole suffix to be cache-written again at ~1.25x instead of read
# at ~0.1x. Where the provider caches prefixes, run with
# TOOLRECALL_DEDUP_PROTECT_LAST=0 (keep-first keeps the full copy anyway).
#
# The provider receives the REWRITTEN body (that is the point — fewer billed
# prompt tokens). Failure of any kind rewrites nothing (fail-open, like the
# adapter). Per-request opt-out: X-ToolRecall-No-Dedup header.


def _dedup_enabled() -> bool:
    """Read the [forward_proxy] dedup flag (default OFF — no silent rewriting)."""
    try:
        from toolrecall.config import load_config

        val = load_config().get("forward_proxy", "dedup", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    except Exception:
        return False


def _dedup_env_num(key: str, default: int) -> int:
    """TOOLRECALL_DEDUP_MIN_CHARS / TOOLRECALL_DEDUP_PROTECT_LAST, robust to garbage."""
    try:
        return int(os.environ.get(key, str(default)))
    except (TypeError, ValueError):
        return default


def _explicit_sampling(body: bytes) -> bool:
    """True when the request body sets temperature > 0 explicitly.

    A cached response to a sampled request is one draw served as every
    later draw: best-of-N / self-consistency through the proxy would get N
    copies of the first sample and bill $0 for the "independent" ones. Such
    requests skip the cache (lookup and store) when bypass_sampled is enabled
    (or via X-ToolRecall-Bypass-Sampled: 1 header), unless the caller opts in
    with X-ToolRecall-Cache-Sampled: 1.

    Only an EXPLICIT temperature counts. Providers default to temperature 1
    when it is absent, but most agent traffic omits it and relies on the
    cache; treating absence as sampling would switch caching off for them.
    """
    if b'"temperature"' not in body:
        return False
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    t = data.get("temperature")
    if t is None and isinstance(data.get("generationConfig"), dict):
        t = data["generationConfig"].get("temperature")
    return isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0


def _bypass_sampled_enabled() -> bool:
    """Read [forward_proxy] bypass_sampled (default OFF — cache transparently).

    When enabled, requests with an explicit temperature > 0 bypass the cache
    (lookup and store) to preserve independent draws in sampling workflows.
    """
    try:
        from toolrecall.config import load_config

        val = load_config().get("forward_proxy", "bypass_sampled", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    except Exception:
        return False


# Paths whose POST bodies carry a ``messages`` array the core understands:
# OpenAI-style ``/chat/completions`` and Anthropic-style ``/messages``
# (Claude Code's ANTHROPIC_BASE_URL traffic). ``/v1/messages/count_tokens``
# ends with ``/count_tokens`` and is deliberately NOT deduped.
_DEDUP_PATH_SUFFIXES = ("/chat/completions", "/messages")
_GEMINI_GENERATE_PATH_RE = re.compile(r"/models/[^/]+:(?:generateContent|streamGenerateContent)$")


def _is_dedup_path(path: str) -> bool:
    """True when a request path carries a dedupable ``messages`` array."""
    return path.split("?", 1)[0].endswith(_DEDUP_PATH_SUFFIXES)


def _is_gemini_generate_path(path: str) -> bool:
    """True when a request path targets a Gemini generateContent / streamGenerateContent endpoint."""
    clean_path = (path or "").split("?", 1)[0]
    return bool(_GEMINI_GENERATE_PATH_RE.search(clean_path))


def _is_gemini_stream_path(path: str) -> bool:
    """True when a Gemini endpoint signals streaming in the URL (``:streamGenerateContent``)."""
    clean_path = (path or "").split("?", 1)[0]
    return clean_path.endswith(":streamGenerateContent")


def _is_working_set_path(path: str) -> bool:
    """True for OpenAI/Anthropic message endpoints and native Gemini generateContent endpoints."""
    return _is_dedup_path(path) or _is_gemini_generate_path(path)


def _api_cache_category(method: str, path: str) -> str:
    """Return cache category: 'llm_passthrough' for LLM generation POST paths, else 'api_cache'."""
    if method.upper() == "POST" and _is_working_set_path(path):
        return "llm_passthrough"
    return "api_cache"


def _maybe_dedup_body(body_bytes: bytes, profile: str | None = None) -> tuple[bytes, dict | None]:
    """Dedup duplicate large text blocks in a chat-completions/messages body.

    Returns (body_bytes_out, stats_dict). stats is None when the body was
    left untouched (not JSON, not chat/completions shape, disabled, nothing
    stubbed, or any internal error — fail-open). The output is always valid
    JSON with the same envelope keys as the input.
    """
    if not _dedup_enabled():
        return body_bytes, None
    try:
        envelope = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body_bytes, None
    if not isinstance(envelope, dict):
        return body_bytes, None
    messages = envelope.get("messages")
    if not isinstance(messages, list) or len(messages) < 3:
        return body_bytes, None

    from toolrecall.dedup import dedup_messages

    normalizer = None
    protect_last_default = 2
    if profile in ("claude-code", "antigravity") or os.environ.get(
        "TOOLRECALL_DEDUP_NORMALIZE"
    ) in (
        "1",
        "true",
        "yes",
    ):
        from toolrecall.dedup import normalize_output

        normalizer = normalize_output
        protect_last_default = 0

    protect_last = _dedup_env_num("TOOLRECALL_DEDUP_PROTECT_LAST", protect_last_default)

    try:
        new_messages, stats = dedup_messages(
            messages,
            min_chars=_dedup_env_num("TOOLRECALL_DEDUP_MIN_CHARS", 800),
            protect_last=protect_last,
            media=os.environ.get("TOOLRECALL_DEDUP_MEDIA", "").lower() in ("1", "true", "yes"),
            normalizer=normalizer,
            chunk_dedup=os.environ.get("TOOLRECALL_DEDUP_CHUNKS", "").lower()
            in ("1", "true", "yes"),
        )
    except Exception:
        log.warning("dedup: internal error — forwarding original body", exc_info=True)
        return body_bytes, None
    if not stats.get("blocks"):
        return body_bytes, None

    envelope["messages"] = new_messages
    out = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
    log.info(
        "DEDUP: stubbed %d duplicate block(s), saved ~%d chars (~%d tokens est.)",
        stats["blocks"],
        stats["chars_saved"],
        stats["est_tokens_saved"],
    )
    return out, stats


# ─── Resilience (retry + circuit breaker) — opt-in, lazy singletons ─────────

_forward_breakers: dict = {}  # per-host CircuitBreaker instances (tests clear it)


def _resilience_flag(key: str) -> bool:
    """Read a boolean [resilience] config key (default off)."""
    try:
        from toolrecall.config import load_config

        val = load_config().get("resilience", key, default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    except Exception:
        return False


def _resilience_num(key: str, default: float) -> float:
    """Read a numeric [resilience] config key."""
    try:
        from toolrecall.config import load_config

        return float(load_config().get("resilience", key, default=default))
    except Exception:
        return default
