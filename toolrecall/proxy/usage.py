"""Forward-proxy usage log: one CSV row per request, and SSE usage parsing.

``_log_proxy_usage`` appends to ``~/.toolrecall/proxy_usage.csv``
(``_USAGE_LOG_PATH``): cache status (HIT/MISS/STREAM), target, request-hash
prefix, provider-reported prompt/completion/cache-read/cache-write tokens,
cost, dedup tokens, prefix-bust tokens, and agent/model/session attribution.
The schema is ``telemetry.usage_lane.USAGE_LOG_HEADER``; old rows read back with
the new columns empty. No request bodies, responses or keys are written.

Usage comes from the response's ``usage`` field (``_try_parse_usage``) or, for
streams, from the final SSE events (``_parse_sse_usage_tail``). Importing this
module creates the CSV if missing — readers that must not do that import
``toolrecall.telemetry.usage_lane`` instead. ``anthropic_lane`` and
``summarize_prefix_busts`` are wrappers kept for existing callers.
"""

import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse

from toolrecall.telemetry import usage_lane as _lane

log = logging.getLogger("toolrecall.proxy")

# ─── Usage Measurement Log ──────────────────────────────────────────────────
# Records actual token usage (from API response "usage" field) on every proxy
# request — works for ANY agent using the proxy, not just Hermes.
#
# Columns:
#   timestamp         float (unix epoch)
#   cache_status      HIT | MISS | STREAM
#   target_host       e.g. openrouter.ai
#   target_path       e.g. /v1/chat/completions
#   request_hash      first 16 hex chars of cache key
#   prompt_tokens     actual prompt tokens in the request (from provider usage)
#   completion_tokens actual completion tokens in the response
#   cache_read_tokens provider's prefix-cache read tokens (if reported)
#   cache_write_tokens provider's prefix-cache write tokens (if reported)
#   cost_usd          provider-billed dollars for this request (usage.cost);
#                     0 when the provider did not report a cost
#
# Security: contains NO request bodies, NO response content, NO
# API keys, NO model output. Only integers and routing metadata.
# The request_hash is a SHA-256 digest — not the request content.
#
# Query examples:
#   Actual tokens sent to LLM:
#     SELECT SUM(prompt_tokens) FROM proxy_usage WHERE cache_status IN ('MISS','STREAM')
#   Tokens saved by proxy cache replay:
#     SELECT SUM(prompt_tokens) FROM proxy_usage WHERE cache_status = 'HIT'
#   Provider prefix-cache effectiveness:
#     SELECT SUM(cache_read_tokens), SUM(cache_write_tokens) FROM proxy_usage
#   Real money spent (provider-reported):
#     SELECT SUM(cost_usd) FROM proxy_usage


_USAGE_LOG_PATH = os.path.expanduser("~/.toolrecall/proxy_usage.csv")
# Header v2 (2026-09-10): +cost_usd (10th column). Rows written before v2 lack
# the column — csv.DictReader returns None for it, and every in-repo consumer
# reads via DictReader + `.get(col) or 0`, so old rows are cost=None → $0.
# cost_usd is the PROVIDER-BILLED dollar amount (OpenRouter `usage.cost`,
# including prompt+completion+cache discount). 0 = not reported (estimate-
# fallback rows, or providers without a cost field) — never guess it here.
# Header v4 (2026-09-19): +cache_discount_usd — provider-reported savings from
# prefix-cache HITS (OpenRouter `usage.cache_discount`; nested in usage when a
# provider reports it inside cost_details). 0 = not reported. cache READS
# already have a column (cache_read_tokens — flat OpenAI/Anthropic fields);
# since v4 the writer also fills it from the OpenAI `prompt_tokens_details.
# cached_tokens` nesting (OpenRouter reports there; flat fields stayed 0 for
# 44k rows while the cache discount was already inside usage.cost).
# Header v5 (2026-11-30): +agent_id,model,session — attribution only, never part
# of a cache key. agent_id comes from X-ToolRecall-Agent / TOOLRECALL_AGENT_ID
# (docs/AGENT_TRACKING.md); model is the request's "model" field; session is
# X-ToolRecall-Run-Id / TOOLRECALL_RUN_ID, else the body's metadata.user_id.
# Old rows read as None via DictReader + `.get(col) or 0` — no migration of data.
_USAGE_LOG_HEADER = _lane.USAGE_LOG_HEADER
_USAGE_LOG_COLUMNS = _USAGE_LOG_HEADER.rstrip("\n").split(",")
_USAGE_LOG_LOCK = threading.Lock()


