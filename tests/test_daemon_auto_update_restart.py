"""An auto-updated daemon must exit in a way the shipped systemd units restart.

Review 2026-11-18: the update refresher called ``stop()``, ``start()`` returned,
``run_daemon`` fell off the end and the process exited 0 — and both shipped
units say ``Restart=on-failure``, which does not restart a clean exit. The new
version was installed but the daemon stayed down.
"""

import re
from pathlib import Path
from unittest import mock

import pytest

from toolrecall import daemon as daemon_mod

ROOT = Path(__file__).resolve().parent.parent


def _server():
    srv = daemon_mod.DaemonServer.__new__(daemon_mod.DaemonServer)
    srv._running = True
    srv.restart_requested = False
    srv.stopped = False

    def _stop():
        srv._running = False
        srv.stopped = True

    srv.stop = _stop
    return srv


def _run_refresher(srv, *, auto_apply=True, applied=True):
    cfg = mock.Mock(update_auto_apply=auto_apply)
    with (
        mock.patch.object(daemon_mod, "load_config", return_value=cfg),
        mock.patch("toolrecall.updater._update_enabled", return_value=True),
        mock.patch("toolrecall.updater.check_for_update", return_value="9.9.9"),
        mock.patch("toolrecall.updater._is_editable_install", return_value=False),
        mock.patch("toolrecall.updater.apply_update", return_value=applied) as apply_,
        mock.patch.object(daemon_mod.time, "sleep"),
    ):
        srv._run_update_refresher()
    return apply_


def test_successful_auto_update_requests_a_restart():
    srv = _server()
    apply_ = _run_refresher(srv)
    apply_.assert_called_once_with("9.9.9")
    assert srv.stopped and srv.restart_requested


def test_failed_update_keeps_the_daemon_running():
    srv = _server()
    # apply fails -> loop continues; stop the loop ourselves on the next sleep
    cfg = mock.Mock(update_auto_apply=True)
    calls = {"n": 0}

    def _sleep(_):
        calls["n"] += 1
        if calls["n"] > 61:
            srv._running = False

    with (
        mock.patch.object(daemon_mod, "load_config", return_value=cfg),
        mock.patch("toolrecall.updater._update_enabled", return_value=True),
        mock.patch("toolrecall.updater.check_for_update", return_value="9.9.9"),
        mock.patch("toolrecall.updater._is_editable_install", return_value=False),
        mock.patch("toolrecall.updater.apply_update", return_value=False),
        mock.patch.object(daemon_mod.time, "sleep", side_effect=_sleep),
    ):
        srv._run_update_refresher()
    assert not srv.restart_requested


def test_restart_request_becomes_a_non_zero_exit():
    srv = _server()
    srv.restart_requested = True
    with pytest.raises(SystemExit) as exc:
        daemon_mod._exit_if_restart_requested(srv)
    assert exc.value.code == daemon_mod.EXIT_RESTART_REQUESTED != 0


def test_no_request_means_no_exit():
    daemon_mod._exit_if_restart_requested(_server())  # must not raise


def test_shipped_units_restart_on_failure_only():
    """The contract this relies on: the shipped units restart on failure only."""
    cli_src = (ROOT / "toolrecall" / "cli" / "setup.py").read_text()
    units = [cli_src, (ROOT / "scripts" / "toolrecall-daemon.service").read_text()]
    for text in units:
        assert re.search(r"^Restart=on-failure\s*$", text, re.M)
