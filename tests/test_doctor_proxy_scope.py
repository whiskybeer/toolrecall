"""Doctor: detect a settings-file ANTHROPIC_BASE_URL override.

A global override in ``~/.claude/settings.json`` (or a project
``.claude/settings.json``) applies to every Claude Code invocation and silently
disables ``claude remote-control``, which refuses any base URL other than
``api.anthropic.com``. Doctor must report the override instead of claiming proxy
routing is inactive.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from toolrecall.cli.doctor import _claude_settings_base_url, _settings_env_base_url

PROXY = "http://127.0.0.1:8569"


class TestSettingsEnvBaseUrl(unittest.TestCase):
    def test_reads_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": PROXY}}), encoding="utf-8")
            self.assertEqual(_settings_env_base_url(str(path)), PROXY)

    def test_missing_file_returns_empty(self):
        self.assertEqual(_settings_env_base_url("/nonexistent/claude/settings.json"), "")

    def test_invalid_json_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(_settings_env_base_url(str(path)), "")

    def test_without_env_block_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"hooks": {}}), encoding="utf-8")
            self.assertEqual(_settings_env_base_url(str(path)), "")

    def test_non_string_value_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": 8569}}), encoding="utf-8")
            self.assertEqual(_settings_env_base_url(str(path)), "")


class TestClaudeSettingsBaseUrl(unittest.TestCase):
    def test_reports_user_scope(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as repo:
            claude_dir = Path(home) / ".claude"
            claude_dir.mkdir()
            (claude_dir / "settings.json").write_text(
                json.dumps({"env": {"ANTHROPIC_BASE_URL": PROXY}}), encoding="utf-8"
            )
            with mock.patch.dict(os.environ, {"HOME": home}):
                self.assertEqual(_claude_settings_base_url(repo), ("user", PROXY))

    def test_reports_project_scope(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as repo:
            claude_dir = Path(repo) / ".claude"
            claude_dir.mkdir()
            (claude_dir / "settings.json").write_text(
                json.dumps({"env": {"ANTHROPIC_BASE_URL": PROXY}}), encoding="utf-8"
            )
            with mock.patch.dict(os.environ, {"HOME": home}):
                self.assertEqual(_claude_settings_base_url(repo), ("project", PROXY))

    def test_unset_reports_empty_scope(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as repo:
            with mock.patch.dict(os.environ, {"HOME": home}):
                self.assertEqual(_claude_settings_base_url(repo), ("", ""))


if __name__ == "__main__":
    unittest.main()
