"""ToolRecall Working Set — lossless, cache-aware context eviction.

The transcript is a cache, not memory: every turn re-sends the whole prompt, and
provider prefix caching makes those re-sends cheap but not free. This module
decides *which already-seen file bodies may leave the request* so the working set
stays small, without summarizing anything away:

* only **clean** files are evictable (never a file the agent edited),
* the bulky body is replaced by a **pointer** (path + size + how to restore),
  so the model keeps the fact that it read the file and can page it back,
* the cut is **batched** (a minimum token batch per event) because every cut
  breaks the provider's cached prefix for the tokens that follow it,
* the cut is **cache-aware**: it is only allowed when the saved tokens pay back
  the prefix invalidation, given the provider's measured cached/miss price ratio.

The module is deliberately pure: it takes message dicts and path sets, returns a
plan plus new messages. No daemon, no I/O, no runtime dependencies — so the same
logic can be driven by a harness hook (``ContextEngine.select_context``), by the
proxy, or by tests.

Terms
-----
resident tokens   tokens currently sent for this request
evicted tokens    tokens replaced by pointers
page-in           restoring an evicted body (the file cache is the backing store)
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

log = logging.getLogger("toolrecall.working_set")

__all__ = [
    "DEFAULT_EVICT_MAX_AGE_DAYS",
    "DEFAULT_EVICT_MAX_FILES",
    "DEFAULT_EVICT_MAX_TOTAL_BYTES",
    "POINTER_MARKER",
    "EvictionCandidate",
    "EvictionPlan",
    "apply_eviction",
    "apply_sticky_evictions",
    "estimate_tokens",
    "eviction_key_for",
    "eviction_key_for_block",
    "eviction_key_for_gemini_part",
    "eviction_key_for_tool_input",
    "find_file_bodies",
    "normalize_path",
    "plan_eviction",
    "pointer_for",
    "pointer_for_ephemeral",
    "pointer_for_superseded_file",
    "pointer_for_tool_input",
    "prune_evicted_blobs",
    "resident_tokens",
    "transcript_clean_paths",
]

# Prefix of every pointer string; also the idempotency marker.
POINTER_MARKER = "[toolrecall working-set]"

_DEFAULT_CONTENT_KEYS = ("content", "text")
# Single-key envelope for a scalar tool return: ``{"result": "<text>"}``. Frameworks
# that build OpenAI tool messages from function returns (Google ADK via LiteLLM, for
# one) wrap every non-dict return this way. Accepted as a file body only for the
# whole payload and only from a known file-read tool — a ``result`` key next to other
# keys is ordinary tool data, not a file.
_RESULT_ENVELOPE_KEY = "result"
_RESULT_ENVELOPE_KEYS = ("result", "output")
# ``name`` covers tool payloads that identify their body by name rather than path —
# a ``skill_view`` result is the common case. Callers gate eviction on the clean
# set anyway, so a name collision cannot evict something they did not vouch for.
_DEFAULT_PATH_KEYS = (
    "path",
    "file_path",
    "filename",
    "Path",
    "TargetFile",
    "AbsolutePath",
    "name",
)
_FILE_READ_TOOLS = frozenset(
    {"read_file", "Read", "NotebookRead", "cached_read", "read", "view_file"}
)
_EDIT_RESULT_TOOLS = frozenset(
    {
        "patch",
        "write_file",
        "edit_file",
        "Write",
        "Edit",
        "MultiEdit",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
    }
)
_WEB_TOOLS = frozenset(
    {
        "web_search",
        "web_extract",
        "WebSearch",
        "WebFetch",
        "fetch_url",
        "search_web",
        "read_url_content",
    }
)
_SEARCH_TOOLS = frozenset(
    {
        "search_files",
        "grep",
        "Grep",
        "Glob",
        "grep_search",
        "find_by_name",
        "list_dir",
        "find_files",
        "list_files",
    }
)
_EPHEMERAL_TOOLS = frozenset(
    {
        "terminal",
        "Bash",
        "shell",
        "execute_code",
        "process_manage",
        "run_command",
        "command_status",
        "read_terminal",
        "view_file_outline",
        "view_code_item",
        *_SEARCH_TOOLS,
        *_WEB_TOOLS,
        *_EDIT_RESULT_TOOLS,
    }
)
_EPHEMERAL_BODY_KEYS = ("output", "stdout", "diff", "result", "content", "text")
_TOOL_INPUT_EVICT_FIELDS = frozenset(
    {
        "command",
        "cmd",
        "CommandLine",
        "content",
        "Content",
        "old_string",
        "new_string",
        "Target",
        "Replacement",
        "TargetContent",
        "ReplacementContent",
        "patch",
        "diff",
        "code",
        "script",
        "text",
        "body",
    }
)


def estimate_tokens(text: str) -> int:
    """Cheap token estimate for a payload.

    Deliberately conservative (len/4). Production callers should inject the
    daemon's own estimator so accounting matches ``cache_stats``.
    """
    if not text:
        return 0
    return max(1, len(text) // 4)


def normalize_path(path: str) -> str:
    """Normalize a path for clean-set matching (no filesystem access)."""
    if not path:
        return ""
    return os.path.normpath(os.path.expanduser(str(path).strip()))


def pointer_for(path: str, tokens: int, saved_path: str | None = None) -> str:
    """The replacement text for an evicted body.

    Shape matters: it must tell the model (a) that content existed, (b) which
    file, (c) how to get it back — without tempting it to guess the contents.
    """
    norm = normalize_path(path)
    loc = f" Full verbatim snapshot archived at {saved_path} as fallback." if saved_path else ""
    return (
        f"{POINTER_MARKER} File body evicted to keep the working set small "
        f"({norm}, ~{tokens} tokens). The content is unchanged "
        f"and available from the ToolRecall cache — read {norm} "
        f"again to page it back in.{loc}"
    )


def pointer_for_superseded_file(path: str, tokens: int, saved_path: str | None = None) -> str:
    """Replacement pointer for a file snapshot superseded by an edit or newer read."""
    norm = normalize_path(path)
    loc = f" Full verbatim snapshot archived at {saved_path} as fallback." if saved_path else ""
    return (
        f"{POINTER_MARKER} Superseded file snapshot evicted ({norm}, ~{tokens} tokens). "
        f"This file was later modified or re-read — read {norm} again "
        f"to see its current contents.{loc}"
    )


def pointer_for_ephemeral(kind: str, label: str, tokens: int, saved_path: str | None = None) -> str:
    """Compact pointer replacing a stale ``terminal``, ``search``, ``web``, or ``edit`` tool output."""
    desc = label.replace("\n", " ").strip()[:80] or kind
    loc = (
        f" Full verbatim output archived at {saved_path} — read that file if needed."
        if saved_path
        else ""
    )
    return (
        f"{POINTER_MARKER} Stale {kind} output evicted to keep the working set small "
        f"({desc!r}, ~{tokens} tokens).{loc}"
    )


def pointer_for_tool_input(
    tool_name: str,
    field_name: str,
    preview: str,
    tokens: int,
    saved_path: str | None = None,
) -> str:
    """Compact pointer replacing a bulky assistant tool-call input argument string."""
    first_line = next((ln.strip() for ln in preview.splitlines() if ln.strip()), "") or field_name
    desc = first_line[:80]
    loc = f" Full verbatim input archived at {saved_path}." if saved_path else ""
    return (
        f"{POINTER_MARKER} Prior {tool_name} `{field_name}` input evicted "
        f"({desc!r}, ~{tokens} tokens).{loc}"
    )


def eviction_key_for_tool_input(call_id: str, field_name: str, raw_value: str) -> str:
    """Stable content-addressed key identifying a bulky assistant tool-input field."""
    digest = hashlib.sha256(raw_value.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"ti:{call_id}:{field_name}:{digest}"


@dataclass(frozen=True)
class EvictionCandidate:
    """One message (or Anthropic ``tool_result`` / assistant ``tool_use`` field) eligible for eviction."""

    index: int
    path: str
    tokens: int
    clean: bool
    kind: str = "file"
    label: str = ""
    block_index: int | None = None
    field_name: str = ""


@dataclass(frozen=True)
class EvictionPlan:
    """The decision for one request, plus the numbers needed to justify it."""

    evict: tuple[int, ...] = ()
    saved_tokens: int = 0
    tail_tokens: int = 0
    resident_before: int = 0
    allowed: bool = False
    reason: str = ""
    cache_ratio: float = 0.0
    cache_ratio_scope: str = ""
    candidates: tuple[EvictionCandidate, ...] = field(default=())
    evict_blocks: tuple[tuple[int, int | None], ...] = ()
    evict_targets: tuple[tuple[int, int | None, str], ...] = ()

    @property
    def evicted_count(self) -> int:
        if self.evict_targets:
            return len(self.evict_targets)
        return len(self.evict_blocks) if self.evict_blocks else len(self.evict)


def _anthropic_tool_result_text(block: Mapping[str, Any]) -> str | None:
    """Return evictable plain text of an Anthropic ``tool_result`` block, or None.

    Returns ``None`` if the block carries any non-text item (e.g., base64 ``image``
    or ``document``), is empty, or already contains ``POINTER_MARKER``.
    """
    if not isinstance(block, Mapping) or block.get("type") != "tool_result":
        return None
    c = block.get("content")
    if isinstance(c, str):
        return c if (c and POINTER_MARKER not in c) else None
    if isinstance(c, list) and c:
        text_parts: list[str] = []
        for item in c:
            if not (isinstance(item, Mapping) and item.get("type") == "text"):
                return None
            txt = item.get("text")
            if not isinstance(txt, str):
                return None
            text_parts.append(txt)
        joined = "\n".join(text_parts)
        return joined if (joined and POINTER_MARKER not in joined) else None
    return None


def _synthetic_tool_msg_from_block(block: Mapping[str, Any]) -> dict[str, Any] | None:
    """Build an OpenAI-equivalent tool message dict from an Anthropic ``tool_result`` block."""
    text = _anthropic_tool_result_text(block)
    if text is None:
        return None
    return {
        "role": "tool",
        "tool_call_id": str(block.get("tool_use_id") or ""),
        "content": text,
    }


def eviction_key_for_block(block: Mapping[str, Any]) -> str:
    """Stable content-addressed key identifying an Anthropic ``tool_result`` block."""
    uid = str(block.get("tool_use_id") or "")
    text = _anthropic_tool_result_text(block)
    if text is None:
        c = block.get("content")
        if isinstance(c, str):
            text = c
        elif c is None:
            text = ""
        else:
            text = json.dumps(c, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{uid}:{digest}"


_GEMINI_MEDIA_KEYS = ("inlineData", "fileData", "inline_data", "file_data")
_GEMINI_WRAPPER_KEYS = ("result", "tool_result", "data")
_GEMINI_RESPONSE_BODY_KEYS = ("content", "text", "output", "stdout", "diff", "result")
_ALL_PATH_ARG_KEYS = ("path", "file_path", "filename", "Path", "TargetFile", "AbsolutePath")


def _is_gemini_msg(msg: Mapping[str, Any]) -> bool:
    """True when ``msg`` uses Gemini native ``parts`` shape without OpenAI/Anthropic ``content``."""
    return isinstance(msg, Mapping) and isinstance(msg.get("parts"), list) and "content" not in msg


def _gemini_part_has_media(part: Mapping[str, Any]) -> bool:
    """True when a Gemini part (or nested ``functionResponse.parts``) carries non-text media."""
    if any(k in part and part[k] is not None for k in _GEMINI_MEDIA_KEYS):
        return True
    fr = part.get("functionResponse")
    if isinstance(fr, Mapping) and isinstance(fr.get("parts"), list):
        for sub in fr["parts"]:
            if not isinstance(sub, Mapping):
                return True
            if any(k in sub and sub[k] is not None for k in _GEMINI_MEDIA_KEYS):
                return True
            if "text" not in sub:
                return True
    return False


def _gemini_function_response_evictable(part: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Return ``functionResponse`` mapping if evictable (Struct response, no media, no pointer)."""
    if not isinstance(part, Mapping):
        return None
    fr = part.get("functionResponse")
    if not isinstance(fr, Mapping) or _gemini_part_has_media(part):
        return None
    resp = fr.get("response")
    if not isinstance(resp, Mapping):
        return None
    if POINTER_MARKER in json.dumps(resp, ensure_ascii=False):
        return None
    return fr


