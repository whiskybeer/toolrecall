"""Tests for toolrecall.updater — opt-out auto-updater (default ON)."""

import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from toolrecall import updater  # noqa: E402


@contextmanager
def _update_check_env(value=None):
    """Run with TOOLRECALL_UPDATE_CHECK removed (value=None) or set.

    conftest sets TOOLRECALL_UPDATE_CHECK=0 suite-wide; tests that exercise
    the enabled path pop it (patch.dict restores on exit).
    """
    with patch.dict(os.environ):
        if value is None:
            os.environ.pop("TOOLRECALL_UPDATE_CHECK", None)
        else:
            os.environ["TOOLRECALL_UPDATE_CHECK"] = value
        yield


class _StateIsolated(unittest.TestCase):
    """Point the updater's state file at a per-test temp path."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_path = os.path.join(self._tmp.name, "state.json")
        env = patch.dict(
            os.environ,
            {"TOOLRECALL_UPDATE_STATE": self.state_path, "TOOLRECALL_UPDATE_CHECK": "1"},
        )
        env.start()
        self.addCleanup(env.stop)

    def _state(self):
        with open(self.state_path) as f:
            return json.load(f)


class TestIndexPinning(unittest.TestCase):
    """F2: the auto-updater's install is pinned to one index (supply-chain)."""

    def test_pip_index_args_default_pypi(self):
        from toolrecall.updater import _pip_index_args

        with _update_check_env("1"):
            os.environ.pop("TOOLRECALL_UPDATE_INDEX_URL", None)
            args = _pip_index_args()
        self.assertIn("--index-url", args)
        self.assertEqual(args[args.index("--index-url") + 1], "https://pypi.org/simple")
        self.assertIn("--no-cache-dir", args)

    def test_pip_index_args_env_override(self):
        from toolrecall.updater import _pip_index_args

        with patch.dict(
            os.environ, {"TOOLRECALL_UPDATE_INDEX_URL": "https://mirror.example/simple"}
        ):
            args = _pip_index_args()
        self.assertEqual(args[args.index("--index-url") + 1], "https://mirror.example/simple")

    def test_pip_index_args_config_override(self):
        import toolrecall.config as config_mod
        from toolrecall.updater import _pip_index_args

        cfg = config_mod.Config.__new__(config_mod.Config)
        cfg._data = {"update": {"index_url": "https://internal-mirror.example/simple"}}
        with patch("toolrecall.config.load_config", return_value=cfg):
            args = _pip_index_args()
        self.assertEqual(
            args[args.index("--index-url") + 1], "https://internal-mirror.example/simple"
        )

    def test_apply_update_command_includes_pin(self):
        """The actual pip invocation carries the pinned index flags."""
        captured = {}

        class FakeCompleted:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return FakeCompleted()

        import toolrecall.config as config_mod

        with _update_check_env("1"):
            os.environ.pop("TOOLRECALL_UPDATE_INDEX_URL", None)
            with (
                patch.object(updater, "_load_state", return_value={}),
                patch.object(updater, "_save_state"),
                patch.object(updater, "_is_editable_install", return_value=False),
                patch.object(updater.subprocess, "run", side_effect=fake_run),
                patch.object(config_mod, "load_config") as lc,
            ):
                c = config_mod.Config.__new__(config_mod.Config)
                c._data = {}
                lc.return_value = c
                ok = updater.apply_update("9.9.9")
        self.assertTrue(ok)
        self.assertIn("--index-url", captured["cmd"])
        self.assertEqual(
            captured["cmd"][captured["cmd"].index("--index-url") + 1], "https://pypi.org/simple"
        )

    def test_apply_update_pipx_uses_pip_args_flag(self):
        captured = {}

        class FakeCompleted:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            return FakeCompleted()

        import toolrecall.config as config_mod

        with _update_check_env("1"):
            os.environ.pop("TOOLRECALL_UPDATE_INDEX_URL", None)
            with (
                patch.object(updater, "_load_state", return_value={}),
                patch.object(updater, "_save_state"),
                patch.object(updater, "_is_editable_install", return_value=False),
                patch.object(
                    updater, "_pip_cmd", return_value=["/usr/bin/pipx", "upgrade", "toolrecall"]
                ),
                patch.object(updater.subprocess, "run", side_effect=fake_run),
                patch.object(config_mod, "load_config") as lc,
            ):
                c = config_mod.Config.__new__(config_mod.Config)
                c._data = {}
                lc.return_value = c
                ok = updater.apply_update("9.9.9")
        self.assertTrue(ok)
        self.assertEqual(captured["cmd"][:3], ["/usr/bin/pipx", "upgrade", "toolrecall"])
        self.assertNotIn("install", captured["cmd"])
        self.assertIn("--pip-args", captured["cmd"])


