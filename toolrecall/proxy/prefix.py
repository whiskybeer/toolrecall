"""Forward-proxy prompt-prefix telemetry and wire stabilisation.

Provider prompt caching only pays when the start of a request is byte-identical
to the previous turn's. This module measures and protects that:

- ``_compute_prefix_fingerprint`` / ``_evaluate_prefix_bust`` hash the stable
  prefix of a multi-turn request and estimate how many tokens a change in it
  forced the provider to re-process (``cache_bust_tokens`` in the usage CSV;
  summarised by ``toolrecall stats`` as ``prefix_busts``).
- ``_stabilize_wire_prefix`` — conservative normalisation of *historical*
  turns, so agent-side drift in old messages stops busting the provider cache.
  On by default (``[forward_proxy] stabilize_prefix``,
  ``TOOLRECALL_STABILIZE_PREFIX``; per request ``X-ToolRecall-Stabilize-Prefix``).
  Unlike ``canon``, this changes the bytes that are sent.
- ``_extract_cache_read_tokens`` reads cache-hit counts from Anthropic, OpenAI
  and OpenRouter usage blocks.
- ``_notify_context_attribution`` tells the Context Tracker which tracked
  files a turn's prompt carried (best-effort, never raises).
"""

import collections
import json
import logging
import re
import threading

from toolrecall.keys import content_digest
from toolrecall.proxy.canon import _canonicalize_body, _strip_tagged_blocks

log = logging.getLogger("toolrecall.proxy")

# ─── Prefix Fingerprinting & Cache-Bust Detection ───────────────────────────


def _extract_cache_read_tokens(usage: dict | None) -> int:
    """Extract cache read tokens across Anthropic/OpenAI/OpenRouter/Gemini structures."""
    if not usage or not isinstance(usage, dict):
        return 0
    _ptd = usage.get("prompt_tokens_details") or {}
    return int(
        usage.get("cache_read_input_tokens", 0)
        or usage.get("cache_read_tokens", 0)
        or usage.get("cachedContentTokenCount", 0)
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
    system_part = obj.get("system") if "system" in obj else obj.get("systemInstruction", "")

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
