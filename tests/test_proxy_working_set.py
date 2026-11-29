"""Tests for Anthropic/OpenAI forward-proxy working-set eviction and HTTP round-trip."""

from __future__ import annotations

import copy
import http.client
import http.server
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import toolrecall.proxy as proxy_mod  # noqa: E402
from toolrecall import working_set as ws  # noqa: E402
from toolrecall.proxy import working_set_policy as ws_policy  # noqa: E402


def _anthropic_payload() -> dict:
    big_clean = "def clean_fn():\n    return " + ("z" * 4_500)
    big_bash = "PASSED test_case\n" * 300
    return {
        "model": "claude-sonnet-4-6",
        "max_tokens": 1024,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Fix the bug."}]},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_read_1",
                        "name": "Read",
                        "input": {"file_path": "/repo/clean.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_bash_1",
                        "name": "Bash",
                        "input": {"command": "pytest -q"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_img_1",
                        "name": "Read",
                        "input": {"file_path": "/repo/shot.png"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_read_1",
                        "content": big_clean,
                        "cache_control": {"type": "ephemeral"},
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_bash_1",
                        "content": big_bash,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_img_1",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": "image/png",
                                    "data": "AAAA",
                                },
                            }
                        ],
                    },
                ],
            },
            {"role": "assistant", "content": [{"type": "text", "text": "Looking."}]},
            {"role": "user", "content": [{"type": "text", "text": "Continue."}]},
        ],
    }


def _clear_ws_env():
    for k in (
        "TOOLRECALL_FORWARD_WORKING_SET",
        "TOOLRECALL_WORKING_SET_CONFIG",
        "TOOLRECALL_WORKING_SET_DECISIONS",
        "TOOLRECALL_WORKING_SET_STATE",
        "TOOLRECALL_DATA_DIR",
        "TOOLRECALL_FORWARD_DEDUP",
        "TOOLRECALL_STABILIZE_PREFIX",
    ):
        os.environ.pop(k, None)


