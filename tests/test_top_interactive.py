"""`toolrecall top` driven in a real pseudo-terminal: first frame, keys, clean exit.

The unit tests cover the data layer; these pin the behaviour that only exists in the
running curses loop: the loader thread must keep keys instant, long windows must
show "Loading" instead of blocking, and quitting must stop the thread.
"""

import os
import pty
import select
import sqlite3
import struct
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX pty")

ROOT = Path(__file__).resolve().parents[1]


class Top:
    """`toolrecall top` in a pty with an empty HOME (no daemon, no real logs)."""

    def __init__(self, tmp_path):
        home = tmp_path / "home"
        (home / ".toolrecall").mkdir(parents=True)
        db = home / ".toolrecall" / "cache.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE cache_stats (category TEXT PRIMARY KEY, hits INT, misses INT)")
        con.execute(
            "CREATE TABLE agent_cache_stats (agent_id TEXT, category TEXT, hits INT,"
            " misses INT, updated_at REAL)"
        )
        con.commit()
        con.close()
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", ""),
            "TERM": "xterm",
            "PYTHONPATH": str(ROOT),
            "TOOLRECALL_CACHE_DB": str(db),
            "TOOLRECALL_NO_UPDATE_CHECK": "1",
        }
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # child
            import fcntl
            import termios

            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
            os.chdir(ROOT)
            os.execve(sys.executable, [sys.executable, "-m", "toolrecall", "top"], env)
        self.out = b""

    def read_until(self, needle: bytes, timeout: float = 30.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if needle in self.out:
                return True
            r, _, _ = select.select([self.fd], [], [], 0.1)
            if r:
                try:
                    chunk = os.read(self.fd, 65536)
                except OSError:
                    return needle in self.out
                if not chunk:
                    break
                self.out += chunk
        return needle in self.out

    def send(self, key: bytes) -> None:
        os.write(self.fd, key)

    def quit(self, timeout: float = 15.0):
        """Press q; return the exit code, or None if it did not exit in time."""
        self.send(b"q")
        end = time.time() + timeout
        while time.time() < end:
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                return os.waitstatus_to_exitcode(status)
            self.read_until(b"\0", 0.1)  # keep draining the pty
        os.kill(self.pid, 9)
        os.waitpid(self.pid, 0)
        return None


@pytest.fixture
def top(tmp_path):
    t = Top(tmp_path)
    yield t
    try:
        os.kill(t.pid, 9)
        os.waitpid(t.pid, 0)
    except (ProcessLookupError, ChildProcessError):
        pass


def test_top_draws_the_summary_and_quits_cleanly(top):
    assert top.read_until(b"WHAT TOOLRECALL DID FOR YOU")
    assert top.read_until(b"last 24h")
    assert top.quit() == 0  # the loader thread must not keep the process alive


def test_loop_stays_responsive_while_a_long_window_loads(top):
    """Cycle to the 'total' window (the slow one), then switch views: the new view
    must draw within seconds, i.e. keys are never queued behind the data load.

    (Curses repaints only changed characters, so the header text itself is not a
    reliable thing to match in the byte stream; the next view's body is.)
    """
    assert top.read_until(b"last 24h")
    for _ in range(3):  # day -> week -> month -> total
        top.send(b"p")
    top.send(b"2")
    assert top.read_until(b"recent access log", timeout=10)
    assert top.quit() == 0


def test_view_keys_switch_views(top):
    assert top.read_until(b"WHAT TOOLRECALL DID FOR YOU")
    for key, marker in ((b"2", b"recent access log"), (b"3", b"daily savings trend")):
        top.send(key)
        assert top.read_until(marker, timeout=15), marker
    assert top.quit() == 0