class TestVersionKey(unittest.TestCase):
    """Dependency-free semver compare (plan Task 1)."""

    def test_ordering(self):
        from toolrecall.updater import _version_key

        self.assertLess(_version_key("0.8.19"), _version_key("0.9.0"))
        self.assertLess(_version_key("0.8.9"), _version_key("0.8.10"))
        self.assertLess(_version_key("1.0.0rc1"), _version_key("1.0.0"))
        self.assertLess(_version_key("0.8.19"), _version_key("0.8.20"))
        self.assertEqual(_version_key("0.8.19"), _version_key("0.8.19"))

    def test_garbage_does_not_crash(self):
        from toolrecall.updater import _version_key

        self.assertIsInstance(_version_key("not-a-version"), tuple)


class TestCheckForUpdate(_StateIsolated):
    """Interval-gated PyPI check (plan Task 2)."""

    def _cfg(self, enabled=True, interval=24):
        import toolrecall.config as config_mod

        cfg = config_mod.Config.__new__(config_mod.Config)
        cfg._data = {"update": {"enabled": enabled, "check_interval_hours": interval}}
        return cfg

    def test_disabled_returns_none_no_network(self):
        with _update_check_env("0"), patch.object(updater, "_pypi_latest") as p:
            r = updater.check_for_update(self._cfg(enabled=False), force=True)
        self.assertIsNone(r)
        p.assert_not_called()

    def test_within_interval_no_network(self):
        hour_ago = time.time() - 3600  # 1h < 24h interval
        with open(self.state_path, "w") as f:
            json.dump({"last_check": hour_ago}, f)
        with patch.object(updater, "_pypi_latest") as p:
            r = updater.check_for_update(self._cfg(), force=False)
        self.assertIsNone(r)
        p.assert_not_called()
        # state last_check is NOT refreshed (no network fired)
        self.assertEqual(self._state()["last_check"], hour_ago)

    def test_force_bypasses_interval(self):
        with patch.object(updater, "_pypi_latest", return_value=updater._VERSION):
            r = updater.check_for_update(self._cfg(), force=True)
        self.assertIsNone(r)  # same version → no update available
        self.assertIn("last_check", self._state())

    def test_newer_version_returned(self):
        with patch.object(updater, "_pypi_latest", return_value="9.9.9"):
            r = updater.check_for_update(self._cfg(), force=True)
        self.assertEqual(r, "9.9.9")

    def test_pypi_failure_recorded_not_silent(self):
        """PyPI failure → None, but state records the failed attempt (auditable)."""
        with patch.object(updater, "_pypi_latest", return_value=None):
            r = updater.check_for_update(self._cfg(), force=True)
        self.assertIsNone(r)
        self.assertTrue(self._state().get("last_check_failed"))

    def test_interval_honored_after_failure(self):
        """A failed check still counts as 'checked' — no hot-loop retries."""
        with patch.object(updater, "_pypi_latest", return_value=None):
            updater.check_for_update(self._cfg(), force=True)
        with patch.object(updater, "_pypi_latest") as p:
            updater.check_for_update(self._cfg(), force=False)
        p.assert_not_called()