def _init_usage_log():
    """Ensure the usage CSV exists with a CURRENT header (one-time, thread-safe).

    Header migration: the file is append-only across daemon restarts and
    version bumps, so a pre-v3 file keeps its v1/v2 header forever — and
    DictReader-based consumers (money_today, cron script) then read
    dedup_tokens/cost_usd as None even though the writer emits them.
    When the existing header lacks a column, rewrite ONLY the header line
    in place (same byte positions for existing columns; consumers treat
    missing values in old rows as 0 via .get() or 0).
    """
    os.makedirs(os.path.dirname(_USAGE_LOG_PATH), exist_ok=True)
    if not os.path.exists(_USAGE_LOG_PATH):
        with open(_USAGE_LOG_PATH, "w") as f:
            f.write(_USAGE_LOG_HEADER)
        return
    with open(_USAGE_LOG_PATH) as f:
        first = f.readline()
    if first.strip() != _USAGE_LOG_HEADER.strip():
        with _USAGE_LOG_LOCK:
            try:
                with open(_USAGE_LOG_PATH) as f:
                    lines = f.readlines()
                if lines:
                    lines[0] = _USAGE_LOG_HEADER
                    with open(_USAGE_LOG_PATH, "w") as f:
                        f.writelines(lines)
            except OSError:
                pass  # best-effort — header migration must never block startup


_GEMINI_USAGE_KEY_RE = re.compile(r'"usageMetadata"\s*:\s*\{')


def _normalize_gemini_usage(um: dict) -> dict:
    """Normalize Gemini ``usageMetadata`` into OpenAI-compatible usage keys.

    Gemini reports ``promptTokenCount`` (including cached tokens),
    ``cachedContentTokenCount``, ``candidatesTokenCount`` (visible output),
    ``thoughtsTokenCount`` (hidden thinking tokens billed as output), and
    ``totalTokenCount``.
    """
    if not isinstance(um, dict) or not um:
        return {}
    try:
        pt = int(um.get("promptTokenCount") or 0)
        crt = int(um.get("cachedContentTokenCount") or 0)
        cand = int(um.get("candidatesTokenCount") or 0)
        thoughts = int(um.get("thoughtsTokenCount") or 0)
        total = int(um.get("totalTokenCount") or 0)
    except (TypeError, ValueError):
        return {}
    if not (pt or crt or cand or thoughts or total):
        return {}
    ct = cand + thoughts
    if total > pt:
        ct = max(ct, total - pt)
    out: dict = {
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "cache_read_tokens": crt,
        "cache_write_tokens": 0,
    }
    if thoughts:
        out["thoughts_tokens"] = thoughts
    if cand:
        out["candidates_tokens"] = cand
    return out


