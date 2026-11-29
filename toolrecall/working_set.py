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
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

__all__ = [
    "POINTER_MARKER",
    "EvictionCandidate",
    "EvictionPlan",
    "apply_eviction",
    "apply_sticky_evictions",
    "estimate_tokens",
    "eviction_key_for",
    "find_file_bodies",
    "normalize_path",
    "plan_eviction",
    "pointer_for",
    "pointer_for_ephemeral",
    "pointer_for_superseded_file",
    "resident_tokens",
    "transcript_clean_paths",
]

# Prefix of every pointer string; also the idempotency marker.
POINTER_MARKER = "[toolrecall working-set]"

_DEFAULT_CONTENT_KEYS = ("content", "text")
# ``name`` covers tool payloads that identify their body by name rather than path —
# a ``skill_view`` result is the common case. Callers gate eviction on the clean
# set anyway, so a name collision cannot evict something they did not vouch for.
_DEFAULT_PATH_KEYS = ("path", "file_path", "filename", "name")
_FILE_READ_TOOLS = frozenset({"read_file", "Read", "cached_read", "read", "view_file"})
_EDIT_RESULT_TOOLS = frozenset({"patch", "write_file", "edit_file", "Write", "Edit", "MultiEdit"})
_WEB_TOOLS = frozenset({"web_search", "web_extract", "WebSearch", "WebFetch", "fetch_url"})
_EPHEMERAL_TOOLS = frozenset(
    {
        "terminal",
        "Bash",
        "shell",
        "search_files",
        "grep",
        "Grep",
        "execute_code",
        "process_manage",
        *_WEB_TOOLS,
        *_EDIT_RESULT_TOOLS,
    }
)
_EPHEMERAL_BODY_KEYS = ("output", "stdout", "diff", "result", "content", "text")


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


def pointer_for(path: str, tokens: int) -> str:
    """The replacement text for an evicted body.

    Shape matters: it must tell the model (a) that content existed, (b) which
    file, (c) how to get it back — without tempting it to guess the contents.
    """
    return (
        f"{POINTER_MARKER} File body evicted to keep the working set small "
        f"({normalize_path(path)}, ~{tokens} tokens). The content is unchanged "
        f"and available from the ToolRecall cache — read {normalize_path(path)} "
        f"again to page it back in."
    )


def pointer_for_superseded_file(path: str, tokens: int) -> str:
    """Replacement pointer for a file snapshot superseded by an edit or newer read."""
    norm = normalize_path(path)
    return (
        f"{POINTER_MARKER} Superseded file snapshot evicted ({norm}, ~{tokens} tokens). "
        f"This file was later modified or re-read — call read_file on {norm} "
        f"to view its current contents."
    )


def pointer_for_ephemeral(kind: str, label: str, tokens: int, saved_path: str | None = None) -> str:
    """Compact pointer replacing a stale ``terminal``, ``search``, ``web``, or ``edit`` tool output."""
    desc = label.replace("\n", " ").strip()[:80] or kind
    loc = (
        f" Full verbatim output archived at {saved_path} — use read_file on that path if needed."
        if saved_path
        else ""
    )
    return (
        f"{POINTER_MARKER} Stale {kind} output evicted to keep the working set small "
        f"({desc!r}, ~{tokens} tokens).{loc}"
    )


@dataclass(frozen=True)
class EvictionCandidate:
    """One message that holds a file or ephemeral body eligible for eviction."""

    index: int
    path: str
    tokens: int
    clean: bool
    kind: str = "file"
    label: str = ""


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
    candidates: tuple[EvictionCandidate, ...] = field(default=())

    @property
    def evicted_count(self) -> int:
        return len(self.evict)


