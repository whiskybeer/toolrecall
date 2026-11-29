"""Regression tests for the 2026-11-18 independent review (small fixes).

Each class pins one finding so it cannot quietly come back.
"""

import io
import json
import struct
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

from toolrecall import client, transport


# ─── client fallback must fail closed on an empty allowlist ───────────────


class _DownClient:
    def send(self, payload, timeout=None):
        return {"error": "daemon_unavailable"}


@pytest.fixture
def daemon_down(monkeypatch):
    monkeypatch.setattr(client, "_get_client", lambda: _DownClient())


def _cfg(paths):
    return SimpleNamespace(mcp_allowed_paths=paths, mcp_allow_symlink_escapes=False)


class TestFallbackAllowlist:
    """Daemon default-denies when allowed_paths is empty; the fallback skipped the check."""

    @pytest.mark.parametrize("fn", ["cached_read", "refresh_file"])
    def test_empty_allowlist_denies(self, daemon_down, tmp_path, fn):
        f = tmp_path / "secret-notes.txt"
        f.write_text("not for the agent")
        with (
            mock.patch("toolrecall.config.load_config", return_value=_cfg([])),
            mock.patch.object(client, "_get_direct_cache") as direct,
        ):
            resp = getattr(client, fn)(str(f))
        assert "access denied" in resp["error"]
        direct.assert_not_called()

    @pytest.mark.parametrize("fn", ["cached_read", "refresh_file"])
    def test_path_outside_allowlist_denies(self, daemon_down, tmp_path, fn):
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        other = tmp_path / "other.txt"
        other.write_text("x")
        with (
            mock.patch("toolrecall.config.load_config", return_value=_cfg([str(allowed)])),
            mock.patch.object(client, "_get_direct_cache") as direct,
        ):
            resp = getattr(client, fn)(str(other))
        assert "access denied" in resp["error"]
        direct.assert_not_called()

    def test_path_inside_allowlist_still_reads(self, daemon_down, tmp_path):
        f = tmp_path / "ok.txt"
        f.write_text("fine")
        with (
            mock.patch("toolrecall.config.load_config", return_value=_cfg([str(tmp_path)])),
            mock.patch.object(client, "_get_direct_cache") as direct,
        ):
            direct.return_value.cached_read.return_value = {"content": "fine"}
            resp = client.cached_read(str(f))
        assert resp == {"content": "fine"}


# ─── oversized frames ─────────────────────────────────────────────────────


class _FakeSock:
    """Sends a 4-byte length prefix, then endless filler. Counts what was read."""

    def __init__(self, claimed_len):
        self._header = struct.pack("!I", claimed_len)
        self.consumed = 0

    def recv(self, n):
        if self._header:
            out, self._header = self._header[:n], self._header[n:]
            self.consumed += len(out)
            return out
        self.consumed += n
        return b"\0" * n


class TestOversizedFrames:
    def test_moderately_oversized_frame_is_drained_and_reported(self):
        size = transport._MAX_MSG_SIZE + 10
        sock = _FakeSock(size)
        assert transport.receive_message(sock) == {"error": "Message too large"}
        assert sock.consumed == 4 + size  # stream is back in sync

    def test_forged_huge_length_drops_the_connection_without_reading_it(self):
        sock = _FakeSock(transport._MAX_DRAIN_SIZE + 1)
        assert transport.receive_message(sock) is None
        assert sock.consumed == 4  # nothing beyond the prefix was read or buffered


# ─── update notice / hook interplay ───────────────────────────────────────


class TestUpdateNoticeChannel:
    def _run(self, argv):
        import toolrecall.cli as cli
        from toolrecall import updater

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(sys, "stderr", err),
            mock.patch.object(updater, "_update_enabled", return_value=True),
            mock.patch.object(updater, "check_for_update", return_value="9.9.9") as chk,
            mock.patch("toolrecall.config.load_config") as cfg,
        ):
            cfg.return_value.update_auto_apply = False
            cli._maybe_auto_update()
        return out.getvalue(), err.getvalue(), chk

    def test_notice_never_lands_on_stdout(self):
        out, err, chk = self._run(["toolrecall", "stats"])
        chk.assert_called_once()
        assert out == "", "stdout is machine-readable for stats/--json commands"
        assert "9.9.9 available" in err

    def test_hook_invocations_skip_the_check_entirely(self):
        out, err, chk = self._run(["toolrecall", "hook", "claude"])
        chk.assert_not_called()
        assert out == err == ""


# ─── Claude Code hook command ─────────────────────────────────────────────


class TestClaudeHookCommand:
    def test_default_is_an_absolute_interpreter_not_bare_python3(self):
        from toolrecall.adapters import claude_code

        cmd = claude_code.default_hook_command()
        assert not cmd.startswith("python3 ")
        assert cmd.startswith("/") or cmd.startswith("'/") or ":\\" in cmd
        cfg = claude_code.hooks_config()
        hooks = [h["hooks"][0]["command"] for h in cfg["hooks"]["PostToolUse"]]
        assert hooks == [cmd]

    def test_explicit_command_wins(self):
        from toolrecall.adapters import claude_code

        cfg = claude_code.hooks_config("/opt/x/tr-cc-hook")
        assert cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "/opt/x/tr-cc-hook"

    def test_print_config_uses_the_resolved_default(self, capsys):
        from toolrecall.adapters import claude_code

        assert claude_code.main(["print-config"]) == 0
        printed = json.loads(capsys.readouterr().out)
        cmd = printed["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        assert cmd == claude_code.default_hook_command()