def _try_parse_usage(body: str) -> dict:
    """Best-effort parse of 'usage' / Gemini 'usageMetadata' from API response JSON. Never raises.

    All major providers (OpenAI, Anthropic, DeepSeek, OpenRouter, Google,
    xAI, Mistral, Groq, Together) report usage in ``usage`` or Gemini's
    ``usageMetadata`` field within responses.

    Provider-specific field names:
      - cache_read_input_tokens (OpenAI, compatible providers)
      - cache_read_tokens (Anthropic, normalized Gemini)
      - cache_creation_input_tokens (OpenAI, compatible)
      - cache_write_tokens (Anthropic)
    """
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
        return {}
    if isinstance(parsed, dict):
        usage = parsed.get("usage")
        if isinstance(usage, dict) and usage:
            return usage
        um = parsed.get("usageMetadata")
        if isinstance(um, dict) and um:
            return _normalize_gemini_usage(um)
        return {}
    if isinstance(parsed, list):
        # Non-SSE Gemini :streamGenerateContent returns a JSON array of chunks.
        for item in reversed(parsed):
            if isinstance(item, dict) and isinstance(item.get("usageMetadata"), dict):
                norm = _normalize_gemini_usage(item["usageMetadata"])
                if norm:
                    return norm
    return {}


def _parse_sse_usage_tail(tail: bytes | str) -> dict:
    """Extract the usage block from relayed SSE chunks or streamed JSON arrays. Never raises.

    Handles:
    - OpenAI-compatible final usage chunks (``usage.prompt_tokens`` / ``usage.cost``)
    - Anthropic ``/v1/messages`` streams (``message_start`` + ``message_delta``)
    - Gemini ``:streamGenerateContent?alt=sse`` chunks (``usageMetadata``)
    - Gemini non-SSE streamed JSON arrays (``[{...}, {..., "usageMetadata": {...}}]``)
    Returns {} when absent — the caller then falls back to the request-size estimate.
    """
    try:
        text = (
            tail.decode("utf-8", "replace") if isinstance(tail, (bytes, bytearray)) else str(tail)
        )
        merged: dict = {}
        gemini_um: dict = {}
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:") or line == "data: [DONE]":
                continue
            try:
                obj = json.loads(line[5:].strip())
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            # Anthropic message_start carries usage nested under obj["message"]["usage"]
            msg = obj.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                merged.update(msg["usage"])
            usage = obj.get("usage")
            if isinstance(usage, dict):
                merged.update(usage)
            um = obj.get("usageMetadata")
            if isinstance(um, dict) and um:
                gemini_um = um
        if merged and (
            merged.get("prompt_tokens")
            or merged.get("input_tokens")
            or merged.get("output_tokens")
            or merged.get("cost")
        ):
            return merged
        if gemini_um:
            norm = _normalize_gemini_usage(gemini_um)
            if norm:
                return norm
        # Non-SSE streamed Gemini JSON array (whole array or truncated tail > 8 KiB)
        direct = _try_parse_usage(text)
        if direct:
            return direct
        decoder = json.JSONDecoder()
        matches = list(_GEMINI_USAGE_KEY_RE.finditer(text))
        for m in reversed(matches):
            brace_idx = m.end() - 1
            try:
                cand_obj, _ = decoder.raw_decode(text, brace_idx)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(cand_obj, dict):
                norm = _normalize_gemini_usage(cand_obj)
                if norm:
                    return norm
    except (UnicodeDecodeError, AttributeError, TypeError, ValueError):
        pass
    return {}


_SENSITIVE_QUERY_KEYS = frozenset(
    {"key", "api_key", "apikey", "token", "access_token", "auth", "secret"}
)


def _redact_path_secrets(path: str) -> str:
    """Replace sensitive query parameter values (e.g. ?key=...) with REDACTED."""
    if not path or "?" not in path:
        return path
    try:
        parts = urllib.parse.urlsplit(path)
        if not parts.query:
            return path
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        changed = False
        redacted: list[tuple[str, str]] = []
        for k, v in pairs:
            if k.lower() in _SENSITIVE_QUERY_KEYS and v:
                redacted.append((k, "REDACTED"))
                changed = True
            else:
                redacted.append((k, v))
        if not changed:
            return path
        new_query = urllib.parse.urlencode(redacted, doseq=True)
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, new_query, parts.fragment)
        )
    except ValueError:
        return path.split("?", 1)[0] + "?REDACTED"


