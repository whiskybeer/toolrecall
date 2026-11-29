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
    "trigger_tokens": None,
    "min_batch_tokens": 40_000,
    "cache_ratio": 0.36,
    "protect_last": 2,
    "expected_turns": 1,
    "refresh_s": 15.0,
    "uds_timeout_s": 0.6,
    "evict_ephemeral": False,
    "evict_superseded_files": False,
    "evict_tool_inputs": False,
    "min_ephemeral_chars": 1024,
    "evict_dir": "",
}

_READ_TOOL_NAMES = frozenset({"read_file", "Read", "cached_read", "read", "view_file"})
_WRITE_TOOL_NAMES = frozenset({"write_file", "patch", "edit_file", "Write", "Edit", "MultiEdit"})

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


def _resolve_state_path() -> Path:
    explicit = os.environ.get("TOOLRECALL_WORKING_SET_STATE")
    if explicit:
        return Path(os.path.expanduser(explicit))
    data_dir = os.environ.get("TOOLRECALL_DATA_DIR")
    if data_dir:
        return Path(os.path.expanduser(data_dir)) / "working_set_state.json"
    return _resolve_decisions_path().with_name("working_set_state.json")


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
        self._daemon_clean: frozenset[str] = frozenset()
        self._daemon_dirty: frozenset[str] = frozenset()
        self._local_clean: set[str] = set()
        self._local_dirty: set[str] = set()
        self._clean_at = 0.0
        self._last_refusal = ""
        self._sticky_evictions: dict[str, str] = {}
        self._sticky_mtime: float = -1.0
        self._session = self._resolve_session()
        self._pid = os.getpid()
        self._install_agent_id()
        log.info(
            "working-set engine loaded (enabled=%s, target=%s, trigger=%s, batch=%s, "
            "r=%s, evict_ephemeral=%s, session=%s)",
            self._cfg["enabled"],
            self._cfg["target_tokens"],
            self._cfg["trigger_tokens"],
            self._cfg["min_batch_tokens"],
            self._cfg["cache_ratio"],
            self._cfg["evict_ephemeral"],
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

    def _recompute_clean(self) -> None:
        self._clean = frozenset(
            ((self._daemon_clean - self._daemon_dirty) | self._local_clean)
            - self._local_dirty
            - self._daemon_dirty
        )

    def on_tool_result(
        self,
        tool_name: str = "",
        args: Any = None,
        result: Any = None,
        session_id: str = "",
        **kwargs: Any,
    ) -> None:
        """Observe read/edit calls natively inside Hermes without needing a .pth shim."""
        if not isinstance(args, dict):
            return None
        raw_path = args.get("path") or args.get("file_path") or args.get("filename")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None
        norm = ws.normalize_path(raw_path)
        if not norm:
            return None
        if tool_name in _WRITE_TOOL_NAMES:
            self._local_dirty.add(norm)
            self._local_clean.discard(norm)
            self._recompute_clean()
        elif tool_name in _READ_TOOL_NAMES:
            if norm not in self._local_dirty and norm not in self._daemon_dirty:
                self._local_clean.add(norm)
                self._recompute_clean()
        return None

    def _refresh_clean(self) -> None:
        now = time.time()
        if now - self._clean_at < float(self._cfg["refresh_s"]):
            self._recompute_clean()
            return
        self._clean_at = now
        resp = _uds(
            {"cmd": "context_get_dirty", "agent_id": self._session, "v": 1},
            float(self._cfg["uds_timeout_s"]),
        )
        if not resp:
            self._recompute_clean()
            return
        inner = resp.get("result", resp)
        if not isinstance(inner, dict):
            self._recompute_clean()
            return
        clean = inner.get("clean") or []
        dirty = inner.get("dirty") or []
        if isinstance(clean, list):
            self._daemon_clean = frozenset(
                ws.normalize_path(str(p)) for p in clean if isinstance(p, str)
            )
        if isinstance(dirty, list):
            self._daemon_dirty = frozenset(
                ws.normalize_path(str(p)) for p in dirty if isinstance(p, str)
            )
        self._recompute_clean()

    def _load_sticky_state(self) -> None:
        state_path = _resolve_state_path()
        try:
            st = state_path.stat()
        except OSError:
            return
        if st.st_mtime == self._sticky_mtime:
            return
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(loaded, dict):
            for k, v in loaded.items():
                if isinstance(k, str) and isinstance(v, str):
                    self._sticky_evictions[k] = v
        self._sticky_mtime = st.st_mtime

    def _save_sticky_state(self) -> None:
        state_path = _resolve_state_path()
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            if len(self._sticky_evictions) > 4000:
                items = list(self._sticky_evictions.items())[-4000:]
                self._sticky_evictions = dict(items)
            tmp_path = state_path.with_name(f"{state_path.name}.tmp.{os.getpid()}")
            tmp_path.write_text(
                json.dumps(self._sticky_evictions, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp_path, state_path)
            self._sticky_mtime = state_path.stat().st_mtime
        except (OSError, TypeError, ValueError) as exc:
            log.debug("working-set: could not write sticky state (%s)", exc)

    def select_context(  # type: ignore[override]
        self,
        request_messages: list[dict],
        *,
        conversation_messages: list[dict] | None = None,
        incoming_message: dict | None = None,
        budget_tokens: int = 0,
    ) -> list[dict] | None:
        """Return the request with clean/superseded file and stale ephemeral bodies evicted."""
        if not self._cfg.get("enabled"):
            return None
        try:
            self._load_sticky_state()
            working_msgs, replayed = ws.apply_sticky_evictions(
                request_messages, self._sticky_evictions
            )
            self._refresh_clean()
            evict_eph = bool(self._cfg.get("evict_ephemeral"))
            evict_sup = bool(self._cfg.get("evict_superseded_files"))
            evict_inputs = bool(self._cfg.get("evict_tool_inputs"))
            min_eph = int(self._cfg.get("min_ephemeral_chars") or 1024)
            tx_clean = (
                ws.transcript_clean_paths(working_msgs) - self._local_dirty - self._daemon_dirty
            )
            eff_clean = self._clean | tx_clean
            if not eff_clean and not evict_eph and not evict_sup and not evict_inputs:
                return working_msgs if replayed > 0 else None
            target = int(self._cfg["target_tokens"] or 0) or None
            if budget_tokens and budget_tokens > 0:
                half = int(budget_tokens * 0.5)
                target = min(target or half, half)
            trig_raw = self._cfg.get("trigger_tokens")
            trig = int(trig_raw) if trig_raw not in (None, "", 0) else None
            plan = ws.plan_eviction(
                working_msgs,
                target_tokens=target,
                trigger_tokens=trig,
                clean_paths=eff_clean,
                cache_ratio=float(self._cfg["cache_ratio"]),
                min_batch_tokens=int(self._cfg["min_batch_tokens"]),
                protect_last=int(self._cfg["protect_last"]),
                expected_turns=int(self._cfg["expected_turns"]),
                evict_ephemeral=evict_eph,
                min_ephemeral_chars=min_eph,
                evict_superseded_files=evict_sup,
                evict_tool_inputs=evict_inputs,
                min_tool_input_chars=int(self._cfg.get("min_ephemeral_chars") or 384),
            )
            if not plan.allowed:
                self._log_decision(None, plan.reason)
                return working_msgs if replayed > 0 else None
            evict_dir = str(self._cfg.get("evict_dir") or "").strip() or None
            new_messages, stats = ws.apply_eviction(
                working_msgs,
                plan,
                evict_dir=evict_dir,
            )
            evicted_map = stats.pop("evicted_map", {})
            if isinstance(evicted_map, dict) and evicted_map:
                for k, v in evicted_map.items():
                    if isinstance(k, str) and isinstance(v, str):
                        self._sticky_evictions[k] = v
                self._save_sticky_state()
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
    """Plugin entry point: hand the engine to Hermes and observe tool results."""
    engine = WorkingSetEngine()
    ctx.register_context_engine(engine)
    if hasattr(ctx, "register_hook"):
        ctx.register_hook("transform_tool_result", engine.on_tool_result)
