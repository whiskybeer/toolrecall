"""ToolRecall Forward Proxy — cache API responses without touching the provider.

Intercepts HTTP requests to LLM providers (OpenAI, Anthropic, Google, DeepSeek, etc.)
by matching the Host header. On repeat requests with identical bodies, returns the
cached response — no API call, no token cost.

Architecture:
    Agent SDK → Forward Proxy (port 8569, set OPENAI_BASE_URL / ANTHROPIC_BASE_URL)
      → Cache HIT: respond from api_cache table
      → Cache MISS: forward to real API, store response, return

No MITM needed — works by redirecting the base URL in your SDK config,
preserving all original headers (Authorization, Content-Type) and body intact.

Usage:
    export OPENAI_BASE_URL=http://localhost:8569/v1
    export ANTHROPIC_BASE_URL=http://localhost:8569
    # Or set any SDK's base_url to http://localhost:8569
    # Then use your agent/scripts normally — API responses are cached automatically.
"""

import collections
import http.client
import http.server
import json
import logging
import os
import re
import sys
import threading
import time
from socketserver import ThreadingMixIn

from toolrecall import tee_settle
from toolrecall.transport import TransportClient
from toolrecall.keys import api_request_hash, content_digest

log = logging.getLogger("toolrecall.proxy")

# Maximum POST body size (5 MB) — prevents OOM from malicious payloads
# or misconfigured clients sending multi-GB blobs to a localhost process.
MAX_BODY_SIZE = 5 * 1024 * 1024

# Regex to detect streaming requests in JSON body.
# Matches "stream": true with any whitespace (including none) around the colon.
# Catches canonical JSON ({"stream": true}), compact ({"stream":true}),
# and any whitespace variation providers might send.
_STREAM_RE = re.compile(rb'"stream"\s*:\s*true')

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
    t = data.get("temperature") if isinstance(data, dict) else None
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


def _canonicalize_default() -> str:
    """Read [forward_proxy] canonicalize_default (default '' — header opt-in only).

    When set (e.g. "hermes"), requests WITHOUT an explicit
    X-ToolRecall-Canonicalize header are canonicalized under this profile.
    An explicit header always wins (allows a different profile or an
    unknown profile to opt OUT by naming one that doesn't exist). Never
    applied to no-cache requests (X-ToolRecall-No-Cache still skips both
    lookup and store)."""
    try:
        from toolrecall.config import load_config

        val = load_config().get("forward_proxy", "canonicalize_default", default="")
        if isinstance(val, str):
            return val.strip().lower()
        return ""
    except Exception:
        return ""


# Paths whose POST bodies carry a ``messages`` array the core understands:
# OpenAI-style ``/chat/completions`` and Anthropic-style ``/messages``
# (Claude Code's ANTHROPIC_BASE_URL traffic). ``/v1/messages/count_tokens``
# ends with ``/count_tokens`` and is deliberately NOT deduped.
_DEDUP_PATH_SUFFIXES = ("/chat/completions", "/messages")


def _is_dedup_path(path: str) -> bool:
    """True when a request path carries a dedupable ``messages`` array."""
    return path.split("?", 1)[0].endswith(_DEDUP_PATH_SUFFIXES)


def _api_cache_category(method: str, path: str) -> str:
    """Return cache category: 'llm_passthrough' for dedup POST paths, else 'api_cache'."""
    if method.upper() == "POST" and _is_dedup_path(path):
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


# ── Body canonicalization ────────────────────────────────────────────────────
# Volatile patterns observed in Warp's server-side harness bodies (live
# capture, 2026-09-03). Each is matched against the DECODED text of message
# content fields; replacing them must be idempotent and must never touch
# semantics the model actually needs.
#
# _RE_CANON_* patterns are applied to the canonicalized body text:
#  1. UUIDs (v4-shaped, used as current_run_id) → fixed placeholder
#  2. ISO-8601 UTC timestamps (current_time fields) → fixed placeholder
#  3. CR characters in terminal-context lines → stripped (PowerShell echo
#     variance: the same command line reaches Turn-0 with \r\n or \n
#     depending on shell/terminal version; live capture 2026-09-04 showed
#     a single \r changing the canon key across otherwise-identical runs)
_RE_CANON_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_RE_CANON_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z\b")
# Hermes WebUI volatile fields (observed in WebUI session system prompts,
# 2026-09-10): a per-session hex id on the "Session ID:" line and the
# "Conversation started:" date line. Both are constant WITHIN a session but
# fork the canon key across sessions/restarts; neither carries model-relevant
# semantics. Session-ID regex is anchored on the literal line prefix — bare
# hex32 hashes elsewhere in a body (file digests, commit SHAs) must NOT merge.
_RE_CANON_SESSION_ID = re.compile(r"\bSession ID: [0-9a-fA-F]{8,64}\b")
_RE_CANON_CONV_STARTED = re.compile(r"^Conversation started: .*$", re.M)
_RE_CTX_SECTION = re.compile(r"# Conversation context.*?(?=\n# )", re.S)

_CTX_SECTION_MARKER = "# Conversation context"
# A heading line the context section runs until (exclusive). After CR
# normalization in _canon_text, section breaks are always bare "\n# ".
_CTX_SECTION_BREAK = "\n# "


def _strip_ctx_section(text: str) -> str:
    """Remove every '# Conversation context ...' section in O(n).

    Replaces _RE_CTX_SECTION.sub("", text): the regex is polynomial on
    adversarial input (CodeQL py/polynomial-redos) — with many repetitions of
    the marker and no following "\\n# " heading, each lazy .*? scans to
    end-of-string, giving O(n²). The str.find loop below is linear and
    produces byte-identical output on normal input (regression-tested in
    tests/test_canon_redos.py).
    """
    if _CTX_SECTION_MARKER not in text:
        return text
    out = []
    last = 0
    while True:
        start = text.find(_CTX_SECTION_MARKER, last)
        if start == -1:
            break
        end = text.find(_CTX_SECTION_BREAK, start + len(_CTX_SECTION_MARKER))
        if end == -1:
            break  # unterminated section runs to EOF — everything after `start` drops
        out.append(text[last:start])
        last = end  # keep the "\n" that precedes the next heading (regex lookahead did too)
    out.append(text[last:])
    return "".join(out)


def _strip_tagged_blocks(
    text: str,
    open_tag: str,
    close_tag: str,
    replacement: str,
    *,
    eat_leading_newline: bool = False,
) -> tuple[str, int]:
    """Replace ``open_tag ... close_tag`` blocks with *replacement* in O(n).

    Stands in for the regex forms ``open_tag[\\s\\S]*?close_tag`` used at the
    antigravity and wire-stabilization call sites below. Those are polynomial
    (CodeQL py/polynomial-redos): with many unterminated open tags, ``re.sub``
    rescans to end-of-string from every start position, so adversarial input
    costs O(n²). This ``str.find`` loop advances monotonically and is linear on
    every input, with byte-identical output (regression-tested in
    tests/test_canon_redos.py).

    ``eat_leading_newline`` mirrors the regex's leading ``\\n?``. Returns the
    new text plus the number of characters removed, which the stabilizer
    reports upstream as "chars stabilized".
    """
    out: list[str] = []
    last = 0
    removed = 0
    while True:
        start = text.find(open_tag, last)
        if start == -1:
            break
        end = text.find(close_tag, start + len(open_tag))
        if end == -1:
            break  # unterminated block: leave the remainder untouched
        end += len(close_tag)
        if eat_leading_newline and start > last and text[start - 1] == "\n":
            start -= 1
        out.append(text[last:start])
        out.append(replacement)
        removed += end - start
        last = end
    if last == 0:
        return text, 0
    out.append(text[last:])
    return "".join(out), removed


