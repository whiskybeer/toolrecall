"""ToolRecall Proxy Usage Measurement Log & SSE Usage Parsing."""

import json
import logging
import os
import threading
import time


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
_USAGE_LOG_HEADER = (
    "timestamp,cache_status,target_host,target_path,request_hash,"
    "prompt_tokens,completion_tokens,cache_read_tokens,cache_write_tokens,cost_usd,"
    "dedup_tokens,cache_discount_usd,prefix_hash,cache_bust_tokens,"
    "agent_id,model,session\n"
)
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


def _try_parse_usage(body: str) -> dict:
    """Best-effort parse of 'usage' from API response JSON. Never raises.

    All major providers (OpenAI, Anthropic, DeepSeek, OpenRouter, Google,
    xAI, Mistral, Groq, Together) report usage in the OpenAI-compatible
    ``usage`` field format within chat completions responses.

    Provider-specific field names:
      - cache_read_input_tokens (OpenAI, compatible providers)
      - cache_read_tokens (Anthropic)
      - cache_creation_input_tokens (OpenAI, compatible)
      - cache_write_tokens (Anthropic)
    """
    try:
        return json.loads(body).get("usage", {})
    except (json.JSONDecodeError, AttributeError, TypeError):
        return {}


def _parse_sse_usage_tail(tail: bytes | str) -> dict:
    """Extract the usage block from relayed SSE chunks. Never raises.

    Handles both:
    - OpenAI-compatible final usage chunks (``usage.prompt_tokens`` / ``usage.cost``)
    - Anthropic ``/v1/messages`` streams (``message_start`` carries
      ``message.usage.input_tokens`` / ``cache_read_input_tokens``;
      ``message_delta`` carries ``usage.output_tokens``).
    Returns {} when absent — the caller then falls back to the request-size estimate.
    """
    try:
        text = (
            tail.decode("utf-8", "replace") if isinstance(tail, (bytes, bytearray)) else str(tail)
        )
        merged: dict = {}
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
        if merged and (
            merged.get("prompt_tokens")
            or merged.get("input_tokens")
            or merged.get("output_tokens")
            or merged.get("cost")
        ):
            return merged
    except (UnicodeDecodeError, AttributeError, TypeError):
        pass
    return {}


