# Copyright (c) 2026 Robin Schultka
# SPDX-License-Identifier: MIT
# Source: https://github.com/whiskybeer/toolrecall
"""Stub an unchanged-file re-read in an agent process — Lever 1 (shim surface).
The bridge stub (``mcp_bridge`` via ``stub_core``) only covers MCP-tool reads.
The HIGHEST-frequency re-read path on agent boxes is the shim (Hermes native
``read_file`` → ``open('rb')``). This module binds the SHARED stub state
machine (``stub_core.FileStubSession`` — one contract, one test surface) to
the shim process: second+ native read of an UNCHANGED file within TTL →
caller gets a one-line stub instead of full content, counted via the daemon's
``dedup_tokens`` counter (mcp_dedup category — same measured tier as the
bridge stub).

TTL resolution (env > config > default, same order as the rest of the config
contract): ``TOOLRECALL_SHIM_STUB_TTL`` env var → ``[shim].stub_ttl`` in
toolrecall.toml (loaded lazily on first stub decision — the shim imports at
every Python process start via ``tr_shim.pth`` and must not pay a config
parse for processes that never read an agent file) → 300s default. The TTL
guards the AGENT-memory axis (harness compaction), not disk staleness — the
cache's mtime+size gate already proves disk content current. See
``stub_core`` module docstring for the full rationale.

Safety contract (identical to the bridge — enforced in stub_core):
  - only in agent processes (``is_agent`` gate, same AND-gate as tagging)
  - only read-only modes, only cache HITs, only byte-lossless content
  - TTL default 300s: after that, re-send full content — a harness may have
    compacted the earlier copy; blind stubs strand the agent
  - max 2 consecutive stubs per path, then 1 full re-send (compaction armor)
  - changed content (digest) → full send, state re-arms
  - opt-out: ``TOOLRECALL_SHIM_STUB=0`` env kills it (default ON for agents)
  - write/invalidation reset: ``cache.invalidate_file`` calls ``reset_path``
    IN THE CALLING PROCESS (daemon-side resets cannot reach this process —
    process-local state by design). A native write is covered regardless:
    changed mtime → cache miss → fresh read → digest compare re-arms.
  - thread-safe (lock), process-local state (per-process like the bridge)
  - counting is fire-and-forget via daemon cmd ``dedup_tokens`` (never breaks
    a read; daemon down => stub still works, count lost, logged at debug)

NOT stubbed: writes (w/a/x/+), non-agent processes, skip-prefix paths,
infra reads (excluded by the same gates as serving).
"""

from __future__ import annotations

from toolrecall.lazylog import get_logger
import os
import threading

from toolrecall.stub_core import FileStubSession, note_agent

log = get_logger("toolrecall.shim_stub")

# ─── Config ──────────────────────────────────────────────────────────────────

_DISABLE_VALUES = ("0", "false", "no", "off")
# Kept for introspection/back-compat; the authoritative disable check runs at
# call time in maybe_stub (a kill switch set after process start must work).
_ENABLED = os.environ.get("TOOLRECALL_SHIM_STUB", "1") not in _DISABLE_VALUES

_DEFAULT_TTL_S = 300.0
_DEFAULT_MAX_CONSECUTIVE = 5  # 6th read in a row gets full content (compaction armor)
_MIN_CHARS = 800  # same floor as request-dedup min_chars

_lock = threading.Lock()
_instance: FileStubSession | None = None

# Decline ledger batching: a declined repeat is far more frequent than a stub
# (every repeat the rails withhold), so it must not cost a daemon round-trip
# per read. Same shape as the shim's local-hit batcher: flush at N entries or
# after a short delay, whichever comes first. Best-effort by design.
_DECLINE_FLUSH_AT = 16
_DECLINE_FLUSH_DELAY_S = 2.0
_decline_lock = threading.Lock()
_decline_pending: list[dict] = []
_decline_timer: threading.Timer | None = None