_RE_DANGLING_COMMA = re.compile(r",(\s*\})")
_RE_LEADING_COMMA = re.compile(r"\{\s*,")
_RE_SPACE_AFTER_COLON = re.compile(r":[ \t]+")
_RE_INDENT_EMPTY = re.compile(r"\n[ \t]+")


def _strip_env_objects(text):
    for key in ("directory_state", "shell", "operating_system"):
        text = re.sub(r'"%s"\s*:\s*\{[^{}]*\}\s*,?\s*' % key, "", text)
    text = _RE_DANGLING_COMMA.sub(r"\1", text)
    text = _RE_LEADING_COMMA.sub("{", text)
    text = _RE_SPACE_AFTER_COLON.sub(": ", text)
    text = _RE_INDENT_EMPTY.sub("\n", text)
    return text


def _collapse_named_arrays(text):
    """Replace embedded JSON arrays of {name,...} objects (skills lists) with
    a placeholder. Balance-scan handles quotes/escapes; arrays that fail the
    {name}-check are kept verbatim."""
    out, last = [], 0
    k = 0
    while True:
        j = text.find("[", k)
        if j == -1:
            break
        if '"name"' in text[j : j + 600]:
            depth, p, end, in_str = 0, j, None, False
            while p < len(text):
                ch = text[p]
                if in_str:
                    if ch == "\\":
                        p += 2
                        continue
                    if ch == '"':
                        in_str = False
                else:
                    if ch == '"':
                        in_str = True
                    elif ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                        if depth == 0:
                            end = p
                            break
                p += 1
            if end is not None:
                block = text[j : end + 1]
                try:
                    arr = json.loads(block)
                    ok = (
                        isinstance(arr, list)
                        and arr
                        and all(isinstance(x, dict) and "name" in x for x in arr)
                    )
                except Exception:
                    ok = False
                out.append(text[last:j])
                if ok:
                    out.append("[[toolrecall-skills-placeholder]]")
                    last = end + 1
                else:
                    out.append(text[j : end + 1])
                    last = end + 1
                k = end + 1
                continue
        k = j + 1
    out.append(text[last:])
    return "".join(out)


def _canon_text(text):
    # CR normalization FIRST (idempotent): PowerShell/terminal echo reaches
    # Turn-0 bodies with \r\n or \n depending on shell version; a lone \r
    # must not fork the canon key (live bugfix-exp capture 2026-09-04).
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Collapse blank-line runs (2+ newlines) to one: blank-line composition
    # inside pasted prompts is a clipboard/terminal artifact, never semantics
    # (live capture seq 54 vs 61: "\n\n\n" vs "\n\n\n\n" forked the key).
    text = re.sub(r"\n{2,}", "\n", text)
    text = _RE_CANON_UUID.sub("00000000-0000-4000-8000-canonuuidplaceholder", text)
    text = _RE_CANON_TIMESTAMP.sub("1970-01-01T00:00:00Z", text)
    text = _strip_ctx_section(text)
    text = _strip_env_objects(text)
    text = _collapse_named_arrays(text)
    return text


