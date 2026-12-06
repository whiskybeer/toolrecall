"""Regression tests for forward-proxy target resolution (_resolve_target).

Bug: an explicit ``X-Target-Host: 127.0.0.1:8080`` (a local OpenAI-compatible
server such as llama.cpp) was treated like a localhost SDK redirect, so the
path-based fallback re-routed ``/v1/chat/completions`` / ``/v1/props`` to
api.openai.com — local-model prompts and the local API key left the machine.
An explicit X-Target-Host must be final; path / API-key routing only applies
when it is absent.

Pure unit tests — no daemon or outbound connection.
"""

import os
import sys
import unittest
import io
from email.message import Message
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from toolrecall.proxy import ForwardProxyHandler
from toolrecall.proxy.server import _host_allowed


def _resolve(path: str, headers: dict[str, str]) -> tuple[str, str]:
    handler = object.__new__(ForwardProxyHandler)
    msg = Message()
    for k, v in headers.items():
        msg[k] = v
    handler.headers = msg
    handler.path = path
    return handler._resolve_target()


class TestExplicitTargetIsFinal(unittest.TestCase):
    def test_loopback_target_not_rerouted_for_chat_completions(self):
        self.assertEqual(
            _resolve(
                "/v1/chat/completions",
                {
                    "Host": "127.0.0.1:64585",
                    "X-Target-Host": "127.0.0.1:8080",
                    "Authorization": "Bearer sk-local-abc",
                },
            ),
            ("127.0.0.1:8080", "/v1/chat/completions"),
        )

    def test_loopback_target_not_rerouted_for_other_v1_paths(self):
        for path in ("/v1/props", "/v1/models", "/v1/embeddings", "/v1/responses"):
            with self.subTest(path=path):
                self.assertEqual(
                    _resolve(path, {"X-Target-Host": "127.0.0.1:8080"}), ("127.0.0.1:8080", path)
                )

    def test_localhost_target_not_rerouted(self):
        self.assertEqual(
            _resolve("/v1/chat/completions", {"X-Target-Host": "localhost:11434"}),
            ("localhost:11434", "/v1/chat/completions"),
        )

    def test_key_prefix_does_not_override_explicit_target(self):
        for key in ("sk-or-x", "sk-ant-x", "xai-x"):
            with self.subTest(key=key):
                self.assertEqual(
                    _resolve(
                        "/v1/chat/completions",
                        {"X-Target-Host": "127.0.0.1:8080", "Authorization": f"Bearer {key}"},
                    ),
                    ("127.0.0.1:8080", "/v1/chat/completions"),
                )

    def test_explicit_cloud_target_unchanged(self):
        self.assertEqual(
            _resolve("/v1/chat/completions", {"X-Target-Host": "api.openai.com"}),
            ("api.openai.com", "/v1/chat/completions"),
        )


class TestNoTargetIsNeverGuessed(unittest.TestCase):
    """Default: without X-Target-Host nothing is routed to a cloud host."""

    def setUp(self):
        os.environ.pop("TOOLRECALL_FORWARD_IMPLICIT_ROUTING", None)
        self._cfg = mock.patch(
            "toolrecall.config.load_config", side_effect=RuntimeError("no config")
        )
        self._cfg.start()

    def tearDown(self):
        self._cfg.stop()

    def test_loopback_host_without_target_resolves_to_nothing(self):
        for path in (
            "/v1/chat/completions",
            "/v1/props",
            "/v1/models",
            "/v1/messages",
            "/v1beta/models",
        ):
            for host in ("127.0.0.1:8569", "localhost:8569", "[::1]:8569", ""):
                with self.subTest(path=path, host=host):
                    self.assertEqual(_resolve(path, {"Host": host} if host else {}), ("", path))

    def test_key_prefix_alone_does_not_pick_a_provider(self):
        for key in ("sk-or-x", "sk-ant-x", "xai-x", "sk-local"):
            with self.subTest(key=key):
                self.assertEqual(
                    _resolve(
                        "/v1/chat/completions",
                        {"Host": "127.0.0.1:8569", "Authorization": f"Bearer {key}"},
                    ),
                    ("", "/v1/chat/completions"),
                )

    def test_handle_refuses_locally_without_any_connection(self):
        handler = object.__new__(ForwardProxyHandler)
        msg = Message()
        msg["Host"] = "127.0.0.1:8569"
        msg["Content-Length"] = "2"
        handler.headers = msg
        handler.path = "/v1/chat/completions"
        handler.rfile, handler.wfile = io.BytesIO(b"{}"), io.BytesIO()
        sent = []
        handler.send_response = lambda code, *a: sent.append(code)
        handler.send_header = lambda *a: None
        handler.end_headers = lambda: None
        with (
            mock.patch("http.client.HTTPSConnection") as https,
            mock.patch("http.client.HTTPConnection") as http_,
            mock.patch("socket.create_connection") as sock,
        ):
            handler._handle("POST")
        self.assertEqual(sent, [400])
        self.assertIn(b"No upstream named", handler.wfile.getvalue())
        https.assert_not_called()
        http_.assert_not_called()
        sock.assert_not_called()