class TestProxyWorkingSetUnit(unittest.TestCase):
    def setUp(self):
        _clear_ws_env()
        self.tmp = Path(tempfile.mkdtemp(prefix="tr_ws_proxy_unit_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.addCleanup(_clear_ws_env)
        os.environ["TOOLRECALL_DATA_DIR"] = str(self.tmp / "data")
        self.cfg_path = self.tmp / "ws.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "trigger_tokens": 1_000,
                    "target_tokens": 200,
                    "min_batch_tokens": 500,
                    "cache_ratio": 0.10,
                    "protect_last": 2,
                    "expected_turns": 20,
                    "evict_ephemeral": True,
                    "evict_superseded_files": True,
                    "min_ephemeral_chars": 384,
                }
            ),
            encoding="utf-8",
        )
        os.environ["TOOLRECALL_WORKING_SET_CONFIG"] = str(self.cfg_path)
        os.environ["TOOLRECALL_WORKING_SET_DECISIONS"] = str(self.tmp / "decisions.jsonl")
        os.environ["TOOLRECALL_WORKING_SET_STATE"] = str(self.tmp / "state.json")

    def test_disabled_by_default_is_passthrough(self):
        os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "false"
        raw = json.dumps(_anthropic_payload()).encode("utf-8")
        out, stats = proxy_mod._maybe_working_set_body(raw)
        self.assertIsNone(stats)
        self.assertEqual(out, raw)

    def test_json_enabled_false_is_respected(self):
        os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "true"
        self.cfg_path.write_text(json.dumps({"enabled": False}), encoding="utf-8")
        raw = json.dumps(_anthropic_payload()).encode("utf-8")
        out, stats = proxy_mod._maybe_working_set_body(raw)
        self.assertIsNone(stats)
        self.assertEqual(out, raw)

    def test_malformed_json_fails_open(self):
        os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "true"
        raw = b"{not valid json"
        out, stats = proxy_mod._maybe_working_set_body(raw)
        self.assertIsNone(stats)
        self.assertEqual(out, raw)

    def test_evicts_and_sticky_replays_preserving_cache_control_and_media(self):
        os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "true"
        p1 = _anthropic_payload()
        raw1 = json.dumps(p1).encode("utf-8")
        out1_b, st1 = proxy_mod._maybe_working_set_body(raw1)
        self.assertIsNotNone(st1)
        assert st1 is not None
        self.assertEqual(st1["evicted_messages"], 2)
        env1 = json.loads(out1_b.decode("utf-8"))
        blk_list = env1["messages"][2]["content"]
        self.assertEqual(blk_list[0]["cache_control"], {"type": "ephemeral"})
        self.assertIn(ws.POINTER_MARKER, blk_list[0]["content"])
        self.assertIn("Stale terminal output evicted", blk_list[1]["content"])
        # Media block must remain untouched
        self.assertEqual(blk_list[2]["content"][0]["type"], "image")
        self.assertTrue((self.tmp / "data" / "ws_evicted").is_dir())
        self.assertTrue((self.tmp / "state.json").is_file())

        # Turn 2: caller resends UNMUTATED Turn 1 messages + assistant/user turn
        p2 = copy.deepcopy(p1)
        p2["messages"].extend(
            [
                {"role": "assistant", "content": [{"type": "text", "text": "Ok"}]},
                {"role": "user", "content": [{"type": "text", "text": "Next"}]},
            ]
        )
        out2_b, st2 = proxy_mod._maybe_working_set_body(json.dumps(p2).encode("utf-8"))
        self.assertIsNotNone(st2)
        assert st2 is not None
        self.assertEqual(st2["replayed"], 2)
        self.assertEqual(st2["evicted_messages"], 0)
        env2 = json.loads(out2_b.decode("utf-8"))
        # Prefix identical to Turn 1!
        self.assertEqual(env2["messages"][: len(p1["messages"])], env1["messages"])

        dec_lines = [
            json.loads(ln)
            for ln in (self.tmp / "decisions.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        self.assertEqual(sum(1 for d in dec_lines if d.get("allowed") is True), 1)


class _AnthropicUpstream(http.server.BaseHTTPRequestHandler):
    last_body: bytes | None = None
    last_path: str = ""
    last_content_length: str | None = None

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        _AnthropicUpstream.last_body = self.rfile.read(length)
        _AnthropicUpstream.last_path = self.path
        _AnthropicUpstream.last_content_length = self.headers.get("Content-Length")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        payload = json.dumps(
            {
                "id": "msg_mock",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 100, "cache_read_input_tokens": 50, "output_tokens": 5},
            }
        ).encode("utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        pass


class TestProxyWorkingSetHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_usage = proxy_mod._USAGE_LOG_PATH
        cls._usage_dir = tempfile.mkdtemp(prefix="tr_proxy_ws_usage_")
        proxy_mod._USAGE_LOG_PATH = os.path.join(cls._usage_dir, "proxy_usage.csv")
        cls._orig_allowed = proxy_mod._host_allowed
        proxy_mod._host_allowed = lambda h: h.startswith("api.anthropic.com")
        cls.upstream = http.server.HTTPServer(("127.0.0.1", 0), _AnthropicUpstream)
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        cls._orig_connect = http.client.HTTPSConnection.connect

        def redirected(self):
            self.sock = socket.create_connection(
                ("127.0.0.1", cls.upstream.server_port), self.timeout
            )

        http.client.HTTPSConnection.connect = redirected

    @classmethod
    def tearDownClass(cls):
        proxy_mod._host_allowed = cls._orig_allowed
        http.client.HTTPSConnection.connect = cls._orig_connect
        proxy_mod._USAGE_LOG_PATH = cls._orig_usage
        shutil.rmtree(cls._usage_dir, ignore_errors=True)
        cls.upstream.shutdown()

    def setUp(self):
        _clear_ws_env()
        self.tmp = Path(tempfile.mkdtemp(prefix="tr_proxy_ws_http_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.addCleanup(_clear_ws_env)
        os.environ["TOOLRECALL_DATA_DIR"] = str(self.tmp / "data")
        cfg_p = self.tmp / "ws.json"
        cfg_p.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "trigger_tokens": 1_000,
                    "target_tokens": 200,
                    "min_batch_tokens": 500,
                    "cache_ratio": 0.10,
                    "protect_last": 2,
                    "expected_turns": 20,
                    "evict_ephemeral": True,
                    "evict_superseded_files": True,
                    "min_ephemeral_chars": 384,
                }
            ),
            encoding="utf-8",
        )
        os.environ["TOOLRECALL_WORKING_SET_CONFIG"] = str(cfg_p)
        os.environ["TOOLRECALL_WORKING_SET_DECISIONS"] = str(self.tmp / "decisions.jsonl")
        os.environ["TOOLRECALL_WORKING_SET_STATE"] = str(self.tmp / "state.json")
        os.environ["TOOLRECALL_FORWARD_DEDUP"] = "false"
        os.environ["TOOLRECALL_STABILIZE_PREFIX"] = "false"

    def _start_proxy(self):
        srv = http.server.HTTPServer(("127.0.0.1", 0), proxy_mod.ForwardProxyHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv

    def _post(self, port: int, path: str, body: bytes, extra_headers: dict | None = None):
        headers = {
            "Host": "api.anthropic.com",
            "Content-Type": "application/json",
            "x-api-key": "test-key",
            "anthropic-version": "2023-06-01",
        }
        headers.update(extra_headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp, data

    def test_http_roundtrip_off_vs_on_and_optout_and_count_tokens(self):
        srv = self._start_proxy()
        p1 = _anthropic_payload()
        raw1 = json.dumps(p1).encode("utf-8")

        # 1. Default OFF: upstream gets exact raw bytes
        os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "false"
        resp, _ = self._post(srv.server_port, "/v1/messages", raw1)
        self.assertEqual(resp.status, 200)
        self.assertEqual(_AnthropicUpstream.last_body, raw1)

        # 2. Opt-out header bypasses even when ON
        os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "true"
        self._post(
            srv.server_port,
            "/v1/messages",
            raw1,
            extra_headers={"X-ToolRecall-No-Working-Set": "1"},
        )
        self.assertEqual(_AnthropicUpstream.last_body, raw1)

        # 3. count_tokens never rewritten
        self._post(srv.server_port, "/v1/messages/count_tokens", raw1)
        self.assertEqual(_AnthropicUpstream.last_body, raw1)

        # 4. ON with ?beta=true: upstream sees smaller evicted body + matching Content-Length
        self._post(srv.server_port, "/v1/messages?beta=true", raw1)
        assert _AnthropicUpstream.last_body is not None
        sent1 = _AnthropicUpstream.last_body
        self.assertLess(len(sent1), len(raw1))
        self.assertEqual(int(_AnthropicUpstream.last_content_length or "0"), len(sent1))
        env1 = json.loads(sent1.decode("utf-8"))
        self.assertIn(ws.POINTER_MARKER, env1["messages"][2]["content"][0]["content"])

        # 5. Turn 2 unmutated prefix arrives upstream byte-aligned with Turn 1 eviction
        p2 = copy.deepcopy(p1)
        p2["messages"].extend(
            [
                {"role": "assistant", "content": [{"type": "text", "text": "Ack"}]},
                {"role": "user", "content": [{"type": "text", "text": "Go on"}]},
            ]
        )
        self._post(srv.server_port, "/v1/messages", json.dumps(p2).encode("utf-8"))
        env2 = json.loads((_AnthropicUpstream.last_body or b"{}").decode("utf-8"))
        self.assertEqual(env2["messages"][: len(p1["messages"])], env1["messages"])

    def test_anthropic_4slot_pinned_breakpoint_lifecycle_and_tool_use_eviction(self):
        os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "true"
        Path(os.environ["TOOLRECALL_WORKING_SET_CONFIG"]).write_text(
            json.dumps(
                {
                    "enabled": True,
                    "trigger_tokens": 1_200,
                    "target_tokens": 300,
                    "min_batch_tokens": 400,
                    "cache_ratio": 0.10,
                    "protect_last": 2,
                    "expected_turns": 25,
                    "evict_ephemeral": True,
                    "evict_superseded_files": True,
                    "evict_tool_inputs": True,
                    "min_ephemeral_chars": 384,
                    "min_tool_input_chars": 384,
                    "pin_anthropic_breakpoint": True,
                }
            ),
            encoding="utf-8",
        )

        big_bash_1 = "python3 -c '\n" + ("print(1)\n" * 250) + "'"
        big_out_1 = "PASSED test_alpha\n" * 320
        big_bash_2 = "python3 -c '\n" + ("print(2)\n" * 250) + "'"
        big_out_2 = "PASSED test_beta\n" * 320
        cc_1h = {"type": "ephemeral", "ttl": "1h"}

        def _req(msgs):
            env = {
                "model": "claude-sonnet-4-6",
                "system": [
                    {"type": "text", "text": "header"},
                    {"type": "text", "text": "s1", "cache_control": dict(cc_1h)},
                    {"type": "text", "text": "s2", "cache_control": dict(cc_1h)},
                ],
                "messages": copy.deepcopy(msgs),
            }
            # Mimic Claude Code's 2 message breakpoints on [-2] and [-1] (4 total!).
            if len(env["messages"]) >= 2:
                env["messages"][-2]["content"][-1]["cache_control"] = dict(cc_1h)
                env["messages"][-1]["content"][-1]["cache_control"] = dict(cc_1h)
            return env

        # Canonical messages up to Wave 1 (Turn 1 -> triggers Wave 1)
        canon = [
            {"role": "user", "content": [{"type": "text", "text": "Issue 1"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "Checking...", "signature": "sig_w1"},
                    {
                        "type": "tool_use",
                        "id": "tu1",
                        "name": "Bash",
                        "input": {"command": big_bash_1},
                    },
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu1", "content": big_out_1}],
            },
            {"role": "assistant", "content": [{"type": "text", "text": "Done issue 1."}]},
            {"role": "user", "content": [{"type": "text", "text": "Issue 2"}]},
        ]
        out1_b, st1 = proxy_mod._maybe_working_set_body(json.dumps(_req(canon)).encode("utf-8"))
        self.assertIsNotNone(st1)
        assert st1 is not None
        self.assertGreaterEqual(st1["evicted_messages"], 2)
        self.assertEqual(st1["cache_write_ratio"], 2.0)
        env1 = json.loads(out1_b.decode("utf-8"))
        self.assertEqual(env1["messages"][1]["content"][0]["signature"], "sig_w1")
        self.assertIn(ws.POINTER_MARKER, env1["messages"][1]["content"][1]["input"]["command"])
        self.assertIn(ws.POINTER_MARKER, env1["messages"][2]["content"][0]["content"])
        sys_cc1, msg_cc1 = ws_policy._count_envelope_cache_controls(env1)
        self.assertEqual(sys_cc1 + len(msg_cc1), 4)

        # Turn 2 (below Wave 2 threshold): normal turn preserves 4 slots and pins Wave 1 end (idx 4)
        canon.extend(
            [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu2",
                            "name": "Bash",
                            "input": {"command": "pytest -k beta"},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu2", "content": "short ok"}
                    ],
                },
            ]
        )
        out2_b, st2 = proxy_mod._maybe_working_set_body(json.dumps(_req(canon)).encode("utf-8"))
        self.assertIsNotNone(st2)
        assert st2 is not None
        self.assertTrue(st2["pinned"])
        env2 = json.loads(out2_b.decode("utf-8"))
        sys_cc2, msg_cc2 = ws_policy._count_envelope_cache_controls(env2)
        self.assertEqual(sys_cc2 + len(msg_cc2), 4)
        self.assertEqual([m for m, _ in msg_cc2], [4, 6])
        self.assertEqual(env2["messages"][4]["content"][-1]["cache_control"], cc_1h)
        self.assertNotIn("cache_control", env2["messages"][5]["content"][-1])

        # Turn 3 (triggers Wave 2): keeps pin at idx 4 on THIS wave request AND evicts strictly after idx 4!
        canon.extend(
            [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu3",
                            "name": "Bash",
                            "input": {"command": big_bash_2},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu3", "content": big_out_2}
                    ],
                },
                {"role": "assistant", "content": [{"type": "text", "text": "Working."}]},
                {"role": "user", "content": [{"type": "text", "text": "Finish."}]},
            ]
        )
        out3_b, st3 = proxy_mod._maybe_working_set_body(json.dumps(_req(canon)).encode("utf-8"))
        self.assertIsNotNone(st3)
        assert st3 is not None
        self.assertGreaterEqual(st3["evicted_messages"], 2)
        self.assertTrue(st3.get("pinned_on_wave"))
        env3 = json.loads(out3_b.decode("utf-8"))
        sys_cc3, msg_cc3 = ws_policy._count_envelope_cache_controls(env3)
        self.assertEqual(sys_cc3 + len(msg_cc3), 4)
        self.assertEqual([m for m, _ in msg_cc3], [4, 10])
        self.assertIn(ws.POINTER_MARKER, env3["messages"][7]["content"][0]["input"]["command"])
        self.assertIn(ws.POINTER_MARKER, env3["messages"][8]["content"][0]["content"])

        # Turn 4: pinned breakpoint advances cleanly to Wave 2 end (idx 10), still 4 slots total!
        canon.extend(
            [
                {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
                {"role": "user", "content": [{"type": "text", "text": "Verify."}]},
            ]
        )
        out4_b, st4 = proxy_mod._maybe_working_set_body(json.dumps(_req(canon)).encode("utf-8"))
        self.assertIsNotNone(st4)
        assert st4 is not None
        self.assertTrue(st4["pinned"])
        env4 = json.loads(out4_b.decode("utf-8"))
        sys_cc4, msg_cc4 = ws_policy._count_envelope_cache_controls(env4)
        self.assertEqual(sys_cc4 + len(msg_cc4), 4)
        self.assertEqual([m for m, _ in msg_cc4], [10, 12])

    def test_concurrent_interleaved_anthropic_sessions_keep_independent_pins(self):
        os.environ["TOOLRECALL_FORWARD_WORKING_SET"] = "true"
        Path(os.environ["TOOLRECALL_WORKING_SET_CONFIG"]).write_text(
            json.dumps(
                {
                    "enabled": True,
                    "trigger_tokens": 1_200,
                    "target_tokens": 300,
                    "min_batch_tokens": 400,
                    "cache_ratio": 0.10,
                    "protect_last": 2,
                    "expected_turns": 25,
                    "evict_ephemeral": True,
                    "evict_superseded_files": True,
                    "evict_tool_inputs": True,
                    "min_ephemeral_chars": 384,
                    "min_tool_input_chars": 384,
                    "pin_anthropic_breakpoint": True,
                }
            ),
            encoding="utf-8",
        )
        cc_1h = {"type": "ephemeral", "ttl": "1h"}

        def _make_session(tag: str, uid: str):
            cmd = f"echo {tag}\n" + (f"print({tag!r})\n" * 250)
            out = f"OK {tag}\n" * 350
            return [
                {"role": "user", "content": [{"type": "text", "text": f"Session {tag} task"}]},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": uid,
                            "name": "Bash",
                            "input": {"command": cmd},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": uid, "content": out}],
                },
                {"role": "assistant", "content": [{"type": "text", "text": f"Step 1 {tag}."}]},
                {"role": "user", "content": [{"type": "text", "text": f"Boundary {tag}"}]},
            ]

        def _req(msgs):
            env = {
                "model": "claude-sonnet-4-6",
                "system": [
                    {"type": "text", "text": "s1", "cache_control": dict(cc_1h)},
                    {"type": "text", "text": "s2", "cache_control": dict(cc_1h)},
                ],
                "messages": copy.deepcopy(msgs),
            }
            env["messages"][-2]["content"][-1]["cache_control"] = dict(cc_1h)
            env["messages"][-1]["content"][-1]["cache_control"] = dict(cc_1h)
            return env

        sess_a = _make_session("alpha", "tu_alpha_1")
        sess_b = _make_session("beta", "tu_beta_1")

        # Wave 1 on Tab A, then Wave 1 on Tab B sharing the same state.json
        _, st_a1 = proxy_mod._maybe_working_set_body(json.dumps(_req(sess_a)).encode("utf-8"))
        _, st_b1 = proxy_mod._maybe_working_set_body(json.dumps(_req(sess_b)).encode("utf-8"))
        self.assertIsNotNone(st_a1)
        self.assertIsNotNone(st_b1)
        assert st_a1 is not None and st_b1 is not None
        self.assertGreaterEqual(st_a1["evicted_messages"], 2)
        self.assertGreaterEqual(st_b1["evicted_messages"], 2)

        # Verify two distinct per-conversation pin keys exist in working_set_state.json
        state_data = json.loads(
            Path(os.environ["TOOLRECALL_WORKING_SET_STATE"]).read_text(encoding="utf-8")
        )
        pin_entries = {
            k: v for k, v in state_data.items() if k.startswith(ws_policy._PIN_STATE_PREFIX)
        }
        self.assertEqual(len(pin_entries), 2)
        self.assertNotEqual(len(set(pin_entries.values())), 1)

        # Follow-up turns on BOTH tabs must independently pin their own Wave 1 boundary (idx 4)!
        sess_a.extend(
            [
                {"role": "assistant", "content": [{"type": "text", "text": "Ack alpha"}]},
                {"role": "user", "content": [{"type": "text", "text": "Next alpha"}]},
            ]
        )
        sess_b.extend(
            [
                {"role": "assistant", "content": [{"type": "text", "text": "Ack beta"}]},
                {"role": "user", "content": [{"type": "text", "text": "Next beta"}]},
            ]
        )
        out_a2, st_a2 = proxy_mod._maybe_working_set_body(json.dumps(_req(sess_a)).encode("utf-8"))
        out_b2, st_b2 = proxy_mod._maybe_working_set_body(json.dumps(_req(sess_b)).encode("utf-8"))
        self.assertIsNotNone(st_a2)
        self.assertIsNotNone(st_b2)
        assert st_a2 is not None and st_b2 is not None
        self.assertTrue(st_a2["pinned"])
        self.assertTrue(st_b2["pinned"])
        env_a2 = json.loads(out_a2.decode("utf-8"))
        env_b2 = json.loads(out_b2.decode("utf-8"))
        sa, ma = ws_policy._count_envelope_cache_controls(env_a2)
        sb, mb = ws_policy._count_envelope_cache_controls(env_b2)
        self.assertEqual(sa + len(ma), 4)
        self.assertEqual(sb + len(mb), 4)
        self.assertEqual([m for m, _ in ma], [4, 6])
        self.assertEqual([m for m, _ in mb], [4, 6])
        self.assertIn("Boundary alpha", env_a2["messages"][4]["content"][0]["text"])
        self.assertIn("Boundary beta", env_b2["messages"][4]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