def _agent_for_counter() -> str:
    """Identity for the measured-tier counter: env first, then shim detection.

    Same precedence as the MCP bridge. Without it the ``dedup_tokens`` row lands
    with ``agent_id = NULL`` and the stub is unattributable — which is exactly
    how shim-origin stubs were showing up in the ledger.
    """
    explicit = (
        os.environ.get("TOOLRECALL_AGENT_ID") or os.environ.get("TOOLRECALL_AGENT") or ""
    ).strip()
    if explicit:
        return explicit
    try:
        from toolrecall.shim import _agent_identity

        return (_agent_identity() or "").strip()
    except Exception:
        return ""


def _counter(tokens: int, path: str, note: str = "") -> None:
    """Measured-tier counter: fire-and-forget daemon cmd (stub_core calls this)."""
    from toolrecall.transport import DEFAULT_PATH as _dp
    from toolrecall.transport import TransportClient as _tc

    payload = {
        "cmd": "dedup_tokens",
        "tokens": int(tokens),
        "path": path,
        # Provenance: which surface produced this stub. Lands in
        # access_log.client so a consumer can split emitters without a
        # path list (no schema change — the column already exists).
        "client": "stub:shim",
    }
    who = _agent_for_counter()
    if who:
        payload["agent_id"] = who
    _tc(_dp).send(payload, timeout=2.0)


def _decline(reason: str, path: str, tokens: int) -> None:
    """Queue one declined repeat read (funnel loss side). Never raises."""
    if not path or tokens <= 0:
        return
    batch = None
    try:
        entry = {"path": path, "reason": reason, "tokens": int(tokens)}
        who = _agent_for_counter()
        if who:
            entry["agent_id"] = who
        with _decline_lock:
            global _decline_timer
            _decline_pending.append(entry)
            if len(_decline_pending) >= _DECLINE_FLUSH_AT:
                batch = list(_decline_pending)
                _decline_pending.clear()
            elif _decline_timer is None:
                timer = threading.Timer(_DECLINE_FLUSH_DELAY_S, _decline_flush_pending)
                timer.daemon = True
                _decline_timer = timer
                timer.start()
    except Exception:  # noqa: BLE001
        return
    if batch:
        _decline_flush(batch)


def _decline_flush_pending() -> None:
    global _decline_timer
    with _decline_lock:
        _decline_timer = None
        if not _decline_pending:
            return
        batch = list(_decline_pending)
        _decline_pending.clear()
    _decline_flush(batch)


def _decline_flush(batch: list[dict]) -> None:
    """Send a decline batch. Best-effort: never raises, never retries."""
    try:
        from toolrecall.transport import DEFAULT_PATH as _dp
        from toolrecall.transport import TransportClient as _tc

        _tc(_dp).send({"cmd": "stub_declined", "entries": batch}, timeout=2.0)
    except Exception:
        log.debug("stub decline batch failed", exc_info=True)


def _resolve_ttl() -> float:
    """env > [shim].stub_ttl config > default. Invalid values fall back."""
    raw = (os.environ.get("TOOLRECALL_SHIM_STUB_TTL") or "").strip()
    if raw:
        try:
            v = float(raw)
            if v >= 0:
                return v
        except ValueError:
            log.debug("TOOLRECALL_SHIM_STUB_TTL=%r is not a number", raw)
    try:
        # Lazy import + lazy load: this module is imported by the shim in
        # EVERY Python process (tr_shim.pth); a config parse must only be
        # paid by processes that actually reach a stub decision.
        from toolrecall.config import load_config

        v = float(load_config().shim_stub_ttl)
        if v >= 0:
            return v
    except Exception:  # noqa: BLE001 — config is optional for the shim
        log.debug("stub TTL config resolution failed", exc_info=True)
    return _DEFAULT_TTL_S


def _resolve_max_consecutive() -> int:
    """env > [shim].stub_max_consecutive config > default. Invalid values fall back."""
    raw = (os.environ.get("TOOLRECALL_SHIM_STUB_MAX_CONSECUTIVE") or "").strip()
    if raw:
        try:
            v = int(raw)
            if v >= 0:
                return v
        except ValueError:
            log.debug("TOOLRECALL_SHIM_STUB_MAX_CONSECUTIVE=%r is not a number", raw)
    try:
        from toolrecall.config import load_config

        v = int(load_config().shim_stub_max_consecutive)
        if v >= 0:
            return v
    except Exception:
        log.debug("stub max_consecutive config resolution failed", exc_info=True)
    return _DEFAULT_MAX_CONSECUTIVE


