"""Forward-proxy Working Set policy: when to evict, how much, and what to replay.

The eviction itself (choosing blocks, writing stubs, archiving bodies under
``ws_evicted/``) lives in ``toolrecall.working_set``. This module decides, per
request, whether and how it runs:

- **Switches** — ``[forward_proxy] working_set`` (default on) and
  ``working_set_anthropic`` (default off); ``X-ToolRecall-No-Working-Set: 1``
  opts a request out.
- **Provider detection** — ``/messages`` paths and bodies carrying Anthropic
  ``cache_control`` use the Anthropic policy (cache writes cost 1.25×, or 2×
  for ``ttl: "1h"``); everything else the OpenAI/OpenRouter policy (1.0×).
  ``_load_ws_config`` picks trigger/target/batch sizes per provider and TTL;
  ``working_set.json`` (``TOOLRECALL_WORKING_SET_CONFIG``) overrides them.
- **Sticky state** — evictions are remembered per conversation
  (``TOOLRECALL_WORKING_SET_STATE``) and replayed into later, longer requests
  of the same conversation, so a rerun sends byte-identical bodies.
- **Anthropic breakpoint pinning** — moves Claude Code's redundant fourth
  ``cache_control`` breakpoint to the last wave's boundary, keeping at most
  four, never inside ``thinking`` blocks.
- **Housekeeping** — every allow/refuse decision is one JSON line in
  ``working_set_decisions.jsonl``; archived blobs still referenced are
  touched, the rest pruned by age, total size and file count.

Entry point: ``_maybe_working_set_body(body, path)`` → ``(body, stats|None)``,
fail-open (any error returns the original body). User docs:
``docs/WORKING_SET.md``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from toolrecall import working_set as ws
from toolrecall.proxy.attribution import normalize_session_id

log = logging.getLogger("toolrecall.proxy")

_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "anthropic_enabled": False,
    "trigger_tokens": 60_000,
    "target_tokens": 20_000,
    "min_batch_tokens": 25_000,
    "cache_ratio": 0.10,
    "protect_last": 6,
    "expected_turns": 20,
    "evict_ephemeral": True,
    "evict_superseded_files": True,
    "evict_tool_inputs": False,
    "min_ephemeral_chars": 384,
    "min_tool_input_chars": 384,
    "pin_anthropic_breakpoint": True,
    "evict_dir": "",
    "evict_max_age_days": ws.DEFAULT_EVICT_MAX_AGE_DAYS,
    "evict_max_total_mb": ws.DEFAULT_EVICT_MAX_TOTAL_BYTES / (1024 * 1024),
    "evict_max_files": ws.DEFAULT_EVICT_MAX_FILES,
}
_PROVIDER_THRESHOLD_DEFAULTS: dict[str, tuple[int, int, int]] = {
    "openai": (60_000, 20_000, 25_000),
    "anthropic": (30_000, 10_000, 15_000),
    "anthropic_1h": (60_000, 20_000, 25_000),
}

_PIN_STATE_PREFIX = "__ws_pin__:"
# Sticky evictions are scoped per conversation and gated by request length:
#   key   = "__ws_ev__:<conversation id>:<eviction key>"
#   value = "<message count of the request the wave fired on>\t<pointer text>"
# An eviction is replayed only into requests of the same conversation that are
# at least as long as the wave request. Without the length gate an identical
# rerun of a recorded session got the later waves' evictions applied to its
# EARLIER turns, so those request bodies no longer matched run 1 byte for byte
# and the replay cache missed from that turn on. Without the conversation scope
# one session's evictions applied to any other session carrying the same
# tool-call id and content.
_EV_STATE_PREFIX = "__ws_ev__:"
# Pin anchors keep a short per-conversation history ("<len>:<hash>;...") so a
# rerun resolves the anchor that was active at the same point of run 1.
_MAX_PIN_ENTRIES = 64
_MAX_PIN_HISTORY = 16
_MAX_ANTHROPIC_CACHE_CONTROL = 4
_NON_PINNABLE_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})
_PRUNE_INTERVAL_SECONDS = 300.0
_DECISIONS_MAX_BYTES = 2 * 1024 * 1024
_DECISIONS_KEEP_LINES = 2000

_WS_LOCK = threading.Lock()
_STATE_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_LAST_REFUSAL: dict[str, str] = {}
_LAST_PRUNE: dict[str, float] = {}
_LAST_TOUCH: dict[str, float] = {}
_ARCHIVE_PATH_RE = re.compile(r"archived at (\S+?\.txt)")


def _working_set_enabled() -> bool:
    """Read the ``[forward_proxy] working_set`` flag (default ON; opt out via ``false``)."""
    try:
        from toolrecall.config import load_config

        val = load_config().get("forward_proxy", "working_set", default=True)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    except Exception:
        return False


def _working_set_anthropic_enabled() -> bool:
    """Read ``[forward_proxy] working_set_anthropic`` (default OFF; opt in via ``true``)."""
    try:
        from toolrecall.config import load_config

        val = load_config().get("forward_proxy", "working_set_anthropic", default=False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    except Exception:
        return False


def _resolve_config_path() -> Path:
    explicit = os.environ.get("TOOLRECALL_WORKING_SET_CONFIG")
    if explicit:
        return Path(os.path.expanduser(explicit))
    data_dir = os.environ.get("TOOLRECALL_DATA_DIR")
    if data_dir:
        return Path(os.path.expanduser(data_dir)) / "working_set.json"
    return Path(os.path.expanduser("~/.toolrecall/working_set.json"))


def _resolve_decisions_path() -> Path:
    # One resolver for writer (here) and readers (telemetry.usage_lane).
    from toolrecall.telemetry.usage_lane import default_decisions_path

    return default_decisions_path()


def _resolve_state_path() -> Path:
    explicit = os.environ.get("TOOLRECALL_WORKING_SET_STATE")
    if explicit:
        return Path(os.path.expanduser(explicit))
    data_dir = os.environ.get("TOOLRECALL_DATA_DIR")
    if data_dir:
        return Path(os.path.expanduser(data_dir)) / "working_set_state.json"
    return _resolve_decisions_path().with_name("working_set_state.json")


def _load_ws_config(*, is_anthropic: bool = False, is_1h_ttl: bool = False) -> dict[str, Any]:
    cfg = dict(_DEFAULTS)
    cfg["anthropic_enabled"] = _working_set_anthropic_enabled()
    if is_anthropic and is_1h_ttl:
        profile = "anthropic_1h"
    elif is_anthropic:
        profile = "anthropic"
    else:
        profile = "openai"
    trig, tgt, batch = _PROVIDER_THRESHOLD_DEFAULTS[profile]
    cfg["trigger_tokens"] = trig
    cfg["target_tokens"] = tgt
    cfg["min_batch_tokens"] = batch
    cfg_path = _resolve_config_path()
    loaded: dict[str, Any] | None = None
    try:
        with cfg_path.open(encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            loaded = raw
            cfg.update({k: v for k, v in raw.items() if k in _DEFAULTS})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        log.debug("proxy working-set: config unreadable (%s); using defaults", exc)

    if not cfg.get("evict_dir") and not (loaded and "evict_dir" in loaded):
        data_dir = os.environ.get("TOOLRECALL_DATA_DIR")
        if data_dir:
            cfg["evict_dir"] = str(Path(os.path.expanduser(data_dir)) / "ws_evicted")
        else:
            cfg["evict_dir"] = str(_resolve_state_path().parent / "ws_evicted")
    return cfg


def _maybe_prune_evicted_blobs(
    evict_dir: str | None,
    cfg: Mapping[str, Any],
    *,
    force: bool = False,
) -> dict[str, int] | None:
    """Periodically prune expired or over-quota archived working-set blobs."""
    if not evict_dir:
        return None
    root_key = str(Path(os.path.expanduser(evict_dir)).resolve())
    now = time.monotonic()
    last = _LAST_PRUNE.get(root_key, -1e18)
    if not force and (now - last) < _PRUNE_INTERVAL_SECONDS:
        return None
    _LAST_PRUNE[root_key] = now
    if len(_LAST_PRUNE) > 32:
        oldest = next(iter(_LAST_PRUNE))
        if oldest != root_key:
            _LAST_PRUNE.pop(oldest, None)
    try:
        age_raw = cfg.get("evict_max_age_days")
        max_age = float(ws.DEFAULT_EVICT_MAX_AGE_DAYS if age_raw is None else age_raw)
        mb_raw = cfg.get("evict_max_total_mb")
        max_mb = float(50.0 if mb_raw is None else mb_raw)
        files_raw = cfg.get("evict_max_files")
        max_files = int(ws.DEFAULT_EVICT_MAX_FILES if files_raw is None else files_raw)
        stats = ws.prune_evicted_blobs(
            evict_dir,
            max_age_days=max_age,
            max_total_bytes=int(max(0.0, max_mb) * 1024 * 1024),
            max_files=max_files,
        )
        removed = stats["removed_age"] + stats["removed_quota"]
        if removed > 0:
            log.debug(
                "proxy working-set: pruned %d blob(s) (%d bytes; age=%d quota=%d)",
                removed,
                stats["removed_bytes"],
                stats["removed_age"],
                stats["removed_quota"],
            )
        return stats
    except Exception as exc:
        log.debug("proxy working-set: blob prune failed (%s)", exc)
        return None


def _touch_referenced_blobs(view: Mapping[str, str], conv_id: str, evict_dir: str | None) -> int:
    """Refresh the mtime of archived blobs this conversation's pointers still name.

    The age/quota prune removes the oldest blobs first; without this a live
    session's pointer could name a blob pruned underneath it. Throttled per
    conversation to once per prune interval; only ``<16-hex>.txt`` files
    directly inside ``evict_dir`` are touched.
    """
    if not evict_dir or not view:
        return 0
    now = time.monotonic()
    if (now - _LAST_TOUCH.get(conv_id, -1e18)) < _PRUNE_INTERVAL_SECONDS:
        return 0
    _LAST_TOUCH[conv_id] = now
    if len(_LAST_TOUCH) > 256:
        _LAST_TOUCH.pop(next(iter(_LAST_TOUCH)), None)
    root = Path(os.path.expanduser(evict_dir)).resolve()
    touched = 0
    for ptr in view.values():
        m = _ARCHIVE_PATH_RE.search(ptr)
        if not m:
            continue
        blob = Path(m.group(1))
        if blob.parent.resolve() != root or not ws._BLOB_FILENAME_RE.match(blob.name):
            continue
        try:
            os.utime(blob, None)
            touched += 1
        except OSError as exc:
            log.debug("proxy working-set: could not refresh %s (%s)", blob, exc)
    return touched


def _load_sticky_state(state_path: Path) -> dict[str, str]:
    key = str(state_path.resolve())
    cached_mtime, sticky = _STATE_CACHE.get(key, (-1.0, {}))
    try:
        st = state_path.stat()
    except OSError:
        return sticky
    if st.st_mtime != cached_mtime:
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return sticky
        if isinstance(loaded, dict):
            merged = dict(sticky)
            for k, v in loaded.items():
                if isinstance(k, str) and isinstance(v, str):
                    merged[k] = v
            sticky = merged
        _STATE_CACHE[key] = (st.st_mtime, sticky)
        if len(_STATE_CACHE) > 32:
            oldest = next(iter(_STATE_CACHE))
            if oldest != key:
                _STATE_CACHE.pop(oldest, None)
    return sticky


def _save_sticky_state(state_path: Path, sticky: dict[str, str]) -> None:
    key = str(state_path.resolve())
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        if len(sticky) > 4000:
            pin_items = [(k, v) for k, v in sticky.items() if k.startswith(_PIN_STATE_PREFIX)][
                -_MAX_PIN_ENTRIES:
            ]
            keep_other = max(0, 4000 - len(pin_items))
            other_items = [
                (k, v) for k, v in sticky.items() if not k.startswith(_PIN_STATE_PREFIX)
            ][-keep_other:]
            sticky = dict(other_items + pin_items)
        tmp_path = state_path.with_name(
            f"{state_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        tmp_path.write_text(json.dumps(sticky, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, state_path)
        _STATE_CACHE[key] = (state_path.stat().st_mtime, sticky)
    except (OSError, TypeError, ValueError) as exc:
        log.debug("proxy working-set: could not persist sticky state (%s)", exc)


def _append_decision(record: dict[str, Any]) -> None:
    """Append one record to the decisions log, rotating it when it grows too large."""
    decisions_path = _resolve_decisions_path()
    decisions_path.parent.mkdir(parents=True, exist_ok=True)
    with decisions_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    try:
        if decisions_path.stat().st_size > _DECISIONS_MAX_BYTES:
            lines = decisions_path.read_text(encoding="utf-8", errors="replace").splitlines()
            tail = lines[-max(1, int(_DECISIONS_KEEP_LINES)) :]
            tmp_path = decisions_path.with_name(
                f"{decisions_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
            )
            tmp_path.write_text("\n".join(tail) + "\n", encoding="utf-8")
            os.replace(tmp_path, decisions_path)
    except OSError:
        pass


def log_measured_wave(record: dict[str, Any]) -> None:
    """Record the provider-measured size of the wave that just fired.

    ``_log_decision`` can only report the chars/4 estimate — the provider's token
    counts arrive with the *next* response. The usage logger calls this once that
    response lands, so a wave ends up with both numbers: ``saved_tokens``
    (estimate, from the decision) and ``measured_drop``/``measured_tail``
    (provider truth, keyed by the same ``ts`` and ``session``).
    """
    try:
        _append_decision(
            {
                "source": "proxy",
                "type": "wave_measured",
                "pid": os.getpid(),
                **record,
            }
        )
    except (OSError, TypeError, ValueError) as exc:
        log.debug("proxy working-set: could not write measured wave (%s)", exc)


def _log_decision(stats: dict[str, Any] | None, reason: str) -> None:
    try:
        decisions_path = _resolve_decisions_path()
        dkey = str(decisions_path.resolve())
        decisions_path.parent.mkdir(parents=True, exist_ok=True)
        if stats is None:
            if reason == _LAST_REFUSAL.get(dkey):
                return
            _LAST_REFUSAL[dkey] = reason
            if len(_LAST_REFUSAL) > 32:
                oldest = next(iter(_LAST_REFUSAL))
                if oldest != dkey:
                    _LAST_REFUSAL.pop(oldest, None)
            record: dict[str, Any] = {
                "ts": round(time.time(), 3),
                "source": "proxy",
                "pid": os.getpid(),
                "allowed": False,
                "reason": reason,
            }
        else:
            _LAST_REFUSAL[dkey] = ""
            record = {
                "ts": round(time.time(), 3),
                "source": "proxy",
                "pid": os.getpid(),
                "allowed": True,
                **stats,
            }
        with decisions_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        try:
            if decisions_path.stat().st_size > _DECISIONS_MAX_BYTES:
                lines = decisions_path.read_text(encoding="utf-8", errors="replace").splitlines()
                tail = lines[-max(1, int(_DECISIONS_KEEP_LINES)) :]
                tmp_path = decisions_path.with_name(
                    f"{decisions_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
                )
                tmp_path.write_text("\n".join(tail) + "\n", encoding="utf-8")
                os.replace(tmp_path, decisions_path)
        except OSError:
            pass
    except (OSError, TypeError, ValueError) as exc:
        log.debug("proxy working-set: could not write decision log (%s)", exc)


def _collect_cache_controls(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, Mapping):
        cc = node.get("cache_control")
        if isinstance(cc, Mapping):
            found.append(dict(cc))
        for k, v in node.items():
            if k != "cache_control":
                found.extend(_collect_cache_controls(v))
    elif isinstance(node, list):
        for item in node:
            found.extend(_collect_cache_controls(item))
    return found


def _inspect_anthropic_cache_control(
    envelope: Mapping[str, Any],
) -> tuple[bool, int, dict[str, Any] | None, float]:
    """Detect Anthropic prompt-caching metadata, template ``cache_control``, and write price multiplier."""
    ccs = (
        _collect_cache_controls(envelope.get("tools"))
        + _collect_cache_controls(envelope.get("system"))
        + _collect_cache_controls(envelope.get("messages"))
    )
    has_anth_blocks = False
    if not ccs and "system" not in envelope:
        for m in envelope.get("messages") or ():
            if isinstance(m, Mapping) and isinstance(m.get("content"), list):
                for b in m["content"]:
                    if isinstance(b, Mapping) and b.get("type") in (
                        "tool_use",
                        "tool_result",
                        "thinking",
                        "redacted_thinking",
                    ):
                        has_anth_blocks = True
                        break
            if has_anth_blocks:
                break
    is_anthropic = bool(ccs) or ("system" in envelope) or has_anth_blocks
    if not is_anthropic:
        return False, 0, None, 1.0

    has_1h = any(cc.get("ttl") == "1h" for cc in ccs)
    if has_1h:
        return True, len(ccs), {"type": "ephemeral", "ttl": "1h"}, 2.0
    if ccs:
        return True, len(ccs), {"type": "ephemeral"}, 1.25
    return True, 0, None, 1.25


def _message_pin_key(msg: Mapping[str, Any]) -> str:
    """Stable hash of ``role`` + message text, invariant to ``cache_control`` edits."""
    role = str(msg.get("role") or "")
    body = ws._message_text(msg)
    raw = f"{role}\n{body}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:24]


def _pinnable_block_index(content: list[Any]) -> int | None:
    """Return index of the last valid non-thinking, non-empty block in a message content list."""
    for bidx in range(len(content) - 1, -1, -1):
        blk = content[bidx]
        if not isinstance(blk, Mapping):
            continue
        btype = str(blk.get("type") or "")
        if btype in _NON_PINNABLE_BLOCK_TYPES:
            continue
        if btype == "text" and not str(blk.get("text") or ""):
            continue
        if btype == "tool_result" and not blk.get("content"):
            continue
        return bidx
    return None


def _count_envelope_cache_controls(
    envelope: Mapping[str, Any],
) -> tuple[int, list[tuple[int, int]]]:
    """Return ``(sys_plus_tools_cc, message_cc_positions)``."""
    sys_tools_cc = len(_collect_cache_controls(envelope.get("tools"))) + len(
        _collect_cache_controls(envelope.get("system"))
    )
    msg_locs: list[tuple[int, int]] = []
    for midx, m in enumerate(envelope.get("messages") or ()):
        if not isinstance(m, Mapping):
            continue
        if "cache_control" in m:
            msg_locs.append((midx, -1))
        c = m.get("content")
        if isinstance(c, list):
            for bidx, blk in enumerate(c):
                if isinstance(blk, Mapping) and "cache_control" in blk:
                    msg_locs.append((midx, bidx))
    return sys_tools_cc, msg_locs


def _apply_pinned_breakpoint(
    envelope: dict[str, Any],
    pin_idx: int,
    template_cc: dict[str, Any],
) -> bool:
    """Attach ``template_cc`` at ``pin_idx`` while keeping total ``cache_control`` blocks <= 4."""
    messages = envelope.get("messages")
    if not isinstance(messages, list) or not (0 <= pin_idx < len(messages) - 2):
        return False

    target_idx = -1
    target_blk: int | None = None
    convert_str = False
    for j in range(pin_idx, max(-1, pin_idx - 5), -1):
        m = messages[j]
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, list):
            if "cache_control" in m or any(
                isinstance(b, Mapping) and "cache_control" in b for b in c
            ):
                return j == pin_idx
            bidx = _pinnable_block_index(c)
            if bidx is not None:
                target_idx = j
                target_blk = bidx
                break
        elif isinstance(c, str) and c:
            if "cache_control" in m:
                return j == pin_idx
            target_idx = j
            convert_str = True
            break

    if target_idx < 0:
        return False

    sys_tools_cc, msg_locs = _count_envelope_cache_controls(envelope)
    total_cc = sys_tools_cc + len(msg_locs)

    drop_loc: tuple[int, int] | None = None
    if total_cc >= _MAX_ANTHROPIC_CACHE_CONTROL:
        # Preserve the very last message breakpoint (messages[-1]); relocate the redundant [-2] slot.
        if len(msg_locs) >= 2 and msg_locs[-2][0] != target_idx:
            drop_loc = msg_locs[-2]
            if (total_cc - 1) >= _MAX_ANTHROPIC_CACHE_CONTROL:
                return False
        else:
            return False

    if drop_loc is not None:
        d_midx, d_bidx = drop_loc
        d_msg = messages[d_midx]
        if d_bidx == -1:
            d_msg.pop("cache_control", None)
        else:
            d_msg["content"][d_bidx].pop("cache_control", None)

    t_msg = messages[target_idx]
    if convert_str:
        t_msg["content"] = [{"type": "text", "text": str(t_msg["content"])}]
        target_blk = 0
    assert target_blk is not None
    t_msg["content"][target_blk]["cache_control"] = dict(template_cc)

    post_sys_tools, post_msgs = _count_envelope_cache_controls(envelope)
    if post_sys_tools + len(post_msgs) > _MAX_ANTHROPIC_CACHE_CONTROL:
        t_msg["content"][target_blk].pop("cache_control", None)
        if convert_str:
            t_msg["content"] = str(t_msg["content"][0]["text"])
        if drop_loc is not None:
            d_midx, d_bidx = drop_loc
            d_msg = messages[d_midx]
            if d_bidx == -1:
                d_msg["cache_control"] = dict(template_cc)
            else:
                d_msg["content"][d_bidx]["cache_control"] = dict(template_cc)
        return False
    return True


def _message_has_cache_control(msg: Any) -> bool:
    if not isinstance(msg, Mapping):
        return False
    if "cache_control" in msg:
        return True
    c = msg.get("content")
    if isinstance(c, list):
        return any(isinstance(b, Mapping) and "cache_control" in b for b in c)
    return False


def _find_post_cut_cached_boundary(
    messages: Sequence[Mapping[str, Any]],
    evicted_indices: Sequence[int],
) -> Mapping[str, Any] | None:
    """Return the last message strictly after the wave cut that carries ``cache_control``."""
    max_evicted = max(evicted_indices) if evicted_indices else -1
    for i in range(len(messages) - 1, max_evicted, -1):
        if _message_has_cache_control(messages[i]):
            return messages[i]
    return None


def _scoped_sticky_view(sticky: Mapping[str, str], conv_id: str, n_msgs: int) -> dict[str, str]:
    """Eviction pointers of ``conv_id`` whose wave fired at or before ``n_msgs`` messages."""
    prefix = f"{_EV_STATE_PREFIX}{conv_id}:"
    view: dict[str, str] = {}
    for k, v in sticky.items():
        if not k.startswith(prefix):
            continue
        min_len_s, sep, ptr = v.partition("\t")
        if not sep or not ptr:
            continue
        try:
            min_len = int(min_len_s)
        except ValueError:
            continue
        if min_len <= n_msgs:
            view[k[len(prefix) :]] = ptr
    return view


def _parse_pin_history(raw: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for part in (raw or "").split(";"):
        n_s, sep, h = part.partition(":")
        if not sep or not h:
            continue  # legacy bare-hash value: no length, cannot be replayed safely
        try:
            out.append((int(n_s), h))
        except ValueError:
            continue
    return out


def _active_pin_hash(sticky: Mapping[str, str], conv_pin_key: str, n_msgs: int) -> str:
    """Anchor recorded by the latest wave that fired on a request SHORTER than ``n_msgs``.

    The wave request itself still uses the previous anchor (the new one only
    exists once that request has been sent), so the gate is strict.
    """
    best = ""
    for min_len, h in _parse_pin_history(sticky.get(conv_pin_key, "")):
        if min_len < n_msgs:
            best = h
    return best


def _record_pin(sticky: dict[str, str], conv_pin_key: str, n_msgs: int, pin_hash: str) -> None:
    hist = [(n, h) for n, h in _parse_pin_history(sticky.get(conv_pin_key, "")) if n != n_msgs]
    hist.append((n_msgs, pin_hash))
    hist.sort(key=lambda item: item[0])
    sticky[conv_pin_key] = ";".join(f"{n}:{h}" for n, h in hist[-_MAX_PIN_HISTORY:])


def _resolve_pin_index(
    messages: list[dict[str, Any]],
    pin_key: str,
) -> int:
    if not pin_key:
        return -1
    limit = len(messages) - 1
    for i in range(max(0, limit)):
        if _message_pin_key(messages[i]) == pin_key:
            return i
    return -1


def _conversation_pin_state_key(messages: Sequence[Mapping[str, Any]]) -> str:
    """Stable per-conversation state key isolating concurrent session pin anchors.

    Computed from the request as the client sent it (before sticky replay), so
    it does not change once early messages are evicted.
    """
    parts: list[str] = []
    if messages:
        m0 = messages[0]
        parts.append(f"{m0.get('role') or ''}:{ws._message_text(m0)}")
    if len(messages) > 1:
        m1 = messages[1]
        ids: list[str] = []
        c1 = m1.get("content")
        if isinstance(c1, list):
            for blk in c1:
                if isinstance(blk, Mapping) and blk.get("type") == "tool_use":
                    bid = str(blk.get("id") or "")
                    if bid:
                        ids.append(bid)
        for tc in m1.get("tool_calls") or ():
            if isinstance(tc, Mapping):
                tid = str(tc.get("id") or tc.get("call_id") or "")
                if tid:
                    ids.append(tid)
        if ids:
            parts.append("ids:" + ",".join(ids))
        else:
            parts.append(f"{m1.get('role') or ''}:{ws._message_text(m1)}")
    digest = hashlib.sha256("\n".join(parts).encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{_PIN_STATE_PREFIX}{digest}"


def _maybe_working_set_body(
    body_bytes: bytes, path: str = "", *, agent_id: str = "", run_id: str | None = None
) -> tuple[bytes, dict[str, Any] | None]:
    """Apply reversible Tier 1 working-set eviction & sticky replay to a request body.

    ``path`` is the request path; ``.../messages`` is always the Anthropic wire
    format. On ``.../chat/completions`` the body decides: Claude models sent
    through OpenRouter with ``cache_control`` blocks pay Anthropic's
    cache-write premium, so they follow the Anthropic (opt-in) policy.
    ``agent_id``/``run_id`` are attribution only (logged in the decision record,
    never part of the eviction key or the cache key).

    Returns ``(body_bytes_out, stats)``. Returns ``(body_bytes, None)`` when disabled,
    not a message-carrying JSON object, failed open, or nothing changed.
    """
    if not _working_set_enabled():
        return body_bytes, None
    try:
        envelope = json.loads(body_bytes.decode("utf-8"))
        if not isinstance(envelope, dict):
            return body_bytes, None
        messages = envelope.get("messages")
        if not isinstance(messages, list) or len(messages) < 3:
            return body_bytes, None

        is_anthropic, _total_cc, template_cc, detected_write_ratio = (
            _inspect_anthropic_cache_control(envelope)
        )
        if (path or "").split("?", 1)[0].endswith("/messages") and not is_anthropic:
            is_anthropic, template_cc, detected_write_ratio = True, None, 1.25
        is_1h_ttl = bool(template_cc and template_cc.get("ttl") == "1h")
        cfg = _load_ws_config(is_anthropic=is_anthropic, is_1h_ttl=is_1h_ttl)
        if not cfg.get("enabled"):
            return body_bytes, None
        if is_anthropic and not cfg.get("anthropic_enabled"):
            return body_bytes, None
        pin_enabled = bool(cfg.get("pin_anthropic_breakpoint", True))
        state_path = _resolve_state_path()
        target_raw = cfg.get("target_tokens")
        target = int(target_raw) if target_raw not in (None, "", 0) else None
        trig_raw = cfg.get("trigger_tokens")
        trig = int(trig_raw) if trig_raw not in (None, "", 0) else None
        min_eph = int(cfg.get("min_ephemeral_chars") or 384)
        min_ti = int(cfg.get("min_tool_input_chars") or min_eph)

        n_msgs = len(messages)
        conv_pin_key = _conversation_pin_state_key(messages)
        conv_id = conv_pin_key[len(_PIN_STATE_PREFIX) :]
        with _WS_LOCK:
            sticky = dict(_load_sticky_state(state_path))
            view = _scoped_sticky_view(sticky, conv_id, n_msgs)
            working_msgs, replayed = ws.apply_sticky_evictions(messages, view)
            if replayed:
                _touch_referenced_blobs(view, conv_id, str(cfg.get("evict_dir") or "") or None)
            active_pin_hash = _active_pin_hash(sticky, conv_pin_key, n_msgs)
            old_pin_idx: int | None = (
                _resolve_pin_index(working_msgs, active_pin_hash) if is_anthropic else None
            )
            clean_paths = ws.transcript_clean_paths(working_msgs)
            plan = ws.plan_eviction(
                working_msgs,
                target_tokens=target,
                trigger_tokens=trig,
                clean_paths=clean_paths,
                cache_ratio=float(cfg["cache_ratio"]),
                min_batch_tokens=int(cfg["min_batch_tokens"]),
                protect_last=int(cfg["protect_last"]),
                expected_turns=int(cfg["expected_turns"]),
                evict_ephemeral=bool(cfg.get("evict_ephemeral")),
                min_ephemeral_chars=min_eph,
                evict_superseded_files=bool(cfg.get("evict_superseded_files")),
                evict_tool_inputs=bool(cfg.get("evict_tool_inputs")),
                min_tool_input_chars=min_ti,
                cache_write_ratio=detected_write_ratio,
                prefix_breakpoint_index=old_pin_idx,
            )
            if not plan.allowed:
                _log_decision(None, plan.reason)
                pinned = False
                envelope["messages"] = working_msgs
                if (
                    is_anthropic
                    and pin_enabled
                    and template_cc is not None
                    and old_pin_idx is not None
                    and old_pin_idx >= 0
                ):
                    pinned = _apply_pinned_breakpoint(envelope, old_pin_idx, template_cc)
                if replayed > 0 or pinned:
                    out = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
                    return out, {
                        "replayed": replayed,
                        "pinned": pinned,
                        "evicted_messages": 0,
                        "saved_tokens": 0,
                    }
                return body_bytes, None

            evict_dir = str(cfg.get("evict_dir") or "").strip() or None
            new_msgs, stats = ws.apply_eviction(working_msgs, plan, evict_dir=evict_dir)
            if evict_dir:
                _maybe_prune_evicted_blobs(evict_dir, cfg)
            evicted_map = stats.pop("evicted_map", {})
            sticky_changed = False
            if isinstance(evicted_map, dict) and evicted_map:
                sticky.update(
                    {
                        f"{_EV_STATE_PREFIX}{conv_id}:{k}": f"{n_msgs}\t{v}"
                        for k, v in evicted_map.items()
                        if isinstance(k, str) and isinstance(v, str)
                    }
                )
                sticky_changed = True

            envelope["messages"] = new_msgs
            pinned_on_wave = False
            if is_anthropic and pin_enabled and template_cc is not None:
                if (
                    old_pin_idx is not None
                    and old_pin_idx >= 0
                    and plan.evict
                    and min(plan.evict) > old_pin_idx
                ):
                    pinned_on_wave = _apply_pinned_breakpoint(envelope, old_pin_idx, template_cc)
                anchor_msg = _find_post_cut_cached_boundary(new_msgs, plan.evict)
                if anchor_msg is not None:
                    _record_pin(sticky, conv_pin_key, n_msgs, _message_pin_key(anchor_msg))
                    sticky_changed = True

            if sticky_changed:
                _save_sticky_state(state_path, sticky)
            if replayed > 0:
                stats["replayed"] = replayed
            stats["cache_write_ratio"] = detected_write_ratio
            # Lane attribution for live accounting (usage.py:anthropic_lane):
            # provider decides the lane, model/session make per-session joins
            # exact without reading the request body twice.
            stats["provider"] = "anthropic" if is_anthropic else "openai"
            if agent_id:
                stats["agent"] = agent_id
            if run_id:
                stats["run_id"] = run_id
            ws_model = str(envelope.get("model") or "").strip()
            if ws_model:
                stats["model"] = ws_model
            # Same key the usage log writes for this request (server.py:
            # ``run_id or extract_model_session(body)``). Reading only
            # metadata.user_id left every OpenAI-format wave without a session,
            # so _measure_pending_wave could never close it and the lane fell
            # back to neighbour matching, which is wrong when sessions interleave.
            ws_meta = envelope.get("metadata")
            ws_session = (run_id or "").strip() or normalize_session_id(
                (ws_meta.get("user_id") if isinstance(ws_meta, dict) else "")
                or envelope.get("session_id")
                or ""
            )
            if ws_session:
                stats["session"] = ws_session
            if is_anthropic:
                stats["cache_ttl"] = "1h" if is_1h_ttl else "5m"
            if old_pin_idx is not None and old_pin_idx >= 0:
                stats["pinned_breakpoint_idx"] = old_pin_idx
            if pinned_on_wave:
                stats["pinned_on_wave"] = True
            _log_decision(stats, plan.reason)

        out = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
        log.info(
            "WORKING_SET: evicted %d body/bodies (~%d tok saved, replayed %d, pin=%s)",
            int(stats.get("evicted_messages") or 0),
            int(stats.get("saved_tokens") or 0),
            replayed,
            stats.get("pinned_breakpoint_idx"),
        )
        return out, stats
    except Exception:
        log.warning("proxy working-set: internal error — forwarding original body", exc_info=True)
        return body_bytes, None
