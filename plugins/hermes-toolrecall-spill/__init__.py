"""ToolRecall spill plugin — external Hermes ``transform_tool_result`` hook.

Install outside the ``hermes-agent`` checkout (e.g.
``~/.hermes/plugins/toolrecall-spill``) so it survives ``hermes update``.

Why this uses stdlib sockets directly
------------------------------------
Hermes runs plugin hooks inside its managed Python environment where the
``toolrecall`` package is typically not installed. Direct UDS framing matches
``toolrecall-compaction-bridge`` (4-byte big-endian uint32 length + UTF-8 JSON)
so local installs need zero extra dependencies; ``tcp://`` transports still
fall back to ``toolrecall.client.spill_output`` because TCP uses HMAC auth.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import struct
from typing import Any

logger = logging.getLogger(__name__)

_CMD = "spill_output"
_PROTOCOL_VERSION = 1
_TIMEOUT_S = 1.5
_MAX_MSG = 16 * 1024 * 1024
_MAX_UDS_FRAME = 950 * 1024  # Stay inside daemon transport._MAX_MSG_SIZE (1 MB).
_SPILL_MARKER = "[toolrecall spill]"
_DEFAULT_THRESHOLD = 4096

_NEVER_SPILL = frozenset(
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


def _local_threshold() -> int:
    raw = os.environ.get("TOOLRECALL_SPILL_MIN_BYTES", "")
    if not raw:
        return _DEFAULT_THRESHOLD
    try:
        return max(512, int(raw))
    except ValueError:
        return _DEFAULT_THRESHOLD


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read up to ``n`` bytes, stopping early if the peer closes."""
    chunks: list[bytes] = []
    while n > 0:
        chunk = sock.recv(min(n, 65536))
        if not chunk:
            break
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def _candidate_sockets() -> list[str]:
    """UDS paths to try in ToolRecall's resolution order, or ``[]`` for ``tcp://``."""
    env_path = os.environ.get("TOOLRECALL_TRANSPORT") or os.environ.get("TOOLRECALL_UDS_PATH")
    if env_path:
        return [] if env_path.startswith("tcp://") else [env_path]

    out: list[str] = []
    try:
        uid = os.getuid()
    except AttributeError:
        return out

    expected = f"/run/user/{uid}"
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        chosen = expected if (xdg != expected and os.path.isdir(expected)) else xdg
        out.append(os.path.join(chosen, "toolrecall.sock"))
    elif os.path.isdir(expected):
        out.append(os.path.join(expected, "toolrecall.sock"))
    out.append(os.path.join(os.path.expanduser("~"), ".toolrecall", "toolrecall.sock"))

    seen: set[str] = set()
    unique: list[str] = []
    for path in out:
        if path and path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def _send_uds(path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(raw) > _MAX_UDS_FRAME:
        return None
    frame = struct.pack("!I", len(raw)) + raw
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(_TIMEOUT_S)
        sock.connect(path)
        sock.sendall(frame)
        header = _recv_exact(sock, 4)
        if len(header) < 4:
            return None
        (length,) = struct.unpack("!I", header)
        if length <= 0 or length > _MAX_MSG:
            return None
        body = _recv_exact(sock, length)
        if len(body) < length:
            return None
        reply = json.loads(body.decode("utf-8"))
    return reply if isinstance(reply, dict) else None


def _dispatch_spill(payload: dict[str, Any]) -> dict[str, Any] | None:
    targets = _candidate_sockets()
    if not targets:
        try:
            from toolrecall.client import spill_output
        except Exception:
            return None
        try:
            res = spill_output(
                str(payload.get("content", "")),
                tool_name=str(payload.get("tool_name") or "terminal"),
                agent_id=payload.get("agent_id"),
            )
            return res if isinstance(res, dict) else None
        except Exception:
            return None

    for path in targets:
        try:
            reply = _send_uds(path, payload)
        except Exception:
            continue
        if isinstance(reply, dict):
            return reply
    return None


def _on_transform_tool_result(
    tool_name: str = "",
    args: Any = None,
    result: Any = None,
    session_id: str = "",
    **kwargs: Any,
) -> str | None:
    """Replace oversized tool outputs with a bounded ``recall_get`` pointer preview."""
    try:
        if not isinstance(result, str) or not result:
            return None
        if tool_name in _NEVER_SPILL:
            return None
        if _SPILL_MARKER in result:
            return None
        if len(result.encode("utf-8")) <= _local_threshold():
            return None

        payload: dict[str, Any] = {
            "cmd": _CMD,
            "v": _PROTOCOL_VERSION,
            "tool_name": tool_name or "terminal",
            "content": result,
            "agent_id": f"hermes:{session_id}" if session_id else None,
        }
        if isinstance(args, dict):
            cmd_arg = args.get("command") or args.get("cmd")
            path_arg = args.get("path") or args.get("file_path")
            if isinstance(cmd_arg, str) and cmd_arg:
                payload["command"] = cmd_arg
            if isinstance(path_arg, str) and path_arg:
                payload["file_path"] = path_arg
        reply = _dispatch_spill(payload)
        if (
            isinstance(reply, dict)
            and reply.get("spilled") is True
            and isinstance(reply.get("preview"), str)
        ):
            return reply["preview"]
        return None
    except Exception:
        logger.debug("toolrecall-spill hook failed open", exc_info=True)
        return None


def register(ctx: Any) -> None:
    """Plugin entry point — called by the Hermes plugin manager on load."""
    ctx.register_hook("transform_tool_result", _on_transform_tool_result)