def _csv_escape(s: str) -> str:
    """Escape a string for CSV — replace commas and newlines that would break columns."""
    return s.replace(",", ";").replace("\n", " ").replace("\r", " ")


_LAST_PROMPT: dict[str, int] = {}
_PENDING_WAVE: dict[str, dict] = {}
_WAVE_STATE_LOCK = threading.Lock()


def note_wave(session: str, saved_tokens: int, tail_tokens: int) -> None:
    """Register a working-set wave so the next response can measure its real drop.

    The decision record can only carry the chars/4 estimate (the provider's counts
    arrive later). This remembers the previous provider-measured prompt size; the
    next non-HIT response closes the loop and writes ``measured_drop`` /
    ``measured_tail`` into the decision log.
    """
    key = (session or "").strip()
    if not key:
        return  # unattributed rows share no identity: measuring would misattribute
    with _WAVE_STATE_LOCK:
        _PENDING_WAVE[key] = {
            "wave_ts": round(time.time(), 3),
            "saved": int(saved_tokens),
            "tail": int(tail_tokens),
            "prev": int(_LAST_PROMPT.get(key, 0)),
        }


def _measure_pending_wave(
    session: str,
    prompt_tokens: int,
    cache_write: int,
    model: str,
    cache_status: str,
    cache_read: int = 0,
) -> None:
    """Close a pending wave with the provider's own prompt delta, once."""
    if (cache_status or "").upper() == "HIT":
        return  # replays never reach the provider: must not touch _LAST_PROMPT or _PENDING_WAVE
    key = (session or "").strip()
    if not key:
        return
    with _WAVE_STATE_LOCK:
        prev = int(_LAST_PROMPT.get(key, 0))
        _LAST_PROMPT[key] = int(prompt_tokens)
        pend = _PENDING_WAVE.pop(key, None)
    if not pend or prev <= 0 or pend.get("prev", 0) <= 0:
        return
    drop = prev - int(prompt_tokens)
    if drop <= 0:
        return
    tail_tokens = (
        int(cache_write) if int(cache_write) > 0 else max(0, int(prompt_tokens) - int(cache_read))
    )
    from toolrecall.proxy.working_set_policy import log_measured_wave

    log_measured_wave(
        {
            "ts": pend["wave_ts"],
            "session": key,
            "model": model,
            "measured_drop": drop,
            "measured_tail": tail_tokens,
            "saved_tokens": pend["saved"],
            "tail_tokens": pend["tail"],
        }
    )


