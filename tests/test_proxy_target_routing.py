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
from email.message import Message

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from toolrecall.proxy import ForwardProxyHandler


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
            _resolve("/v1/chat/completions", {
                "Host": "127.0.0.1:64585",
                "X-Target-Host": "127.0.0.1:8080",
                "Authorization": "Bearer sk-local-abc",
            }),
            ("127.0.0.1:8080", "/v1/chat/completions"),
        )

    def test_loopback_target_not_rerouted_for_other_v1_paths(self):
        for path in ("/v1/props", "/v1/models", "/v1/embeddings", "/v1/responses"):
            with self.subTest(path=path):
                self.assertEqual(_resolve(path, {"X-Target-Host": "127.0.0.1:8080"}), ("127.0.0.1:8080", path))

    def test_localhost_target_not_rerouted(self):
        self.assertEqual(
            _resolve("/v1/chat/completions", {"X-Target-Host": "localhost:11434"}),
            ("localhost:11434", "/v1/chat/completions"),
        )

    def test_key_prefix_does_not_override_explicit_target(self):
        for key in ("sk-or-x", "sk-ant-x", "xai-x"):
            with self.subTest(key=key):
                self.assertEqual(
                    _resolve("/v1/chat/completions", {"X-Target-Host": "127.0.0.1:8080", "Authorization": f"Bearer {key}"}),
                    ("127.0.0.1:8080", "/v1/chat/completions"),
                )

    def test_explicit_cloud_target_unchanged(self):
        self.assertEqual(
            _resolve("/v1/chat/completions", {"X-Target-Host": "api.openai.com"}),
            ("api.openai.com", "/v1/chat/completions"),
        )


class TestImplicitRoutingUnchanged(unittest.TestCase):
    """Without X-Target-Host the legacy SDK-redirect routing still applies."""

    def test_localhost_host_path_routed(self):
        self.assertEqual(_resolve("/v1/chat/completions", {"Host": "127.0.0.1:8569"}), ("api.openai.com", "/v1/chat/completions"))

    def test_anthropic_path_routed(self):
        self.assertEqual(_resolve("/v1/messages", {"Host": "localhost:8569"}), ("api.anthropic.com", "/v1/messages"))

    def test_openrouter_key_routed_and_path_rewritten(self):
        self.assertEqual(
            _resolve("/v1/chat/completions", {"Host": "127.0.0.1:8569", "Authorization": "Bearer sk-or-abc"}),
            ("openrouter.ai", "/api/v1/chat/completions"),
        )


if __name__ == "__main__":
    unittest.main()