class TestApplyUpdate(_StateIsolated):
    """pip/uv upgrade with editable-guard (plan Task 3)."""

    def test_editable_install_never_upgrades(self):
        with (
            patch.object(updater, "_is_editable_install", return_value=True),
            patch.object(updater.subprocess, "run") as run,
        ):
            ok = updater.apply_update("9.9.9")
        self.assertFalse(ok)
        run.assert_not_called()
        # refusal is recorded, not swallowed
        self.assertEqual(self._state().get("last_update_status"), "skipped_editable")

    def test_pip_failure_recorded(self):
        """pip exit ≠ 0 → False, failure recorded (visible via status)."""
        proc = updater.subprocess.CompletedProcess([], 1)
        with (
            patch.object(updater, "_is_editable_install", return_value=False),
            patch.object(updater.subprocess, "run", return_value=proc),
        ):
            ok = updater.apply_update("9.9.9")
        self.assertFalse(ok)
        self.assertEqual(self._state().get("last_update_status"), "failed")

    def test_pip_success_recorded(self):
        proc = updater.subprocess.CompletedProcess([], 0)
        with (
            patch.object(updater, "_is_editable_install", return_value=False),
            patch.object(updater.subprocess, "run", return_value=proc) as run,
        ):
            ok = updater.apply_update("9.9.9")
        self.assertTrue(ok)
        self.assertEqual(self._state().get("last_update_status"), "updated")
        # upgrade targets THIS interpreter's pip module
        args = run.call_args[0][0]
        self.assertIn("-m", args)
        self.assertIn("pip", args)
        self.assertIn("toolrecall", args)

    def test_pip_exception_recorded(self):
        with (
            patch.object(updater, "_is_editable_install", return_value=False),
            patch.object(updater.subprocess, "run", side_effect=OSError("no pip")),
        ):
            ok = updater.apply_update("9.9.9")
        self.assertFalse(ok)
        self.assertEqual(self._state().get("last_update_status"), "failed")


class TestConfigUpdateKeys(unittest.TestCase):
    """[update] section: default ON, TOML off, env override wins."""

    def _cfg(self, data):
        import toolrecall.config as config_mod

        cfg = config_mod.Config.__new__(config_mod.Config)
        cfg._data = data
        return cfg

    def test_default_enabled(self):
        with _update_check_env():  # pop conftest's =0 so the default applies
            cfg = self._cfg({})
            self.assertTrue(cfg.update_enabled)
            self.assertEqual(cfg.update_check_interval_hours, 24.0)

    def test_toml_disable(self):
        cfg = self._cfg({"update": {"enabled": False, "check_interval_hours": 7}})
        self.assertFalse(cfg.update_enabled)
        self.assertEqual(cfg.update_check_interval_hours, 7.0)

    def test_env_override_wins(self):
        # env=1 forces ON even when TOML says false
        cfg = self._cfg({"update": {"enabled": False}})
        with patch.dict(os.environ, {"TOOLRECALL_UPDATE_CHECK": "1"}):
            self.assertTrue(cfg.update_enabled)


class TestCliHook(unittest.TestCase):
    """main() fires the updater only when enabled; skip-list honored."""

    def test_main_skips_check_when_disabled(self):
        """TOOLRECALL_UPDATE_CHECK=0 → check_for_update never fires (conftest default)."""
        import io
        import toolrecall.cli as cli

        buf = io.StringIO()
        argv = patch.object(sys, "argv", ["toolrecall", "--version"])
        out = patch.object(sys, "stderr", buf)
        with _update_check_env("0"), argv, out, patch.object(updater, "check_for_update") as chk:
            cli.main()
        chk.assert_not_called()

    def test_main_calls_check_when_enabled(self):
        import io
        import toolrecall.cli as cli

        buf = io.StringIO()
        argv = patch.object(sys, "argv", ["toolrecall", "--version"])
        out = patch.object(sys, "stderr", buf)
        with (
            _update_check_env(),
            argv,
            out,
            patch.object(updater, "check_for_update", return_value=None) as chk,
        ):
            cli.main()
        chk.assert_called_once()

    def test_daemon_command_never_checks(self):
        import io
        import toolrecall.cli as cli

        buf = io.StringIO()
        argv = patch.object(sys, "argv", ["toolrecall", "daemon", "--status"])
        out = patch.object(sys, "stderr", buf)
        with _update_check_env(), argv, out, patch.object(updater, "check_for_update") as chk:
            try:
                cli._maybe_auto_update()
            except SystemExit:
                pass
        chk.assert_not_called()

    def test_hook_notifies_only_by_default(self):
        """auto_apply defaults FALSE: newer version → notice printed, no pip.

        The 2026-09 review's top recommendation: a compromised PyPI account
        must not mean silent code execution on the next CLI run.
        """
        import io
        import toolrecall.cli as cli

        buf = io.StringIO()
        argv = patch.object(sys, "argv", ["toolrecall", "status"])
        out = patch.object(sys, "stderr", buf)
        with (
            _update_check_env(),
            argv,
            out,
            patch.object(updater, "check_for_update", return_value="9.9.9") as chk,
            patch.object(updater, "apply_update") as app,
            patch("toolrecall.config.load_config") as load_cfg,
        ):
            load_cfg.return_value.update_auto_apply = False
            cli._maybe_auto_update()
        chk.assert_called_once()
        app.assert_not_called()
        self.assertIn("9.9.9 available", buf.getvalue())
        self.assertIn("toolrecall update", buf.getvalue())
        self.assertNotIn("Updating", buf.getvalue())

    def test_hook_applies_when_auto_apply_true(self):
        """[update] auto_apply = true restores install-on-detect (opt-in)."""
        import io
        import toolrecall.cli as cli

        buf = io.StringIO()
        argv = patch.object(sys, "argv", ["toolrecall", "status"])
        out = patch.object(sys, "stderr", buf)
        with (
            _update_check_env(),
            argv,
            out,
            patch.object(updater, "check_for_update", return_value="9.9.9") as chk,
            patch.object(updater, "apply_update", return_value=True) as app,
            patch("toolrecall.config.load_config") as load_cfg,
        ):
            load_cfg.return_value.update_auto_apply = True
            cli._maybe_auto_update()
        chk.assert_called_once()
        app.assert_called_once_with("9.9.9")
        self.assertIn("Updated", buf.getvalue())

    def test_hook_applies_update_when_newer(self):
        import io
        import toolrecall.cli as cli

        buf = io.StringIO()
        argv = patch.object(sys, "argv", ["toolrecall", "status"])
        out = patch.object(sys, "stderr", buf)
        with (
            _update_check_env(),
            argv,
            out,
            patch.object(updater, "check_for_update", return_value="9.9.9") as chk,
            patch.object(updater, "apply_update") as app,
            patch("toolrecall.config.load_config"),
        ):
            cli._maybe_auto_update()
        chk.assert_called_once()
        app.assert_called_once_with("9.9.9")
        self.assertIn("Updated", buf.getvalue())