def _canon_walk(node):
    if isinstance(node, dict):
        return {k: _canon_walk(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_canon_walk(x) for x in node]
    if isinstance(node, str):
        return _canon_text(node)
    return node


def _hermes_canon_text(text):
    """Hermes-profile text canon: CR + blank-line rules (inherited from warp —
    same terminal/clipboard artifact classes), shared UUID/timestamp
    placeholders, plus Hermes-specific volatile fields (WebUI session id,
    conversation-start date). NO ctx-section/env-object/named-array
    stripping — those are Warp-harness structures Hermes doesn't inject."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{2,}", "\n", text)
    text = _RE_CANON_UUID.sub("00000000-0000-4000-8000-canonuuidplaceholder", text)
    text = _RE_CANON_TIMESTAMP.sub("1970-01-01T00:00:00Z", text)
    text = _RE_CANON_SESSION_ID.sub("Session ID: canon-session", text)
    text = _RE_CANON_CONV_STARTED.sub("Conversation started: canon-date", text)
    return text


def _hermes_canon_walk(node):
    if isinstance(node, dict):
        return {k: _hermes_canon_walk(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_hermes_canon_walk(x) for x in node]
    if isinstance(node, str):
        return _hermes_canon_text(node)
    return node


# Test-runner wall-clock durations ("2 passed in 0.25s", "Ran 4 tests in
# 0.003s", "took 120ms"): measured 2026-10-22 as the first point where two
# otherwise byte-identical headless Claude Code runs diverge, which breaks the
# replay chain right after the first tool call. Only "in/took <number><unit>"
# phrases are touched — counts and pass/fail stay in the key.
_RE_CANON_DURATION = re.compile(r"\b(in|took) \d+(?:\.\d+)?\s?(?:ms|s|sec|seconds)\b")

# Tool-schema default values that Claude Code draws per session from a
# server-side flag: measured on a SWE-bench A/B, the Bash tool's
# run_in_background description said "default 600000 ms" or "default 1800000
# ms" (~50/50), so call 1 of about half the reruns missed. Applied to the
# ``tools`` array only (key-only; the provider gets the original body).
_RE_CANON_TOOL_DEFAULT_MS = re.compile(r"\bdefault \d+ ms\b")


def _cc_strip_cache_control(node):
    """Drop ``cache_control`` markers (provider caching hints, not model input)."""
    if isinstance(node, dict):
        return {k: _cc_strip_cache_control(v) for k, v in node.items() if k != "cache_control"}
    if isinstance(node, list):
        return [_cc_strip_cache_control(x) for x in node]
    return node


def _cc_canon_message(msg):
    """Key-only: order the tool_result blocks of a message by tool_use_id.

    Measured on a SWE-bench A/B: Claude Code appends the results of parallel
    tool calls (e.g. Read + Grep in one turn) in completion order, so the same
    turn came back as [Read, Grep] in one run and [Grep, Read] in the next and
    replay stopped there. Each result is bound to its call by tool_use_id, so
    the order carries no meaning for the model. cache_control is dropped first:
    Claude Code puts it on the last block, which moves with the order.
    """
    if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
        return msg
    content = _cc_strip_cache_control(msg["content"])
    slots = [
        i for i, b in enumerate(content) if isinstance(b, dict) and b.get("type") == "tool_result"
    ]
    if len(slots) > 1:
        ordered = sorted((content[i] for i in slots), key=lambda b: str(b.get("tool_use_id", "")))
        content = list(content)
        for i, b in zip(slots, ordered):
            content[i] = b
    return {**msg, "content": content}


def _cc_sort_lines(text):
    return "\n".join(sorted(text.split("\n")))


def _cc_sort_grep_block(block):
    """Key-only: sort the lines of one Grep tool_result (string or text blocks)."""
    content = block.get("content")
    if isinstance(content, str):
        return {**block, "content": _cc_sort_lines(content)}
    if isinstance(content, list):
        return {
            **block,
            "content": [
                {**c, "text": _cc_sort_lines(c["text"])}
                if isinstance(c, dict) and isinstance(c.get("text"), str)
                else c
                for c in content
            ],
        }
    return block


def _cc_canon_grep_results(messages):
    """Key-only: make Grep tool_results independent of file order.

    Measured on a SWE-bench A/B: Claude Code's Grep returned the same lines with
    files in a different order between identical runs (ripgrep searches files in
    parallel), so replay stopped at the next call. Only the order is dropped: a
    changed, added or removed line still forks the key. Grep only, matched by
    tool_use_id; other tools' output order can carry meaning.
    """
    grep_ids = {
        b.get("id")
        for m in messages
        if isinstance(m, dict) and isinstance(m.get("content"), list)
        for b in m["content"]
        if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "Grep"
    }
    if not grep_ids:
        return messages
    out = []
    for m in messages:
        if isinstance(m, dict) and isinstance(m.get("content"), list):
            m = {
                **m,
                "content": [
                    _cc_sort_grep_block(b)
                    if isinstance(b, dict)
                    and b.get("type") == "tool_result"
                    and b.get("tool_use_id") in grep_ids
                    else b
                    for b in m["content"]
                ],
            }
        out.append(m)
    return out


def _cc_canon_tools(node):
    """Replace per-session 'default <n> ms' values inside tool definitions."""
    if isinstance(node, dict):
        return {k: _cc_canon_tools(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_cc_canon_tools(x) for x in node]
    if isinstance(node, str):
        return _RE_CANON_TOOL_DEFAULT_MS.sub("default <ms>", node)
    return node


def _cc_canon_walk(node):
    """claude-code profile: hermes text rules + duration placeholder; the
    top-level ``metadata`` object (account/session identifiers, sent on every
    request, never semantic for the model) is dropped from the key."""
    if isinstance(node, dict):
        return {k: _cc_canon_walk(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_cc_canon_walk(x) for x in node]
    if isinstance(node, str):
        return _RE_CANON_DURATION.sub(r"\1 <duration>", _hermes_canon_text(node))
    return node


_RE_AG_TIME = re.compile(
    r"The current local time is: \d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"
)
_RE_AG_BRAIN_PATH = re.compile(r"/brain/[0-9a-fA-F-]{36}")
_RE_AG_CONV_ID = re.compile(r"Conversation ID: [0-9a-fA-F-]{36}")
# Reference implementation for the equivalence test only: `.sub()` here is
# polynomial on adversarial input (CodeQL py/polynomial-redos); the production
# path is `_strip_tagged_blocks` below.
_RE_AG_SETTINGS_CHANGE = re.compile(r"\n?<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>")


def _ag_canon_text(text: str) -> str:
    """Antigravity profile: volatile timestamp in <ADDITIONAL_METADATA>,
    conversation UUIDs, brain directory paths, user settings changes, test durations + hermes rules."""
    text, _ = _strip_tagged_blocks(
        text,
        "<USER_SETTINGS_CHANGE>",
        "</USER_SETTINGS_CHANGE>",
        "",
        eat_leading_newline=True,
    )
    text = _hermes_canon_text(text)
    text = _RE_AG_TIME.sub("The current local time is: 1970-01-01T00:00:00Z", text)
    text = _RE_AG_CONV_ID.sub("Conversation ID: 00000000-0000-0000-0000-000000000000", text)
    text = _RE_AG_BRAIN_PATH.sub("/brain/00000000-0000-0000-0000-000000000000", text)
    text = _RE_CANON_DURATION.sub(r"\1 <duration>", text)
    return text


def _ag_canon_message(msg):
    """Sort parallel tool result/call blocks deterministically across OpenAI and Gemini wire formats."""
    if not isinstance(msg, dict):
        return msg
    # OpenAI / Anthropic format
    content = msg.get("content")
    if isinstance(content, list):
        slots = [
            i
            for i, b in enumerate(content)
            if isinstance(b, dict) and b.get("type") in ("tool_result", "function_call", "tool_use")
        ]
        if len(slots) > 1:
            ordered = sorted(
                (content[i] for i in slots),
                key=lambda b: str(b.get("tool_use_id") or b.get("name") or b.get("id") or ""),
            )
            content = list(content)
            for i, b in zip(slots, ordered):
                content[i] = b
            msg = {**msg, "content": content}
    # Google Gemini format
    parts = msg.get("parts")
    if isinstance(parts, list):
        fn_slots = [
            i
            for i, p in enumerate(parts)
            if isinstance(p, dict) and ("functionResponse" in p or "functionCall" in p)
        ]
        if len(fn_slots) > 1:
            ordered = sorted(
                (parts[i] for i in fn_slots),
                key=lambda p: str(
                    (p.get("functionResponse") or {}).get("name")
                    or (p.get("functionCall") or {}).get("name")
                    or ""
                ),
            )
            parts = list(parts)
            for i, p in zip(fn_slots, ordered):
                parts[i] = p
            msg = {**msg, "parts": parts}
    return msg


def _ag_canon_walk(node):
    if isinstance(node, dict):
        return {k: _ag_canon_walk(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_ag_canon_walk(x) for x in node]
    if isinstance(node, str):
        return _ag_canon_text(node)
    return node


_RE_CANON_GIT_STATUS = re.compile(
    r"# gitStatus\b[\s\S]*?(?=(?:\n# [A-Za-z]+|\n?Claude Code attached|</system-reminder>|\n\n\S|\Z))"
)
_RE_CANON_USER_EMAIL = re.compile(
    r"# userEmail\b[\s\S]*?(?=(?:\n# [A-Za-z]+|\n?Claude Code attached|</system-reminder>|\n\n\S|\Z))"
)


def _normalize_git_context(text: str) -> str:
    """Normalize volatile git commit SHAs, status, and user email."""
    text = _RE_CANON_GIT_STATUS.sub("# gitStatus\n<git-context-normalized>\n", text)
    return _RE_CANON_USER_EMAIL.sub("# userEmail\n<user-email-normalized>\n", text)


def _git_norm_walk(node):
    if isinstance(node, dict):
        return {k: _git_norm_walk(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_git_norm_walk(x) for x in node]
    if isinstance(node, str):
        return _normalize_git_context(node)
    return node


def _canonicalize_body(profile: str, body: bytes, ignore_git: bool = False):
    """Canonicalized body for cache-key hashing under `profile`, or None.

    Profile `warp`: strips volatile fields observed in Warp's server-side
    harness (run UUIDs, timestamps, session context section, ephemeral env
    objects, skill-list arrays — live capture 2026-09-03). Envelope is parsed
    once and re-serialized with sorted keys; only the cache key uses the
    canonical form — the provider always receives the original body.

    Profile `hermes`: volatile fields observed in Hermes WebUI system prompts
    (session id, conversation-start date) + shared UUID/timestamp/CR/
    blank-line rules. Same envelope contract as `warp`.

    Profile `claude-code`: `hermes` rules + test-runner durations, and the
    top-level `metadata` object (session/account ids) is dropped.

    Profile `antigravity`: volatile local time in <ADDITIONAL_METADATA>,
    conversation IDs, brain paths, plus hermes rules + test-runner durations.

    When `ignore_git` is True (or profile suffix `-nogit`, or env
    `TOOLRECALL_IGNORE_GIT_CONTEXT=1`, or header `X-ToolRecall-Ignore-Git-Context: 1`),
    agent-injected `# gitStatus` (recent commit SHAs, branch, status) and `# userEmail`
    are normalized, allowing identical runs across unrelated commits to replay."""
    if profile.endswith("-nogit"):
        profile = profile[:-6]
        ignore_git = True
    if profile == "warp":
        walk = _canon_walk
    elif profile == "hermes":
        walk = _hermes_canon_walk
    elif profile == "claude-code":
        walk = _cc_canon_walk
    elif profile == "antigravity":
        walk = _ag_canon_walk
    else:
        return None
    try:
        envelope = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if profile == "claude-code" and isinstance(envelope, dict):
        envelope.pop("metadata", None)
        if isinstance(envelope.get("tools"), list):
            envelope["tools"] = _cc_canon_tools(envelope["tools"])
        if isinstance(envelope.get("messages"), list):
            envelope["messages"] = _cc_canon_grep_results(
                [_cc_canon_message(m) for m in envelope["messages"]]
            )
    elif profile == "antigravity" and isinstance(envelope, dict):
        if isinstance(envelope.get("messages"), list):
            envelope["messages"] = [_ag_canon_message(m) for m in envelope["messages"]]
        if isinstance(envelope.get("contents"), list):
            envelope["contents"] = [_ag_canon_message(m) for m in envelope["contents"]]
    envelope = walk(envelope)
    if ignore_git:
        envelope = _git_norm_walk(envelope)
    return json.dumps(envelope, sort_keys=True, ensure_ascii=False).encode("utf-8")


def _sse_complete(raw: str) -> bool:
    """True when an SSE stream reached its provider end-of-stream marker.

    OpenAI-style streams end with ``data: [DONE]``; Anthropic Messages streams
    end with a ``message_stop`` event and never send ``[DONE]``. Checking only
    ``[DONE]`` discarded every Claude Code stream as "truncated" (measured
    2026-11-07: 0 of 9 streamed calls stored, so replay never fired).
    """
    if "[DONE]" in raw:
        return True
    for line in raw.splitlines():
        line = line.strip()
        if line == "event: message_stop":
            return True
        if line.startswith("data:") and '"message_stop"' in line:
            try:
                if json.loads(line[5:].strip()).get("type") == "message_stop":
                    return True
            except (json.JSONDecodeError, AttributeError):
                continue
    return False


def _key_trace(
    profile: str,
    request_hash: str,
    canonical: bytes,
    hit: bool,
    run_id: str | None = None,
) -> None:
    """Opt-in replay diagnostics: TOOLRECALL_KEY_TRACE_DIR=<dir>.

    Writes the canonical body that was hashed to ``<dir>/<request_hash>.json``
    and appends ``{"ts", "request_hash", "profile", "hit"}`` to
    ``<dir>/trace.jsonl``. ``toolrecall keytrace <dir>`` then explains each
    miss (first differing field vs the closest earlier request). Bodies hold
    prompts and tool output: local only, off by default, never affects keys.
    Fail-open: tracing errors never touch the request.
    """
    d = os.environ.get("TOOLRECALL_KEY_TRACE_DIR")
    if not d:
        return
    try:
        os.makedirs(d, exist_ok=True)
        body_path = os.path.join(d, f"{request_hash}.json")
        if not os.path.exists(body_path):
            with open(body_path, "wb") as fh:
                fh.write(canonical)
        line = {"ts": time.time(), "request_hash": request_hash, "profile": profile, "hit": hit}
        if run_id:
            line["run_id"] = run_id
        with open(os.path.join(d, "trace.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
    except OSError:
        log.debug("key trace write failed", exc_info=True)


# Upstream HTTPS connection timeout. Configurable via TOOLRECALL_FORWARD_TIMEOUT
# env var (seconds). Default: 30s for normal API calls, 300s for streaming SSE.
_FORWARD_TIMEOUT = int(os.environ.get("TOOLRECALL_FORWARD_TIMEOUT", "30"))
_FORWARD_STREAM_TIMEOUT = int(os.environ.get("TOOLRECALL_FORWARD_STREAM_TIMEOUT", "300"))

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

# ─── Prefix Fingerprinting & Cache-Bust Detection ───────────────────────────


def _extract_cache_read_tokens(usage: dict | None) -> int:
    """Extract cache read tokens across Anthropic/OpenAI/OpenRouter structures."""
    if not usage or not isinstance(usage, dict):
        return 0
    _ptd = usage.get("prompt_tokens_details") or {}
    return int(
        usage.get("cache_read_input_tokens", 0)
        or usage.get("cache_read_tokens", 0)
        or _ptd.get("cached_tokens", 0)
        or 0
    )


def _compute_prefix_fingerprint(body_bytes: bytes, profile: str = "") -> dict:
    """Compute deterministic fingerprint for request prefix messages.

    Returns dict with chain_key, raw_prefix_hash, canon_prefix_hash, prefix_tokens.
    Returns {} if body is not valid JSON or has fewer than 2 turns.
    """
    if not body_bytes:
        return {}
    try:
        obj = json.loads(body_bytes.decode("utf-8", errors="replace"))
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}

    msgs = obj.get("messages")
    if isinstance(msgs, list) and len(msgs) >= 2:
        msg_key = "messages"
    else:
        contents = obj.get("contents")
        if isinstance(contents, list) and len(contents) >= 2:
            msg_key = "contents"
            msgs = contents
        else:
            return {}

    prefix_msgs = msgs[:-1]
    system_part = obj.get("system", "")

    chain_seed = {"system": system_part, "first": msgs[0]}
    seed_bytes = json.dumps(chain_seed, sort_keys=True, ensure_ascii=False).encode("utf-8")
    canon_seed = _canonicalize_body(profile or "hermes", seed_bytes)
    if canon_seed is None:
        canon_seed = seed_bytes
    chain_key = content_digest(canon_seed)[:16]

    raw_prefix_bytes = json.dumps(
        {"system": system_part, msg_key: prefix_msgs}, sort_keys=True, ensure_ascii=False
    ).encode("utf-8")
    canon_prefix_obj = _canonicalize_body(profile or "hermes", raw_prefix_bytes)
    if canon_prefix_obj is None:
        canon_prefix_obj = raw_prefix_bytes

    raw_prefix_hash = content_digest(raw_prefix_bytes)[:16]
    canon_prefix_hash = content_digest(canon_prefix_obj)[:16]
    prefix_tokens = max(1, len(raw_prefix_bytes) // 4)

    return {
        "chain_key": chain_key,
        "raw_prefix_hash": raw_prefix_hash,
        "canon_prefix_hash": canon_prefix_hash,
        "prefix_tokens": prefix_tokens,
    }


_PREFIX_CHAINS: collections.OrderedDict[str, dict] = collections.OrderedDict()
_PREFIX_LOCK = threading.Lock()


def _evaluate_prefix_bust(
    body_bytes: bytes,
    profile: str = "",
    cache_read_tokens: int = 0,
) -> tuple[str, int]:
    """Evaluate prefix stability and return (raw_prefix_hash, cache_bust_tokens)."""
    fp = _compute_prefix_fingerprint(body_bytes, profile=profile)
    if not fp:
        return ("", 0)

    chain_key = fp["chain_key"]
    raw_prefix_hash = fp["raw_prefix_hash"]
    canon_prefix_hash = fp["canon_prefix_hash"]
    prefix_tokens = fp["prefix_tokens"]

    with _PREFIX_LOCK:
        prev = _PREFIX_CHAINS.get(chain_key)
        if (
            prev is not None
            and raw_prefix_hash != prev["raw_prefix_hash"]
            and canon_prefix_hash == prev["canon_prefix_hash"]
        ):
            bust = max(
                0,
                min(prefix_tokens, prev["prefix_tokens"]) - max(0, int(cache_read_tokens or 0)),
            )
        else:
            bust = 0

        _PREFIX_CHAINS[chain_key] = fp
        _PREFIX_CHAINS.move_to_end(chain_key)
        while len(_PREFIX_CHAINS) > 256:
            _PREFIX_CHAINS.popitem(last=False)

    return (raw_prefix_hash, bust)


# ─── P4.2 Opt-in Wire Prefix Stabilization ──────────────────────────────────

# Reference implementation for the equivalence test only (see _strip_tagged_blocks).
_RE_STABILIZE_ADDITIONAL_METADATA = re.compile(
    r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>"
)
_RE_STABILIZE_CONV_STARTED = re.compile(r"(?m)^Conversation started: .*$")
_RE_STABILIZE_CURRENT_TIME = re.compile(r"\bCurrent time: [^\n\r]+")
_RE_STABILIZE_LOCAL_TIME = re.compile(r"\bThe current local time is: [^\n\r]+")


def _stabilize_wire_text(text: str) -> tuple[str, int]:
    chars = 0

    text, _meta_chars = _strip_tagged_blocks(
        text,
        "<ADDITIONAL_METADATA>",
        "</ADDITIONAL_METADATA>",
        "<ADDITIONAL_METADATA>[STABILIZED]</ADDITIONAL_METADATA>",
    )
    chars += _meta_chars

    def _sub_conv(m: re.Match) -> str:
        nonlocal chars
        chars += len(m.group(0))
        return "Conversation started: 1970-01-01T00:00:00Z"

    text = _RE_STABILIZE_CONV_STARTED.sub(_sub_conv, text)

    def _sub_curr(m: re.Match) -> str:
        nonlocal chars
        chars += len(m.group(0))
        return "Current time: 1970-01-01T00:00:00Z"

    text = _RE_STABILIZE_CURRENT_TIME.sub(_sub_curr, text)

    def _sub_local(m: re.Match) -> str:
        nonlocal chars
        chars += len(m.group(0))
        return "The current local time is: 1970-01-01T00:00:00Z"

    text = _RE_STABILIZE_LOCAL_TIME.sub(_sub_local, text)
    return text, chars


def _stabilize_wire_prefix(profile: str, body_bytes: bytes) -> tuple[bytes, int]:
    """Conservative wire-level normalization for historical prefix turns.

    Normalizes volatile timestamps and metadata in `system` and `messages[:-1]`
    while leaving `messages[-1]` untouched. Preserves dict key order and
    returns (new_body_bytes, chars_stabilized) or (body_bytes, 0) if unchanged.
    """
    if not body_bytes:
        return (body_bytes, 0)
    try:
        obj = json.loads(body_bytes.decode("utf-8"))
    except Exception:
        return (body_bytes, 0)
    if not isinstance(obj, dict):
        return (body_bytes, 0)

    if isinstance(obj.get("messages"), list):
        msg_key = "messages"
    elif isinstance(obj.get("contents"), list):
        msg_key = "contents"
    else:
        return (body_bytes, 0)

    msgs = obj[msg_key]
    if not isinstance(msgs, list) or not msgs:
        return (body_bytes, 0)

    total_chars = 0

    def _walk(node):
        nonlocal total_chars
        if isinstance(node, str):
            stabilized, c = _stabilize_wire_text(node)
            total_chars += c
            return stabilized
        if isinstance(node, dict):
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(x) for x in node]
        return node

    new_obj = dict(obj)
    if "system" in new_obj:
        new_obj["system"] = _walk(new_obj["system"])

    if len(msgs) >= 2:
        prefix_msgs = [_walk(m) for m in msgs[:-1]]
        new_obj[msg_key] = prefix_msgs + [msgs[-1]]
    else:
        new_obj[msg_key] = msgs

    if total_chars == 0:
        return (body_bytes, 0)

    new_bytes = json.dumps(new_obj, ensure_ascii=False).encode("utf-8")
    return (new_bytes, total_chars)


def _stabilize_prefix_enabled(headers) -> bool:
    """True if wire prefix stabilization is enabled via header or config."""
    if headers is not None:
        hdr = ""
        if hasattr(headers, "get"):
            hdr = headers.get("X-ToolRecall-Stabilize-Prefix") or ""
        hdr_clean = str(hdr).strip().lower()
        if hdr_clean in ("1", "true", "yes"):
            return True
        if hdr_clean in ("0", "false", "no"):
            return False
    try:
        from toolrecall.config import load_config

        cfg_val = load_config().get("forward_proxy", "stabilize_prefix", default=True)
        if isinstance(cfg_val, str):
            return cfg_val.strip().lower() in ("1", "true", "yes", "on")
        return bool(cfg_val)
    except Exception:
        return False


# ─── P4.5 Context Attribution Hook ──────────────────────────────────────────


def _notify_context_attribution(
    client,
    body_bytes: bytes,
    prompt_tokens: int,
    cache_read_tokens: int,
    cost_usd: float,
) -> None:
    """Best-effort turn attribution to context tracker anchors. Never raises."""
    if client is None or not body_bytes or prompt_tokens <= 0:
        return
    try:
        resp = client.send({"cmd": "context_get_anchors"})
        if not isinstance(resp, dict):
            return
        raw_anchors = resp.get("anchors")
        if not raw_anchors or not isinstance(raw_anchors, dict):
            return
        body_text = body_bytes.decode("utf-8", errors="replace")
        matched_paths = []
        for k, v in raw_anchors.items():
            if isinstance(v, dict):
                anchor = v.get("anchor") or ""
                path = k
            elif isinstance(v, str):
                if ("/" in k or "\\" in k) and not ("/" in v or "\\" in v):
                    anchor = v
                    path = k
                elif ("/" in v or "\\" in v) and not ("/" in k or "\\" in k):
                    anchor = k
                    path = v
                else:
                    anchor = v
                    path = k
            else:
                continue
            if anchor and anchor in body_text:
                matched_paths.append(path)
        if matched_paths:
            client.send(
                {
                    "cmd": "context_attribute_turn",
                    "matched_paths": matched_paths,
                    "prompt_tokens": prompt_tokens,
                    "cache_read_tokens": cache_read_tokens,
                    "cost_usd": cost_usd,
                }
            )
    except Exception as e:
        log.debug("Context attribution failed open: %s", e)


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
_USAGE_LOG_HEADER = (
    "timestamp,cache_status,target_host,target_path,request_hash,"
    "prompt_tokens,completion_tokens,cache_read_tokens,cache_write_tokens,cost_usd,"
    "dedup_tokens,cache_discount_usd,prefix_hash,cache_bust_tokens\n"
)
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
    """
    if usage is None:
        usage = _try_parse_usage(body)
    pt = (
        prompt_tokens_override
        if prompt_tokens_override > 0
        else (usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    )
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
                    f"{cache_discount_usd:.6f},{_csv_escape(prefix_hash)},{int(cache_bust_tokens)}\n"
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


# Ensure log file exists at import time
_init_usage_log()


# ─── Constants: known API hosts ─────────────────────────────────────────────

# Known LLM API hosts that the forward proxy routes requests for.
FORWARD_HOSTS = {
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


def _host_allowed(host: str) -> bool:
    """SSRF guard — only known, trusted LLM API hosts may be forwarded to.

    target_host is derived from caller-controlled headers (Host /
    X-Target-Host), so every outbound connection must be checked against this
    allowlist first. This prevents using the localhost proxy as a relay to
    cloud-metadata endpoints or internal services (py/full-ssrf).
    """
    return host.split(":", 1)[0] in FORWARD_HOSTS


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
# Used when the SDK sends Host: localhost (OPENAI_BASE_URL=http://localhost:8569).
# Ordered by specificity — more specific paths checked first.
# /v1beta (Google) must be checked before /v1 to avoid matching /v1/... wrongly.
PATH_ROUTES: list[tuple[str, str]] = [
    ("generativelanguage.googleapis.com", "/v1beta"),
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
        self._usage_prompt_tokens_fallback = 0
        super().__init__(*args, **kwargs)

    # ── Generic dispatch ────────────────────────────────

    def _handle(self, method: str):
        """Handle any HTTP method (GET, POST, etc.) via forwarding proxy.

        Resolves the real target host from:
          1. X-Target-Host header (explicit override, for SDK usage)
          2. Host header (works with curl -H "Host: api.openai.com")
          3. Path-based routing: /v1/chat/completions -> api.openai.com
          4. Authorization header override: API key prefix tells us the real provider
        """
        target_host = self.headers.get("X-Target-Host") or self.headers.get("Host", "")
        if target_host is None:
            target_host = ""
        target_path = self.path

        # Path-based routing fallback: when Host is localhost (SDK redirect),
        # infer the real API host from the path prefix.
        if not target_host or target_host.split(":")[0] in ("localhost", "127.0.0.1"):
            for known_host, path_prefix in PATH_ROUTES:
                if target_path.startswith(path_prefix):
                    target_host = known_host
                    break

            # Header-based routing: API key prefix tells us the real provider.
            # This overrides path-based routing for any path — essential for
            # providers that reuse OpenAI-compatible paths (OpenRouter, xAI, etc.)
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer sk-or-"):
                target_host = "openrouter.ai"
            elif auth.startswith("Bearer sk-ant-"):
                target_host = "api.anthropic.com"
            elif auth.startswith("Bearer xai-"):
                target_host = "api.x.ai"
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

        target_scheme = "https"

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

        body_bytes = b""
        content_length = int(self.headers.get("Content-Length", 0))
        is_streaming = False
        if content_length > 0:
            if content_length > MAX_BODY_SIZE:
                self.send_response(413)
                self.end_headers()
                self.wfile.write(b'{"error":"Request too large"}')
                return
            body_bytes = self.rfile.read(content_length)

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
                    self._request_dedup_blocks = int(_dedup_stats["blocks"])
                    # Which tool's output was stubbed — the usage CSV only
                    # knows the per-request total. Best-effort, never raises.
                    from toolrecall import dedup_stats

                    dedup_stats.record(_dedup_stats.get("by_tool") or {})

            # ── P4.2 Opt-in wire prefix stabilization ─────────────────────────
            if (
                method == "POST"
                and body_bytes
                and _is_dedup_path(target_path)
                and _stabilize_prefix_enabled(self.headers)
            ):
                body_bytes, _chars_stab = _stabilize_wire_prefix(profile_hint, body_bytes)

            # ── P6 Egress Guard hook ──────────────────────────────────────────
            if method == "POST" and body_bytes:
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
                        return
                    if egress_mode == "redact" and matches:
                        body_bytes = egress_res["redacted_payload"]

            # Detect streaming requests — bypass cache, use chunked relay
            if body_bytes and _STREAM_RE.search(body_bytes):
                is_streaming = True

        # Estimate prompt tokens from request body (fallback when response
        # body has no usage field — e.g. cached HIT or malformed response).
        self._usage_prompt_tokens_fallback = max(1, len(body_bytes) // 4)
        # Per-request dedup default (0) — set above only when dedup ran and
        # stubbed something. Consumed by the usage-log calls downstream.
        if not hasattr(self, "_request_dedup_tokens"):
            self._request_dedup_tokens = 0

        # ── Canonicalization (X-ToolRecall-Canonicalize: <profile>) ─────────
        # Agent harnesses inject per-request volatile fields (run UUIDs,
        # timestamps, ephemeral env state) into message content. Byte-hashing
        # then yields a different key for semantically identical requests —
        # measured live against Warp's server-side harness (2026-09-03):
        # two identical tasks differed in 4 places, hit rate 0%.
        # Canonicalization strips/replaces those fields BEFORE hashing so
        # replay fires for identical semantics. The upstream provider still
        # receives the ORIGINAL body — only the cache key is canonicalized.
        # Note: canonical replays serve the cached response for a body that
        # differs at the stripped positions only; correctness rests on those
        # positions being genuinely non-semantic.
        # Build cache key: hash(method + host + path + body)
        # Opt-out header: X-ToolRecall-No-Cache skips BOTH the HIT lookup and
        # the store. Baseline arms in benchmarks use this to bill every pass.
        # (Defined BEFORE the canonicalize_default fallback below, which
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

        agent_id = (
            (self.headers.get("X-ToolRecall-Agent") or "").strip()
            or os.environ.get("TOOLRECALL_AGENT_ID")
            or os.environ.get("TOOLRECALL_AGENT")
            or ""
        )

        run_id = (
            (
                self.headers.get("X-ToolRecall-Run-Id")
                or self.headers.get("X-ToolRecall-Run")
                or ""
            ).strip()
            or (os.environ.get("TOOLRECALL_RUN_ID") or "").strip()
            or None
        )
        self._run_id = run_id

        sampled = (
            method == "POST"
            and bypass_sampled_active
            and not cache_sampled_opt_in
            and _explicit_sampling(body_bytes)
        )
        if sampled:
            no_cache = True

        canonical_profile = (self.headers.get("X-ToolRecall-Canonicalize") or "").strip().lower()
        if not canonical_profile and not no_cache:
            # Session-wide default (e.g. [forward_proxy] canonicalize_default
            # = "hermes"): apply the configured profile to headerless requests.
            # Explicit header wins; no-cache requests stay byte-hashed.
            canonical_profile = _canonicalize_default()
        if sampled:
            canonical_profile = ""  # no stream cache either
        ignore_git = (
            self.headers.get("X-ToolRecall-Ignore-Git-Context")
            or self.headers.get("X-ToolRecall-Ignore-Git")
            or ""
        ).strip().lower() in ("1", "true", "yes") or os.environ.get(
            "TOOLRECALL_IGNORE_GIT_CONTEXT", ""
        ).strip().lower() in ("1", "true", "yes")
        hash_body = body_bytes
        if canonical_profile and body_bytes:
            canonical = _canonicalize_body(canonical_profile, body_bytes, ignore_git=ignore_git)
            if canonical is not None:
                hash_body = canonical

        # Build cache key: hash(method + host + path + body)
        body_hash = content_digest(hash_body)
        request_hash = api_request_hash(method, target_host, target_path, hash_body)

        if is_streaming:
            # Stream cache (canonical profiles): streaming requests normally
            # bypass the cache, but Warp's harness ALWAYS streams — so without
            # this the api_cache is dead behind Warp (measured 2026-09-03:
            # 0% hits despite canonical keys matching). For canonical-profile
            # requests we (a) serve cache HITs as synthesized SSE and
            # (b) tee MISS streams into a non-stream cache entry.
            if canonical_profile:
                check_cmd = {
                    "cmd": "cached_api_check",
                    "request_hash": request_hash,
                    "category": _api_cache_category(method, target_path),
                }
                if agent_id:
                    check_cmd["agent_id"] = agent_id
                cached = self._client.send(check_cmd)
                _key_trace(
                    canonical_profile,
                    request_hash,
                    hash_body,
                    bool(cached.get("cached") and 200 <= cached.get("status", 200) < 300),
                    run_id=run_id,
                )
                if cached.get("cached") and 200 <= cached.get("status", 200) < 300:
                    n = self._replay_stream_from_cache(
                        cached, target_host, target_path, request_hash
                    )
                    if n is not None:
                        raw_cached_body = cached.get("body", "")
                        usage = _try_parse_usage(raw_cached_body) or _parse_sse_usage_tail(
                            raw_cached_body
                        )
                        crt = _extract_cache_read_tokens(usage)
                        p_hash, bust_tokens = _evaluate_prefix_bust(
                            body_bytes, profile=canonical_profile, cache_read_tokens=crt
                        )
                        _log_proxy_usage(
                            "HIT",
                            target_host,
                            target_path,
                            request_hash,
                            prompt_tokens_override=n,
                            dedup_tokens=getattr(self, "_request_dedup_tokens", 0),
                            prefix_hash=p_hash,
                            cache_bust_tokens=bust_tokens,
                        )
                        self._maybe_notify_attribution(
                            method, target_path, body_bytes, usage=usage, prompt_tokens=n
                        )
                        return  # replay written
                # MISS (or replay failed). Two sub-cases:
                #  - another thread is tee-storing THIS hash right now →
                #    wait for its commit and re-check (closes the store
                #    race: r2 fired right after r1's stream end);
                #  - genuinely absent → go live.
                if tee_settle.wait_settled(request_hash):
                    cached = self._client.send(check_cmd)
                    if cached.get("cached") and 200 <= cached.get("status", 200) < 300:
                        n = self._replay_stream_from_cache(
                            cached, target_host, target_path, request_hash
                        )
                        if n is not None:
                            raw_cached_body = cached.get("body", "")
                            usage = _try_parse_usage(raw_cached_body) or _parse_sse_usage_tail(
                                raw_cached_body
                            )
                            crt = _extract_cache_read_tokens(usage)
                            p_hash, bust_tokens = _evaluate_prefix_bust(
                                body_bytes, profile=canonical_profile, cache_read_tokens=crt
                            )
                            _log_proxy_usage(
                                "HIT",
                                target_host,
                                target_path,
                                request_hash,
                                prompt_tokens_override=n,
                                dedup_tokens=getattr(self, "_request_dedup_tokens", 0),
                                prefix_hash=p_hash,
                                cache_bust_tokens=bust_tokens,
                            )
                            self._maybe_notify_attribution(
                                method, target_path, body_bytes, usage=usage, prompt_tokens=n
                            )
                            return  # replay written
                # still a MISS → live streaming, which will tee the response.

            log.info(
                "STREAM: %s %s%s — %s",
                method,
                target_host,
                target_path,
                "cache miss, tee-to-cache" if canonical_profile else "bypassing cache",
            )
            self._forward_streaming(
                method,
                target_host,
                target_path,
                target_scheme,
                body_bytes,
                canonical_profile=canonical_profile,
                request_hash=request_hash,
                body_for_tee=body_bytes,
                dedup_tokens=getattr(self, "_request_dedup_tokens", 0),
            )
            return

        if no_cache:
            log.info(
                "NO-CACHE: %s %s%s — %s, forwarding directly",
                method,
                target_host,
                target_path,
                "temperature > 0 (bypass_sampled)" if sampled else "opt-out header",
            )
            resp_status, resp_headers, resp_body = self._forward(
                method,
                target_host,
                target_path,
                target_scheme,
                body_bytes,
            )
            resp_usage = _try_parse_usage(
                resp_body.decode("utf-8", "replace") if isinstance(resp_body, bytes) else resp_body
            )
            crt = _extract_cache_read_tokens(resp_usage)
            p_hash, bust_tokens = _evaluate_prefix_bust(
                body_bytes, profile=canonical_profile, cache_read_tokens=crt
            )
            _log_proxy_usage(
                "STREAM",  # counted as cache-ineligible, like streaming
                target_host,
                target_path,
                request_hash,
                resp_body.decode("utf-8", "replace"),
                dedup_tokens=getattr(self, "_request_dedup_tokens", 0),
                prefix_hash=p_hash,
                cache_bust_tokens=bust_tokens,
            )
            self._maybe_notify_attribution(method, target_path, body_bytes, usage=resp_usage)
            resp_body_bytes = (
                resp_body if isinstance(resp_body, bytes) else resp_body.encode("utf-8")
            )
            self.send_response(resp_status)
            self.send_header("Content-Length", str(len(resp_body_bytes)))
            for k, v in resp_headers:
                if k.lower() not in ("transfer-encoding", "content-encoding"):
                    self.send_header(k, v)
            self.send_header("X-ToolRecall-Cache", "NOCACHE")
            self.end_headers()
            self.wfile.write(resp_body_bytes)
            return

        # Check cache — only serve cached 2xx responses
        check_cmd = {
            "cmd": "cached_api_check",
            "request_hash": request_hash,
            "category": _api_cache_category(method, target_path),
        }
        if agent_id:
            check_cmd["agent_id"] = agent_id
        cached = self._client.send(check_cmd)
        if canonical_profile:
            _key_trace(
                canonical_profile,
                request_hash,
                hash_body,
                bool(cached.get("cached") and 200 <= cached.get("status", 200) < 300),
                run_id=run_id,
            )
        if cached.get("cached"):
            status = cached.get("status", 200)
            # Don't replay non-2xx responses even if cached
            if status < 200 or status >= 300:
                log.warning(
                    "Skipping cached non-2xx response (status %d) for %s %s%s",
                    status,
                    method,
                    target_host,
                    target_path,
                )
            else:
                log.info(
                    "API CACHE HIT: %s %s%s (hash=%s, saved ~%s tokens)",
                    method,
                    target_host,
                    target_path,
                    request_hash[:12],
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
                cached_usage = _try_parse_usage(cached_body)
                crt = _extract_cache_read_tokens(cached_usage)
                p_hash, bust_tokens = _evaluate_prefix_bust(
                    body_bytes, profile=canonical_profile, cache_read_tokens=crt
                )
                _log_proxy_usage(
                    "HIT",
                    target_host,
                    target_path,
                    request_hash,
                    cached_body,
                    dedup_tokens=getattr(self, "_request_dedup_tokens", 0),
                    prefix_hash=p_hash,
                    cache_bust_tokens=bust_tokens,
                )
                self._maybe_notify_attribution(method, target_path, body_bytes, usage=cached_usage)
                return

        # Cache MISS — forward to real API
        log.info("API CACHE MISS: %s %s%s — forwarding...", method, target_host, target_path)
        _t_fwd = time.perf_counter()
        resp_status, resp_headers, resp_body = self._forward(
            method,
            target_host,
            target_path,
            target_scheme,
            body_bytes,
        )
        log.info(
            "API FORWARD DONE: %s %s%s status=%d dur=%.0fms bytes=%d",
            method,
            target_host,
            target_path,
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
                "request_hash": request_hash,
                "method": method,
                "host": target_host,
                "path": target_path,
                "request_body_hash": body_hash,
                "response_status": resp_status,
                "response_headers": headers_dict,
                "response_body": body_str,
                "ttl": int(os.environ.get("TOOLRECALL_API_TTL", "300")),
            }
            if getattr(self, "_run_id", None):
                store_cmd["run_id"] = self._run_id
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

        # Log usage from the live response body
        resp_usage = _try_parse_usage(body_str)
        crt = _extract_cache_read_tokens(resp_usage)
        p_hash, bust_tokens = _evaluate_prefix_bust(
            body_bytes, profile=canonical_profile, cache_read_tokens=crt
        )
        if 200 <= resp_status < 300:
            _log_proxy_usage(
                "MISS",
                target_host,
                target_path,
                request_hash,
                body_str,
                dedup_tokens=getattr(self, "_request_dedup_tokens", 0),
                prefix_hash=p_hash,
                cache_bust_tokens=bust_tokens,
            )
        else:
            _log_proxy_usage(
                "MISS",
                target_host,
                target_path,
                request_hash,
                dedup_tokens=getattr(self, "_request_dedup_tokens", 0),
                prefix_hash=p_hash,
                cache_bust_tokens=bust_tokens,
            )
        self._maybe_notify_attribution(method, target_path, body_bytes, usage=resp_usage)

    def _maybe_notify_attribution(
        self,
        method: str,
        target_path: str,
        body_bytes: bytes,
        usage: dict | None = None,
        prompt_tokens: int = 0,
    ) -> None:
        if method != "POST" or not _is_dedup_path(target_path) or not body_bytes:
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
                conn = http.client.HTTPConnection(host, timeout=_FORWARD_TIMEOUT)
            else:
                conn = http.client.HTTPSConnection(
                    host, timeout=_FORWARD_TIMEOUT
                )  # nosemgrep: httpsconnection-detected — this IS the forward proxy's function; TLS posture reviewed (Warp trust-model doc)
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
            log.error("Forward failed for %s %s%s: %s", method, host, path, e)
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
                conn = http.client.HTTPSConnection(
                    host, timeout=_FORWARD_STREAM_TIMEOUT
                )  # nosemgrep: httpsconnection-detected — this IS the forward proxy's function; TLS posture reviewed (Warp trust-model doc)
        except Exception as e:
            log.error(
                "Cannot establish %s connection to %s: %s",
                "HTTP" if is_loopback else "HTTPS",
                host,
                e,
            )
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": f"HTTPS connection failed: {e}"}).encode())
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

        try:
            conn.request(method, path, body=body or None, headers=headers)
            resp = conn.getresponse()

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
            log.error("Streaming forward failed for %s %s%s: %s", method, host, path, e)
            try:
                self.wfile.write(b"\n\n[ToolRecall streaming error]\n")
            except Exception:
                pass
        finally:
            # Settle on EVERY exit path (stored, discarded-truncated, relay
            # error) — a leaked registration would stall racing duplicates
            # until the 10s stale sweep.
            if tee_registered and request_hash:
                tee_settle.settle(request_hash)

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
            path,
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
                if line.startswith("data: ") and line != "data: [DONE]":
                    try:
                        obj = json.loads(line[6:])
                        u = obj.get("usage") or (obj.get("message") or {}).get("usage")
                        if u and u.get("prompt_tokens"):
                            prompt_tokens = u["prompt_tokens"]
                        elif u and obj.get("type") == "message_start":
                            # Anthropic: prompt = input + cache read + cache write
                            prompt_tokens = (
                                int(u.get("input_tokens") or 0)
                                + int(u.get("cache_read_input_tokens") or 0)
                                + int(u.get("cache_creation_input_tokens") or 0)
                            )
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
                resp_id = obj.get("id") or resp_id
                model = obj.get("model") or model
                # Anthropic Messages SSE: typed events instead of choices[].
                etype = obj.get("type") if isinstance(obj, dict) else None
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
                u = obj.get("usage")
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
                "path": path,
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
        log.debug("ForwardProxy: " + format, *args)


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
    from toolrecall.logging_setup import setup_logging

    setup_logging()  # payload-free rotating file log for the log.* calls below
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


# ─── Debug/Demo Server ──────────────────────────────
# Minimal HTTP server for quick speed demos and debugging.
# 4 endpoints: /read, /term, /stats, /health
# Not a full bridge — just curl-friendly cache access.


class DebugHandler(http.server.BaseHTTPRequestHandler):
    """Minimal HTTP handler for debugging and demos — 4 endpoints."""

    def __init__(self, *args, **kwargs):
        self._client = TransportClient()
        super().__init__(*args, **kwargs)

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs

        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        q = {k: v[0] if v else "" for k, v in params.items()}

        try:
            if path == "/read":
                p = q.get("path", "")
                if not p:
                    result = {"error": "Missing 'path' param"}
                else:
                    # Resolve against THIS server's cwd: the docs advertise a
                    # relative argument (curl .../read?path=README.md), and the
                    # daemon would otherwise open it against its OWN cwd and
                    # serve whatever it happened to have there.
                    result = self._client.send(
                        {
                            "cmd": "cached_read",
                            "path": os.path.abspath(os.path.expanduser(p)),
                        }
                    )

            elif path == "/term":
                c = q.get("cmd", "")
                if not c:
                    result = {"error": "Missing 'cmd' param"}
                else:
                    result = self._client.send(
                        {"cmd": "cached_terminal", "command": c, "cwd": os.getcwd()}
                    )

            elif path == "/stats":
                result = self._client.send({"cmd": "cache_status"})

            elif path == "/health":
                ping = self._client.send({"cmd": "ping"})
                if ping.get("error") == "daemon_unavailable":
                    self.send_response(503)
                    result = {"status": "error", "daemon": "not running"}
                else:
                    self.send_response(200)
                    result = {"status": "ok"}

            else:
                self.send_response(404)
                result = {"error": f"Unknown: {path}"}

            if "error" in result and path != "/health":
                self.send_response(500 if result["error"] != "daemon_unavailable" else 503)

            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

        except Exception as e:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": str(e)}).encode())

    def log_message(self, format, *args):
        log.debug("DebugServer: " + format, *args)


def run_debug_server(bind: str = "127.0.0.1", port: int = 8570):
    """Start minimal debug/demo server on localhost (:8570).

    Endpoints:
      GET /read?path=X   -> cached_read
      GET /term?cmd=X    -> cached_terminal
      GET /stats         -> cache statistics
      GET /health        -> daemon status
    """
    try:
        server = ThreadedHTTPServer((bind, port), DebugHandler)
        actual_port = server.server_port
    except OSError as e:
        if e.errno == 98:
            log.error("Port %d already in use", port)
            return
        raise

    print(f"ToolRecall Debug Server on http://{bind}:{actual_port}")
    log.info("Endpoints: GET /read?path=  GET /term?cmd=  GET /stats  GET /health")
    sys.stdout.flush()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down.")