# Re-entrancy kill-switch (per-thread, mirroring shim.py's own guard): True
# while this thread is inside a stub decision. A stub decision must NEVER run
# code that calls open() again — if builtins.open is shim-patched, that open
# re-enters maybe_stub. The lock-only fix in instance() is not sufficient
# alone: after instance() is built, the counter_fn sends over the transport
# and future code inside FileStubSession could open files too. This flag
# makes the recursion structurally impossible. Thread-local (not global):
# another thread's in-flight stub window must not suppress independent
# agent reads; a re-entrant open happens on the SAME thread by construction.
_reentrant = threading.local()


def _reentrancy_active() -> bool:
    return getattr(_reentrant, "active", False)


def instance() -> FileStubSession:
    """The process-global shim stub session (lazy: built on first decision).

    Re-entrancy safe: lazy init calls load_config(), which opens the config
    file — and if builtins.open is shim-patched (full suites run shim tests
    in one process), that open() re-enters maybe_stub. The per-thread guard
    short-circuits that recursion to "serve content, no stub state" BEFORE
    the lock is touched, so a non-reentrant self-deadlock is impossible and
    direct instance() callers (reset_path, tests) are covered too. The lock
    guards only the check-and-set; TTL resolution happens outside it.
    """
    global _instance
    if _instance is not None:
        return _instance
    if _reentrancy_active():
        # We are inside our own open() during lazy init: never recurse.
        # Return a temporary placeholder without clobbering config resolution
        # on the outermost call.
        return FileStubSession(
            ttl_s=0.0 if not _ENABLED else _DEFAULT_TTL_S,
            max_consecutive=_DEFAULT_MAX_CONSECUTIVE,
            min_chars=_MIN_CHARS,
            note_fn=note_agent,
            counter_fn=_counter,
            decline_fn=_decline,
        )
    # Outermost window: set the re-entrancy guard while resolving config so
    # any open() inside load_config() short-circuits cleanly without deadlocking.
    _reentrant.active = True
    try:
        resolved = 0.0 if not _ENABLED else _resolve_ttl()
        resolved_max_consecutive = _resolve_max_consecutive()
    finally:
        _reentrant.active = False
    with _lock:
        if _instance is None:
            _instance = FileStubSession(
                # TOOLRECALL_SHIM_STUB=0 → ttl 0 → core no-op (belt);
                # maybe_stub's call-time check is the braces.
                ttl_s=resolved,
                max_consecutive=resolved_max_consecutive,
                min_chars=_MIN_CHARS,
                note_fn=note_agent,
                counter_fn=_counter,
                decline_fn=_decline,
            )
    return _instance


def maybe_stub(path: str, content: str, is_agent: bool, lossless: bool) -> str | None:
    """Return a stub string if this read should be stubbed, else None.

    Called with the FULL content the shim was about to serve. None means
    "serve the content as usual" (and registers it as a full send).
    Kill switch ``TOOLRECALL_SHIM_STUB`` is honored at CALL time (a disable
    set after process start must take effect — the value is read per call).
    """
    if os.environ.get("TOOLRECALL_SHIM_STUB", "1") in _DISABLE_VALUES:
        return None
    if _reentrancy_active():
        # We are inside our own open() (config load, transport send…):
        # serve the content, touch no stub state. The re-entrant read is
        # by definition toolrecall's own infrastructure, never agent traffic.
        return None
    inst = instance()
    _reentrant.active = True
    try:
        return inst.maybe_stub(path, content, is_agent=is_agent, lossless=lossless)
    finally:
        _reentrant.active = False


def reset_path(path: str) -> None:
    """Clear stub state for a path (called when the file is written/patched)."""
    instance().reset_path(path)


def reset_all() -> None:
    instance().reset_all()


# A short-lived process can exit before the decline timer fires; flush what is
# pending at interpreter teardown so the funnel's loss side is not silently lost.
try:  # pragma: no cover - interpreter teardown
    import atexit as _atexit

    _atexit.register(_decline_flush_pending)
except Exception:  # pragma: no cover
    log.debug("atexit register failed", exc_info=True)