def _safe_float(val: float | int | str | None) -> float:
    try:
        parsed = float(val or 0.0)
        return parsed if math.isfinite(parsed) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _safe_int(val: int | float | str | None) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _log_proxy_usage(
    cache_status: str,
    target_host: str,
    target_path: str,
    request_hash: str,
    body: str = "",
    prompt_tokens_override: int = 0,
    usage: dict | None = None,
    dedup_tokens: int = 0,
    prefix_hash: str = "",
    cache_bust_tokens: int = 0,
    agent_id: str = "",
    model: str = "",
    session: str = "",
    provider: str = "",
    duration_ms: float = 0.0,
    upstream_ms: float = 0.0,
    ttft_ms: float = 0.0,
    overhead_ms: float = 0.0,
    status_code: int = 0,
    retries: int = 0,
) -> None:
    """Append one usage row to the proxy_usage.csv log.

    Thread-safe via lock. Best-effort — never raises, never blocks
    the proxy response path.

    Args:
        cache_status: HIT | MISS | STREAM
        target_host: upstream API hostname
        target_path: upstream API path (e.g. /v1/chat/completions)
        request_hash: SHA-256 cache key (first 16 chars logged)
        body: response body to extract usage from (optional)
        prompt_tokens_override: if > 0, use this instead of parsing (for STREAM)
        usage: pre-parsed provider usage dict (from a stream's final SSE
            chunk). Takes precedence over body parsing; empty/None falls
            back to body parsing, then prompt_tokens_override.
        dedup_tokens: wire-verified tokens REMOVED from this request by
            request-body dedup before billing (est. chars//4 from the
            dedup stats). 0 = nothing stubbed. This is the per-request
            Y in the user-facing "sent X, not sent Y" accounting.
        prefix_hash: first 16 chars of SHA-256 digest of prefix turns.
        cache_bust_tokens: estimated tokens wasted due to prefix cache bust.
        agent_id: caller identity header/env (attribution only, not cached).
        model: request "model" field as sent upstream.
        session: run/session id (X-ToolRecall-Run-Id, TOOLRECALL_RUN_ID, or
            body metadata.user_id) — the key that makes per-session joins exact.
        duration_ms: total end-to-end proxy request duration in milliseconds.
        upstream_ms: time spent waiting on upstream API in milliseconds.
        ttft_ms: time to first non-empty stream chunk from upstream in ms.
        overhead_ms: ToolRecall processing overhead (rewrites, hashing, IPC) in ms.
        status_code: upstream or replayed HTTP status code (599 = aborted stream).
        retries: number of upstream retry attempts performed (0 on 1st try).
    """
    if usage is None:
        usage = _try_parse_usage(body)
    ct = usage.get("completion_tokens") or usage.get("output_tokens") or 0
    # Cache reads/writes: OpenAI/Anthropic flat fields first, then the
    # OpenAI-compatible nesting (OpenRouter reports prompt_tokens_details.
    # cached_tokens; its flat cache_read_* fields stay absent → all rows
    # logged 0 while the discount was billed inside usage.cost).
    _ptd = usage.get("prompt_tokens_details") or {}
    crt = (
        usage.get("cache_read_input_tokens", 0)
        or usage.get("cache_read_tokens", 0)
        or _ptd.get("cached_tokens", 0)
        or 0
    )
    cwt = (
        usage.get("cache_creation_input_tokens", 0)
        or usage.get("cache_write_tokens", 0)
        or _ptd.get("cache_write_tokens", 0)
        or 0
    )
    # Prompt size = what the provider billed as prompt. OpenAI-compatible
    # usage.prompt_tokens ALREADY includes the cached prefix; Anthropic's
    # input_tokens EXCLUDES cache_read/cache_creation, which are billed
    # separately. Logging input_tokens alone understated a live Claude Code turn
    # as "2 tokens" when 19,275 more were cache-written (2026-11-30) — and that
    # number is the denominator of every kept-off-wire share.
    if prompt_tokens_override > 0:
        pt = prompt_tokens_override
    elif usage.get("prompt_tokens"):
        pt = usage.get("prompt_tokens") or 0
    elif "input_tokens" in usage:
        pt = int(usage.get("input_tokens") or 0) + int(crt or 0) + int(cwt or 0)
    else:
        pt = 0
    # Provider-reported prefix-cache discount in dollars (OpenRouter
    # usage.cache_discount; null when the upstream didn't discount — write 0,
    # consumers treat 0 as "no discount reported", same convention as cost).
    try:
        cache_discount_usd = float(
            usage.get("cache_discount")
            or (usage.get("cost_details") or {}).get("prompts_cache_discount")
            or 0.0
        )
    except (TypeError, ValueError):
        cache_discount_usd = 0.0
    # Provider-billed dollars (OpenRouter usage.cost). Empty when the provider
    # didn't report cost — honesty: absent ≠ 0, but the column is numeric, so
    # write 0 and let consumers treat 0 as "no provider cost reported".
    try:
        cost_usd = float(usage.get("cost") or 0.0)
    except (TypeError, ValueError):
        cost_usd = 0.0
    if (cache_status or "").strip().upper() == "HIT":
        cost_usd = 0.0
        cache_discount_usd = 0.0
    safe_path = _redact_path_secrets(target_path)
    dur_val = _safe_float(duration_ms)
    up_val = _safe_float(upstream_ms)
    ttft_val = _safe_float(ttft_ms)
    ovh_val = _safe_float(overhead_ms)
    sc_val = _safe_int(status_code)
    ret_val = _safe_int(retries)
    ts = time.time()
    _measure_pending_wave(
        session,
        int(pt or 0),
        int(cwt or 0),
        model,
        cache_status,
        cache_read=int(crt or 0),
    )
    if (cache_status or "").strip().upper() != "HIT" and cost_usd > 0.0 and target_host and model:
        obs_provider = (provider or "").strip()
        if not obs_provider and body:
            try:
                parsed_body = json.loads(body)
                if isinstance(parsed_body, dict) and isinstance(parsed_body.get("provider"), str):
                    obs_provider = parsed_body["provider"].strip()
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
        try:
            from toolrecall.proxy.working_set_policy import record_observed_cost_sample

            record_observed_cost_sample(
                upstream_host=target_host,
                model=model,
                provider=obs_provider,
                fresh_tokens=max(0, int(pt or 0) - int(crt or 0)),
                cache_read_tokens=int(crt or 0),
                completion_tokens=int(ct or 0),
                cost_usd=cost_usd,
            )
        except Exception:
            pass  # best-effort — never break usage logging
    with _USAGE_LOG_LOCK:
        try:
            with open(_USAGE_LOG_PATH, "a") as f:
                f.write(
                    f"{ts:.3f},{cache_status},{_csv_escape(target_host)}"
                    f",{_csv_escape(safe_path)},{_csv_escape(request_hash[:16])}"
                    f",{pt},{ct},{crt},{cwt},{cost_usd:.6f},{dedup_tokens},"
                    f"{cache_discount_usd:.6f},{_csv_escape(prefix_hash)},{int(cache_bust_tokens)},"
                    f"{_csv_escape(agent_id)},{_csv_escape(model)},{_csv_escape(session)},"
                    f"{dur_val:.1f},{up_val:.1f},{ttft_val:.1f},{ovh_val:.1f},"
                    f"{sc_val},{ret_val}\n"
                )
        except OSError:
            pass  # best-effort — never break the proxy over a log write


