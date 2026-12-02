"""One release gate per machine: flock, wait, and a loud warning.

The suite is one single-threaded pytest process over ~2900 tests, so two gates
do not go twice as fast: they share the machine's cores and each one stretches
(the same 264-test slice measured 106 s at load ~7 against 34-41 s at load ~5).
The lock therefore lives *inside* pytest, not in the Makefile, so that a
hand-run ``pytest tests/``, a gate in another checkout and an agent session all
contend for the same lock file.

Design notes:

* ``fcntl.flock`` rather than a bare PID file: the kernel drops the lock when the
  holder exits, so ``kill -9`` or a crash never leaves a stale lock that blocks
  the machine forever. The lock file itself is only metadata.
* The fd is opened ``O_CLOEXEC`` and the holder exports
  ``TOOLRECALL_GATE_LOCK_HELD``, so a pytest started from inside a locked gate
  (a test spawning one, a nested harness) inherits the lock instead of
  deadlocking against its own parent.
* Waiting is loud: the holder's pid, checkout, age and command go to stderr, and
  the warning repeats while the wait continues.
* Locking must never fail a gate: if the lock file cannot be created or flock is
  unavailable, warn once and run unlocked — but say so.
"""

from __future__ import annotations

import atexit
import errno
import fcntl
import os
import sys
import time

LOCK_ENV = "TOOLRECALL_GATE_LOCK"
WAIT_ENV = "TOOLRECALL_GATE_LOCK_WAIT"
HELD_ENV = "TOOLRECALL_GATE_LOCK_HELD"
OPTOUT_ENV = "TOOLRECALL_NO_GATE_LOCK"

DEFAULT_LOCK = "/tmp/toolrecall-gate.lock"
DEFAULT_WAIT = 7200.0
_ANNOUNCE_EVERY = 60.0
_POLL = 0.5


class GateLockTimeout(RuntimeError):
    """A gate waited out TOOLRECALL_GATE_LOCK_WAIT and gave up."""


def _say(message: str) -> None:
    sys.stderr.write(message.rstrip() + "\n")
    sys.stderr.flush()


def lock_path() -> str:
    return os.environ.get(LOCK_ENV) or DEFAULT_LOCK


def wait_seconds() -> float:
    """Seconds to queue for a running gate; 0 means fail fast, never queue."""
    raw = os.environ.get(WAIT_ENV)
    if not raw:
        return DEFAULT_WAIT
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_WAIT


def holder() -> dict[str, str]:
    """Read the holder metadata left in the lock file (best effort)."""
    info: dict[str, str] = {}
    try:
        with open(lock_path(), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                key, _, value = line.strip().partition("=")
                if key and value:
                    info[key] = value
    except OSError:
        pass
    return info


def describe(info: dict[str, str] | None = None) -> str:
    """Human-readable holder block for warnings and status output."""
    info = holder() if info is None else info
    if not info:
        return "  holder: unknown (lock file carries no metadata)"
    age = ""
    try:
        age = f", running {max(0.0, time.time() - float(info['started'])):.0f}s"
    except (KeyError, ValueError):
        pass
    return (
        f"  holder: pid {info.get('pid', '?')} in {info.get('cwd', '?')}{age}\n"
        f"  command: {info.get('cmd', '?')}"
    )


class GateLock:
    """Exclusive, machine-wide gate lock for the lifetime of one pytest run."""

    def __init__(self, path: str | None = None, wait: float | None = None) -> None:
        self.path = path or lock_path()
        self.wait = wait_seconds() if wait is None else float(wait)
        self.waited = 0.0
        self._fd: int | None = None

    # ── internals ──────────────────────────────────────────────────────────
    def _write_holder(self) -> None:
        assert self._fd is not None
        payload = (
            f"pid={os.getpid()}\n"
            f"started={time.time():.0f}\n"
            f"cwd={os.getcwd()}\n"
            f"cmd={' '.join(sys.argv)}\n"
        ).encode("utf-8", "replace")
        try:
            os.ftruncate(self._fd, 0)
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, payload)
        except OSError:
            pass

    def _close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    # ── public ─────────────────────────────────────────────────────────────
    def acquire(self) -> bool:
        """Take the gate lock, waiting loudly for a running gate.

        Returns True when this process holds the lock. Returns False when the
        caller asked to skip it (opt-out or inherited lock) or when the lock
        infrastructure is unusable — a gate must never fail because of the lock.
        """
        if os.environ.get(OPTOUT_ENV):
            return False
        if os.environ.get(HELD_ENV):
            # Started from inside an already-locked gate: inheriting the lock is
            # the intent, re-acquiring it would deadlock against the parent.
            return False

        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
        except OSError as exc:
            _say(f"gate-lock: cannot use {self.path} ({exc.strerror}) — running UNLOCKED")
            return False
        self._fd = fd

        wait_started = 0.0
        announced_at = 0.0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    _say(f"gate-lock: flock failed ({exc.strerror}) — running UNLOCKED")
                    self._close()
                    return False
                now = time.monotonic()
                if not wait_started:
                    wait_started = now
                    announced_at = now - _ANNOUNCE_EVERY  # warn on the first poll
                if now - announced_at >= _ANNOUNCE_EVERY:
                    if self.wait > 0:
                        header = "gate-lock: ANOTHER GATE IS RUNNING — waiting for it to finish"
                        budget = (
                            f"\n  waiting: {now - wait_started:.0f}s of {self.wait:.0f}s"
                            f" ({WAIT_ENV} to change, {OPTOUT_ENV}=1 to skip)"
                        )
                    else:
                        header = f"gate-lock: ANOTHER GATE IS RUNNING — {WAIT_ENV}=0, not queueing"
                        budget = f"\n  ({WAIT_ENV} to queue, {OPTOUT_ENV}=1 to skip the check)"
                    _say(header + "\n" + describe() + f"\n  lock: {self.path}" + budget)
                    announced_at = now
                # wait <= 0 means "do not queue": fail fast instead of hanging.
                if self.wait <= 0 or now - wait_started >= self.wait:
                    self._close()
                    gave_up = (
                        f"after waiting {now - wait_started:.0f}s"
                        if self.wait > 0
                        else f"and {WAIT_ENV}=0 (not queueing)"
                    )
                    raise GateLockTimeout(
                        f"another gate is still running {gave_up}\n"
                        + describe()
                        + f"\n  lock: {self.path}"
                    )
                time.sleep(_POLL)

        self._write_holder()
        os.environ[HELD_ENV] = str(os.getpid())
        atexit.register(self.release)
        if wait_started:
            self.waited = time.monotonic() - wait_started
            _say(f"gate-lock: previous gate finished after {self.waited:.0f}s — starting")
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            os.ftruncate(self._fd, 0)  # drop stale metadata before unlocking
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._close()
        os.environ.pop(HELD_ENV, None)


def report() -> int:
    """Print whether a gate is running right now (exit status always 0)."""
    path = lock_path()
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    except OSError as exc:
        print(f"gate: unknown — cannot open {path} ({exc.strerror})")
        return 0
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                print(f"gate: RUNNING — {path} is held")
                print(describe())
                return 0
            print(f"gate: unknown — flock failed ({exc.strerror})")
            return 0
        fcntl.flock(fd, fcntl.LOCK_UN)
        print(f"gate: idle — no gate running (lock {path})")
        return 0
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