class TestUpstreamNamedInUrl(unittest.TestCase):
    """/t/<host>/... in the base URL names the upstream; no header, no guess."""

    def test_cloud_targets(self):
        cases = {
            "/t/api.anthropic.com/v1/messages": ("api.anthropic.com", "/v1/messages"),
            "/t/api.openai.com/v1/chat/completions": ("api.openai.com", "/v1/chat/completions"),
            "/t/openrouter.ai/api/v1/chat/completions": (
                "openrouter.ai",
                "/api/v1/chat/completions",
            ),
            "/t/generativelanguage.googleapis.com/v1beta/models/x:generateContent?alt=sse": (
                "generativelanguage.googleapis.com",
                "/v1beta/models/x:generateContent?alt=sse",
            ),
        }
        for path, want in cases.items():
            with self.subTest(path=path):
                self.assertEqual(_resolve(path, {"Host": "127.0.0.1:8569"}), want)

    def test_local_server_target_is_final(self):
        for key in ("sk-or-x", "sk-ant-x", "xai-x", "sk-local"):
            with self.subTest(key=key):
                self.assertEqual(
                    _resolve(
                        "/t/127.0.0.1:8080/v1/chat/completions",
                        {"Host": "127.0.0.1:8569", "Authorization": f"Bearer {key}"},
                    ),
                    ("127.0.0.1:8080", "/v1/chat/completions"),
                )

    def test_bare_target_and_query_on_host(self):
        self.assertEqual(_resolve("/t/127.0.0.1:8080", {}), ("127.0.0.1:8080", "/"))
        self.assertEqual(_resolve("/t/127.0.0.1:8080?x=1", {}), ("127.0.0.1:8080", "/?x=1"))

    def test_malformed_or_conflicting_target_is_refused(self):
        for path in ("/t//v1/models", "/t/evil.com@api.openai.com/v1/models", "/t/a b/v1"):
            with self.subTest(path=path):
                self.assertEqual(_resolve(path, {})[0], "")
        self.assertEqual(
            _resolve("/t/api.openai.com/v1/models", {"X-Target-Host": "127.0.0.1:8080"})[0], ""
        )
        self.assertEqual(
            _resolve("/t/127.0.0.1:8080/v1/models", {"X-Target-Host": "127.0.0.1:8080"}),
            ("127.0.0.1:8080", "/v1/models"),
        )

    def test_self_loop_refused_without_connection(self):
        handler = object.__new__(ForwardProxyHandler)
        msg = Message()
        msg["Host"] = "127.0.0.1:8569"
        handler.headers = msg
        handler.path = "/t/127.0.0.1:8569/v1/models"
        handler.server = mock.Mock(server_address=("127.0.0.1", 8569))
        handler.rfile, handler.wfile = io.BytesIO(b""), io.BytesIO()
        sent = []
        handler.send_response = lambda code, *a: sent.append(code)
        handler.send_header = lambda *a: None
        handler.end_headers = lambda: None
        with (
            mock.patch("http.client.HTTPConnection") as http_,
            mock.patch("http.client.HTTPSConnection") as https,
        ):
            handler._handle("GET")
        self.assertEqual(sent, [400])
        http_.assert_not_called()
        https.assert_not_called()