def summarize_prefix_busts(usage_csv: str | None = None, days: int = 7) -> dict:
    """Read usage CSV and summarize cache bust metrics.

    Delegates to ``toolrecall.trend.summarize_prefix_busts`` while preserving
    ``proxy._USAGE_LOG_PATH`` as the default target for callers and tests.
    """
    from toolrecall.trend import summarize_prefix_busts as _trend_summarize_prefix_busts

    return _trend_summarize_prefix_busts(usage_csv=usage_csv or _USAGE_LOG_PATH, days=days)


def _iter_usage_rows_tail(days: float, chunk: int = 1 << 20) -> list[dict]:
    """Tail of ``_USAGE_LOG_PATH`` covering ``days`` (see ``telemetry.usage_lane``)."""
    return _lane.iter_usage_rows_tail(_USAGE_LOG_PATH, days, chunk)


def anthropic_lane(days: float = 1.0, measured_only: bool = False, **kw) -> dict:
    """Anthropic-lane accounting over this proxy's logs.

    Thin wrapper over :func:`toolrecall.telemetry.usage_lane.anthropic_lane`
    that resolves both paths at call time (``_USAGE_LOG_PATH`` and
    ``working_set_policy._resolve_decisions_path``), so tests that pin either
    keep working.
    """
    from toolrecall.proxy import working_set_policy as _wsp

    return _lane.anthropic_lane(
        days,
        usage_csv=_USAGE_LOG_PATH,
        decisions_path=_wsp._resolve_decisions_path(),
        measured_only=measured_only,
        **kw,
    )


# Ensure log file exists at import time
_init_usage_log()