def _message_text(msg: Mapping[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        base_text = content
    elif isinstance(content, list):
        # Anthropic-style content blocks: concatenate text parts.
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if isinstance(block.get("text"), str):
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
    """Map ``tool_call_id`` -> ``(tool_name, args_dict)`` from assistant tool invocations."""
    index: dict[str, tuple[str, dict[str, Any]]] = {}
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
            args: dict[str, Any] = {}
            if isinstance(raw_args, Mapping):
                args = dict(raw_args)
            elif isinstance(raw_args, str) and raw_args.strip().startswith("{"):
                try:
                    parsed = json.loads(raw_args)
                    if isinstance(parsed, dict):
                        args = parsed
                except (ValueError, TypeError):
                    pass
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
    is_search = eff_tool in ("search_files", "grep", "Grep") or (
        isinstance(payload, dict) and "matches" in payload
    )
    kind = "web" if is_web else ("edit" if is_edit else ("search" if is_search else "terminal"))
    if is_edit:
        raw_path = args.get("path") or args.get("file_path") or args.get("filename") or eff_tool
        status_tag = ""
        if isinstance(payload, dict) and isinstance(payload.get("success"), bool):
            status_tag = " [ok]" if payload["success"] else " [failed]"
        label = f"{str(raw_path).replace(chr(10), ' ').strip()[:70]}{status_tag}"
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
        or args.get("pattern")
        or args.get("url")
        or urls_label
        or args.get("query")
        or args.get("code")
        or eff_tool
        or kind
    )
    label = str(raw_label).replace("\n", " ").strip()[:80]
    return kind, label, body


def _call_target_path(args: Mapping[str, Any]) -> str:
    for k in ("path", "file_path", "filename"):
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
        except (ValueError, TypeError):
            pass
    return {}


def _latest_write_indices(
    messages: Sequence[Mapping[str, Any]],
    tool_call_index: Mapping[str, tuple[str, dict[str, Any]]],
) -> dict[str, int]:
    """Map normalized path -> highest message index modifying that file."""
    latest: dict[str, int] = {}
    for i, msg in enumerate(messages):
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
    return latest


def _latest_read_indices(
    messages: Sequence[Mapping[str, Any]],
    tool_call_index: Mapping[str, tuple[str, dict[str, Any]]],
) -> dict[str, int]:
    """Map normalized path -> highest message index holding a live file body."""
    latest: dict[str, int] = {}
    for i, msg in enumerate(messages):
        found = _file_body_of(msg, tool_call_index=tool_call_index)
        if found is not None:
            latest[normalize_path(found[0])] = i
    return latest


def transcript_clean_paths(messages: Sequence[Mapping[str, Any]]) -> set[str]:
    """Return normalized file paths read in ``messages`` with no write/edit in ``messages``."""
    tc_idx = _build_tool_call_index(messages)
    written = set(_latest_write_indices(messages, tc_idx).keys())
    read_paths = set(_latest_read_indices(messages, tc_idx).keys())
    return read_paths - written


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
    for i, msg in enumerate(out):
        content = msg.get("content")
        if isinstance(content, str) and POINTER_MARKER in content:
            continue
        key = eviction_key_for(msg)
        ptr = sticky_map.get(key)
        if ptr:
            m_copy = dict(msg)
            m_copy["content"] = ptr
            out[i] = m_copy
            replayed += 1
    return out, replayed


def find_file_bodies(
    messages: Sequence[Mapping[str, Any]],
    *,
    clean_paths: Iterable[str] | None = None,
    estimator: Callable[[str], int] = estimate_tokens,
    evict_ephemeral: bool = False,
    min_ephemeral_chars: int = 1024,
    evict_superseded_files: bool = False,
) -> list[EvictionCandidate]:
    """Locate evictable file bodies (and optionally stale ephemeral/superseded outputs).

    ``clean_paths=None`` marks non-superseded file candidates as not clean (nothing
    evicted unless ``evict_ephemeral=True`` or ``evict_superseded_files=True``).
    """
    clean = {normalize_path(p) for p in (clean_paths or ())}
    tc_idx = _build_tool_call_index(messages)
    latest_write = _latest_write_indices(messages, tc_idx) if evict_superseded_files else {}
    latest_read = _latest_read_indices(messages, tc_idx) if evict_superseded_files else {}
    out: list[EvictionCandidate] = []
    for i, msg in enumerate(messages):
        found = _file_body_of(msg, tool_call_index=tc_idx)
        if found is not None:
            path, body = found
            norm = normalize_path(path)
            is_superseded = evict_superseded_files and (
                latest_write.get(norm, -1) > i or latest_read.get(norm, -1) > i
            )
            out.append(
                EvictionCandidate(
                    index=i,
                    path=norm,
                    tokens=estimator(body),
                    clean=True if is_superseded else (bool(clean) and norm in clean),
                    kind="file_superseded" if is_superseded else "file",
                    label=norm,
                )
            )
            continue
        if evict_ephemeral:
            eph = _ephemeral_body_of(msg, tool_call_index=tc_idx, min_chars=min_ephemeral_chars)
            if eph is not None:
                kind, label, body = eph
                out.append(
                    EvictionCandidate(
                        index=i,
                        path=f"{kind}:{label}",
                        tokens=estimator(body),
                        clean=True,
                        kind=kind,
                        label=label,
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
) -> EvictionPlan:
    """Decide which clean file (and optional stale ephemeral/superseded) bodies to evict."""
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

    # Oldest first: those bodies have been re-sent most and sit deepest in the
    # cached prefix, so removing them saves the most tokens per turn.
    eligible.sort(key=lambda c: c.index)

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
        need = sum(c.tokens for c in eligible)

    chosen: list[EvictionCandidate] = []
    saved = 0
    for cand in eligible:
        if saved >= need:
            break
        chosen.append(cand)
        saved += cand.tokens

    # Only content AFTER the first evicted message is invalidated: the prefix
    # before it stays cached. Charging the whole request would refuse profitable
    # late cuts (prefix caching is positional).
    first_cut = chosen[0].index
    prefix_before = sum(estimator(_message_text(m)) for m in messages[:first_cut])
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
    if r > 0.0:
        payback = saved * r * max(1, int(expected_turns))
        bust = tail * (1.0 - r)
        if payback < bust:
            return EvictionPlan(
                resident_before=resident,
                tail_tokens=tail,
                allowed=False,
                reason=(
                    f"cache-unprofitable: saves {saved:,} tok x r={r:.2f} x "
                    f"{max(1, int(expected_turns))} turn(s) vs "
                    f"{tail:,} tail tok x (1-r); needs a bigger cut or more turns"
                ),
                candidates=tuple(candidates),
            )

    return EvictionPlan(
        evict=tuple(c.index for c in chosen),
        saved_tokens=saved,
        tail_tokens=tail,
        resident_before=resident,
        allowed=True,
        reason=f"evict {len(chosen)} clean body/bodies ({saved:,} tokens)",
        cache_ratio=r,
        candidates=tuple(candidates),
    )


def _archive_evicted_text(evict_dir: Path | str | None, body: str) -> str | None:
    """Persist verbatim evicted text when ``evict_dir`` is configured."""
    if not evict_dir:
        return None
    root = Path(os.path.expanduser(str(evict_dir)))
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()[:16]
    dest = root / f"{digest}.txt"
    if not dest.exists():
        dest.write_text(body, encoding="utf-8")
    return str(dest)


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
    cand_by_idx = {c.index: c for c in plan.candidates}
    evicted_map: dict[str, str] = {}
    evicted = 0
    saved = 0
    for idx in plan.evict:
        if not (0 <= idx < len(new_messages)):
            continue
        msg = new_messages[idx]
        sticky_key = eviction_key_for(msg)
        found = _file_body_of(msg, tool_call_index=tc_idx)
        if found is not None:
            path, body = found
            tokens = estimator(body)
            cand = cand_by_idx.get(idx)
            ptr = (
                pointer_for_superseded_file(path, tokens)
                if cand is not None and cand.kind == "file_superseded"
                else pointer_for(path, tokens)
            )
            msg["content"] = ptr
            evicted_map[sticky_key] = ptr
            evicted += 1
            saved += tokens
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
            saved += tokens
    before = plan.resident_before
    after = resident_tokens(new_messages, estimator=estimator)
    return new_messages, {
        "evicted_messages": evicted,
        "saved_tokens": saved,
        "resident_before": before,
        "resident_after": after,
        "tail_tokens": plan.tail_tokens,
        "reason": plan.reason,
        # saved*r / tail; >= (1-r) means the cut paid for its prefix bust.
        "payback_ratio": (
            round((saved * plan.cache_ratio) / plan.tail_tokens, 4) if plan.tail_tokens else None
        ),
        "evicted_map": evicted_map,
    }
