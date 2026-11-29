"""Hermes Working Set context engine — lossless, cache-aware context eviction.

Registered as a Hermes context engine (``context.engine: hermes-working-set``).
On every provider request it evicts **clean** file bodies from the request,
replacing each with a pointer, so the working set stays small without
summarizing anything away.

Hermetic path resolution (override-safe for parallel runs & tests):
  - Config JSON: ``TOOLRECALL_WORKING_SET_CONFIG`` -> ``$TOOLRECALL_DATA_DIR/working_set.json`` -> ``~/.toolrecall/working_set.json``
  - Decisions JSONL: ``TOOLRECALL_WORKING_SET_DECISIONS`` -> ``$TOOLRECALL_DATA_DIR/working_set_decisions.jsonl`` -> ``~/.toolrecall/working_set_decisions.jsonl``
  - Daemon UDS socket: ``TOOLRECALL_TRANSPORT`` -> ``TOOLRECALL_UDS_PATH`` -> ``/run/user/<uid>/toolrecall.sock``
"""

from __future__ import annotations

import json
import logging
import os
import socket
import struct
import time
from pathlib import Path
from typing import Any

from agent.context_compressor import ContextCompressor
from agent.context_engine import ContextEngine  # noqa: F401  (contract reference)

from . import _working_set_core as ws

log = logging.getLogger(__name__)

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "target_tokens": 100_000,
    "min_batch_tokens": 40_000,
    "cache_ratio": 0.36,
    "protect_last": 2,
    "expected_turns": 1,
    "refresh_s": 15.0,
    "uds_timeout_s": 0.6,
}

_SESSION_ID_ENV = ("HERMES_SESSION_CHAT_ID", "HERMES_SESSION_ID", "HERMES_CONVERSATION_ID")


def _resolve_config_path() -> Path:
    explicit = os.environ.get("TOOLRECALL_WORKING_SET_CONFIG")
    if explicit:
        return Path(os.path.expanduser(explicit))
    data_dir = os.environ.get("TOOLRECALL_DATA_DIR")
    if data_dir:
        return Path(os.path.expanduser(data_dir)) / "working_set.json"
    return Path(os.path.expanduser("~/.toolrecall/working_set.json"))


def _resolve_decisions_path() -> Path:
    explicit = os.environ.get("TOOLRECALL_WORKING_SET_DECISIONS")
    if explicit:
        return Path(os.path.expanduser(explicit))
    data_dir = os.environ.get("TOOLRECALL_DATA_DIR")
    if data_dir:
        return Path(os.path.expanduser(data_dir)) / "working_set_decisions.jsonl"
    return Path(os.path.expanduser("~/.toolrecall/working_set_decisions.jsonl"))


def _resolve_socket_path() -> str:
    env_path = os.environ.get("TOOLRECALL_TRANSPORT") or os.environ.get("TOOLRECALL_UDS_PATH")
    if env_path:
        return os.path.expanduser(env_path)
    return f"/run/user/{os.getuid()}/toolrecall.sock"