def _replace_gemini_response_body(resp: Mapping[str, Any], ptr: str) -> dict[str, Any]:
    """Replace the bulky body in a Gemini ``functionResponse.response`` while preserving a JSON dict."""
    outer = dict(resp)
    for wk in _GEMINI_WRAPPER_KEYS:
        if isinstance(outer.get(wk), Mapping):
            inner = dict(outer[wk])
            best_inner = max(
                (
                    k
                    for k in _GEMINI_RESPONSE_BODY_KEYS
                    if isinstance(inner.get(k), str) and inner[k]
                ),
                key=lambda k: len(inner[k]),
                default=None,
            )
            outer[wk] = {**inner, best_inner: ptr} if best_inner else {"result": ptr}
            return outer
    best_key = max(
        (k for k in _GEMINI_RESPONSE_BODY_KEYS if isinstance(outer.get(k), str) and outer[k]),
        key=lambda k: len(outer[k]),
        default=None,
    )
    if best_key:
        outer[best_key] = ptr
        return outer
    return {"result": ptr}


def _build_gemini_call_pairing(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, tuple[str, dict[str, Any]]], dict[tuple[int, int], str]]:
    """Pair Gemini ``functionCall`` and ``functionResponse`` parts via ``id`` or FIFO per-tool order."""
    call_index: dict[str, tuple[str, dict[str, Any]]] = {}
    part_pair_ids: dict[tuple[int, int], str] = {}
    call_occ: dict[str, int] = defaultdict(int)
    unpaired_occ: dict[str, int] = defaultdict(int)
    pending_by_name: dict[str, deque[str]] = defaultdict(deque)
    for msg_idx, msg in enumerate(messages):
        if not _is_gemini_msg(msg):
            continue
        parts = msg.get("parts") or ()
        # Scan every part regardless of message role: some clients (e.g. agy CLI)
        # place ``functionResponse`` parts on ``role: "model"`` turns.
        for pidx, part in enumerate(parts):
            if not isinstance(part, Mapping):
                continue
            fc = part.get("functionCall")
            if isinstance(fc, Mapping):
                tname = str(fc.get("name") or "")
                cid = str(fc.get("id") or "")
                occ = call_occ[tname]
                call_occ[tname] += 1
                pair_id = cid if cid else f"gemini:{tname}#{occ}"
                args = _parse_raw_args(fc.get("args"))
                call_index[pair_id] = (tname, args)
                part_pair_ids[(msg_idx, pidx)] = pair_id
                pending_by_name[tname].append(pair_id)
            fr = part.get("functionResponse")
            if isinstance(fr, Mapping):
                tname = str(fr.get("name") or "")
                cid = str(fr.get("id") or "")
                if cid:
                    pair_id = cid
                    try:
                        pending_by_name[tname].remove(cid)
                    except ValueError:
                        pass
                elif pending_by_name[tname]:
                    pair_id = pending_by_name[tname].popleft()
                else:
                    u_occ = unpaired_occ[tname]
                    unpaired_occ[tname] += 1
                    pair_id = f"gemini:{tname}#unpaired-{u_occ}"
                part_pair_ids[(msg_idx, pidx)] = pair_id
    return call_index, part_pair_ids


def _synthetic_tool_msg_from_gemini_part(
    part: Mapping[str, Any], pair_id: str
) -> dict[str, Any] | None:
    """Build an OpenAI-equivalent tool message dict from a Gemini ``functionResponse`` part."""
    fr = _gemini_function_response_evictable(part)
    if fr is None:
        return None
    return {
        "role": "tool",
        "tool_call_id": pair_id,
        "tool_name": str(fr.get("name") or ""),
        "content": dict(fr["response"]),
    }


def eviction_key_for_gemini_part(part: Mapping[str, Any], call_id: str = "") -> str:
    """Stable content-addressed key identifying a Gemini ``functionResponse`` part."""
    fr = part.get("functionResponse") if isinstance(part, Mapping) else None
    cid = str(call_id or (fr.get("id") if isinstance(fr, Mapping) else "") or "")
    resp = fr.get("response") if isinstance(fr, Mapping) else None
    raw = json.dumps(resp, sort_keys=True, ensure_ascii=False) if resp is not None else ""
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{cid}:{digest}"


def _message_text(msg: Mapping[str, Any]) -> str:
    if _is_gemini_msg(msg):
        gparts: list[str] = []
        for part in msg.get("parts") or ():
            if isinstance(part, Mapping):
                if isinstance(part.get("text"), str):
                    gparts.append(part["text"])
                if part.get("functionCall") is not None:
                    gparts.append(json.dumps(part["functionCall"], ensure_ascii=False))
                if part.get("functionResponse") is not None:
                    gparts.append(json.dumps(part["functionResponse"], ensure_ascii=False))
            elif isinstance(part, str):
                gparts.append(part)
        return "\n".join(gparts)

    content = msg.get("content")
    if isinstance(content, str):
        base_text = content
    elif isinstance(content, list):
        # Anthropic-style content blocks: extract text, tool_result bodies, and tool_use inputs.
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                btype = block.get("type")
                if btype == "tool_result":
                    bc = block.get("content")
                    if isinstance(bc, str):
                        parts.append(bc)
                    elif isinstance(bc, list):
                        for item in bc:
                            if isinstance(item, dict) and isinstance(item.get("text"), str):
                                parts.append(item["text"])
                elif btype == "tool_use":
                    if isinstance(block.get("text"), str):
                        parts.append(block["text"])
                    inp = block.get("input")
                    if inp is not None:
                        parts.append(
                            inp if isinstance(inp, str) else json.dumps(inp, ensure_ascii=False)
                        )
                elif isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block.get("content"), str):
                    parts.append(block["content"])
            elif isinstance(block, str):
                parts.append(block)
        base_text = "\n".join(parts)
    elif content is None:
        base_text = ""
    else:
        base_text = str(content)

    tcalls = msg.get("tool_calls")
    if tcalls:
        tc_text = tcalls if isinstance(tcalls, str) else json.dumps(tcalls, ensure_ascii=False)
        if tc_text:
            return f"{base_text}\n{tc_text}" if base_text else tc_text
    return base_text