class TestProxyBaseFor(unittest.TestCase):
    def test_keeps_the_users_upstream(self):
        from toolrecall.cli.setup import proxy_base_for

        self.assertEqual(
            proxy_base_for("https://openrouter.ai/api/v1", 8569),
            "http://127.0.0.1:8569/t/openrouter.ai/api/v1",
        )
        self.assertEqual(
            proxy_base_for("http://127.0.0.1:8080/v1/", "8569"),
            "http://127.0.0.1:8569/t/127.0.0.1:8080/v1",
        )
        self.assertEqual(
            proxy_base_for("https://api.anthropic.com", 9000),
            "http://127.0.0.1:9000/t/api.anthropic.com",
        )

    def test_unreproducible_scheme_refused(self):
        from toolrecall.cli.setup import proxy_base_for

        self.assertIsNone(proxy_base_for("http://llm.corp.example/v1", 8569))
        self.assertIsNone(proxy_base_for("https://127.0.0.1:8443/v1", 8569))
        self.assertIsNone(proxy_base_for("not a url", 8569))


class TestImplicitRoutingOptIn(unittest.TestCase):
    """With implicit_routing opted in, the legacy SDK-redirect routing still applies."""

    def setUp(self):
        os.environ["TOOLRECALL_FORWARD_IMPLICIT_ROUTING"] = "1"

    def tearDown(self):
        os.environ.pop("TOOLRECALL_FORWARD_IMPLICIT_ROUTING", None)

    def test_localhost_host_path_routed(self):
        self.assertEqual(
            _resolve("/v1/chat/completions", {"Host": "127.0.0.1:8569"}),
            ("api.openai.com", "/v1/chat/completions"),
        )

    def test_anthropic_path_routed(self):
        self.assertEqual(
            _resolve("/v1/messages", {"Host": "localhost:8569"}),
            ("api.anthropic.com", "/v1/messages"),
        )

    def test_openrouter_key_routed_and_path_rewritten(self):
        self.assertEqual(
            _resolve(
                "/v1/chat/completions",
                {"Host": "127.0.0.1:8569", "Authorization": "Bearer sk-or-abc"},
            ),
            ("openrouter.ai", "/api/v1/chat/completions"),
        )


class TestForwardOnlyHostsLock(unittest.TestCase):
    """TOOLRECALL_FORWARD_ONLY_HOSTS must override FORWARD_HOSTS strictly."""

    def tearDown(self):
        os.environ.pop("TOOLRECALL_FORWARD_ONLY_HOSTS", None)

    def test_only_hosts_allows_listed_and_blocks_cloud_hosts(self):
        os.environ["TOOLRECALL_FORWARD_ONLY_HOSTS"] = "127.0.0.1:8080, localhost"
        self.assertTrue(_host_allowed("127.0.0.1:8080"))
        self.assertTrue(_host_allowed("127.0.0.1"))
        self.assertTrue(_host_allowed("localhost:11434"))
        self.assertFalse(_host_allowed("api.openai.com"))
        self.assertFalse(_host_allowed("openrouter.ai"))
        self.assertFalse(_host_allowed("api.anthropic.com"))
        self.assertFalse(_host_allowed("generativelanguage.googleapis.com"))

    def test_unset_only_hosts_preserves_default_allowlist(self):
        os.environ.pop("TOOLRECALL_FORWARD_ONLY_HOSTS", None)
        self.assertTrue(_host_allowed("api.openai.com"))
        self.assertTrue(_host_allowed("openrouter.ai"))
        self.assertFalse(_host_allowed("169.254.169.254"))


if __name__ == "__main__":
    unittest.main()
