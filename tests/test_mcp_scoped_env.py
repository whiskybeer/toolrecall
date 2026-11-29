"""Scoped environment for multiplexed MCP children ([mcp_multiplex] scoped_env).

Review 2026-11-18: every MCP child inherited the daemon's whole environment and
every entry of ~/.toolrecall/.env, so a third-party server saw the secrets meant
for the others. SECURITY.md's "the LLM never sees the tokens" is true for the
agent; this is the second hop — least privilege BETWEEN servers.
"""

import json
import sys
import textwrap
from unittest import mock

import pytest

from toolrecall import daemon as daemon_mod
from toolrecall.config import Config
from toolrecall.daemon import MCPClientSession, build_child_env, shutdown_all_mcp_sessions

PARENT = {
    "PATH": "/usr/bin",
    "HOME": "/home/u",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "https_proxy": "http://proxy:3128",
    "XDG_RUNTIME_DIR": "/run/user/1004",
    "TOOLRECALL_TRANSPORT": "/run/user/1004/toolrecall.sock",
    "TOOLRECALL_NETWORK_TOKEN": "hmac-secret",
    "GITHUB_TOKEN": "gh-secret",
    "OPENAI_API_KEY": "sk-secret",
    "AWS_SECRET_ACCESS_KEY": "aws-secret",
    "SLACK_BOT_TOKEN": "xoxb-secret",
}


class TestBuildChildEnv:
    def test_unscoped_is_the_historical_behaviour(self):
        env = build_child_env(
            PARENT, {"A": "server"}, {"B": "dotenv", "A": "dotenv-wins"}, scoped=False
        )
        assert env == {**PARENT, "A": "dotenv-wins", "B": "dotenv"}

    def test_scoped_drops_every_credential_it_was_not_asked_for(self):
        env = build_child_env(PARENT, {}, {"DOTENV_SECRET": "x"}, scoped=True)
        for secret in (
            "GITHUB_TOKEN",
            "OPENAI_API_KEY",
            "AWS_SECRET_ACCESS_KEY",
            "SLACK_BOT_TOKEN",
            "TOOLRECALL_NETWORK_TOKEN",
            "DOTENV_SECRET",
        ):
            assert secret not in env, secret

    def test_scoped_keeps_what_an_interpreter_or_runner_needs(self):
        env = build_child_env(PARENT, {}, {}, scoped=True)
        for name in (
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "https_proxy",
            "XDG_RUNTIME_DIR",
            "TOOLRECALL_TRANSPORT",
        ):
            assert env[name] == PARENT[name], name

    def test_passthrough_takes_a_name_from_the_daemon_environment(self):
        env = build_child_env(PARENT, {}, {}, scoped=True, passthrough=["GITHUB_TOKEN"])
        assert env["GITHUB_TOKEN"] == "gh-secret"
        assert "SLACK_BOT_TOKEN" not in env

    def test_passthrough_takes_a_name_from_dotenv_and_dotenv_wins(self):
        env = build_child_env(
            PARENT,
            {},
            {"GITHUB_TOKEN": "from-dotenv", "OTHER": "no"},
            scoped=True,
            passthrough=["GITHUB_TOKEN"],
        )
        assert env["GITHUB_TOKEN"] == "from-dotenv"
        assert "OTHER" not in env

    def test_the_servers_own_env_table_is_always_passed(self):
        env = build_child_env(PARENT, {"SLACK_BOT_TOKEN": "mine"}, {}, scoped=True)
        assert env["SLACK_BOT_TOKEN"] == "mine"