def _build_tool_call_index(
    messages: Sequence[Mapping[str, Any]],
) -> dict[str, tuple[str, dict[str, Any]]]:
    """Map ``tool_call_id`` -> ``(tool_name, args_dict)`` from assistant/model tool invocations."""
    index: dict[str, tuple[str, dict[str, Any]]] = {}
    gemini_calls, _gemini_pairs = _build_gemini_call_pairing(messages)
    index.update(gemini_calls)
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or ():
            if not isinstance(tc, Mapping):
                continue
            cid = str(tc.get("id") or tc.get("call_id") or "")
            fn = tc.get("function") or {}
            if not cid or not isinstance(fn, Mapping):
                continue
            tname = str(fn.get("name") or "")
            raw_args = fn.get("arguments")
            args = _parse_raw_args(raw_args)
            index[cid] = (tname, args)
        content = msg.get("content")
        if isinstance(content, list):
            for blk in content:
                if not isinstance(blk, Mapping) or blk.get("type") != "tool_use":
                    continue
                cid = str(blk.get("id") or "")
                tname = str(blk.get("name") or "")
                inp = blk.get("input")
                args = dict(inp) if isinstance(inp, Mapping) else {}
                if cid:
                    index[cid] = (tname, args)
    return index


def _unwrap_tool_payload(content: Any) -> dict[str, Any] | None:
    payload: Any = None
    if isinstance(content, str):
        stripped = content.strip()
        if not stripped.startswith("{"):
            return None
        try:
            payload = json.loads(stripped)
        except (ValueError, TypeError):
            return None
    elif isinstance(content, Mapping):
        payload = dict(content)
    if not isinstance(payload, dict):
        return None
    for wrapper in ("result", "tool_result", "data"):
        inner = payload.get(wrapper)
        if isinstance(inner, dict):
            payload = inner
            break
    return payload


def _file_body_of(
    msg: Mapping[str, Any],
    *,
    tool_call_index: Mapping[str, tuple[str, dict[str, Any]]] | None = None,
) -> tuple[str, str] | None:
    """Return ``(path, body)`` when a message carries a file body, else None.

    Recognised shapes (ToolRecall bridge JSON, native Hermes ``read_file``
    whose path lives on the assistant ``tool_calls`` entry, and skill views):

    * ``{"path": ..., "content": ...}``  (cached_read / read_file result)
    * ``{"file_path": ..., "content": ...}``
    * ``{"path": ..., "text": ...}``
    * ``{"name": ..., "content": ...}``  (skill_view result)
    * ``{"content": ...}`` paired via ``tool_call_id`` with ``read_file({"path": ...})``
    * ``{"result": "<text>"}`` (exactly that key, a string) paired the same way —
      the envelope Google ADK/LiteLLM put around a ``str`` tool return
    """
    if msg.get("role") not in ("tool", "function"):
        return None
    content = msg.get("content")
    call_id = str(msg.get("tool_call_id") or "")
    tname, args = tool_call_index.get(call_id, ("", {})) if tool_call_index else ("", {})
    eff_tool = tname or str(msg.get("tool_name") or msg.get("name") or "")

    payload = _unwrap_tool_payload(content)
    if payload is not None:
        path = next((payload[k] for k in _DEFAULT_PATH_KEYS if isinstance(payload.get(k), str)), "")
        body = next(
            (payload[k] for k in _DEFAULT_CONTENT_KEYS if isinstance(payload.get(k), str)), ""
        )
        if not body and eff_tool in _FILE_READ_TOOLS and len(payload) == 1:
            sole_key = next(iter(payload))
            if sole_key in _RESULT_ENVELOPE_KEYS and isinstance(payload[sole_key], str):
                body = payload[sole_key]
        if not path and body and (not eff_tool or eff_tool in _FILE_READ_TOOLS):
            path = next(
                (str(args[k]) for k in _DEFAULT_PATH_KEYS if isinstance(args.get(k), str)),
                "",
            )
        if not path or not body or POINTER_MARKER in body:
            return None
        return path, body

    if isinstance(content, str) and content and eff_tool in _FILE_READ_TOOLS:
        if POINTER_MARKER in content:
            return None
        path = next(
            (str(args[k]) for k in _DEFAULT_PATH_KEYS if isinstance(args.get(k), str)),
            "",
        )
        if path:
            return path, content
    return None


def _ephemeral_body_of(
    msg: Mapping[str, Any],
    *,
    tool_call_index: Mapping[str, tuple[str, dict[str, Any]]] | None = None,
    min_chars: int = 1024,
) -> tuple[str, str, str] | None:
    """Return ``(kind, label, body)`` for stale terminal/search/web/edit tool outputs."""
    if msg.get("role") not in ("tool", "function"):
        return None
    content = msg.get("content")
    if content is None:
        return None
    call_id = str(msg.get("tool_call_id") or "")
    tname, args = tool_call_index.get(call_id, ("", {})) if tool_call_index else ("", {})
    eff_tool = tname or str(msg.get("tool_name") or msg.get("name") or "")
    if eff_tool in _FILE_READ_TOOLS:
        return None

    payload = _unwrap_tool_payload(content)
    is_ephemeral = eff_tool in _EPHEMERAL_TOOLS or (
        isinstance(payload, dict) and any(k in payload for k in ("output", "stdout", "matches"))
    )
    if not is_ephemeral:
        return None

    body = ""
    if isinstance(payload, dict):
        body = next(
            (payload[k] for k in _EPHEMERAL_BODY_KEYS if isinstance(payload.get(k), str)),
            "",
        )
    if not body:
        body = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    if not body or POINTER_MARKER in body or len(body) < min_chars:
        return None

    is_web = eff_tool in _WEB_TOOLS
    is_edit = eff_tool in _EDIT_RESULT_TOOLS
    is_search = eff_tool in _SEARCH_TOOLS or (isinstance(payload, dict) and "matches" in payload)
    kind = "web" if is_web else ("edit" if is_edit else ("search" if is_search else "terminal"))
    if is_edit:
        raw_path = next(
            (str(args[k]) for k in _ALL_PATH_ARG_KEYS if isinstance(args.get(k), str) and args[k]),
            eff_tool,
        )
        status_tag = ""
        if isinstance(payload, dict) and isinstance(payload.get("success"), bool):
            status_tag = " [ok]" if payload["success"] else " [failed]"
        label = f"{raw_path.replace(chr(10), ' ').strip()[:70]}{status_tag}"
        return kind, label, body
    urls_arg = args.get("urls")
    urls_label = ""
    if isinstance(urls_arg, (list, tuple)) and urls_arg:
        urls_label = ", ".join(str(u) for u in urls_arg[:2])
    elif urls_arg:
        urls_label = str(urls_arg)
    raw_label = (
        args.get("command")
        or args.get("cmd")
        or args.get("CommandLine")
        or args.get("pattern")
        or args.get("Pattern")
        or (
            (args.get("path") or args.get("SearchPath") or args.get("DirectoryPath"))
            if is_search
            else None
        )
        or args.get("url")
        or args.get("Url")
        or urls_label
        or args.get("query")
        or args.get("Query")
        or args.get("code")
        or eff_tool
        or kind
    )
    label = str(raw_label).replace("\n", " ").strip()[:80]
    return kind, label, body


def _call_target_path(args: Mapping[str, Any]) -> str:
    for k in _ALL_PATH_ARG_KEYS:
        val = args.get(k)
        if isinstance(val, str) and val.strip():
            return normalize_path(val)
    return ""


def _parse_raw_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, Mapping):
        return dict(raw_args)
    if isinstance(raw_args, str) and raw_args.strip().startswith("{"):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError) as exc:
            log.debug("working_set: ignoring unparseable tool args JSON: %s", exc)
    return {}