def _csv_escape(s: str) -> str:
    """Escape a string for CSV — replace commas and newlines that would break columns."""
    return s.replace(",", ";").replace("\n", " ").replace("\r", " ")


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
    ts = time.time()
    with _USAGE_LOG_LOCK:
        try:
            with open(_USAGE_LOG_PATH, "a") as f:
                f.write(
                    f"{ts:.3f},{cache_status},{_csv_escape(target_host)}"
                    f",{_csv_escape(target_path)},{_csv_escape(request_hash[:16])}"
                    f",{pt},{ct},{crt},{cwt},{cost_usd:.6f},{dedup_tokens},"
                    f"{cache_discount_usd:.6f},{_csv_escape(prefix_hash)},{int(cache_bust_tokens)},"
                    f"{_csv_escape(agent_id)},{_csv_escape(model)},{_csv_escape(session)}\n"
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
    """Parse only the tail of the usage CSV needed for ``days``.

    The file is append-only history (tens of thousands of rows); a dashboard that
    re-parses all of it every 2 s gets slower every month. Read backwards in
    ``chunk`` blocks until the oldest parsed row predates the cutoff (cap 16 MiB,
    then fall back to a full read) and drop the partial first line.

    The column names are supplied explicitly: a tail read has no header line, and
    ``csv.DictReader`` would otherwise treat the first *data* row as the header
    and return rows keyed by numbers — i.e. an empty window (found live on a
    7.4 MB log, 2026-11-30).
    """
    import csv as _csv

    cut = time.time() - days * 86400
    try:
        size = os.path.getsize(_USAGE_LOG_PATH)
    except OSError:
        return []
    want = min(size, chunk)
    while True:
        try:
            with open(_USAGE_LOG_PATH, "rb") as f:
                f.seek(size - want)
                blob = f.read()
        except OSError:
            return []
        text = blob.decode("utf-8", "replace")
        if want < size:
            text = text.split("\n", 1)[-1]  # drop the partial leading line
        reader = _csv.DictReader(text.splitlines(), fieldnames=_USAGE_LOG_COLUMNS)
        rows = [r for r in reader if (r.get("timestamp") or "").strip() not in ("", "timestamp")]
        try:
            oldest = min(float(r["timestamp"]) for r in rows) if rows else cut
        except (TypeError, ValueError):
            oldest = cut
        if oldest <= cut or want >= size:
            return rows
        if want >= min(size, 16 << 20):
            return rows  # window bigger than 16 MiB of tail: accept what we have
        want = min(size, want * 2)


def anthropic_lane(days: float = 1.0) -> dict:
    """Tokens actually sent to Anthropic vs tokens ToolRecall kept off the wire.

    Live accounting for the Claude Code / ``/v1/messages`` lane: ``sent`` is the
    provider-billed prompt size of rows whose ``target_host`` is
    ``api.anthropic.com``; ``evicted`` is the sum of ``saved_tokens`` over allowed
    working-set waves tagged ``provider=anthropic``; ``share_pct`` is
    ``evicted / (sent + evicted)`` — the share of would-be context that never
    reached the provider. Reads the two log files only, never the network, and
    returns zeros when the lane is empty. Attribution is best-effort: agent comes
    from the header/env, model from the request body, session from the run id or
    ``metadata.user_id`` (empty on clients that declare none).
    """
    from toolrecall.proxy.working_set_policy import _resolve_decisions_path

    cut = time.time() - days * 86400
    out: dict = {
        "requests": 0,
        "sent": 0,
        "completion": 0,
        "cache_read": 0,
        "cache_write": 0,
        "cost_usd": 0.0,
        "dedup": 0,
        "evicted": 0,
        "waves": 0,
        "share_pct": 0.0,
        "agents": {},
        "models": {},
        "sessions": set(),
        "unattributed": 0,
        "replays": 0,
        "replay_tokens": 0,
    }
    try:
        for r in _iter_usage_rows_tail(days):
            try:
                if float(r.get("timestamp") or 0) < cut:
                    continue
            except (TypeError, ValueError):
                continue
            if (r.get("target_host") or "") != "api.anthropic.com":
                continue
            out["requests"] = int(out["requests"]) + 1
            # A HIT never reaches the provider: its prompt was replayed from the
            # api_cache. Counting it in ``sent`` would report tokens as "sent to
            # Anthropic" that were never sent (and would deflate share_pct).
            _hit = (r.get("cache_status") or "").upper() == "HIT"
            if _hit:
                out["replays"] = int(out["replays"]) + 1
            for col, key in (
                ("prompt_tokens", "sent"),
                ("completion_tokens", "completion"),
                ("cache_read_tokens", "cache_read"),
                ("cache_write_tokens", "cache_write"),
                ("dedup_tokens", "dedup"),
            ):
                if _hit and key == "sent":
                    try:
                        out["replay_tokens"] = int(out["replay_tokens"]) + int(
                            float(r.get(col) or 0)
                        )
                    except (TypeError, ValueError):
                        pass
                    continue
                try:
                    out[key] = int(out[key]) + int(float(r.get(col) or 0))
                except (TypeError, ValueError):
                    pass
            try:
                out["cost_usd"] = float(out["cost_usd"]) + float(r.get("cost_usd") or 0)
            except (TypeError, ValueError):
                pass
            agent = (r.get("agent_id") or "").strip() or "(none)"
            model = (r.get("model") or "").strip() or "(unknown)"
            out["agents"][agent] = out["agents"].get(agent, 0) + 1
            out["models"][model] = out["models"].get(model, 0) + 1
            sess = (r.get("session") or "").strip()
            if sess:
                out["sessions"].add(sess)
            else:
                out["unattributed"] = int(out["unattributed"]) + 1
    except OSError:
        pass
    try:
        with open(_resolve_decisions_path(), encoding="utf-8") as f:
            for line in f:
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if float(o.get("ts") or 0) < cut or not o.get("allowed"):
                    continue
                if (o.get("provider") or "") != "anthropic":
                    continue
                out["waves"] = int(out["waves"]) + 1
                out["evicted"] = int(out["evicted"]) + int(o.get("saved_tokens") or 0)
    except OSError:
        pass
    denom = int(out["sent"]) + int(out["evicted"])
    out["share_pct"] = round(100.0 * int(out["evicted"]) / denom, 1) if denom else 0.0
    out["sessions"] = len(out["sessions"])
    return out


# Ensure log file exists at import time
_init_usage_log()
