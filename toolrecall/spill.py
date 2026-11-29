"""Spill-at-write-time output blobs — shrink oversized tool outputs before context entry.

Unlike retroactive context eviction, spilling at write time keeps the session
transcript append-only so provider prefix caching stays intact, while persisting
the verbatim body in ``recall_cache`` for lossless ``recall_get`` paging.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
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


def _write_spill_file(
    file_dir: Path | str | None,
    *,
    tool_name: str,
    node_id: str,
    content: str,
) -> Path | None:
    """Persist verbatim spilled body to a readable file when ``file_dir`` is configured."""
    if not file_dir:
        return None
    from toolrecall.working_set import make_private_dir, write_private_text

    base = Path(file_dir).expanduser()
    make_private_dir(base)
    safe_tool = "".join(c if (c.isalnum() or c in "-_") else "_" for c in (tool_name or "tool"))
    out_file = base / f"{safe_tool}_{node_id}.txt"
    if not out_file.exists():
        write_private_text(out_file, content)
    return out_file


def build_preview(
    content: str,
    *,
    node_id: str,
    tool_name: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    saved_path: Path | None = None,
) -> str:
    """Build a bounded head+tail preview with a lossless ``recall_get`` or ``read_file`` pointer."""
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
        if saved_path is not None:
            probe_hint = (
                f"... [omitted ~{total_bytes:,} bytes — full output saved to {saved_path}; "
                f'use read_file(path="{saved_path}", offset=1, limit={total_lines})] ...'
            )
        else:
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
        suggest_limit = min(200, max(1, omit_end - omit_start + 1))
        suggest_end = min(total_lines, omit_start + 199)
        if saved_path is not None:
            middle = (
                f"... [omitted ~{omitted_bytes:,} bytes (lines {omit_start}-{omit_end}) — "
                f'full output saved to {saved_path}; use read_file(path="{saved_path}", '
                f"offset={omit_start}, limit={suggest_limit})] ..."
            )
        else:
            middle = (
                f"... [omitted ~{omitted_bytes:,} bytes (lines {omit_start}-{omit_end}) — "
                f'call recall_get(node_id="{node_id}", start_line={omit_start}, '
                f'end_line={suggest_end}) or recall_get(node_id="{node_id}", query="...")] ...'
            )
        parts = [header, "\n".join(head_lines), middle, "\n".join(tail_lines)]
        return "\n\n".join(p for p in parts if p)

    if saved_path is not None:
        middle = (
            f"... [omitted middle — full output saved to {saved_path}; "
            f'use read_file(path="{saved_path}", offset=1, limit=200)] ...'
        )
    else:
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


def _build_compact_preview(
    content: str,
    *,
    node_id: str,
    tool_name: str,
    max_bytes: int,
    command: str = "",
    file_path: str = "",
    saved_path: Path | None = None,
) -> str | None:
    """Build a bounded progressive-disclosure preview using ``toolrecall.compact``."""
    from toolrecall import compact as _compact

    total_bytes = _utf8_bytes(content)
    lines = content.splitlines()
    total_lines = len(lines)
    budget = max(512, int(max_bytes))

    header = (
        f"{SPILL_MARKER} {tool_name} compacted+spilled "
        f"({total_bytes:,} bytes, {total_lines:,} lines, node_id={node_id})"
    )
    if saved_path is not None:
        footer = (
            f'Full output saved to {saved_path} — use read_file(path="{saved_path}", '
            f"offset=1, limit={min(total_lines, 200)}) to inspect specific lines"
        )
    else:
        footer = (
            f'[recall_get pointer: call recall_get(node_id="{node_id}", '
            f"start_line=1, end_line={min(total_lines, 200)}) or "
            f'recall_get(node_id="{node_id}", query="...") for verbatim body]'
        )
    body_budget = budget - _utf8_bytes(header) - _utf8_bytes(footer) - 8
    if body_budget < 400:
        return None

    body = ""
    if tool_name in ("read_file", "mcp__toolrecall__read_file"):
        outline = _compact.build_file_outline(
            file_path or "file.txt",
            lines,
            budget=min(body_budget, 3200),
        )
        if outline:
            body = outline
    else:
        threshold_arg = min(budget, max(1, len(content) - 1))
        compacted_text, _, _ = _compact.compact_output(
            command or tool_name,
            content,
            threshold=threshold_arg,
            target_chars=min(2400, body_budget),
            out_dir=None,
        )
        if len(compacted_text) < len(content):
            body = compacted_text.rstrip()

    if not body:
        return None

    candidate = f"{header}\n\n{body}\n\n{footer}"
    cand_bytes = _utf8_bytes(candidate)
    if cand_bytes > budget or cand_bytes >= total_bytes:
        return None
    return candidate


def spill_payload(
    content: str,
    *,
    tool_name: str = "terminal",
    max_bytes: int = DEFAULT_MAX_BYTES,
    ttl: float = DEFAULT_TTL,
    allowed_tools: frozenset[str] | None = None,
    exclude_tools: frozenset[str] = frozenset(),
    store_fn: Callable[..., str] | None = None,
    compact_mode: bool = False,
    command: str = "",
    file_path: str = "",
    file_dir: Path | str | None = None,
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
    if file_dir and file_path:
        real_dir = os.path.realpath(os.path.expanduser(str(file_dir)))
        real_fp = os.path.realpath(os.path.expanduser(str(file_path)))
        if real_fp == real_dir or real_fp.startswith(real_dir + os.sep):
            return {"spilled": False, "reason": "spill_file_read"}

    original_bytes = _utf8_bytes(content)
    limit = max(512, int(max_bytes))
    if original_bytes <= limit:
        return {"spilled": False, "reason": "below_threshold"}

    persist = store_fn or recall.store
    content_type = _TOOL_CONTENT_TYPES.get(tool_name, "other")

    def _render_preview(raw_text: str, nid_val: str) -> tuple[str, Path | None]:
        saved_p = _write_spill_file(
            file_dir, tool_name=tool_name, node_id=nid_val, content=raw_text
        )
        if compact_mode:
            compacted = _build_compact_preview(
                raw_text,
                node_id=nid_val,
                tool_name=tool_name,
                max_bytes=limit,
                command=command,
                file_path=file_path,
                saved_path=saved_p,
            )
            if compacted is not None:
                return compacted, saved_p
        return (
            build_preview(
                raw_text,
                node_id=nid_val,
                tool_name=tool_name,
                max_bytes=limit,
                saved_path=saved_p,
            ),
            saved_p,
        )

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
        preview_field, saved_p = _render_preview(field_text, nid)
        obj[field_key] = preview_field
        obj["toolrecall_spill_node_id"] = nid
        if saved_p is not None:
            obj["toolrecall_spill_path"] = str(saved_p)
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
        preview_out, saved_p = _render_preview(content, nid)

    preview_bytes = _utf8_bytes(preview_out)
    if preview_bytes >= original_bytes:
        return {"spilled": False, "reason": "preview_not_smaller"}

    saved_tokens = max(0, _estimate_tokens(content) - _estimate_tokens(preview_out))
    out_dict: dict[str, Any] = {
        "spilled": True,
        "node_id": nid,
        "preview": preview_out,
        "tool_name": tool_name,
        "original_bytes": original_bytes,
        "preview_bytes": preview_bytes,
        "saved_tokens": saved_tokens,
    }
    if saved_p is not None:
        out_dict["file_path"] = str(saved_p)
    return out_dict