class TestRealChild:
    @pytest.fixture(autouse=True)
    def _reap(self):
        yield
        shutdown_all_mcp_sessions()

    def _child_env(self, monkeypatch, tmp_path, **session_kwargs):
        home = tmp_path / "home"
        (home / ".toolrecall").mkdir(parents=True)
        (home / ".toolrecall" / ".env").write_text(
            "GITHUB_TOKEN=gh-from-dotenv\nSLACK_BOT_TOKEN=slack\n"
        )
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
        script = textwrap.dedent(
            """
            import json, os, sys
            req = json.loads(sys.stdin.readline())
            print(json.dumps({"jsonrpc": "2.0", "id": req["id"],
                              "result": {"env": sorted(os.environ)}}), flush=True)
            """
        )
        s = MCPClientSession("env-probe", sys.executable, ["-c", script], **session_kwargs)
        try:
            resp = s._send_raw({"jsonrpc": "2.0", "method": "probe", "params": {}})
        finally:
            s.shutdown()
        return set(resp["result"]["env"])

    def test_scoped_child_sees_only_what_it_was_given(self, monkeypatch, tmp_path):
        seen = self._child_env(
            monkeypatch, tmp_path, scoped_env=True, env_passthrough=["GITHUB_TOKEN"]
        )
        assert "GITHUB_TOKEN" in seen  # asked for it
        assert "OPENAI_API_KEY" not in seen  # daemon env, not asked for
        assert "SLACK_BOT_TOKEN" not in seen  # in .env, not asked for
        assert "PATH" in seen

    def test_default_child_still_inherits_everything(self, monkeypatch, tmp_path):
        seen = self._child_env(monkeypatch, tmp_path)
        assert {"OPENAI_API_KEY", "GITHUB_TOKEN", "SLACK_BOT_TOKEN"} <= seen


class TestConfigAndWiring:
    def test_flag_defaults_off_and_has_an_env_override(self, monkeypatch):
        monkeypatch.delenv("TOOLRECALL_MCP_MULTIPLEX_SCOPED_ENV", raising=False)
        assert Config().mcp_multiplex_scoped_env is False
        monkeypatch.setenv("TOOLRECALL_MCP_MULTIPLEX_SCOPED_ENV", "1")
        assert Config().mcp_multiplex_scoped_env is True

    def test_github_declares_its_token_and_users_can_add_more(self):
        names = daemon_mod._server_env_passthrough("github", {"env_passthrough": ["EXTRA_TOKEN"]})
        assert {"GITHUB_PERSONAL_ACCESS_TOKEN", "GITHUB_TOKEN", "EXTRA_TOKEN"} <= set(names)
        assert daemon_mod._server_env_passthrough("time", {}) == []
        assert daemon_mod._server_env_passthrough("x", {"env_passthrough": "ONE"}) == ["ONE"]

    def test_multiplexer_hands_the_flag_and_names_to_the_session(self):
        cfg = mock.Mock()
        cfg.mcp_multiplex_idle_minutes = 15
        cfg.mcp_multiplex_scoped_env = True
        cfg.mcp_multiplex_servers = ["github"]
        cfg.mcp_multiplex_servers_config = {
            "github": {"command": "py", "args": ["-m", "x"], "env_passthrough": ["EXTRA_TOKEN"]}
        }
        with mock.patch.object(daemon_mod.mcp_catalog, "catalog_path", return_value="/tmp/none"):
            mux = daemon_mod.MCPMultiplexer(cfg)
        mux._discover_configs()
        captured = {}

        class FakeSession:
            def __init__(self, **kw):
                captured.update(kw)

            def initialize(self):
                return {"result": {}}

            def list_tools(self):
                return []

            def shutdown(self):
                pass

            running = True

        with mock.patch.object(daemon_mod, "MCPClientSession", FakeSession):
            mux._ensure_server("github")
        assert captured["scoped_env"] is True
        assert "EXTRA_TOKEN" in captured["env_passthrough"]
        assert "GITHUB_TOKEN" in captured["env_passthrough"]
        json.dumps(captured["env_passthrough"])


def test_a_config_object_without_the_flag_means_off():
    """Custom/older config objects (tests, embedders) predate scoped_env."""

    class OldCfg:
        mcp_multiplex_idle_minutes = 15
        mcp_multiplex_servers = ["time"]
        mcp_multiplex_servers_config = {"time": {"command": "py", "args": []}}

    with mock.patch.object(daemon_mod.mcp_catalog, "catalog_path", return_value="/tmp/none"):
        mux = daemon_mod.MCPMultiplexer(OldCfg())
    mux._discover_configs()
    seen = {}

    class FakeSession:
        running = True

        def __init__(self, **kw):
            seen.update(kw)

        def initialize(self):
            return {"result": {}}

        def list_tools(self):
            return []

        def shutdown(self):
            pass

    with mock.patch.object(daemon_mod, "MCPClientSession", FakeSession):
        mux._ensure_server("time")
    assert seen["scoped_env"] is False
