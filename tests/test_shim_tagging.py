"""Tests for shim source tagging (CONTEXT tier): shim reads as agent_tool.

The shim serves an agent's file reads; when the content enters LLM
context those hits must count toward tokens_not_sent_to_llm. Tagging is
a conservative AND-gate (agent process + non-library path + text suffix
+ size cap), fail-closed to "shim".

Covers:
  - _tag_source_for() gate: agent env, library paths, binary suffixes,
    size cap, mode overrides (always/never), invalid mode fallback
  - _shim_open() routing: hit in agent process → agent_tool reach the
    client layer (mocked), miss → fall-through, exactly-once stats
  - config plumbing: [shim].tag_source registered, env override
"""

import builtins
import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from toolrecall import shim as shim_mod
from toolrecall.shim import _tag_source_for


def _agent_env(monkeypatch_like):
    """Set one known agent marker; return the setter for teardown lists."""
    monkeypatch_like.setenv("HERMES_SESSION_ID", "test-session")


class TestTagSourceGate(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._tmpdir = tempfile.mkdtemp()
        # Cache resets — every test resolves env/mode fresh.
        self._saved = (shim_mod._agent_process_cache, shim_mod._tag_source_mode_cache)
        shim_mod._agent_process_cache = None
        shim_mod._tag_source_mode_cache = None
        # Detach from the outer agent's env (Hermes, Claude Code, Codex, …):
        # assertions must hold for the SYNTHETIC environment, not the real one.
        self._saved_environ = os.environ.copy()
        for key in [k for k in os.environ if k.startswith(shim_mod._AGENT_ENV_MARKERS)]:
            del os.environ[key]
        # The harness-neutral activation contract is an agent signal too
        # (2026-11-11): assertions must not depend on whether the developer's
        # own shell exports it.
        for key in ("TOOLRECALL_AGENT_ID", "TOOLRECALL_AGENT_SESSION"):
            os.environ.pop(key, None)
        os.environ.pop("TOOLRECALL_SHIM_TAG_SOURCE", None)

    def tearDown(self):
        shim_mod._agent_process_cache, shim_mod._tag_source_mode_cache = self._saved
        os.environ.clear()
        os.environ.update(self._saved_environ)

    # ── agent-process detection ──

    def test_agent_env_marker_tags_agent_tool(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertEqual(_tag_source_for("/home/u/project/main.py"), "agent_tool")

    def test_claude_code_marker_tags_agent_tool(self):
        os.environ["CLAUDECODE"] = "1"
        self.assertEqual(_tag_source_for("/home/u/project/main.py"), "agent_tool")

    def test_non_agent_process_stays_shim(self):
        # No agent markers at all → shim (fail closed).
        self.assertEqual(_tag_source_for("/home/u/project/main.py"), "shim")

    # ── library-path gate ──

    def test_site_packages_stays_shim(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertEqual(
            _tag_source_for("/home/u/.venv/lib/python3.11/site-packages/requests/api.py"),
            "shim",
        )

    def test_node_modules_stays_shim(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertEqual(_tag_source_for("/home/u/proj/node_modules/left-pad/index.js"), "shim")

    def test_agent_home_config_stays_shim(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertEqual(_tag_source_for("/home/u/.hermes/webui/sessions/abc.json"), "shim")

    # ── non-context system/PATH paths ──

    def test_etc_mime_types_stays_shim(self):
        """Python's mimetypes initialization is infra, not an agent tool result."""
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertEqual(_tag_source_for("/etc/mime.types"), "shim")

    def test_local_bin_executable_stays_shim(self):
        """PATH/completion discovery is not model context, even in an agent process."""
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertEqual(_tag_source_for("/home/u/.local/bin/git"), "shim")

    def test_toolrecall_source_config_remains_agent_tool(self):
        """Keep the ToolRecall development workflow; do not exclude its whole tree."""
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertEqual(
            _tag_source_for("/home/user/toolrecall/toolrecall/config.toml"),
            "agent_tool",
        )

    def test_workspace_source_file_remains_agent_tool(self):
        """Project files read by agents are still valid agent-tool content."""
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertEqual(_tag_source_for("/home/u/project/module.py"), "agent_tool")

    # ── config-load window: dependency reads inside an agent process ──

    def test_reads_during_a_config_load_stay_shim(self):
        """The loader's own TOML read is a dependency read, not model context."""
        import toolrecall.config as cfgmod

        os.environ["HERMES_SESSION_ID"] = "s"
        cfgmod._LOAD_DEPTH += 1
        try:
            self.assertEqual(
                _tag_source_for("/home/user/toolrecall/toolrecall/config.toml"), "shim"
            )
            self.assertEqual(_tag_source_for("/home/u/project/main.py"), "shim")
        finally:
            cfgmod._LOAD_DEPTH -= 1
        # Outside the window the same file is agent context again — the
        # development workflow for toolrecall's own config is untouched.
        self.assertEqual(
            _tag_source_for("/home/user/toolrecall/toolrecall/config.toml"),
            "agent_tool",
        )

    def test_a_real_config_load_tags_its_own_read_as_shim(self):
        """E2E: the gate sees the open inside Config._load, and it closes after."""
        import toolrecall.config as cfgmod

        os.environ["HERMES_SESSION_ID"] = "s"
        shim_mod._agent_process_cache = None
        # A steady-state process has already resolved its tag mode; prewarm it
        # so the peek below does not start a nested config load (a real process
        # resolves the mode on its first shim read, long before this point).
        shim_mod._tag_source_mode_cache = "auto"
        pkg_cfg = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(cfgmod.__file__))), "config.toml"
        )
        seen = {}
        real_load = cfgmod.Config._load

        def peek(self, path=None):
            seen["tag"] = _tag_source_for(pkg_cfg)
            seen["depth"] = cfgmod._LOAD_DEPTH
            return real_load(self, path)

        cfgmod.Config._load = peek
        try:
            cfgmod.load_config()
        finally:
            cfgmod.Config._load = real_load
        self.assertEqual(seen.get("tag"), "shim")
        self.assertGreaterEqual(seen.get("depth", 0), 1)
        self.assertEqual(cfgmod._LOAD_DEPTH, 0)

    # ── binary-suffix gate ──

    def test_binary_suffix_stays_shim(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertEqual(_tag_source_for("/home/u/proj/logo.png"), "shim")
        self.assertEqual(_tag_source_for("/home/u/proj/data.parquet"), "shim")

    # ── size cap ──

    def test_oversized_file_stays_shim(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        big = os.path.join(self._tmpdir, "big.py")
        with open(big, "wb") as f:
            f.write(b"x = 1\n" * (300 * 1024))
        self.assertEqual(_tag_source_for(big), "shim")

    def test_small_file_within_cap(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        small = os.path.join(self._tmpdir, "small.py")
        with open(small, "w") as f:
            f.write("x = 1\n")
        self.assertEqual(_tag_source_for(small), "agent_tool")

    # ── mode overrides ──

    def test_mode_always_forces_agent_tool(self):
        os.environ["TOOLRECALL_SHIM_TAG_SOURCE"] = "always"
        # No agent env, library path — still forced.
        self.assertEqual(_tag_source_for("/home/u/.venv/lib/x/y.py"), "agent_tool")

    def test_mode_never_forces_shim(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        os.environ["TOOLRECALL_SHIM_TAG_SOURCE"] = "never"
        self.assertEqual(_tag_source_for("/home/u/proj/main.py"), "shim")

    def test_invalid_mode_falls_back_to_auto(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        os.environ["TOOLRECALL_SHIM_TAG_SOURCE"] = "bogus"
        self.assertEqual(_tag_source_for("/home/u/proj/main.py"), "agent_tool")

    # ── caches ──

    def test_agent_process_cache_prevents_repeated_env_scan(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        self.assertTrue(shim_mod._process_is_agent())
        # Remove marker; cached result must hold (per-process semantics).
        del os.environ["HERMES_SESSION_ID"]
        self.assertTrue(shim_mod._process_is_agent())

    def test_tag_mode_cached(self):
        os.environ["TOOLRECALL_SHIM_TAG_SOURCE"] = "never"
        self.assertEqual(shim_mod._tag_source_mode(), "never")
        os.environ["TOOLRECALL_SHIM_TAG_SOURCE"] = "always"
        self.assertEqual(shim_mod._tag_source_mode(), "never")  # cached


class TestShimOpenRouting(unittest.TestCase):
    """_shim_open passes the gated source through to the read function."""

    def setUp(self):
        self._tmpdir = os.path.realpath(os.path.join(__import__("tempfile").mkdtemp(), ""))
        self._saved = (
            shim_mod._agent_process_cache,
            shim_mod._tag_source_mode_cache,
            shim_mod._TR,
            shim_mod._original_open,
            shim_mod._SKIP_PREFIXES,
        )
        shim_mod._agent_process_cache = None
        shim_mod._tag_source_mode_cache = None
        shim_mod._TR = None
        shim_mod._SKIP_PREFIXES = []
        self._saved_environ = os.environ.copy()
        for key in [k for k in os.environ if k.startswith("HERMES_")]:
            del os.environ[key]
        # This class asserts the DEFAULT tag-source behaviour, so it must not
        # inherit the suite-wide "never" default that conftest sets for test
        # processes (see conftest: tests are not model context).
        os.environ.pop("TOOLRECALL_SHIM_TAG_SOURCE", None)

    def tearDown(self):
        (
            shim_mod._agent_process_cache,
            shim_mod._tag_source_mode_cache,
            shim_mod._TR,
            shim_mod._original_open,
            shim_mod._SKIP_PREFIXES,
        ) = self._saved
        os.environ.clear()
        os.environ.update(self._saved_environ)
        shim_mod._thread_local.active = False
        import shutil

        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_hit_uses_gated_source(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        seen = {}

        def read(path, source="", **kwargs):
            seen["source"] = source
            return {"cached": True, "content": "cached content"}

        shim_mod._TR = {"read": read}
        result = shim_mod._shim_open(os.path.join(self._tmpdir, "main.py"), "r")
        self.assertEqual(result.read(), "cached content")
        result.close()
        self.assertEqual(seen["source"], "agent_tool")

    def test_hit_library_path_uses_shim_source(self):
        os.environ["HERMES_SESSION_ID"] = "s"
        seen = {}

        def read(path, source="", **kwargs):
            seen["source"] = source
            return {"cached": True, "content": "lib"}

        shim_mod._TR = {"read": read}
        lib = os.path.join(self._tmpdir, "site-packages", "x.py")
        os.makedirs(os.path.dirname(lib), exist_ok=True)
        result = shim_mod._shim_open(lib, "r")
        result.close()
        self.assertEqual(seen["source"], "shim")

    def test_miss_source_is_still_gated(self):
        # Miss: source tagging applies to the read that POPULATES the cache.
        os.environ["HERMES_SESSION_ID"] = "s"
        seen = {}

        def read(path, source="", **kwargs):
            seen["source"] = source
            return {"cached": False, "content": ""}

        shim_mod._TR = {"read": read}
        real_file = os.path.join(self._tmpdir, "main.py")
        with open(real_file, "w") as f:
            f.write("real")
        shim_mod._original_open = MagicMock(
            return_value=builtins.open(real_file)  # noqa: SIM115 — test handle
        )
        result = shim_mod._shim_open(real_file, "r")
        result.close()
        self.assertEqual(seen["source"], "agent_tool")
        shim_mod._original_open.assert_called_once()

    def test_exactly_one_read_call_per_open(self):
        # No double-call regression: the gate must run pre-call.
        os.environ["HERMES_SESSION_ID"] = "s"
        calls = []

        def read(path, source="", **kwargs):
            calls.append(source)
            return {"cached": True, "content": "content"}

        shim_mod._TR = {"read": read}
        result = shim_mod._shim_open(os.path.join(self._tmpdir, "main.py"), "r")
        result.close()
        self.assertEqual(len(calls), 1)


class TestConfigPlumbing(unittest.TestCase):
    def test_tag_source_registered_in_known_keys(self):
        from toolrecall.config import Config

        self.assertIn("tag_source", Config._KNOWN["shim"])

    def test_env_map_has_shim_tag_source(self):
        from toolrecall.config import ENV_MAP

        self.assertEqual(ENV_MAP.get("TOOLRECALL_SHIM_TAG_SOURCE"), ("shim", "tag_source"))


class TestTagHotPathBudget(unittest.TestCase):
    """_tag_source_for must stay path + one stat: no content read, no config load."""

    def test_no_open_and_at_most_one_stat(self):
        from unittest.mock import patch

        saved = (shim_mod._agent_process_cache, shim_mod._tag_source_mode_cache)
        shim_mod._agent_process_cache = True
        shim_mod._tag_source_mode_cache = "auto"
        opens, stats = [], [0]
        real_stat = os.stat

        def _counting_stat(*a, **k):
            stats[0] += 1
            return real_stat(*a, **k)

        def _forbidden_open(*a, **k):
            opens.append(a)
            raise AssertionError("_tag_source_for must not read file content")

        try:
            with (
                patch("builtins.open", _forbidden_open),
                patch("os.stat", _counting_stat),
                patch("os.path.getsize", lambda p: (stats.__setitem__(0, stats[0] + 1), 64)[1]),
            ):
                _tag_source_for("/home/user/toolrecall/toolrecall/shim.py")
        finally:
            shim_mod._agent_process_cache, shim_mod._tag_source_mode_cache = saved
        self.assertEqual(opens, [])
        self.assertLessEqual(stats[0], 1)


class TestStubProvenanceColumn(unittest.TestCase):
    """A stub event records its emitter so consumers need no path list."""

    def test_shim_counter_sends_client_tag(self):
        from unittest.mock import patch

        from toolrecall import shim_stub as shim_mod_stub

        sent = {}

        class _T:
            def __init__(self, *a, **k):
                pass

            def send(self, payload, timeout=None):
                sent.update(payload)

        with (
            patch("toolrecall.transport.TransportClient", _T),
            patch("toolrecall.transport.DEFAULT_PATH", "/tmp/x.sock"),
        ):
            shim_mod_stub._counter(1234, "/tmp/probe.txt", "unchanged")
        self.assertEqual(sent.get("client"), "stub:shim")
        self.assertEqual(sent.get("tokens"), 1234)

    def test_bridge_count_measured_sends_client_tag(self):
        from toolrecall.mcp_bridge import MCPBridge

        sent = {}
        bridge = MCPBridge.__new__(MCPBridge)
        bridge._uds_request = lambda cmd, **kw: sent.update({"cmd": cmd, **kw}) or {}
        bridge._count_measured(512, "/tmp/file.py", "unchanged")
        self.assertEqual(sent.get("cmd"), "dedup_tokens")
        self.assertEqual(sent.get("client"), "stub:bridge")
        self.assertEqual(sent.get("tokens"), 512)

    def test_handle_dedup_tokens_forwards_client_to_cache_record(self):
        from unittest.mock import patch

        from toolrecall.daemon_handlers.cache import CacheHandlersMixin

        recorded = {}
        handler = CacheHandlersMixin.__new__(CacheHandlersMixin)
        with patch(
            "toolrecall.daemon_handlers.cache._cache_record",
            lambda *a, **kw: recorded.update(kw),
        ):
            res = handler._handle_dedup_tokens(
                {
                    "tokens": 256,
                    "path": "/tmp/file.py",
                    "category": "mcp_dedup",
                    "client": "stub:shim",
                }
            )
        self.assertTrue(res["ok"])
        self.assertEqual(recorded.get("client"), "stub:shim")
        self.assertEqual(recorded.get("agent_id"), "stub:shim")


if __name__ == "__main__":
    unittest.main()
