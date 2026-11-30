"""Request attribution for the forward proxy — model name and caller session id.

Attribution only: these values are logged next to a request, they never enter a
cache key, a canonical body, or a dedup decision. Keeping them in one module
matters because three call sites need the identical answer (the usage CSV, the
working-set decision record, and any dashboard that joins the two) — a drift
between them silently splits per-session accounting.

Claude Code declares its identity in ``metadata.user_id`` as a *pseudo-JSON*
string (``{"device_id":"…";"account_uuid":"…";"session_id":"…"}`` — separators are
semicolons, so ``json.loads`` rejects it). It is still the only place the CLI
reports a session, so the session id is pulled out with a regex fallback instead
of dropping the row to "unattributed".
"""

from __future__ import annotations

import json
import re
from typing import Any

_SESSION_ID_RE = re.compile(r'"session_id"\s*:\s*"([^"]+)"')
_USER_ID_RE = re.compile(r'"user_id"\s*:\s*"([^"]+)"')


def normalize_session_id(raw: Any) -> str:
    """Best-effort session id from a caller-declared identity string.

    Accepts a plain id (``gwk_…``, ``cc-1234``), a well-formed JSON object
    (``{"session_id": "…"}``), or Claude Code's semicolon-delimited pseudo-JSON.
    Returns ``""`` when nothing usable is declared — an honest empty beats a
    wrong key.
    """
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.startswith("{"):
        try:
            obj = json.loads(s)
        except (json.JSONDecodeError, ValueError):
            obj = None
        if isinstance(obj, dict):
            for key in ("session_id", "sessionId", "run_id"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        m = _SESSION_ID_RE.search(s) or _USER_ID_RE.search(s)
        return m.group(1).strip() if m else ""
    return s


def extract_model_session(body_bytes: bytes) -> tuple[str, str]:
    """Model name and normalised session id from a request body.

    Bodies carry ``model``; a session id exists only when the caller declares one
    (``metadata.user_id`` in Anthropic-style clients, or an explicit
    ``session_id``). Returns ``("", "")`` rather than guessing.
    """
    try:
        obj = json.loads(body_bytes)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return "", ""
    if not isinstance(obj, dict):
        return "", ""
    meta = obj.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
    model = str(obj.get("model") or "").strip()
    session = normalize_session_id(meta.get("user_id") or obj.get("session_id") or "")
    return model, session
