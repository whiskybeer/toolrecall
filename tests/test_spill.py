"""Unit and integration tests for spill-at-write-time, sliced recall_get, and Hermes plugin."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from toolrecall import _db  # noqa: E402
from toolrecall.config import Config, load_config  # noqa: E402


def _reset_db(db_path: str) -> None:
    os.environ["TOOLRECALL_CACHE_DB"] = db_path
    with _db._db_lock:
        if _db._db_real is not None:
            _db._db_real.close()
            _db._db_real = None
    _db._cached_config = None
    from toolrecall.cache import _init

    _init()


def _cleanup_db(tmp_dir: str) -> None:
    os.environ.pop("TOOLRECALL_CACHE_DB", None)
    with _db._db_lock:
        if _db._db_real is not None:
            _db._db_real.close()
            _db._db_real = None
    _db._cached_config = None
    shutil.rmtree(tmp_dir, ignore_errors=True)


class TestSpillConfigGate(unittest.TestCase):
    """[spill] config is opt-in (default OFF) and parses cleanly without unknown-key warnings."""

    def setUp(self):
        self._orig = dict(os.environ)
        _db._cached_config = None

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig)
        _db._cached_config = None

    def test_spill_disabled_by_default(self):
        cfg = load_config()
        self.assertFalse(cfg.spill_enabled)
        self.assertEqual(cfg.spill_max_bytes, 4096)
        self.assertEqual(cfg.spill_ttl, 86400.0)
        self.assertIsNone(cfg.spill_tools)
        self.assertEqual(cfg.spill_exclude_tools, frozenset())

    def test_spill_env_overrides(self):
        for raw, expected in [("true", True), ("1", True), ("false", False), ("0", False)]:
            os.environ["TOOLRECALL_SPILL_ENABLED"] = raw
            cfg = load_config()
            self.assertEqual(cfg.spill_enabled, expected)
        os.environ["TOOLRECALL_SPILL_MAX_BYTES"] = "128"
        os.environ["TOOLRECALL_SPILL_TTL"] = "120.5"
        cfg = load_config()
        self.assertEqual(cfg.spill_max_bytes, 512)
        self.assertAlmostEqual(cfg.spill_ttl, 120.5)

    def test_spill_section_accepted_without_warnings(self):
        import warnings

        tmp = tempfile.mkdtemp()
        try:
            toml_path = os.path.join(tmp, "toolrecall.toml")
            with open(toml_path, "w") as f:
                f.write(
                    "[spill]\n"
                    "enabled = true\n"
                    "max_bytes = 2048\n"
                    "ttl = 3600\n"
                    'tools = ["terminal", "read_file"]\n'
                    'exclude_tools = ["skill_view"]\n'
                )
            with warnings.catch_warnings(record=True) as w:
                warnings.simplefilter("always")
                cfg = Config(toml_path)
            unknown_warns = [str(x.message) for x in w if "unknown" in str(x.message).lower()]
            self.assertEqual(unknown_warns, [])
            self.assertTrue(cfg.spill_enabled)
            self.assertEqual(cfg.spill_max_bytes, 2048)
            self.assertEqual(cfg.spill_tools, frozenset({"terminal", "read_file"}))
            self.assertEqual(cfg.spill_exclude_tools, frozenset({"skill_view"}))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRecallSlicing(unittest.TestCase):
    """recall.get() stays backward compatible and supports line slicing + query filtering."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        _reset_db(os.path.join(self._tmp, "test_recall_slicing.db"))

    def tearDown(self):
        _cleanup_db(self._tmp)

    def test_default_get_backward_compat_keys(self):
        from toolrecall import recall

        nid = recall.store(
            fingerprint="compat-fp",
            content="alpha\nbeta\ngamma",
            content_type="terminal",
            reproducible=False,
        )
        entry = recall.get(nid)
        self.assertEqual(
            set(entry.keys()),
            {"content", "summary", "content_type", "reproducible", "tokens"},
        )
        self.assertEqual(entry["content"], "alpha\nbeta\ngamma")

    def test_line_slice_inclusive_and_clamped(self):
        from toolrecall import recall

        lines = [f"line-{i}" for i in range(1, 21)]
        nid = recall.store(
            fingerprint="slice-fp",
            content="\n".join(lines),
            content_type="terminal",
            reproducible=False,
        )
        res = recall.get(nid, start_line=5, end_line=8)
        self.assertEqual(res["content"], "line-5\nline-6\nline-7\nline-8")
        self.assertEqual(res["start_line"], 5)
        self.assertEqual(res["end_line"], 8)
        self.assertEqual(res["total_lines"], 20)
        self.assertFalse(res["truncated"])

        clamped = recall.get(nid, start_line=18, end_line=999)
        self.assertEqual(clamped["content"], "line-18\nline-19\nline-20")
        self.assertEqual(clamped["end_line"], 20)

    def test_query_case_insensitive_with_context_and_truncation(self):
        from toolrecall import recall

        lines = [f"row {i}" for i in range(1, 30)]
        lines[4] = "first ERROR here"
        lines[24] = "second error there"
        sliced = recall.slice_content("\n".join(lines), query="error", context_lines=1)
        self.assertEqual(sliced["matched_lines"], [5, 25])
        self.assertEqual(sliced["query"], "error")
        self.assertIn("5| first ERROR here", sliced["content"])
        self.assertIn("4| row 4", sliced["content"])
        self.assertIn("--", sliced["content"])
        self.assertIn("25| second error there", sliced["content"])

        capped = recall.slice_content("\n".join(lines), start_line=1, end_line=29, max_chars=30)
        self.assertTrue(capped["truncated"])
        self.assertLessEqual(len(capped["content"]), 30)
        self.assertLess(capped["end_line"], 29)