def _load_config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    cfg_path = _resolve_config_path()
    try:
        with cfg_path.open(encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            cfg.update({k: v for k, v in loaded.items() if k in DEFAULTS})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        log.debug("working-set: config unreadable (%s); using defaults (disabled)", exc)
    return cfg


def _uds(payload: dict[str, Any], timeout: float) -> dict[str, Any] | None:
    """One framed request on the ToolRecall socket; None on any failure."""
    sock_path = _resolve_socket_path()
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(sock_path)
            raw = json.dumps(payload).encode()
            sock.sendall(struct.pack("!I", len(raw)) + raw)
            head = sock.recv(4)
            if len(head) < 4:
                return None
            (length,) = struct.unpack("!I", head)
            chunks, got = [], 0
            while got < length:
                part = sock.recv(min(65536, length - got))
                if not part:
                    break
                chunks.append(part)
                got += len(part)
            body = b"".join(chunks)
            out = json.loads(body.decode()) if body else None
            return out if isinstance(out, dict) else None
        finally:
            sock.close()
    except (OSError, ValueError, struct.error) as exc:
        log.debug("working-set: daemon query failed (%s)", exc)
        return None


class WorkingSetEngine(ContextCompressor):
    """Compaction (inherited from host config) + clean-body eviction."""

    def __init__(self) -> None:
        super().__init__(model="")
        self._cfg = _load_config()
        self._clean: frozenset[str] = frozenset()
        self._clean_at = 0.0
        self._last_refusal = ""
        self._session = self._resolve_session()
        self._pid = os.getpid()
        self._install_agent_id()
        log.info(
            "working-set engine loaded (enabled=%s, target=%s, batch=%s, r=%s, session=%s)",
            self._cfg["enabled"],
            self._cfg["target_tokens"],
            self._cfg["min_batch_tokens"],
            self._cfg["cache_ratio"],
            self._session,
        )

    @property
    def name(self) -> str:
        """Must differ from the inherited ``compressor``: the host matches on it."""
        return "hermes-working-set"

    @staticmethod
    def _resolve_session() -> str:
        for key in _SESSION_ID_ENV:
            val = (os.environ.get(key) or "").strip()
            if val:
                return f"hermes:{val[:24]}"
        return "hermes"

    def _install_agent_id(self) -> None:
        try:
            if not os.environ.get("TOOLRECALL_AGENT_ID"):
                os.environ["TOOLRECALL_AGENT_ID"] = self._session
        except (OSError, ValueError) as exc:  # pragma: no cover
            log.debug("working-set: could not set TOOLRECALL_AGENT_ID (%s)", exc)

    def _refresh_clean(self) -> None:
        now = time.time()
        if now - self._clean_at < float(self._cfg["refresh_s"]):
            return
        self._clean_at = now
        resp = _uds(
            {"cmd": "context_get_dirty", "agent_id": self._session, "v": 1},
            float(self._cfg["uds_timeout_s"]),
        )
        if not resp:
            return
        inner = resp.get("result", resp)
        if not isinstance(inner, dict):
            return
        clean = inner.get("clean") or []
        if isinstance(clean, list):
            self._clean = frozenset(ws.normalize_path(str(p)) for p in clean if isinstance(p, str))

    def select_context(  # type: ignore[override]
        self,
        request_messages: list[dict],
        *,
        conversation_messages: list[dict] | None = None,
        incoming_message: dict | None = None,
        budget_tokens: int = 0,
    ) -> list[dict] | None:
        """Return the request with clean file bodies evicted, or None to leave it."""
        if not self._cfg.get("enabled"):
            return None
        try:
            self._refresh_clean()
            if not self._clean:
                return None
            target = int(self._cfg["target_tokens"] or 0) or None
            if budget_tokens and budget_tokens > 0:
                half = int(budget_tokens * 0.5)
                target = min(target or half, half)
            plan = ws.plan_eviction(
                request_messages,
                target_tokens=target,
                clean_paths=self._clean,
                cache_ratio=float(self._cfg["cache_ratio"]),
                min_batch_tokens=int(self._cfg["min_batch_tokens"]),
                protect_last=int(self._cfg["protect_last"]),
                expected_turns=int(self._cfg["expected_turns"]),
            )
            if not plan.allowed:
                self._log_decision(None, plan.reason)
                return None
            new_messages, stats = ws.apply_eviction(request_messages, plan)
            self._log_decision(stats, plan.reason)
            return new_messages
        except Exception:  # noqa: BLE001 - a context engine must never break a request
            log.debug("working-set: select_context failed", exc_info=True)
            return None

    def _log_decision(self, stats: dict[str, Any] | None, reason: str) -> None:
        try:
            decisions_path = _resolve_decisions_path()
            decisions_path.parent.mkdir(parents=True, exist_ok=True)
            if stats is None:
                if reason == self._last_refusal:
                    return
                self._last_refusal = reason
                record: dict[str, Any] = {
                    "ts": round(time.time(), 3),
                    "session": self._session,
                    "pid": self._pid,
                    "allowed": False,
                    "reason": reason,
                }
            else:
                self._last_refusal = ""
                record = {
                    "ts": round(time.time(), 3),
                    "session": self._session,
                    "pid": self._pid,
                    "allowed": True,
                    **stats,
                }
            with decisions_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except (OSError, TypeError, ValueError) as exc:
            log.debug("working-set: could not write decision log (%s)", exc)


def register(ctx: Any) -> None:
    """Plugin entry point: hand the engine to Hermes."""
    ctx.register_context_engine(WorkingSetEngine())