class TestPipxDetection(unittest.TestCase):
    """_pip_cmd() prefers the pipx manager inside pipx venvs; pip elsewhere."""

    def test_non_pipx_env_uses_pip(self):
        # Repo/plain venv: prefix not under pipx venvs root → naked pip
        with patch.object(updater, "_pipx_venv_root", return_value=None):
            self.assertEqual(updater._pip_cmd(), [sys.executable, "-m", "pip"])

    def test_pipx_env_prefers_pipx_upgrade(self):
        with (
            patch.object(updater, "_pipx_venv_root", return_value="/home/u/.local/pipx/venvs"),
            patch("shutil.which", return_value="/usr/bin/pipx"),
        ):
            self.assertEqual(updater._pip_cmd(), ["/usr/bin/pipx", "upgrade", "toolrecall"])

    def test_pipx_env_falls_back_to_pip_without_pipx_binary(self):
        # pipx dir removed from PATH but we still run in its venv → pip
        with (
            patch.object(updater, "_pipx_venv_root", return_value="/home/u/.local/pipx/venvs"),
            patch("shutil.which", return_value=None),
        ):
            self.assertEqual(updater._pip_cmd(), [sys.executable, "-m", "pip"])

    def test_detection_matches_real_pipx_layout(self):
        # sys.prefix directly under ~/.local/pipx/venvs/<pkg> is detected;
        # the root itself or an unrelated prefix is not.
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, ".local", "pipx", "venvs")
            pkg = os.path.join(root, "toolrecall")
            os.makedirs(pkg)
            expected = os.path.realpath(root)
            # HOME is not honoured by expanduser on Windows (it reads
            # USERPROFILE), so pin the expansion itself instead.
            with patch.object(updater.os.path, "expanduser", lambda p: p.replace("~", tmp, 1)):
                with patch.object(updater.sys, "prefix", pkg):
                    self.assertEqual(updater._pipx_venv_root(), expected)
                with patch.object(updater.sys, "prefix", root):
                    self.assertIsNone(updater._pipx_venv_root())
                with patch.object(updater.sys, "prefix", os.path.join(tmp, "elsewhere")):
                    self.assertIsNone(updater._pipx_venv_root())

    def test_custom_pipx_home_respected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "custom-pipx", "venvs")
            pkg = os.path.join(root, "toolrecall")
            os.makedirs(pkg)
            with (
                patch.object(updater.sys, "prefix", pkg),
                patch.dict(os.environ, {"PIPX_LOCAL_VENVS": root}),
            ):
                self.assertEqual(updater._pipx_venv_root(), os.path.realpath(root))


if __name__ == "__main__":
    unittest.main()