class TestSpillPayload(unittest.TestCase):
    """spill_payload thresholds, JSON awareness, UTF-8 safety, idempotency, and dedup."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        _reset_db(os.path.join(self._tmp, "test_spill_payload.db"))

    def tearDown(self):
        _cleanup_db(self._tmp)

    def test_skips_threshold_never_spill_and_double_spill(self):
        from toolrecall import spill

        self.assertEqual(
            spill.spill_payload("short", tool_name="terminal")["reason"], "below_threshold"
        )
        big = "x\n" * 5000
        self.assertEqual(spill.spill_payload(big, tool_name="patch")["reason"], "excluded_tool")
        self.assertEqual(
            spill.spill_payload(big, tool_name="recall_get")["reason"], "excluded_tool"
        )

        first = spill.spill_payload(big, tool_name="terminal", max_bytes=1024)
        self.assertTrue(first["spilled"])
        second = spill.spill_payload(first["preview"], tool_name="terminal", max_bytes=1024)
        self.assertFalse(second["spilled"])
        self.assertEqual(second["reason"], "already_spilled")

    def test_plain_text_roundtrip_and_dedup(self):
        from toolrecall import recall, spill

        body = "\n".join(f"log line {i:04d} payload" for i in range(500))
        res1 = spill.spill_payload(body, tool_name="terminal", max_bytes=2048)
        res2 = spill.spill_payload(body, tool_name="terminal", max_bytes=2048)
        self.assertTrue(res1["spilled"])
        self.assertEqual(res1["node_id"], res2["node_id"])
        self.assertLessEqual(res1["preview_bytes"], 2048)
        self.assertIn("recall_get", res1["preview"])

        restored = recall.get(res1["node_id"])
        self.assertEqual(restored["content"], body)

    def test_json_wrapped_hermes_payload_preserves_metadata(self):
        from toolrecall import recall, spill

        raw_lines = "\n".join(f"item {i}: value={i * 2}" for i in range(400))
        payload = json.dumps({"output": raw_lines, "exit_code": 0, "total_lines": 400})
        res = spill.spill_payload(payload, tool_name="terminal", max_bytes=2048)
        self.assertTrue(res["spilled"])

        parsed = json.loads(res["preview"])
        self.assertEqual(parsed["exit_code"], 0)
        self.assertEqual(parsed["total_lines"], 400)
        self.assertEqual(parsed["toolrecall_spill_node_id"], res["node_id"])
        self.assertIn(spill.SPILL_MARKER, parsed["output"])

        # Stored body is unescaped verbatim raw_lines, and slice retrieval works.
        full = recall.get(res["node_id"])
        self.assertEqual(full["content"], raw_lines)
        part = recall.get(res["node_id"], start_line=10, end_line=12)
        self.assertEqual(part["content"], "item 9: value=18\nitem 10: value=20\nitem 11: value=22")

    def test_single_giant_utf8_line_safe(self):
        from toolrecall import recall, spill

        giant = "€" * 4000  # 12,000 UTF-8 bytes on a single line
        res = spill.spill_payload(giant, tool_name="terminal", max_bytes=1024)
        self.assertTrue(res["spilled"])
        res["preview"].encode("utf-8")
        self.assertEqual(recall.get(res["node_id"])["content"], giant)


class TestDaemonAndMcpSpill(unittest.TestCase):
    """Daemon RPCs, cache_stats accounting, and MCP bridge visibility for [spill]."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self._db_path = os.path.join(self._tmp, "test_daemon_spill.db")
        _reset_db(self._db_path)

    def tearDown(self):
        _cleanup_db(self._tmp)

    def _server(self, *, recall_on: bool = False, spill_on: bool = False):
        from toolrecall.daemon import DaemonServer

        srv = DaemonServer.__new__(DaemonServer)
        srv._context = mock.Mock()
        srv._context.is_armed.return_value = True
        srv._context.get_stats.return_value = {}
        srv.security = mock.Mock(
            allowed_paths=["/tmp"],
            allow_terminal=False,
            allowed_terminal_commands=[],
            allow_invalidate=False,
            allow_multiplex=False,
        )
        srv.multiplexer = mock.Mock(_sessions={})
        srv.cfg = mock.Mock(
            recall_enabled=recall_on,
            spill_enabled=spill_on,
            spill_max_bytes=1024,
            spill_ttl=3600.0,
            spill_tools=None,
            spill_exclude_tools=frozenset(),
            mcp_emit_context_hints=False,
            mcp_client_hint_policy={},
            mcp_multiplex_gateway=False,
            get=lambda *a, **kw: True,
        )
        return srv

    def test_daemon_routes_and_accounting(self):
        srv_off = self._server(recall_on=False, spill_on=False)
        off_res = srv_off._route(
            {"cmd": "spill_output", "content": "x" * 5000, "tool_name": "terminal"}
        )
        self.assertFalse(off_res["spilled"])
        self.assertTrue(off_res["disabled"])
        self.assertFalse(srv_off._route({"cmd": "ping"})["spill_enabled"])

        srv_on = self._server(recall_on=False, spill_on=True)
        self.assertTrue(srv_on._route({"cmd": "ping"})["spill_enabled"])
        body = "\n".join(f"entry {i}" for i in range(400))
        sp_res = srv_on._route(
            {
                "cmd": "spill_output",
                "content": body,
                "tool_name": "terminal",
                "agent_id": "hermes:s1",
            }
        )
        self.assertTrue(sp_res["spilled"])

        # recall_get works even when only spill_enabled=True
        got = srv_on._route(
            {"cmd": "recall_get", "node_id": sp_res["node_id"], "start_line": 2, "end_line": 3}
        )
        self.assertEqual(got["entry"]["content"], "entry 1\nentry 2")

        import sqlite3

        con = sqlite3.connect(self._db_path)
        try:
            row = con.execute(
                "SELECT tokens_not_sent_measured FROM cache_stats WHERE category='spill'"
            ).fetchone()
            arow = con.execute(
                "SELECT agent_id FROM agent_cache_stats WHERE agent_id='hermes:s1' AND category='spill'"
            ).fetchone()
        finally:
            con.close()
        self.assertIsNotNone(row)
        self.assertGreater(row[0], 0)
        self.assertIsNotNone(arow)

    def test_mcp_bridge_exposes_recall_get_with_slice_schema_when_spill_enabled(self):
        from toolrecall.mcp_bridge import MCPBridge
        from tests.test_mcp_bridge import MockDaemonServer

        sock_path = os.path.join(self._tmp, "mcp_spill.sock")
        daemon = MockDaemonServer(sock_path)
        daemon.start(
            ping_response={
                "allowed_paths": ["/tmp"],
                "allow_terminal": True,
                "allow_invalidate": True,
                "multiplex_enabled": False,
                "recall_enabled": False,
                "spill_enabled": True,
            }
        )
        try:
            bridge = MCPBridge(sock_path)
            resp = bridge.handle_request({"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            tools = {t["name"]: t for t in resp["result"]["tools"]}
            self.assertNotIn("recall_store", tools)
            self.assertIn("recall_get", tools)
            props = tools["recall_get"]["inputSchema"]["properties"]
            self.assertIn("start_line", props)
            self.assertIn("end_line", props)
            self.assertIn("query", props)
        finally:
            daemon.stop()


class TestHermesSpillPlugin(unittest.TestCase):
    """External Hermes plugin: fast-path skips, absent-socket fail-open, UDS round-trip."""

    @classmethod
    def setUpClass(cls):
        plugin_file = (
            Path(__file__).resolve().parent.parent
            / "plugins"
            / "hermes-toolrecall-spill"
            / "__init__.py"
        )
        spec = importlib.util.spec_from_file_location("hermes_toolrecall_spill_test", plugin_file)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls.plugin = mod

    def setUp(self):
        self._orig_env = dict(os.environ)
        self._tmp = tempfile.mkdtemp()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_env)
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_fast_path_skips_and_fail_open(self):
        os.environ["TOOLRECALL_TRANSPORT"] = os.path.join(self._tmp, "missing.sock")
        hook = self.plugin._on_transform_tool_result
        self.assertIsNone(hook(tool_name="terminal", result="small"))
        self.assertIsNone(hook(tool_name="patch", result="x" * 10000))
        self.assertIsNone(hook(tool_name="terminal", result="[toolrecall spill] " + "x" * 10000))
        self.assertIsNone(hook(tool_name="terminal", result="x" * 10000))

    def test_uds_roundtrip_and_register(self):
        sock_path = os.path.join(self._tmp, "plugin_spill.sock")
        os.environ["TOOLRECALL_TRANSPORT"] = sock_path
        seen: list[dict] = []

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(2)

        def _serve_one():
            conn, _ = srv.accept()
            with conn:
                hdr = conn.recv(4)
                (n,) = struct.unpack("!I", hdr)
                buf = b""
                while len(buf) < n:
                    chunk = conn.recv(n - len(buf))
                    if not chunk:
                        break
                    buf += chunk
                req = json.loads(buf.decode("utf-8"))
                seen.append(req)
                reply = json.dumps(
                    {"spilled": True, "preview": "[toolrecall spill] mock-preview", "node_id": "n1"}
                ).encode("utf-8")
                conn.sendall(struct.pack("!I", len(reply)) + reply)

        th = threading.Thread(target=_serve_one, daemon=True)
        th.start()
        try:
            payload = json.dumps({"output": "z" * 10_000, "exit_code": 0})
            out = self.plugin._on_transform_tool_result(
                tool_name="terminal", result=payload, session_id="sess-42"
            )
            th.join(timeout=2)
        finally:
            srv.close()

        self.assertEqual(out, "[toolrecall spill] mock-preview")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["cmd"], "spill_output")
        self.assertEqual(seen[0]["tool_name"], "terminal")
        self.assertEqual(seen[0]["agent_id"], "hermes:sess-42")

        ctx = mock.Mock()
        self.plugin.register(ctx)
        ctx.register_hook.assert_called_once_with(
            "transform_tool_result", self.plugin._on_transform_tool_result
        )
