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
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

__all__ = [
    "POINTER_MARKER",
    "EvictionCandidate",
    "EvictionPlan",
    "apply_eviction",
    "estimate_tokens",
    "find_file_bodies",
    "normalize_path",
    "plan_eviction",
    "pointer_for",
    "resident_tokens",
]

# Prefix of every pointer string; also the idempotency marker.
POINTER_MARKER = "[toolrecall working-set]"

_DEFAULT_CONTENT_KEYS = ("content", "text")
# ``name`` covers tool payloads that identify their body by name rather than path —
# a ``skill_view`` result is the common case. Callers gate eviction on the clean
# set anyway, so a name collision cannot evict something they did not vouch for.
_DEFAULT_PATH_KEYS = ("path", "file_path", "filename", "name")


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


@dataclass(frozen=True)
class EvictionCandidate:
    """One message that holds a file body eligible for eviction."""

    index: int
    path: str
    tokens: int
    clean: bool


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
        return content
    if isinstance(content, list):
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
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _file_body_of(msg: Mapping[str, Any]) -> tuple[str, str] | None:
    """Return ``(path, body)`` when a message carries a file body, else None.

    Recognised shapes (what the ToolRecall bridge/daemon actually return):

    * ``{"path": ..., "content": ...}``  (cached_read / read_file result)
    * ``{"file_path": ..., "content": ...}``
    * ``{"path": ..., "text": ...}``
    * ``{"name": ..., "content": ...}``  (skill_view result)
    """
    if msg.get("role") not in ("tool", "function"):
        return None
    content = msg.get("content")
    payload: Any = None
    if isinstance(content, str):
        stripped = content.strip()
        if not stripped.startswith("{"):
            return None
        try:
            payload = json.loads(stripped)
        except (ValueError, TypeError):
            return None
    elif isinstance(content, dict):
        payload = content
    if not isinstance(payload, dict):
        return None
    # Some bridges wrap the result: {"result": {...}} or {"success": true, ...}
    for wrapper in ("result", "tool_result", "data"):
        inner = payload.get(wrapper)
        if isinstance(inner, dict):
            payload = inner
            break
    path = next((payload[k] for k in _DEFAULT_PATH_KEYS if isinstance(payload.get(k), str)), "")
    body = next((payload[k] for k in _DEFAULT_CONTENT_KEYS if isinstance(payload.get(k), str)), "")
    if not path or not body:
        return None
    return path, body


def find_file_bodies(
    messages: Sequence[Mapping[str, Any]],
    *,
    clean_paths: Iterable[str] | None = None,
    estimator: Callable[[str], int] = estimate_tokens,
) -> list[EvictionCandidate]:
    """Locate file bodies in the request, marking which are clean.

    ``clean_paths=None`` marks every candidate as not clean (i.e. nothing is
    evictable) — eviction always requires an explicit clean set.
    """
    clean = {normalize_path(p) for p in (clean_paths or ())}
    out: list[EvictionCandidate] = []
    for i, msg in enumerate(messages):
        found = _file_body_of(msg)
        if found is None:
            continue
        path, body = found
        norm = normalize_path(path)
        out.append(
            EvictionCandidate(
                index=i,
                path=norm,
                tokens=estimator(body),
                clean=bool(clean) and norm in clean,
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
    clean_paths: Iterable[str] | None = None,
    cache_ratio: float = 0.36,
    min_batch_tokens: int = 30_000,
    protect_last: int = 2,
    expected_turns: int = 1,
    estimator: Callable[[str], int] = estimate_tokens,
) -> EvictionPlan:
    """Decide which clean file bodies to evict for this request.

    Args:
        messages: the assembled request (system + history + prefill).
        target_tokens: evict until the working set is at or below this size
            (``None`` = evict every eligible body).
        clean_paths: paths the agent has read but NOT modified (tracker output).
        cache_ratio: provider's cached-price / miss-price ratio (measured, e.g.
            0.36 for the DeepSeek lane, ~0.10 for Anthropic-style caching,
            0.0 for a provider with no prefix cache).
        min_batch_tokens: minimum tokens per eviction event — one cut buys one
            prefix invalidation, so small cuts are silently unprofitable.
        protect_last: trailing messages never touched (the live turn).
        expected_turns: how many further requests the saving should be weighed
            against; 1 = must pay back immediately (conservative).

    Returns:
        An :class:`EvictionPlan`. When the guard rejects the cut, ``allowed`` is
        False, ``evict`` is empty and ``reason`` says why — callers must not
        evict anyway.
    """
    resident = resident_tokens(messages, estimator=estimator)
    candidates = find_file_bodies(messages, clean_paths=clean_paths, estimator=estimator)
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


def apply_eviction(
    messages: Sequence[dict[str, Any]],
    plan: EvictionPlan,
    *,
    estimator: Callable[[str], int] = estimate_tokens,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return ``(new_messages, stats)`` with the planned bodies replaced.

    Pointer replacement (not deletion) keeps block pairing intact — important
    for providers that require ``tool_use``/``tool_result`` pairs to match.
    Idempotent: an already-evicted body is never re-processed, and the pointer
    text is not a file body, so a second plan finds nothing.
    """
    new_messages: list[dict[str, Any]] = copy.deepcopy(list(messages))
    evicted = 0
    saved = 0
    for idx in plan.evict:
        if not (0 <= idx < len(new_messages)):
            continue
        msg = new_messages[idx]
        found = _file_body_of(msg)
        if found is None:
            continue
        path, body = found
        tokens = estimator(body)
        newer = pointer_for(path, tokens)
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str):
            # Keep the message shape; replace only the payload.
            msg["content"] = newer
        else:
            msg["content"] = newer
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
    }