def _latest_write_indices(
    messages: Sequence[Mapping[str, Any]],
    tool_call_index: Mapping[str, tuple[str, dict[str, Any]]],
    gemini_part_pairs: Mapping[tuple[int, int], str] | None = None,
) -> dict[str, int]:
    """Map normalized path -> highest message index modifying that file."""
    latest: dict[str, int] = {}
    for i, msg in enumerate(messages):
        if _is_gemini_msg(msg):
            parts = msg.get("parts") or ()
            for pidx, part in enumerate(parts):
                if not isinstance(part, Mapping):
                    continue
                fc = part.get("functionCall")
                if isinstance(fc, Mapping) and str(fc.get("name") or "") in _EDIT_RESULT_TOOLS:
                    p = _call_target_path(_parse_raw_args(fc.get("args")))
                    if p:
                        latest[p] = i
                fr = part.get("functionResponse")
                if not isinstance(fr, Mapping):
                    continue
                pair_id = (
                    gemini_part_pairs.get((i, pidx), "")
                    if gemini_part_pairs
                    else str(fr.get("id") or "")
                )
                tname, args = tool_call_index.get(pair_id, ("", {}))
                eff = tname or str(fr.get("name") or "")
                if eff in _EDIT_RESULT_TOOLS:
                    p = _call_target_path(args)
                    if p:
                        latest[p] = i
            continue

        role = msg.get("role")
        if role == "assistant":
            for tc in msg.get("tool_calls") or ():
                if not isinstance(tc, Mapping):
                    continue
                fn = tc.get("function") or {}
                if not isinstance(fn, Mapping):
                    continue
                if str(fn.get("name") or "") in _EDIT_RESULT_TOOLS:
                    p = _call_target_path(_parse_raw_args(fn.get("arguments")))
                    if p:
                        latest[p] = i
            content = msg.get("content")
            if isinstance(content, list):
                for blk in content:
                    if (
                        isinstance(blk, Mapping)
                        and blk.get("type") == "tool_use"
                        and str(blk.get("name") or "") in _EDIT_RESULT_TOOLS
                    ):
                        inp = blk.get("input")
                        p = _call_target_path(inp if isinstance(inp, Mapping) else {})
                        if p:
                            latest[p] = i
        elif role in ("tool", "function"):
            cid = str(msg.get("tool_call_id") or "")
            tname, args = tool_call_index.get(cid, ("", {}))
            eff = tname or str(msg.get("tool_name") or msg.get("name") or "")
            if eff in _EDIT_RESULT_TOOLS:
                p = _call_target_path(args)
                if p:
                    latest[p] = i
        elif role == "user" and isinstance(msg.get("content"), list):
            for blk in msg["content"]:
                if not isinstance(blk, Mapping) or blk.get("type") != "tool_result":
                    continue
                cid = str(blk.get("tool_use_id") or "")
                tname, args = tool_call_index.get(cid, ("", {}))
                if tname in _EDIT_RESULT_TOOLS:
                    p = _call_target_path(args)
                    if p:
                        latest[p] = i
    return latest


_FULL_SPAN: tuple[int, int] = (1, 10**9)


def _parse_pos_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return n if n >= 1 else None


def _read_line_span(args: Mapping[str, Any]) -> tuple[int, int]:
    """Extract 1-based inclusive ``(start_line, end_line)`` for a file-read call."""
    if not isinstance(args, Mapping):
        return _FULL_SPAN
    start = _parse_pos_int(args.get("StartLine") or args.get("start_line") or args.get("offset"))
    end = _parse_pos_int(args.get("EndLine") or args.get("end_line"))
    if end is None and start is not None:
        limit = _parse_pos_int(args.get("limit"))
        if limit is not None:
            end = start + limit - 1
    if start is None and end is None:
        return _FULL_SPAN
    s = start if start is not None else 1
    e = end if end is not None else 10**9
    return (s, e) if e >= s else _FULL_SPAN


def _span_superseded_by_later(
    span: tuple[int, int],
    later_reads: int | Sequence[tuple[int, tuple[int, int]]],
    index: int,
) -> bool:
    """True when a later read at ``j > index`` covers or >=50% overlaps ``span``."""
    if isinstance(later_reads, int):
        return later_reads > index
    s1, e1 = span
    len1 = max(1, e1 - s1 + 1)
    for j, (s2, e2) in later_reads:
        if j <= index:
            continue
        if s2 <= s1 and e2 >= e1:
            return True
        overlap = min(e1, e2) - max(s1, s2) + 1
        if overlap > 0 and overlap * 2 >= len1:
            return True
    return False


def _latest_read_indices(
    messages: Sequence[Mapping[str, Any]],
    tool_call_index: Mapping[str, tuple[str, dict[str, Any]]],
    gemini_part_pairs: Mapping[tuple[int, int], str] | None = None,
) -> dict[str, list[tuple[int, tuple[int, int]]]]:
    """Map normalized path -> ``[(msg_index, (start_line, end_line)), ...]``."""
    reads: dict[str, list[tuple[int, tuple[int, int]]]] = defaultdict(list)

    def _record(msg_obj: Mapping[str, Any], idx: int, norm_path: str) -> None:
        cid = str(msg_obj.get("tool_call_id") or "")
        _tname, args = tool_call_index.get(cid, ("", {}))
        reads[norm_path].append((idx, _read_line_span(args)))

    for i, msg in enumerate(messages):
        if _is_gemini_msg(msg):
            for pidx, part in enumerate(msg.get("parts") or ()):
                pair_id = (
                    gemini_part_pairs.get((i, pidx), "")
                    if gemini_part_pairs
                    else str(
                        (part.get("functionResponse") or {}).get("id")
                        if isinstance(part, Mapping)
                        and isinstance(part.get("functionResponse"), Mapping)
                        else ""
                    )
                )
                synth = (
                    _synthetic_tool_msg_from_gemini_part(part, pair_id)
                    if isinstance(part, Mapping)
                    else None
                )
                if synth is None:
                    continue
                g_found = _file_body_of(synth, tool_call_index=tool_call_index)
                if g_found is not None:
                    _record(synth, i, normalize_path(g_found[0]))
            continue

        found = _file_body_of(msg, tool_call_index=tool_call_index)
        if found is not None:
            _record(msg, i, normalize_path(found[0]))
            continue
        if msg.get("role") == "user" and isinstance(msg.get("content"), list):
            for blk in msg["content"]:
                synth = _synthetic_tool_msg_from_block(blk) if isinstance(blk, Mapping) else None
                if synth is None:
                    continue
                blk_found = _file_body_of(synth, tool_call_index=tool_call_index)
                if blk_found is not None:
                    _record(synth, i, normalize_path(blk_found[0]))
    return dict(reads)


def _paths_collide(a: str, b: str) -> bool:
    """True when two normalized paths match exactly or as relative vs absolute suffix."""
    if not a or not b:
        return False
    if a == b:
        return True
    a_abs, b_abs = os.path.isabs(a), os.path.isabs(b)
    if a_abs == b_abs:
        return False
    rel, full = (b, a) if a_abs else (a, b)
    rel_clean = rel.lstrip("/")
    while rel_clean.startswith("./"):
        rel_clean = rel_clean[2:]
    if not rel_clean or rel_clean == ".":
        return False
    return full == "/" + rel_clean or full.endswith("/" + rel_clean)


def transcript_clean_paths(messages: Sequence[Mapping[str, Any]]) -> set[str]:
    """Return normalized file paths whose latest read in ``messages`` postdates any write."""
    tc_idx = _build_tool_call_index(messages)
    _, gemini_pairs = _build_gemini_call_pairing(messages)
    latest_writes = _latest_write_indices(messages, tc_idx, gemini_part_pairs=gemini_pairs)
    latest_reads = _latest_read_indices(messages, tc_idx, gemini_part_pairs=gemini_pairs)
    clean: set[str] = set()
    for r_path, r_entries in latest_reads.items():
        r_idx = max((e[0] for e in r_entries), default=-1)
        last_write = max(
            (w_idx for w_path, w_idx in latest_writes.items() if _paths_collide(r_path, w_path)),
            default=-1,
        )
        if r_idx > last_write:
            clean.add(r_path)
    return clean


