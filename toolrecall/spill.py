"""Spill-at-write-time output blobs — shrink oversized tool outputs before context entry.

Unlike retroactive context eviction, spilling at write time keeps the session
transcript append-only so provider prefix caching stays intact, while persisting
the verbatim body in ``recall_cache`` for lossless ``recall_get`` paging.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from toolrecall import recall
from toolrecall.cache import _estimate_tokens

SPILL_MARKER = "[toolrecall spill]"
DEFAULT_MAX_BYTES = 4096
DEFAULT_TTL = 86400.0
DEFAULT_SPILL_TOOLS: frozenset[str] = frozenset(
    {
        "terminal",
        "session_search",
        "search_files",
        "execute_code",
        "web_search",
        "web_extract",
        "browser_exec",
        "skill_view",
        "read_file",
    }
)
NEVER_SPILL_TOOLS: frozenset[str] = frozenset(
    {
        "write_file",
        "patch",
        "edit_file",
        "recall_get",
        "recall_store",
        "mcp__toolrecall__recall_get",
        "mcp__toolrecall__recall_store",
        "mcp__toolrecall__write_file",
        "mcp__toolrecall__patch",
    }
)
_JSON_BODY_KEYS: tuple[str, ...] = ("output", "stdout", "content", "text", "result")

_TOOL_CONTENT_TYPES: dict[str, str] = {
    "terminal": "terminal",
    "read_file": "file",
    "mcp__toolrecall__read_file": "file",
    "execute_code": "code",
    "browser_exec": "browser",
    "web_search": "web",
    "web_extract": "web",
}


def _utf8_bytes(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8_prefix(text: str, budget_bytes: int) -> str:
    if budget_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= budget_bytes:
        return text
    return raw[:budget_bytes].decode("utf-8", errors="ignore")


def _truncate_utf8_suffix(text: str, budget_bytes: int) -> str:
    if budget_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= budget_bytes:
        return text
    return raw[-budget_bytes:].decode("utf-8", errors="ignore")


def build_preview(
    content: str,
    *,
    node_id: str,
    tool_name: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> str:
    """Build a bounded head+tail preview with a lossless ``recall_get`` pointer."""
    total_bytes = _utf8_bytes(content)
    lines = content.splitlines()
    total_lines = len(lines)
    budget = max(512, int(max_bytes))

    header = (
        f"{SPILL_MARKER} {tool_name} output spilled "
        f"({total_bytes:,} bytes, {total_lines:,} lines, node_id={node_id})"
    )

    if total_lines > 1:
        # Reserve ~45% head, ~45% tail after header + omission marker.
        probe_hint = (
            f"... [omitted ~{total_bytes:,} bytes — call "
            f'recall_get(node_id="{node_id}", start_line=1, end_line={total_lines}) '
            f'or recall_get(node_id="{node_id}", query="...")] ...'
        )
        overhead = _utf8_bytes(header) + _utf8_bytes(probe_hint) + 8
        avail = max(0, budget - overhead)
        head_budget = min(int(budget * 0.45), avail // 2)
        tail_budget = min(int(budget * 0.45), avail - head_budget)

        head_lines: list[str] = []
        head_used = 0
        for line in lines:
            cost = _utf8_bytes(line) + (1 if head_lines else 0)
            if head_used + cost > head_budget:
                break
            head_lines.append(line)
            head_used += cost
        if not head_lines and lines:
            head_lines.append(_truncate_utf8_prefix(lines[0], head_budget))
            head_count = 1
        else:
            head_count = len(head_lines)

        tail_lines: list[str] = []
        tail_used = 0
        for line in reversed(lines[head_count:]):
            cost = _utf8_bytes(line) + (1 if tail_lines else 0)
            if tail_used + cost > tail_budget:
                break
            tail_lines.append(line)
            tail_used += cost
        tail_lines.reverse()
        if not tail_lines and head_count < total_lines:
            tail_lines.append(_truncate_utf8_suffix(lines[-1], tail_budget))

        omit_start = min(total_lines, head_count + 1)
        omit_end = max(omit_start, total_lines - len(tail_lines))
        omitted_bytes = max(0, total_bytes - head_used - tail_used)
        suggest_end = min(total_lines, omit_start + 199)
        middle = (
            f"... [omitted ~{omitted_bytes:,} bytes (lines {omit_start}-{omit_end}) — "
            f'call recall_get(node_id="{node_id}", start_line={omit_start}, '
            f'end_line={suggest_end}) or recall_get(node_id="{node_id}", query="...")] ...'
        )
        parts = [header, "\n".join(head_lines), middle, "\n".join(tail_lines)]
        return "\n\n".join(p for p in parts if p)

    middle = (
        f'... [omitted middle — call recall_get(node_id="{node_id}", '
        f'start_line=1, end_line=1) or recall_get(node_id="{node_id}", query="...")] ...'
    )
    overhead = _utf8_bytes(header) + _utf8_bytes(middle) + 8
    avail = max(0, budget - overhead)
    head_budget = min(int(budget * 0.45), avail // 2)
    tail_budget = min(int(budget * 0.45), avail - head_budget)
    head_txt = _truncate_utf8_prefix(content, head_budget)
    tail_txt = _truncate_utf8_suffix(content, tail_budget)
    parts = [header, head_txt, middle, tail_txt]
    return "\n\n".join(p for p in parts if p)


def _find_bulky_json_field(content: str, max_bytes: int) -> tuple[dict[str, Any], str, str] | None:
    """Return ``(parsed_dict, key, body_text)`` for the largest oversized JSON body field."""
    if not content.lstrip().startswith("{"):
        return None
    try:
        obj = json.loads(content)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None

    best_key = ""
    best_text = ""
    best_bytes = 0
    for key in _JSON_BODY_KEYS:
        val = obj.get(key)
        if isinstance(val, str):
            b = _utf8_bytes(val)
            if b > max_bytes and b > best_bytes:
                best_key = key
                best_text = val
                best_bytes = b
    if not best_key:
        return None
    return obj, best_key, best_text


def spill_payload(
    content: str,
    *,
    tool_name: str = "terminal",
    max_bytes: int = DEFAULT_MAX_BYTES,
    ttl: float = DEFAULT_TTL,
    allowed_tools: frozenset[str] | None = None,
    exclude_tools: frozenset[str] = frozenset(),
    store_fn: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Persist an oversized tool output in ``recall_cache`` and return a bounded preview."""
    if not isinstance(content, str) or not content:
        return {"spilled": False, "reason": "empty_or_non_string"}
    if SPILL_MARKER in content:
        return {"spilled": False, "reason": "already_spilled"}
    if tool_name in NEVER_SPILL_TOOLS or tool_name in exclude_tools:
        return {"spilled": False, "reason": "excluded_tool"}
    if allowed_tools is not None and tool_name not in allowed_tools:
        return {"spilled": False, "reason": "tool_not_allowed"}

    original_bytes = _utf8_bytes(content)
    limit = max(512, int(max_bytes))
    if original_bytes <= limit:
        return {"spilled": False, "reason": "below_threshold"}

    persist = store_fn or recall.store
    content_type = _TOOL_CONTENT_TYPES.get(tool_name, "other")

    json_match = _find_bulky_json_field(content, limit)
    if json_match is not None:
        obj, field_key, field_text = json_match
        digest = hashlib.sha256(field_text.encode("utf-8")).hexdigest()
        fp = f"spill:{tool_name}:{digest}"
        nid = persist(
            fingerprint=fp,
            content=field_text,
            content_type=content_type,
            reproducible=False,
            summary=f"{tool_name}.{field_key} ({_utf8_bytes(field_text):,} bytes)",
            ttl=ttl,
        )
        obj[field_key] = build_preview(
            field_text, node_id=nid, tool_name=tool_name, max_bytes=limit
        )
        obj["toolrecall_spill_node_id"] = nid
        preview_out = json.dumps(obj, ensure_ascii=False)
    else:
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        fp = f"spill:{tool_name}:{digest}"
        nid = persist(
            fingerprint=fp,
            content=content,
            content_type=content_type,
            reproducible=False,
            summary=f"{tool_name} ({original_bytes:,} bytes)",
            ttl=ttl,
        )
        preview_out = build_preview(content, node_id=nid, tool_name=tool_name, max_bytes=limit)

    preview_bytes = _utf8_bytes(preview_out)
    if preview_bytes >= original_bytes:
        return {"spilled": False, "reason": "preview_not_smaller"}

    saved_tokens = max(0, _estimate_tokens(content) - _estimate_tokens(preview_out))
    return {
        "spilled": True,
        "node_id": nid,
        "preview": preview_out,
        "tool_name": tool_name,
        "original_bytes": original_bytes,
        "preview_bytes": preview_bytes,
        "saved_tokens": saved_tokens,
    }
