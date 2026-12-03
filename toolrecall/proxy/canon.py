"""Forward-proxy request canonicalization — make near-identical requests share a key.

Agents put volatile text into otherwise identical prompts: timestamps, session
ids, git SHAs, tool-result order, per-session timeouts. A canonicalization
profile strips or normalises such fields **for the cache key only**; the
request forwarded to the provider is unchanged.

Profiles (``_canonicalize_body(body, profile)``):

- ``warp`` — the Warp conversation-context sections and environment objects.
- ``hermes`` — warp's text rules plus Hermes' skill lists and blank-line drift.
- ``claude-code`` — hermes rules, ``cache_control`` markers dropped, tool
  results ordered by ``tool_use_id``, Grep results order-independent,
  ``default <n> ms`` timeouts in tool definitions replaced.
- ``antigravity`` — the metadata timestamp and parallel tool-call order.
- ``*-nogit`` variants and ``TOOLRECALL_IGNORE_GIT_CONTEXT`` — also normalise
  git status, recent SHAs and the user's e-mail (``_normalize_git_context``).

A profile is chosen per request by ``X-ToolRecall-Canonicalize`` or, without
the header, ``[forward_proxy] canonicalize_default`` (default: none).
``_key_trace`` writes per-request key material when
``TOOLRECALL_KEY_TRACE_DIR`` is set (read with ``toolrecall keytrace``).
``_sse_complete`` tells a finished SSE stream from a truncated one before it
is stored. Contract, experiments and known risks: ``docs/CANONICALIZATION.md``.
"""

import json
import logging
import os
import re
import time


log = logging.getLogger("toolrecall.proxy")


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
    end with a ``message_stop`` event and never send ``[DONE]``. Gemini SSE
    streams (``?alt=sse``) emit a candidate carrying a non-empty ``finishReason``
    and never send ``[DONE]``. Checking only ``[DONE]`` discarded every Claude
    Code and Gemini stream as "truncated".
    """
    if "[DONE]" in raw:
        return True
    for line in raw.splitlines():
        line = line.strip()
        if line == "event: message_stop":
            return True
        if line.startswith("data:"):
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except (json.JSONDecodeError, ValueError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("type") == "message_stop":
                return True
            for cand in obj.get("candidates") or ():
                if isinstance(cand, dict) and str(cand.get("finishReason") or "").strip():
                    return True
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
