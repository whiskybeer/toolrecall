"""ToolRecall Daemon lifecycle tests (systemd-based).

Daemon is managed by systemd --user. These tests verify that:
- stop_daemon() falls back to PID file on Windows / no-systemd
- daemon_status() falls back to PID file on Windows / no-systemd
- The PID_FILE constant still exists for fallback compatibility
"""

import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

# Ensure the package is importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import toolrecall.daemon as daemon


class TestDaemonPIDFallback(unittest.TestCase):
    """Test that stop_daemon() and daemon_status() fall back to PID file."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tr_test_pid_")
        self.pid_file = os.path.join(self.tmpdir, "daemon.pid")
        # Patch PID_FILE to our temp path
        self._orig_pid_file = daemon.PID_FILE
        daemon.PID_FILE = self.pid_file
        # daemon_status()/stop_daemon() probe the live socket as source of
        # truth. Point the socket path at an empty temp dir so the tests are
        # hermetic (and don't depend on the production daemon being down).
        self._orig_sock_fn = daemon._default_socket_path
        daemon._default_socket_path = lambda: os.path.join(self.tmpdir, "no.sock")
        # CRITICAL hermeticity: stop_daemon() tries `systemctl --user stop
        # toolrecall-daemon` FIRST. Without stubbing, every test-suite run
        # STOPPED THE PRODUCTION DAEMON (observed 5× on 2026-09-06: unit
        # flapped at 18:14/18:27/18:35/18:48/19:04, each correlated with a
        # pytest run). Stub subprocess.run with a failing result so the
        # systemd path is inert and tests exercise the PID-file fallback —
        # which is exactly what this class claims to test.
        self._sp_patcher = patch(
            "toolrecall.daemon.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=1, stdout="inactive", stderr="stubbed"
            ),
        )
        self._sp_patcher.start()

    def tearDown(self):
        self._sp_patcher.stop()
        daemon.PID_FILE = self._orig_pid_file
        daemon._default_socket_path = self._orig_sock_fn
        # Clean up any leftover PID file
        if os.path.exists(self.pid_file):
            os.remove(self.pid_file)
        os.rmdir(self.tmpdir)

    def test_stop_daemon_no_pid_file(self):
        """stop_daemon prints 'not running' when no PID file exists."""
        import io
        from types import SimpleNamespace

        buf = io.StringIO()
        with (
            patch(
                "subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="")
            ),
            patch("sys.stdout", buf),
        ):
            daemon.stop_daemon()
        self.assertIn("not running", buf.getvalue().lower())

    def test_stop_daemon_stale_pid(self):
        """stop_daemon removes stale PID file in no-systemd fallback."""
        import io
        from types import SimpleNamespace

        with open(self.pid_file, "w") as f:
            f.write("999999999")
        buf = io.StringIO()
        with (
            patch(
                "subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="")
            ),
            patch("sys.stdout", buf),
        ):
            daemon.stop_daemon()
        self.assertFalse(os.path.exists(self.pid_file))
        self.assertIn("not running", buf.getvalue().lower())

    def test_daemon_status_no_pid_file(self):
        """daemon_status prints 'not running' when no PID file exists."""
        import io
        from types import SimpleNamespace

        buf = io.StringIO()
        with (
            patch(
                "subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="")
            ),
            patch("sys.stdout", buf),
        ):
            daemon.daemon_status()
        self.assertIn("not running", buf.getvalue().lower())

    def test_pid_file_constant_exists(self):
        """PID_FILE constant still exists for fallback compatibility."""
        self.assertTrue(hasattr(daemon, "PID_FILE"))
        self.assertIn("daemon.pid", daemon.PID_FILE)


class TestDaemonSingleInstanceLock(unittest.TestCase):
    """The flock-based single-instance lock that prevents daemon stacking.

    Regression test for the daemon-leak bug: `bind_socket` unconditionally
    unlinks/rebinds the socket path, so repeated `daemon` invocations could
    stack orphaned instances on fd 6. The flock guard is the atomic
    single-instance mechanism that stops this.
    """

    @classmethod
    def setUpClass(cls):
        cls._orig_pid_file = daemon.PID_FILE

    @classmethod
    def tearDownClass(cls):
        daemon.PID_FILE = cls._orig_pid_file

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tr_test_lock_")
        # Point PID_FILE at the tmpdir so lock files land here, not in ~/.toolrecall
        daemon.PID_FILE = os.path.join(self.tmpdir, "daemon.pid")
        self.sock_a = os.path.join(self.tmpdir, "a.sock")
        self.sock_b = os.path.join(self.tmpdir, "b.sock")

    def tearDown(self):
        daemon.PID_FILE = (
            self._orig_pid_file if hasattr(self, "_orig_pid_file") else daemon.PID_FILE
        )
        if os.path.exists(self.tmpdir):
            import shutil

            shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_acquire_then_block_same_socket(self):
        """A second acquire on the same socket is refused (dup daemon)."""
        fh1 = daemon._acquire_instance_lock(self.sock_a)
        self.assertIsNotNone(fh1)
        try:
            fh2 = daemon._acquire_instance_lock(self.sock_a)
            self.assertIsNone(fh2, "second daemon on same socket must be blocked")
        finally:
            fh1.close()

    def test_independent_locks_for_different_sockets(self):
        """E2E tests binding distinct temp sockets get their own lock."""
        fh1 = daemon._acquire_instance_lock(self.sock_a)
        fh2 = daemon._acquire_instance_lock(self.sock_b)
        try:
            self.assertIsNotNone(fh1)
            self.assertIsNotNone(fh2, "different socket must be independently lockable")
        finally:
            fh1.close()
            fh2.close()

    def test_lock_released_on_close(self):
        """Closing the lock file releases it (auto-release semantics)."""
        fh1 = daemon._acquire_instance_lock(self.sock_a)
        self.assertIsNotNone(fh1)
        fh1.close()
        fh2 = daemon._acquire_instance_lock(self.sock_a)
        self.assertIsNotNone(fh2, "should be re-acquirable after release")
        fh2.close()

    def test_lock_path_is_hash_scoped(self):
        """Distinct sockets map to distinct lock files."""
        p1 = daemon._instance_lock_path(self.sock_a)
        p2 = daemon._instance_lock_path(self.sock_b)
        self.assertNotEqual(p1, p2)
        # Same socket maps to same lock file
        p3 = daemon._instance_lock_path(self.sock_a)
        self.assertEqual(p1, p3)
        for p in (p1, p2):
            self.assertTrue(os.path.basename(p).startswith("daemon-"))
            self.assertTrue(p.endswith(".lck"))

    def test_release_unlinks_lock_file(self):
        """Graceful shutdown removes the lock file — no orphan accumulation."""
        fh1 = daemon._acquire_instance_lock(self.sock_a)
        self.assertIsNotNone(fh1)
        lock_path = daemon._instance_lock_path(self.sock_a)
        self.assertTrue(os.path.exists(lock_path), "lock file exists while held")
        # Simulate the SIGTERM path: global fh set, then _release_instance_lock()
        daemon._instance_lock_fh = fh1
        daemon._release_instance_lock()
        self.assertIsNone(daemon._instance_lock_fh)
        self.assertFalse(os.path.exists(lock_path), "lock file must be unlinked on release")
        # And the socket is immediately re-lockable (no stale-lock trap)
        fh2 = daemon._acquire_instance_lock(self.sock_a)
        self.assertIsNotNone(fh2, "re-acquire after unlink must succeed")
        daemon._instance_lock_fh = fh2
        daemon._release_instance_lock()

    def test_release_is_noop_without_lock(self):
        """Releasing when nothing is held must not raise."""
        daemon._instance_lock_fh = None
        daemon._release_instance_lock()
        self.assertIsNone(daemon._instance_lock_fh)


if __name__ == "__main__":
    unittest.main()
