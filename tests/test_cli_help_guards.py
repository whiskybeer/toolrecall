"""Regression tests ensuring `toolrecall stop/setup --help` never execute side effects."""

from __future__ import annotations

import sys

import pytest

from toolrecall.cli import daemon as cli_daemon
from toolrecall.cli import setup as cli_setup


def test_cmd_stop_help_prints_usage_without_stopping(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["toolrecall", "stop", "--help"])
    monkeypatch.setattr(
        cli_daemon._cli_setup,
        "_revert_proxy_wiring",
        lambda: (_ for _ in ()).throw(AssertionError("should not revert on --help")),
    )
    cli_daemon.cmd_stop()
    out = capsys.readouterr().out
    assert "Usage: toolrecall stop" in out


def test_cmd_setup_help_prints_usage_without_running(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["toolrecall", "setup", "--help"])
    cli_setup.cmd_setup()
    out = capsys.readouterr().out
    assert "Usage: toolrecall setup" in out
