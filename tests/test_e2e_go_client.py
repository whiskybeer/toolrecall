"""The Go client (`go-client/`, the `tr` binary) against a real hermetic daemon.

The README offers `tr` as the access path for non-Python agents and shells,
but nothing exercised it: its socket default had drifted from the Python
resolver (fixed 2026-11-19, pinned by go-client/main_test.go). This builds the
binary and checks the wire protocol end to end. Skipped where `go` is absent.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain not installed"),
]

GO_CLIENT = Path(__file__).resolve().parent.parent / "go-client"


@pytest.fixture(scope="module")
def tr_binary(tmp_path_factory):
    out = tmp_path_factory.mktemp("go-client") / "tr"
    env = dict(os.environ, GOFLAGS="-mod=mod", CGO_ENABLED="0")
    subprocess.run(
        ["go", "build", "-o", str(out), "."],
        cwd=GO_CLIENT,
        env=env,
        check=True,
        capture_output=True,
        timeout=300,
    )
    return out


def test_go_client_pings_a_hermetic_daemon(tr_binary):
    from tests.e2e_helpers import E2EDaemon

    daemon = E2EDaemon()
    daemon.start()
    try:
        env = dict(os.environ, TOOLRECALL_TRANSPORT=daemon.socket_path)
        r = subprocess.run(
            [str(tr_binary), "ping"], env=env, capture_output=True, text=True, timeout=30
        )
    finally:
        daemon.stop()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Daemon: RUNNING" in r.stdout, r.stdout


def test_go_client_reports_a_missing_daemon(tr_binary, tmp_path):
    env = dict(os.environ, TOOLRECALL_TRANSPORT=str(tmp_path / "nobody-listens.sock"))
    r = subprocess.run(
        [str(tr_binary), "ping"], env=env, capture_output=True, text=True, timeout=30
    )
    assert r.returncode == 1
    assert "NOT RUNNING" in r.stdout