def eviction_key_for(msg: Mapping[str, Any]) -> str:
    """Stable content-addressed key identifying a message before eviction."""
    call_id = str(msg.get("tool_call_id") or "")
    content = msg.get("content")
    if isinstance(content, str):
        raw = content
    elif content is None:
        raw = ""
    else:
        raw = json.dumps(content, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{call_id}:{digest}"


def apply_sticky_evictions(
    messages: Sequence[dict[str, Any]],
    sticky_map: Mapping[str, str],
) -> tuple[list[dict[str, Any]], int]:
    """Replay previously persisted pointer replacements onto canonical messages."""
    if not sticky_map:
        return list(messages), 0
    out = list(messages)
    replayed = 0
    gemini_pairs = _build_gemini_call_pairing(out)[1] if any(_is_gemini_msg(m) for m in out) else {}
    for i, msg in enumerate(out):
        if _is_gemini_msg(msg):
            role = msg.get("role")
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            new_parts: list[Any] | None = None
            for pidx, part in enumerate(parts):
                if not isinstance(part, Mapping):
                    continue
                part_copy: dict[str, Any] | None = None

                fr = _gemini_function_response_evictable(part)
                if fr is not None:
                    pair_id = gemini_pairs.get((i, pidx), str(fr.get("id") or ""))
                    gkey = eviction_key_for_gemini_part(part, pair_id)
                    ptr = sticky_map.get(gkey)
                    if ptr:
                        part_copy = dict(part)
                        fr_copy = dict(fr)
                        fr_copy["response"] = _replace_gemini_response_body(fr["response"], ptr)
                        part_copy["functionResponse"] = fr_copy
                        replayed += 1

                if role == "model" and not part.get("thought") and "thoughtSignature" not in part:
                    fc = part.get("functionCall")
                    if isinstance(fc, Mapping):
                        args = fc.get("args")
                        if isinstance(args, Mapping):
                            pair_id = gemini_pairs.get((i, pidx), str(fc.get("id") or ""))
                            new_args: dict[str, Any] | None = None
                            for fk, fv in args.items():
                                if (
                                    fk not in _TOOL_INPUT_EVICT_FIELDS
                                    or not isinstance(fv, str)
                                    or POINTER_MARKER in fv
                                ):
                                    continue
                                tkey = eviction_key_for_tool_input(pair_id, fk, fv)
                                ptr = sticky_map.get(tkey)
                                if ptr:
                                    if new_args is None:
                                        new_args = dict(args)
                                    new_args[fk] = ptr
                                    replayed += 1
                            if new_args is not None:
                                if part_copy is None:
                                    part_copy = dict(part)
                                fc_copy = dict(fc)
                                fc_copy["args"] = new_args
                                part_copy["functionCall"] = fc_copy

                if part_copy is not None:
                    if new_parts is None:
                        new_parts = list(parts)
                    new_parts[pidx] = part_copy

            if new_parts is not None:
                m_copy = dict(msg)
                m_copy["parts"] = new_parts
                out[i] = m_copy
            continue

        content = msg.get("content")
        if isinstance(content, str) and POINTER_MARKER in content:
            continue
        if msg.get("role") == "user" and isinstance(content, list):
            new_blocks: list[Any] | None = None
            for bidx, blk in enumerate(content):
                if not isinstance(blk, Mapping) or _anthropic_tool_result_text(blk) is None:
                    continue
                bkey = eviction_key_for_block(blk)
                ptr = sticky_map.get(bkey)
                if ptr:
                    if new_blocks is None:
                        new_blocks = list(content)
                    blk_copy = dict(blk)
                    blk_copy["content"] = ptr
                    new_blocks[bidx] = blk_copy
                    replayed += 1
            if new_blocks is not None:
                m_copy = dict(msg)
                m_copy["content"] = new_blocks
                out[i] = m_copy
            continue
        if msg.get("role") == "assistant":
            asst_copy: dict[str, Any] | None = None
            if isinstance(content, list):
                new_blocks = None
                for bidx, blk in enumerate(content):
                    if not isinstance(blk, Mapping) or blk.get("type") != "tool_use":
                        continue
                    cid = str(blk.get("id") or "")
                    inp = blk.get("input")
                    if not isinstance(inp, Mapping):
                        continue
                    new_inp: dict[str, Any] | None = None
                    for fk, fv in inp.items():
                        if (
                            fk not in _TOOL_INPUT_EVICT_FIELDS
                            or not isinstance(fv, str)
                            or POINTER_MARKER in fv
                        ):
                            continue
                        tkey = eviction_key_for_tool_input(cid, fk, fv)
                        ptr = sticky_map.get(tkey)
                        if ptr:
                            if new_inp is None:
                                new_inp = dict(inp)
                            new_inp[fk] = ptr
                            replayed += 1
                    if new_inp is not None:
                        if new_blocks is None:
                            new_blocks = list(content)
                        blk_copy = dict(blk)
                        blk_copy["input"] = new_inp
                        new_blocks[bidx] = blk_copy
                if new_blocks is not None:
                    asst_copy = dict(msg)
                    asst_copy["content"] = new_blocks
            tcalls = msg.get("tool_calls")
            if isinstance(tcalls, list) and tcalls:
                new_tcs: list[Any] | None = None
                for tc_idx, tc in enumerate(tcalls):
                    if not isinstance(tc, Mapping):
                        continue
                    fn = tc.get("function")
                    if not isinstance(fn, Mapping):
                        continue
                    cid = str(tc.get("id") or tc.get("call_id") or "")
                    raw_args = fn.get("arguments")
                    args = _parse_raw_args(raw_args)
                    if not args:
                        continue
                    changed_tc = False
                    for fk, fv in list(args.items()):
                        if (
                            fk not in _TOOL_INPUT_EVICT_FIELDS
                            or not isinstance(fv, str)
                            or POINTER_MARKER in fv
                        ):
                            continue
                        tkey = eviction_key_for_tool_input(cid, fk, fv)
                        ptr = sticky_map.get(tkey)
                        if ptr:
                            args[fk] = ptr
                            changed_tc = True
                            replayed += 1
                    if changed_tc:
                        if new_tcs is None:
                            new_tcs = list(tcalls)
                        tc_copy = dict(tc)
                        fn_copy = dict(fn)
                        fn_copy["arguments"] = (
                            json.dumps(args, ensure_ascii=False)
                            if isinstance(raw_args, str)
                            else args
                        )
                        tc_copy["function"] = fn_copy
                        new_tcs[tc_idx] = tc_copy
                if new_tcs is not None:
                    if asst_copy is None:
                        asst_copy = dict(msg)
                    asst_copy["tool_calls"] = new_tcs
            if asst_copy is not None:
                out[i] = asst_copy
            continue
        key = eviction_key_for(msg)
        ptr = sticky_map.get(key)
        if ptr:
            m_copy = dict(msg)
            m_copy["content"] = ptr
            out[i] = m_copy
            replayed += 1
    return out, replayed


def _candidate_from_tool_msg(
    msg: Mapping[str, Any],
    *,
    index: int,
    block_index: int | None,
    clean: set[str],
    tc_idx: Mapping[str, tuple[str, dict[str, Any]]],
    estimator: Callable[[str], int],
    evict_ephemeral: bool,
    min_ephemeral_chars: int,
    evict_superseded_files: bool,
    latest_write: Mapping[str, int],
    latest_read: Mapping[str, int | Sequence[tuple[int, tuple[int, int]]]],
) -> EvictionCandidate | None:
    found = _file_body_of(msg, tool_call_index=tc_idx)
    if found is not None:
        path, body = found
        norm = normalize_path(path)
        cid = str(msg.get("tool_call_id") or "")
        _tname, args = tc_idx.get(cid, ("", {}))
        span = _read_line_span(args)
        superseded_write = max(
            (w_idx for wp, w_idx in latest_write.items() if _paths_collide(norm, wp)),
            default=-1,
        )
        superseded = superseded_write > index or _span_superseded_by_later(
            span, latest_read.get(norm, ()), index
        )
        if superseded:
            return EvictionCandidate(
                index=index,
                path=norm,
                tokens=estimator(body),
                clean=bool(evict_superseded_files),
                kind="file_superseded" if evict_superseded_files else "file",
                label=norm,
                block_index=block_index,
            )
        return EvictionCandidate(
            index=index,
            path=norm,
            tokens=estimator(body),
            clean=bool(clean) and norm in clean,
            kind="file",
            label=norm,
            block_index=block_index,
        )
    if evict_ephemeral:
        eph = _ephemeral_body_of(msg, tool_call_index=tc_idx, min_chars=min_ephemeral_chars)
        if eph is not None:
            kind, label, body = eph
            return EvictionCandidate(
                index=index,
                path=f"{kind}:{label}",
                tokens=estimator(body),
                clean=True,
                kind=kind,
                label=label,
                block_index=block_index,
            )
    return None


def _tool_input_preview(inp: Mapping[str, Any], raw_val: str) -> str:
    first_ln = next((ln.strip() for ln in raw_val.splitlines() if ln.strip()), "")
    fpath = next((inp[k] for k in _ALL_PATH_ARG_KEYS if isinstance(inp.get(k), str) and inp[k]), "")
    if isinstance(fpath, str) and fpath.strip():
        norm_p = normalize_path(fpath)
        return f"{norm_p}: {first_ln}" if first_ln else norm_p
    return first_ln


def _collect_tool_input_arg_candidates(
    out: list[EvictionCandidate],
    *,
    index: int,
    block_index: int,
    tool_name: str,
    args: Mapping[str, Any],
    estimator: Callable[[str], int],
    min_chars: int,
) -> None:
    for fk, fv in args.items():
        if (
            fk in _TOOL_INPUT_EVICT_FIELDS
            and isinstance(fv, str)
            and len(fv) >= min_chars
            and POINTER_MARKER not in fv
        ):
            out.append(
                EvictionCandidate(
                    index=index,
                    path=f"tool_input:{tool_name}.{fk}",
                    tokens=estimator(fv),
                    clean=True,
                    kind="tool_input",
                    label=_tool_input_preview(args, fv),
                    block_index=block_index,
                    field_name=fk,
                )
            )


def _find_tool_input_candidates(
    messages: Sequence[Mapping[str, Any]],
    *,
    estimator: Callable[[str], int],
    min_chars: int,
) -> list[EvictionCandidate]:
    """Locate bulky string fields inside assistant/model tool-call arguments."""
    out: list[EvictionCandidate] = []
    for i, msg in enumerate(messages):
        if _is_gemini_msg(msg):
            if msg.get("role") != "model":
                continue
            for pidx, part in enumerate(msg.get("parts") or ()):
                if (
                    not isinstance(part, Mapping)
                    or part.get("thought")
                    or "thoughtSignature" in part
                ):
                    continue
                fc = part.get("functionCall")
                if not isinstance(fc, Mapping):
                    continue
                tname = str(fc.get("name") or "tool")
                args = fc.get("args")
                if not isinstance(args, Mapping):
                    continue
                _collect_tool_input_arg_candidates(
                    out,
                    index=i,
                    block_index=pidx,
                    tool_name=tname,
                    args=args,
                    estimator=estimator,
                    min_chars=min_chars,
                )
            continue

        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for bidx, blk in enumerate(content):
                if not isinstance(blk, Mapping) or blk.get("type") != "tool_use":
                    continue
                tname = str(blk.get("name") or "tool")
                inp = blk.get("input")
                if not isinstance(inp, Mapping):
                    continue
                _collect_tool_input_arg_candidates(
                    out,
                    index=i,
                    block_index=bidx,
                    tool_name=tname,
                    args=inp,
                    estimator=estimator,
                    min_chars=min_chars,
                )
        tcalls = msg.get("tool_calls")
        if isinstance(tcalls, list):
            for tc_idx, tc in enumerate(tcalls):
                if not isinstance(tc, Mapping):
                    continue
                fn = tc.get("function")
                if not isinstance(fn, Mapping):
                    continue
                tname = str(fn.get("name") or "tool")
                args = _parse_raw_args(fn.get("arguments"))
                if not args:
                    continue
                _collect_tool_input_arg_candidates(
                    out,
                    index=i,
                    block_index=tc_idx,
                    tool_name=tname,
                    args=args,
                    estimator=estimator,
                    min_chars=min_chars,
                )
    return out


def find_file_bodies(
    messages: Sequence[Mapping[str, Any]],
    *,
    clean_paths: Iterable[str] | None = None,
    estimator: Callable[[str], int] = estimate_tokens,
    evict_ephemeral: bool = False,
    min_ephemeral_chars: int = 1024,
    evict_superseded_files: bool = False,
    evict_tool_inputs: bool = False,
    min_tool_input_chars: int = 384,
) -> list[EvictionCandidate]:
    """Locate evictable file bodies (and optionally stale ephemeral/superseded/tool-input payloads).

    ``clean_paths=None`` marks non-superseded file candidates as not clean (nothing
    evicted unless ``evict_ephemeral=True``, ``evict_superseded_files=True``, or
    ``evict_tool_inputs=True``).
    """
    clean = {normalize_path(p) for p in (clean_paths or ())}
    tc_idx = _build_tool_call_index(messages)
    _, gemini_pairs = _build_gemini_call_pairing(messages)
    latest_write = _latest_write_indices(messages, tc_idx, gemini_part_pairs=gemini_pairs)
    latest_read = _latest_read_indices(messages, tc_idx, gemini_part_pairs=gemini_pairs)
    out: list[EvictionCandidate] = []
    for i, msg in enumerate(messages):
        if _is_gemini_msg(msg):
            for pidx, part in enumerate(msg.get("parts") or ()):
                pair_id = gemini_pairs.get((i, pidx), "")
                synth = (
                    _synthetic_tool_msg_from_gemini_part(part, pair_id)
                    if isinstance(part, Mapping)
                    else None
                )
                if synth is None:
                    continue
                cand = _candidate_from_tool_msg(
                    synth,
                    index=i,
                    block_index=pidx,
                    clean=clean,
                    tc_idx=tc_idx,
                    estimator=estimator,
                    evict_ephemeral=evict_ephemeral,
                    min_ephemeral_chars=min_ephemeral_chars,
                    evict_superseded_files=evict_superseded_files,
                    latest_write=latest_write,
                    latest_read=latest_read,
                )
                if cand is not None:
                    out.append(cand)
            continue

        if msg.get("role") == "user" and isinstance(msg.get("content"), list):
            for bidx, blk in enumerate(msg["content"]):
                synth = _synthetic_tool_msg_from_block(blk) if isinstance(blk, Mapping) else None
                if synth is None:
                    continue
                cand = _candidate_from_tool_msg(
                    synth,
                    index=i,
                    block_index=bidx,
                    clean=clean,
                    tc_idx=tc_idx,
                    estimator=estimator,
                    evict_ephemeral=evict_ephemeral,
                    min_ephemeral_chars=min_ephemeral_chars,
                    evict_superseded_files=evict_superseded_files,
                    latest_write=latest_write,
                    latest_read=latest_read,
                )
                if cand is not None:
                    out.append(cand)
            continue
        cand = _candidate_from_tool_msg(
            msg,
            index=i,
            block_index=None,
            clean=clean,
            tc_idx=tc_idx,
            estimator=estimator,
            evict_ephemeral=evict_ephemeral,
            min_ephemeral_chars=min_ephemeral_chars,
            evict_superseded_files=evict_superseded_files,
            latest_write=latest_write,
            latest_read=latest_read,
        )
        if cand is not None:
            out.append(cand)
    if evict_tool_inputs:
        out.extend(
            _find_tool_input_candidates(
                messages,
                estimator=estimator,
                min_chars=min_tool_input_chars,
            )
        )
    return out


def resident_tokens(
    messages: Sequence[Mapping[str, Any]],
    *,
    estimator: Callable[[str], int] = estimate_tokens,
) -> int:
    """Estimate the tokens this request sends (working-set size)."""
    return sum(estimator(_message_text(m)) for m in messages)


def _estimate_pointer_tokens(cand: EvictionCandidate, estimator: Callable[[str], int]) -> int:
    """Estimate replacement pointer tokens for a candidate so savings are net."""
    if cand.kind == "file":
        ptr = pointer_for(cand.path, cand.tokens)
    elif cand.kind == "file_superseded":
        ptr = pointer_for_superseded_file(cand.path, cand.tokens)
    elif cand.kind == "tool_input":
        tool_field = cand.path.removeprefix("tool_input:")
        tname, _, fname = tool_field.partition(".")
        ptr = pointer_for_tool_input(
            tname or "tool", fname or cand.field_name, cand.label, cand.tokens
        )
    else:
        ptr = pointer_for_ephemeral(cand.kind, cand.label, cand.tokens)
    return estimator(ptr)


def plan_eviction(
    messages: Sequence[Mapping[str, Any]],
    *,
    target_tokens: int | None = None,
    trigger_tokens: int | None = None,
    clean_paths: Iterable[str] | None = None,
    cache_ratio: float = 0.36,
    min_batch_tokens: int = 30_000,
    protect_last: int = 2,
    expected_turns: int = 1,
    estimator: Callable[[str], int] = estimate_tokens,
    evict_ephemeral: bool = False,
    min_ephemeral_chars: int = 1024,
    evict_superseded_files: bool = False,
    evict_tool_inputs: bool = False,
    min_tool_input_chars: int = 384,
    cache_write_ratio: float = 1.0,
    prefix_breakpoint_index: int | None = None,
    cache_ratio_scope: str = "",
) -> EvictionPlan:
    """Decide which clean file (and optional stale ephemeral/superseded/tool-input) bodies to evict."""
    resident = resident_tokens(messages, estimator=estimator)
    if trigger_tokens is not None and resident < int(trigger_tokens):
        return EvictionPlan(
            resident_before=resident,
            allowed=False,
            reason=f"below trigger_tokens ({resident:,} < {int(trigger_tokens):,})",
        )
    candidates = find_file_bodies(
        messages,
        clean_paths=clean_paths,
        estimator=estimator,
        evict_ephemeral=evict_ephemeral,
        min_ephemeral_chars=min_ephemeral_chars,
        evict_superseded_files=evict_superseded_files,
        evict_tool_inputs=evict_tool_inputs,
        min_tool_input_chars=min_tool_input_chars,
    )
    eligible = [c for c in candidates if c.clean]
    if not eligible:
        return EvictionPlan(
            resident_before=resident,
            allowed=False,
            reason="no clean file bodies in the request",
            candidates=tuple(candidates),
        )

    limit = len(messages) - max(0, protect_last)
    eligible = [c for c in eligible if c.index < limit]
    if not eligible:
        return EvictionPlan(
            resident_before=resident,
            allowed=False,
            reason="all clean bodies sit inside the protected tail",
            candidates=tuple(candidates),
        )

    def _net_saved(c: EvictionCandidate) -> int:
        return max(0, c.tokens - _estimate_pointer_tokens(c, estimator))

    if prefix_breakpoint_index is not None and prefix_breakpoint_index >= 0:
        after_bp = [c for c in eligible if c.index > prefix_breakpoint_index]
        if sum(_net_saved(c) for c in after_bp) >= min_batch_tokens:
            eligible = after_bp

    # Oldest first: those bodies have been re-sent most and sit deepest in the
    # cached prefix, so removing them saves the most tokens per turn.
    eligible.sort(
        key=lambda c: (c.index, -1 if c.block_index is None else c.block_index, c.field_name)
    )

    if target_tokens is not None:
        need = max(0, resident - max(0, target_tokens))
        if need <= 0:
            return EvictionPlan(
                resident_before=resident,
                allowed=False,
                reason="already at or below target",
                candidates=tuple(candidates),
            )
    else:
        need = sum(_net_saved(c) for c in eligible)

    chosen: list[EvictionCandidate] = []
    saved = 0
    for cand in eligible:
        if saved >= need:
            break
        net = _net_saved(cand)
        if net <= 0:
            continue
        chosen.append(cand)
        saved += net
    if not chosen:
        return EvictionPlan(
            resident_before=resident,
            allowed=False,
            reason="no clean body yields net savings after pointer overhead",
            candidates=tuple(candidates),
        )

    # Determine how much prefix actually remains cached on this cut:
    # positional-KV providers cache up to first_cut; explicit cache_control
    # providers cache up to prefix_breakpoint_index (or 0 if invalidated before it).
    first_cut = chosen[0].index
    if prefix_breakpoint_index is None:
        cached_prefix_end = first_cut
    elif prefix_breakpoint_index >= 0 and first_cut > prefix_breakpoint_index:
        cached_prefix_end = prefix_breakpoint_index + 1
    else:
        cached_prefix_end = 0
    prefix_before = sum(estimator(_message_text(m)) for m in messages[:cached_prefix_end])
    tail = max(0, resident - prefix_before - saved)
    if saved < min_batch_tokens:
        return EvictionPlan(
            resident_before=resident,
            tail_tokens=tail,
            allowed=False,
            reason=(
                f"batch too small: {saved:,} tokens < min_batch_tokens "
                f"{min_batch_tokens:,} (one bust per cut must be worth it)"
            ),
            candidates=tuple(candidates),
        )

    r = max(0.0, float(cache_ratio))
    w = max(r, float(cache_write_ratio))
    if r > 0.0:
        payback = saved * r * max(1, int(expected_turns))
        bust = tail * (w - r)
        if payback < bust:
            scope_tag = f" ({cache_ratio_scope})" if cache_ratio_scope else ""
            return EvictionPlan(
                resident_before=resident,
                tail_tokens=tail,
                allowed=False,
                reason=(
                    f"cache-unprofitable: saves {saved:,} tok x r={r:.4g}{scope_tag} x "
                    f"{max(1, int(expected_turns))} turn(s) vs "
                    f"{tail:,} tail tok x ({w:.2f}-r); needs a bigger cut or more turns"
                ),
                cache_ratio=r,
                cache_ratio_scope=cache_ratio_scope,
                candidates=tuple(candidates),
            )

    return EvictionPlan(
        evict=tuple(dict.fromkeys(c.index for c in chosen)),
        saved_tokens=saved,
        tail_tokens=tail,
        resident_before=resident,
        allowed=True,
        reason=f"evict {len(chosen)} clean body/bodies ({saved:,} tokens)",
        cache_ratio=r,
        cache_ratio_scope=cache_ratio_scope,
        candidates=tuple(candidates),
        evict_blocks=tuple((c.index, c.block_index) for c in chosen),
        evict_targets=tuple((c.index, c.block_index, c.field_name) for c in chosen),
    )


_BLOB_FILENAME_RE = re.compile(r"^[0-9a-f]{16}\.txt$")
DEFAULT_EVICT_MAX_AGE_DAYS: float = 7.0
DEFAULT_EVICT_MAX_TOTAL_BYTES: int = 50 * 1024 * 1024
DEFAULT_EVICT_MAX_FILES: int = 2000


def make_private_dir(root: Path) -> None:
    """Create ``root`` (and parents) owner-only; leave an existing directory's mode alone."""
    if root.is_dir():
        return
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        # mkdir's mode is masked by the umask; 0o700 = owner-only (stricter than 0o644).
        os.chmod(root, 0o700)  # nosemgrep: insecure-file-permissions
    except OSError as exc:
        log.debug("working_set: could not restrict %s: %s", root, exc)


def write_private_text(dest: Path, body: str) -> None:
    """Write ``body`` to a new file readable by the owner only (0600).

    Archived tool output can hold secrets (``.env`` reads, environment dumps);
    with the default umask and a 0755 data dir it was readable by every local
    user. Written via a temp file + ``os.replace`` so a reader never sees a
    partial blob.
    """
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:
            f.write(body)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError as exc:
            log.debug("working_set: could not remove temp blob %s: %s", tmp, exc)
        raise


def _archive_evicted_text(evict_dir: Path | str | None, body: str) -> str | None:
    """Persist verbatim evicted text (owner-only) when ``evict_dir`` is configured."""
    if not evict_dir:
        return None
    root = Path(os.path.expanduser(str(evict_dir)))
    make_private_dir(root)
    digest = hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()[:16]
    dest = root / f"{digest}.txt"
    if dest.exists():
        try:
            os.utime(dest, None)
        except OSError as exc:
            log.debug("working_set: failed to refresh mtime for %s: %s", dest, exc)
    else:
        write_private_text(dest, body)
    return str(dest)


def prune_evicted_blobs(
    evict_dir: Path | str | None,
    *,
    max_age_days: float = DEFAULT_EVICT_MAX_AGE_DAYS,
    max_total_bytes: int = DEFAULT_EVICT_MAX_TOTAL_BYTES,
    max_files: int = DEFAULT_EVICT_MAX_FILES,
    now: float | None = None,
) -> dict[str, int]:
    """Prune expired or over-quota archived working-set blobs inside ``evict_dir``.

    Only non-symlink ``<16-hex>.txt`` files created by ``_archive_evicted_text``
    are eligible; unrelated files, symlinks, and subdirectories are untouched.
    """
    empty = {
        "removed_age": 0,
        "removed_quota": 0,
        "removed_bytes": 0,
        "kept_files": 0,
        "kept_bytes": 0,
    }
    if not evict_dir:
        return empty
    root = Path(os.path.expanduser(str(evict_dir)))
    if not root.is_dir():
        return empty

    ts = float(now) if now is not None else time.time()
    max_age_sec = float(max_age_days) * 86400.0 if max_age_days and float(max_age_days) > 0 else 0.0
    entries: list[tuple[float, str, Path, int]] = []
    try:
        it = list(root.iterdir())
    except OSError:
        return empty
    for entry in it:
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            if not _BLOB_FILENAME_RE.match(entry.name):
                continue
            st = entry.stat()
            entries.append((float(st.st_mtime), entry.name, entry, int(st.st_size)))
        except OSError:
            continue

    removed_age = 0
    removed_quota = 0
    removed_bytes = 0
    survivors: list[tuple[float, str, Path, int]] = []
    for mtime, name, path, size in entries:
        if max_age_sec > 0.0 and (ts - mtime) > max_age_sec:
            try:
                path.unlink()
                removed_age += 1
                removed_bytes += size
            except OSError as exc:
                log.debug("working_set: failed to unlink expired blob %s: %s", path, exc)
        else:
            survivors.append((mtime, name, path, size))

    survivors.sort(key=lambda item: (item[0], item[1]))
    kept_bytes = sum(item[3] for item in survivors)
    file_cap = int(max_files) if max_files and int(max_files) > 0 else 0
    byte_cap = int(max_total_bytes) if max_total_bytes and int(max_total_bytes) > 0 else 0
    idx = 0
    while idx < len(survivors):
        rem_files = len(survivors) - idx
        over_files = file_cap > 0 and rem_files > file_cap
        over_bytes = byte_cap > 0 and kept_bytes > byte_cap
        if not (over_files or over_bytes):
            break
        _, _, path, size = survivors[idx]
        try:
            path.unlink()
            removed_quota += 1
            removed_bytes += size
        except OSError as exc:
            log.debug("working_set: failed to unlink over-quota blob %s: %s", path, exc)
        kept_bytes = max(0, kept_bytes - size)
        idx += 1

    return {
        "removed_age": removed_age,
        "removed_quota": removed_quota,
        "removed_bytes": removed_bytes,
        "kept_files": len(survivors) - idx,
        "kept_bytes": kept_bytes,
    }


def _build_eviction_pointer(
    tool_msg: Mapping[str, Any],
    cand: EvictionCandidate | None,
    *,
    tc_idx: Mapping[str, tuple[str, dict[str, Any]]],
    estimator: Callable[[str], int],
    evict_dir: Path | str | None,
) -> tuple[str, int] | None:
    """Compute ``(pointer_text, saved_tokens)`` for an evictable file or ephemeral tool result."""
    found = _file_body_of(tool_msg, tool_call_index=tc_idx)
    if found is not None:
        path, body = found
        tokens = estimator(body)
        ptr = (
            pointer_for_superseded_file(path, tokens)
            if cand is not None and cand.kind == "file_superseded"
            else pointer_for(path, tokens)
        )
        return ptr, tokens
    eph = _ephemeral_body_of(tool_msg, tool_call_index=tc_idx, min_chars=0)
    if eph is not None:
        kind, label, body = eph
        tokens = estimator(body)
        saved_path = _archive_evicted_text(evict_dir, body)
        return pointer_for_ephemeral(kind, label, tokens, saved_path=saved_path), tokens
    return None


def apply_eviction(
    messages: Sequence[dict[str, Any]],
    plan: EvictionPlan,
    *,
    estimator: Callable[[str], int] = estimate_tokens,
    evict_dir: Path | str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return ``(new_messages, stats)`` with the planned bodies replaced.

    Pointer replacement (not deletion) keeps block pairing intact — important
    for providers that require ``tool_use``/``tool_result`` pairs to match.
    Idempotent: already-evicted bodies contain ``POINTER_MARKER`` and are skipped.
    """
    new_messages: list[dict[str, Any]] = copy.deepcopy(list(messages))
    tc_idx = _build_tool_call_index(new_messages)
    _, gemini_pairs = (
        _build_gemini_call_pairing(new_messages)
        if any(_is_gemini_msg(m) for m in new_messages)
        else ({}, {})
    )
    cand_by_pos = {(c.index, c.block_index, c.field_name): c for c in plan.candidates}
    evicted_map: dict[str, str] = {}
    evicted = 0
    saved = 0
    if plan.evict_targets:
        targets = plan.evict_targets
    elif plan.evict_blocks:
        targets = tuple((idx, bidx, "") for idx, bidx in plan.evict_blocks)
    else:
        targets = tuple((idx, None, "") for idx in plan.evict)

    for idx, bidx, fname in targets:
        if not (0 <= idx < len(new_messages)):
            continue
        msg = new_messages[idx]
        cand = cand_by_pos.get((idx, bidx, fname))
        if fname:
            if bidx is None or msg.get("role") not in ("assistant", "model"):
                continue
            if _is_gemini_msg(msg):
                parts = msg.get("parts")
                if (
                    msg.get("role") == "model"
                    and isinstance(parts, list)
                    and 0 <= bidx < len(parts)
                ):
                    part = parts[bidx]
                    if (
                        isinstance(part, dict)
                        and not part.get("thought")
                        and "thoughtSignature" not in part
                        and isinstance(part.get("functionCall"), dict)
                    ):
                        fc = part["functionCall"]
                        args = fc.get("args")
                        if isinstance(args, dict):
                            raw_val = args.get(fname)
                            if isinstance(raw_val, str) and POINTER_MARKER not in raw_val:
                                tname = str(fc.get("name") or "tool")
                                pair_id = gemini_pairs.get((idx, bidx), str(fc.get("id") or ""))
                                tokens = estimator(raw_val)
                                saved_path = _archive_evicted_text(evict_dir, raw_val)
                                preview = cand.label if cand is not None and cand.label else raw_val
                                ptr = pointer_for_tool_input(
                                    tname, fname, preview, tokens, saved_path=saved_path
                                )
                                args[fname] = ptr
                                evicted_map[
                                    eviction_key_for_tool_input(pair_id, fname, raw_val)
                                ] = ptr
                                evicted += 1
                                saved += tokens
                continue
            content = msg.get("content")
            if isinstance(content, list) and 0 <= bidx < len(content):
                blk = content[bidx]
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    inp = blk.get("input")
                    if isinstance(inp, dict):
                        raw_val = inp.get(fname)
                        if isinstance(raw_val, str) and POINTER_MARKER not in raw_val:
                            tname = str(blk.get("name") or "tool")
                            cid = str(blk.get("id") or "")
                            tokens = estimator(raw_val)
                            saved_path = _archive_evicted_text(evict_dir, raw_val)
                            preview = cand.label if cand is not None and cand.label else raw_val
                            ptr = pointer_for_tool_input(
                                tname, fname, preview, tokens, saved_path=saved_path
                            )
                            inp[fname] = ptr
                            evicted_map[eviction_key_for_tool_input(cid, fname, raw_val)] = ptr
                            evicted += 1
                            saved += max(0, tokens - estimator(ptr))
                            continue
            tcalls = msg.get("tool_calls")
            if isinstance(tcalls, list) and 0 <= bidx < len(tcalls):
                tc = tcalls[bidx]
                if isinstance(tc, dict):
                    fn = tc.get("function")
                    if isinstance(fn, dict):
                        raw_args = fn.get("arguments")
                        args = _parse_raw_args(raw_args)
                        raw_val = args.get(fname) if args else None
                        if isinstance(raw_val, str) and POINTER_MARKER not in raw_val:
                            tname = str(fn.get("name") or "tool")
                            cid = str(tc.get("id") or tc.get("call_id") or "")
                            tokens = estimator(raw_val)
                            saved_path = _archive_evicted_text(evict_dir, raw_val)
                            preview = cand.label if cand is not None and cand.label else raw_val
                            ptr = pointer_for_tool_input(
                                tname, fname, preview, tokens, saved_path=saved_path
                            )
                            args[fname] = ptr
                            fn["arguments"] = (
                                json.dumps(args, ensure_ascii=False)
                                if isinstance(raw_args, str)
                                else args
                            )
                            evicted_map[eviction_key_for_tool_input(cid, fname, raw_val)] = ptr
                            evicted += 1
                            saved += max(0, tokens - estimator(ptr))
            continue

        if bidx is not None:
            if _is_gemini_msg(msg):
                parts = msg.get("parts")
                if not isinstance(parts, list) or not (0 <= bidx < len(parts)):
                    continue
                part = parts[bidx]
                if not isinstance(part, dict):
                    continue
                pair_id = gemini_pairs.get((idx, bidx), "")
                synth = _synthetic_tool_msg_from_gemini_part(part, pair_id)
                if synth is None:
                    continue
                fr = part.get("functionResponse")
                if not isinstance(fr, dict) or not isinstance(fr.get("response"), dict):
                    continue
                sticky_key = eviction_key_for_gemini_part(part, pair_id)
                built = _build_eviction_pointer(
                    synth, cand, tc_idx=tc_idx, estimator=estimator, evict_dir=evict_dir
                )
                if built is not None:
                    ptr, tokens = built
                    fr["response"] = _replace_gemini_response_body(fr["response"], ptr)
                    evicted_map[sticky_key] = ptr
                    evicted += 1
                    saved += tokens
                continue

            content = msg.get("content")
            if not isinstance(content, list) or not (0 <= bidx < len(content)):
                continue
            blk = content[bidx]
            if not isinstance(blk, dict):
                continue
            synth = _synthetic_tool_msg_from_block(blk)
            if synth is None:
                continue
            sticky_key = eviction_key_for_block(blk)
            found = _file_body_of(synth, tool_call_index=tc_idx)
            if found is not None:
                path, body = found
                tokens = estimator(body)
                saved_path = _archive_evicted_text(evict_dir, body)
                ptr = (
                    pointer_for_superseded_file(path, tokens, saved_path=saved_path)
                    if cand is not None and cand.kind == "file_superseded"
                    else pointer_for(path, tokens, saved_path=saved_path)
                )
                blk["content"] = ptr
                evicted_map[sticky_key] = ptr
                evicted += 1
                saved += max(0, tokens - estimator(ptr))
                continue
            eph = _ephemeral_body_of(synth, tool_call_index=tc_idx, min_chars=0)
            if eph is not None:
                kind, label, body = eph
                tokens = estimator(body)
                saved_path = _archive_evicted_text(evict_dir, body)
                ptr = pointer_for_ephemeral(kind, label, tokens, saved_path=saved_path)
                blk["content"] = ptr
                evicted_map[sticky_key] = ptr
                evicted += 1
                saved += max(0, tokens - estimator(ptr))
            continue

        sticky_key = eviction_key_for(msg)
        found = _file_body_of(msg, tool_call_index=tc_idx)
        if found is not None:
            path, body = found
            tokens = estimator(body)
            saved_path = _archive_evicted_text(evict_dir, body)
            ptr = (
                pointer_for_superseded_file(path, tokens, saved_path=saved_path)
                if cand is not None and cand.kind == "file_superseded"
                else pointer_for(path, tokens, saved_path=saved_path)
            )
            msg["content"] = ptr
            evicted_map[sticky_key] = ptr
            evicted += 1
            saved += max(0, tokens - estimator(ptr))
            continue
        eph = _ephemeral_body_of(msg, tool_call_index=tc_idx, min_chars=0)
        if eph is not None:
            kind, label, body = eph
            tokens = estimator(body)
            saved_path = _archive_evicted_text(evict_dir, body)
            ptr = pointer_for_ephemeral(kind, label, tokens, saved_path=saved_path)
            msg["content"] = ptr
            evicted_map[sticky_key] = ptr
            evicted += 1
            saved += max(0, tokens - estimator(ptr))
    before = plan.resident_before
    after = resident_tokens(new_messages, estimator=estimator)
    stats_out: dict[str, Any] = {
        "evicted_messages": evicted,
        "saved_tokens": saved,
        "resident_before": before,
        "resident_after": after,
        "tail_tokens": plan.tail_tokens,
        "reason": plan.reason,
        "cache_ratio": plan.cache_ratio,
        # saved*r / tail; >= (1-r) means the cut paid for its prefix bust.
        "payback_ratio": (
            round((saved * plan.cache_ratio) / plan.tail_tokens, 4) if plan.tail_tokens else None
        ),
        "evicted_map": evicted_map,
    }
    if plan.cache_ratio_scope:
        stats_out["cache_ratio_scope"] = plan.cache_ratio_scope
    return new_messages, stats_out
