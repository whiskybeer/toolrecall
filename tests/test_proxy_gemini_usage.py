"""Tests for Gemini ``usageMetadata``, routing, streaming detection, and proxy round-trip."""

from __future__ import annotations

import csv
import http.client
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import toolrecall.proxy as proxy_mod  # noqa: E402
from toolrecall import working_set as ws  # noqa: E402
from toolrecall.proxy import usage as usage_mod  # noqa: E402
from toolrecall.proxy import working_set_policy as ws_policy  # noqa: E402
from toolrecall.telemetry import usage_lane  # noqa: E402


class _MockGeminiUpstream(http.server.BaseHTTPRequestHandler):
    """Captures incoming path/headers/body and replies with canned Gemini JSON or SSE."""

    protocol_version = "HTTP/1.1"
    last_path = ""
    last_body = b""
    last_headers: dict[str, str] = {}
    mode = "json"  # "json" | "sse"
    turn_usage_seq: list[dict] = []
    status_seq: list[int] = []
    turn_idx = 0

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(n) if n > 0 else b""
        _MockGeminiUpstream.last_path = self.path
        _MockGeminiUpstream.last_body = body
        _MockGeminiUpstream.last_headers = {k.lower(): v for k, v in self.headers.items()}
        idx = _MockGeminiUpstream.turn_idx
        _MockGeminiUpstream.turn_idx += 1
        status = (
            _MockGeminiUpstream.status_seq[idx]
            if idx < len(_MockGeminiUpstream.status_seq)
            else 200
        )
        if status != 200:
            err = json.dumps(
                {"error": {"code": status, "message": f"upstream error {status}"}}
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return
        um = (
            _MockGeminiUpstream.turn_usage_seq[idx]
            if idx < len(_MockGeminiUpstream.turn_usage_seq)
            else {
                "promptTokenCount": max(1, len(body) // 4),
                "candidatesTokenCount": 25,
                "thoughtsTokenCount": 40,
                "cachedContentTokenCount": 500,
                "totalTokenCount": max(1, len(body) // 4) + 65,
            }
        )
        if _MockGeminiUpstream.mode == "sse":
            chunks = [
                {
                    "candidates": [
                        {"content": {"role": "model", "parts": [{"thought": True, "text": "hmm"}]}}
                    ],
                    "usageMetadata": {"promptTokenCount": um["promptTokenCount"]},
                },
                {
                    "candidates": [
                        {
                            "content": {"role": "model", "parts": [{"text": "Done."}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": um,
                },
            ]
            payload = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            resp = {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "Ok."}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": um,
            }
            payload = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    def log_message(self, format, *args):  # noqa: A002
        pass


class TestGeminiUsageParsingAndAttribution(unittest.TestCase):
    def test_try_parse_usage_non_streaming_and_thoughts_billing(self):
        body = json.dumps(
            {
                "candidates": [{"content": {"parts": [{"text": "hi"}]}, "finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": 1200,
                    "cachedContentTokenCount": 800,
                    "candidatesTokenCount": 40,
                    "thoughtsTokenCount": 110,
                    "totalTokenCount": 1350,
                },
            }
        )
        u = proxy_mod._try_parse_usage(body)
        self.assertEqual(u["prompt_tokens"], 1200)
        self.assertEqual(u["completion_tokens"], 150)  # candidates + thoughts!
        self.assertEqual(u["cache_read_tokens"], 800)
        self.assertEqual(u["cache_write_tokens"], 0)

    def test_try_parse_usage_non_sse_json_array_and_sse_tail(self):
        arr = json.dumps(
            [
                {"candidates": [{"content": {"parts": [{"text": "a"}]}}]},
                {
                    "candidates": [{"content": {"parts": [{"text": "b"}]}, "finishReason": "STOP"}],
                    "usageMetadata": {
                        "promptTokenCount": 2000,
                        "cachedContentTokenCount": 1500,
                        "candidatesTokenCount": 30,
                        "thoughtsTokenCount": 70,
                        "totalTokenCount": 2100,
                    },
                },
            ]
        )
        u_arr = proxy_mod._try_parse_usage(arr)
        self.assertEqual(u_arr["prompt_tokens"], 2000)
        self.assertEqual(u_arr["completion_tokens"], 100)
        self.assertEqual(u_arr["cache_read_tokens"], 1500)

        # Truncated tail (> 8 KiB streamed JSON array) still parses final usageMetadata
        big_padding = json.dumps([{"text": "x" * 10_000}])[:-1]
        tail_fragment = (
            big_padding[-200:]
            + ', {"candidates": [{"finishReason": "STOP"}], "usageMetadata": '
            + '{"promptTokenCount": 3333, "candidatesTokenCount": 20, "thoughtsTokenCount": 5, "totalTokenCount": 3358}}]'
        )
        u_tail = proxy_mod._parse_sse_usage_tail(tail_fragment.encode("utf-8"))
        self.assertEqual(u_tail["prompt_tokens"], 3333)
        self.assertEqual(u_tail["completion_tokens"], 25)

        # SSE chunks (?alt=sse): last usageMetadata wins
        sse = (
            'data: {"candidates": [], "usageMetadata": {"promptTokenCount": 100}}\n\n'
            'data: {"candidates": [{"finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 500, "cachedContentTokenCount": 300, "candidatesTokenCount": 10, "thoughtsTokenCount": 40, "totalTokenCount": 550}}\n\n'
        )
        u_sse = proxy_mod._parse_sse_usage_tail(sse.encode("utf-8"))
        self.assertEqual(u_sse["prompt_tokens"], 500)
        self.assertEqual(u_sse["completion_tokens"], 50)
        self.assertEqual(u_sse["cache_read_tokens"], 300)

    def test_sse_complete_and_attribution_and_path_gates(self):
        complete_sse = 'data: {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}\n\n'
        partial_sse = 'data: {"candidates": [{"content": {"parts": [{"text": "partial"}]}}]}\n\n'
        self.assertTrue(proxy_mod._sse_complete(complete_sse))
        self.assertFalse(proxy_mod._sse_complete(partial_sse))

        from toolrecall.proxy.attribution import (
            extract_gemini_model_from_path,
            extract_model_session,
        )

        self.assertEqual(
            extract_gemini_model_from_path("/v1/models/gemini-3-pro:generateContent"),
            "gemini-3-pro",
        )
        self.assertEqual(
            extract_gemini_model_from_path(
                "/v1/projects/p/locations/us/publishers/google/models/gemini-2.5-pro:generateContent"
            ),
            "gemini-2.5-pro",
        )
        self.assertEqual(
            extract_model_session(
                json.dumps({"contents": [], "session_id": "agy-s1"}).encode("utf-8"),
                "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            ),
            ("gemini-2.5-pro", "agy-s1"),
        )
        # Keep _is_dedup_path False for Gemini while _is_working_set_path is True
        self.assertFalse(proxy_mod._is_dedup_path("/v1beta/models/gemini-2.5-pro:generateContent"))
        self.assertTrue(
            proxy_mod._is_working_set_path("/v1beta/models/gemini-2.5-pro:generateContent")
        )
        self.assertTrue(
            proxy_mod._is_gemini_stream_path(
                "/v1/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
            )
        )
        self.assertFalse(
            proxy_mod._is_gemini_stream_path("/v1beta/models/gemini-2.5-pro:generateContent")
        )
        self.assertEqual(
            usage_lane.PROVIDER_OF_HOST.get("generativelanguage.googleapis.com"), "gemini"
        )


class TestProxyGeminiEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_allowed = proxy_mod._host_allowed
        proxy_mod._host_allowed = lambda h: True
        cls.upstream = http.server.HTTPServer(("127.0.0.1", 0), _MockGeminiUpstream)
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()
        cls._orig_connect = http.client.HTTPSConnection.connect

        def redirected(self):
            import socket

            self.sock = socket.create_connection(
                ("127.0.0.1", cls.upstream.server_port), self.timeout
            )

        http.client.HTTPSConnection.connect = redirected

    @classmethod
    def tearDownClass(cls):
        proxy_mod._host_allowed = cls._orig_allowed
        http.client.HTTPSConnection.connect = cls._orig_connect
        cls.upstream.shutdown()
        cls.upstream.server_close()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tr_e2e_gemini_"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.csv_path = str(self.tmp / "proxy_usage.csv")
        self.dec_path = str(self.tmp / "working_set_decisions.jsonl")
        self.state_path = str(self.tmp / "working_set_state.json")
        self.cfg_path = self.tmp / "working_set.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "trigger_tokens": 500,
                    "target_tokens": 100,
                    "min_batch_tokens": 200,
                    "cache_ratio": 0.05,
                    "protect_last": 2,
                    "expected_turns": 20,
                    "evict_ephemeral": True,
                    "min_ephemeral_chars": 384,
                }
            ),
            encoding="utf-8",
        )
        ws_policy._STATE_CACHE.clear()
        ws_policy._LAST_REFUSAL.clear()
        usage_mod._LAST_PROMPT.clear()
        usage_mod._PENDING_WAVE.clear()
        self._env_patch = patch.dict(
            os.environ,
            {
                "TOOLRECALL_FORWARD_WORKING_SET": "true",
                "TOOLRECALL_FORWARD_WORKING_SET_GEMINI": "true",
                "TOOLRECALL_FORWARD_IMPLICIT_ROUTING": "1",
                "TOOLRECALL_WORKING_SET_CONFIG": str(self.cfg_path),
                "TOOLRECALL_WORKING_SET_DECISIONS": self.dec_path,
                "TOOLRECALL_WORKING_SET_STATE": self.state_path,
                "TOOLRECALL_DATA_DIR": str(self.tmp / "data"),
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self._patches = [
            patch.object(proxy_mod, "_USAGE_LOG_PATH", self.csv_path),
            patch.object(
                proxy_mod.TransportClient,
                "send",
                lambda self, msg: {"_error": "daemon_unavailable"},
            ),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        # Initialize clean CSV header in temp path
        usage_mod._init_usage_log()

        self.proxy = proxy_mod.ThreadedHTTPServer(("127.0.0.1", 0), proxy_mod.ForwardProxyHandler)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.proxy.shutdown(), self.proxy.server_close()))
        _MockGeminiUpstream.turn_idx = 0
        _MockGeminiUpstream.turn_usage_seq = []
        _MockGeminiUpstream.status_seq = []

    def _post(self, path: str, body: dict, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=10)
        hdrs = {
            "Content-Type": "application/json",
            "x-goog-api-key": "AIza-fake-test-key",
            "X-ToolRecall-Run-Id": "gem-e2e-1",
            **(headers or {}),
        }
        conn.request("POST", path, body=json.dumps(body).encode("utf-8"), headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_hdrs, data

    def _wait_csv_rows(self, expected: int) -> list[dict[str, str]]:
        import time as _time

        deadline = _time.monotonic() + 2.0
        while True:
            with open(self.csv_path, newline="") as f:
                rows = list(csv.DictReader(f))
            if len(rows) >= expected or _time.monotonic() >= deadline:
                return rows
            _time.sleep(0.01)

    def test_streaming_v1_route_working_set_eviction_and_usage_and_wave_measured(self):
        # Verify /v1/models/...:streamGenerateContent routes to generativelanguage.googleapis.com
        # (not api.openai.com), triggers STREAM mode without "stream":true, evicts clean file body
        # after initial turn, logs usageMetadata + thoughtsTokenCount, and writes wave_measured.
        _MockGeminiUpstream.mode = "sse"
        _MockGeminiUpstream.turn_usage_seq = [
            # Turn 0 (no eviction yet -> 6000 prompt tokens establishes prev baseline)
            {
                "promptTokenCount": 6000,
                "cachedContentTokenCount": 0,
                "candidatesTokenCount": 30,
                "thoughtsTokenCount": 70,
                "totalTokenCount": 6100,
            },
            # Turn 1 (eviction fires -> prompt drops to 2000!)
            {
                "promptTokenCount": 2000,
                "cachedContentTokenCount": 1200,
                "candidatesTokenCount": 20,
                "thoughtsTokenCount": 30,
                "totalTokenCount": 2050,
            },
        ]

        turn0 = {
            "contents": [
                {"role": "user", "parts": [{"text": "Start"}]},
                {"role": "model", "parts": [{"text": "Ready"}]},
            ]
        }
        st0, hdrs0, _ = self._post(
            "/v1/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            turn0,
        )
        self.assertEqual(st0, 200)
        self.assertEqual(hdrs0.get("x-toolrecall-cache"), "STREAM")
        self.assertEqual(
            _MockGeminiUpstream.last_headers.get("host"), "generativelanguage.googleapis.com"
        )

        turn1 = {
            "contents": [
                {"role": "user", "parts": [{"text": "Read big file"}]},
                {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"name": "read_file", "args": {"Path": "/repo/a.py"}}}
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "name": "read_file",
                                "response": {"content": "def x():\n    pass\n" * 400},
                            }
                        }
                    ],
                },
                {"role": "model", "parts": [{"text": "Reading."}]},
                {"role": "user", "parts": [{"text": "Next"}]},
            ]
        }
        st1, hdrs1, _ = self._post(
            "/v1/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            turn1,
        )
        self.assertEqual(st1, 200)
        self.assertEqual(hdrs1.get("x-toolrecall-cache"), "STREAM")
        sent1 = json.loads(_MockGeminiUpstream.last_body.decode("utf-8"))
        self.assertIn(
            ws.POINTER_MARKER,
            sent1["contents"][2]["parts"][0]["functionResponse"]["response"]["content"],
        )

        rows = self._wait_csv_rows(2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["target_host"], "generativelanguage.googleapis.com")
        self.assertEqual(rows[0]["model"], "gemini-2.5-pro")
        self.assertEqual(rows[0]["prompt_tokens"], "6000")
        self.assertEqual(rows[0]["completion_tokens"], "100")  # 30 + 70
        self.assertEqual(rows[1]["prompt_tokens"], "2000")
        self.assertEqual(rows[1]["cache_read_tokens"], "1200")
        self.assertEqual(rows[1]["completion_tokens"], "50")  # 20 + 30

        decs = [
            json.loads(ln)
            for ln in Path(self.dec_path).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        measured = [d for d in decs if d.get("type") == "wave_measured"]
        self.assertEqual(len(measured), 1)
        self.assertEqual(measured[0]["measured_drop"], 4000)

    def test_non_streaming_v1beta_route_and_miss_usage(self):
        _MockGeminiUpstream.mode = "json"
        _MockGeminiUpstream.turn_usage_seq = [
            {
                "promptTokenCount": 4200,
                "cachedContentTokenCount": 3100,
                "candidatesTokenCount": 15,
                "thoughtsTokenCount": 25,
                "totalTokenCount": 4240,
            }
        ]
        st, hdrs, raw = self._post(
            "/v1beta/models/gemini-3-pro:generateContent",
            {
                "contents": [
                    {"role": "user", "parts": [{"text": "Hi"}]},
                    {"role": "model", "parts": [{"text": "Hello"}]},
                ]
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-toolrecall-cache"), "MISS")
        rows = self._wait_csv_rows(1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target_host"], "generativelanguage.googleapis.com")
        self.assertEqual(rows[0]["model"], "gemini-3-pro")
        self.assertEqual(rows[0]["prompt_tokens"], "4200")
        self.assertEqual(rows[0]["cache_read_tokens"], "3100")
        self.assertEqual(rows[0]["completion_tokens"], "40")

    def test_non_2xx_streaming_skips_usage_and_preserves_pending_wave_measured(self):
        _MockGeminiUpstream.mode = "sse"
        _MockGeminiUpstream.status_seq = [200, 429, 200, 503]
        _MockGeminiUpstream.turn_usage_seq = [
            {
                "promptTokenCount": 6000,
                "cachedContentTokenCount": 0,
                "candidatesTokenCount": 30,
                "thoughtsTokenCount": 70,
                "totalTokenCount": 6100,
            },
            {},
            {
                "promptTokenCount": 2000,
                "cachedContentTokenCount": 1200,
                "candidatesTokenCount": 20,
                "thoughtsTokenCount": 30,
                "totalTokenCount": 2050,
            },
            {},
        ]

        turn0 = {
            "contents": [
                {"role": "user", "parts": [{"text": "Start"}]},
                {"role": "model", "parts": [{"text": "Ready"}]},
            ]
        }
        st0, _, _ = self._post(
            "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse", turn0
        )
        self.assertEqual(st0, 200)
        rows0 = self._wait_csv_rows(1)
        self.assertEqual(len(rows0), 1)

        # Turn 1 triggers wave eviction, but first upstream attempt fails with 429
        turn1 = {
            "contents": [
                {"role": "user", "parts": [{"text": "Read big file"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "c1",
                                "name": "read_file",
                                "args": {"Path": "/repo/a.py"},
                            }
                        }
                    ],
                },
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionResponse": {
                                "id": "c1",
                                "name": "read_file",
                                "response": {"output": "def x():\n    pass\n" * 400},
                            }
                        }
                    ],
                },
                {"role": "model", "parts": [{"text": "Reading."}]},
                {"role": "user", "parts": [{"text": "Next"}]},
            ]
        }
        st1_429, _, _ = self._post(
            "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse", turn1
        )
        self.assertEqual(st1_429, 429)
        with open(self.csv_path, newline="") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 1)

        # Client retries Turn 1 -> sticky replay + 200 OK closes pending wave_measured cleanly!
        st1_200, _, _ = self._post(
            "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse", turn1
        )
        self.assertEqual(st1_200, 200)
        rows = self._wait_csv_rows(2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["prompt_tokens"], "2000")

        decs = [
            json.loads(ln)
            for ln in Path(self.dec_path).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        measured = [d for d in decs if d.get("type") == "wave_measured"]
        self.assertEqual(len(measured), 1)
        self.assertEqual(measured[0]["measured_drop"], 4000)

        # Subsequent 503 also writes 0 rows
        st_503, _, _ = self._post(
            "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse", turn0
        )
        self.assertEqual(st_503, 503)
        with open(self.csv_path, newline="") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 2)


if __name__ == "__main__":
    unittest.main()
