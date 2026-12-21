"""Regression tests for Commit 4: proxy api_cache isolation, redaction, and method safety."""

from __future__ import annotations

import csv
import email.message
import hashlib
import io
import json
from unittest import mock

from toolrecall.keys import api_request_hash
from toolrecall.proxy import server as proxy_server, usage as proxy_usage


def _make_handler(
    headers: dict[str, str] | None = None,
    body: bytes = b"{}",
    client_cmds: list | None = None,
):
    h = proxy_server.ForwardProxyHandler.__new__(proxy_server.ForwardProxyHandler)
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    h.headers = msg
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()
    h.path = "/"
    h.command = "POST"
    h._client = mock.Mock()
    if client_cmds is not None:
        h._client.send.side_effect = lambda cmd: client_cmds.append(cmd) or {"cached": False}
    else:
        h._client.send.return_value = {"cached": False}
    h.send_response = mock.Mock()
    h.send_header = mock.Mock()
    h.end_headers = mock.Mock()
    h._request_dedup_tokens = 0
    h._request_dedup_by_tool = {}
    h._run_id = None
    return h


def test_api_request_hash_backward_compatible_and_auth_isolated():
    # Direct 4-arg call stays byte-identical
    body = b'{"model":"gpt","messages":[]}'
    body_h = hashlib.sha256(body).hexdigest()
    expected = hashlib.sha256(
        f"POST:api.openai.com:/v1/chat/completions:{body_h}".encode()
    ).hexdigest()
    assert api_request_hash("POST", "api.openai.com", "/v1/chat/completions", body) == expected

    # Credential scopes isolate hashes
    h1 = _make_handler({"Authorization": "Bearer sk-user-1"})
    h2 = _make_handler({"Authorization": "Bearer sk-user-2"})
    h3 = _make_handler({})
    p1 = h1._request_policy("POST", "api.openai.com", "/v1/chat/completions", body)
    p2 = h2._request_policy("POST", "api.openai.com", "/v1/chat/completions", body)
    p3 = h3._request_policy("POST", "api.openai.com", "/v1/chat/completions", body)
    assert len({p1.request_hash, p2.request_hash, p3.request_hash}) == 3

    # ?key= also isolates Gemini requests
    g1 = h3._request_policy(
        "POST", "generativelanguage.googleapis.com", "/v1/models/x:generateContent?key=k1", body
    )
    g2 = h3._request_policy(
        "POST", "generativelanguage.googleapis.com", "/v1/models/x:generateContent?key=k2", body
    )
    assert g1.request_hash != g2.request_hash


def test_mutating_stateful_and_gemini_streaming_never_cached(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy_usage, "_USAGE_LOG_PATH", str(tmp_path / "usage.csv"))
    for method in ("PUT", "DELETE", "PATCH"):
        assert not proxy_server._is_cacheable_api_request(method, "/v1/objects/1")
        p = _make_handler()._request_policy(method, "api.openai.com", "/v1/objects/1", b"{}")
        assert p.no_cache is True
        assert p.canonical_profile == ""

    for path in (
        "/v1/batches",
        "/v1/batches/b1",
        "/v1/files",
        "/v1/threads/t1/runs",
        "/v1/operations/op1",
        "/v1/models/gemini:streamGenerateContent",
        "/v1/models/gemini:generateContent?alt=sse",
    ):
        assert not proxy_server._is_cacheable_api_request("POST", path), path

    assert proxy_server._is_gemini_streaming("/v1/models/gemini:streamGenerateContent?key=secret")
    assert proxy_server._is_gemini_streaming("/v1/models/gemini:generateContent?alt=sse")

    # Gemini streaming dispatches to _serve_streaming with no_cache/no canonical_profile
    cmds: list = []
    h = _make_handler(
        {
            "Host": "generativelanguage.googleapis.com",
            "X-Target-Host": "generativelanguage.googleapis.com",
            "X-ToolRecall-Canonicalize": "hermes",
            "Content-Length": "2",
        },
        body=b"{}",
        client_cmds=cmds,
    )
    h.path = "/v1beta/models/gemini-2.5-flash:streamGenerateContent?key=secret_key_val"
    h._serve_streaming = mock.Mock()
    h._handle("POST")
    h._serve_streaming.assert_called_once()
    policy = h._serve_streaming.call_args[0][-1]
    assert policy.no_cache is True
    assert policy.canonical_profile == ""


def test_unknown_canonical_profile_clears_profile_for_stream_tee():
    h = _make_handler({"X-ToolRecall-Canonicalize": "totally-unknown-profile-xyz"})
    p = h._request_policy("POST", "api.openai.com", "/v1/chat/completions", b'{"messages":[]}')
    assert p.canonical_profile == ""


def test_mutating_methods_still_enforce_ssrf_and_egress(monkeypatch):
    # SSRF still blocks DELETE to non-allowlisted host
    h_ssrf = _make_handler({"X-Target-Host": "169.254.169.254"})
    h_ssrf.path = "/latest/meta-data"
    h_ssrf._handle("DELETE")
    h_ssrf.send_response.assert_called_with(403)

    # Egress scan still blocks PUT carrying secrets
    monkeypatch.setattr("toolrecall.egress.egress_mode_from_config", lambda: ("block", []))
    monkeypatch.setattr(
        "toolrecall.egress.scan_egress",
        lambda b, mode="block", allow_rules=None: {
            "allowed": False,
            "matches": [{"rule": "openai_key"}],
        },
    )
    secret_body = b'{"secret":"sk-proj-1234567890abcdef"}'
    h_eg = _make_handler(
        {"X-Target-Host": "api.openai.com", "Content-Length": str(len(secret_body))},
        body=secret_body,
    )
    h_eg.path = "/v1/files"
    h_eg._handle("PUT")
    h_eg.send_response.assert_called_with(400)


def test_query_secret_redacted_in_csv_and_store_while_upstream_keeps_raw_path(
    tmp_path, monkeypatch
):
    csv_path = tmp_path / "usage.csv"
    with open(csv_path, "w", newline="") as f:
        f.write(proxy_usage._lane.USAGE_LOG_HEADER)
    monkeypatch.setattr(proxy_usage, "_USAGE_LOG_PATH", str(csv_path))

    raw_path = "/v1beta/models/gemini:generateContent?key=AIzaSySecret123&alt=json"
    cmds: list = []
    h = _make_handler(
        {"Content-Type": "application/json"}, body=b'{"contents":[]}', client_cmds=cmds
    )
    seen_forward_paths: list[str] = []

    def _fake_forward(method, host, path, scheme, body):
        seen_forward_paths.append(path)
        return (
            200,
            [("Content-Type", "application/json")],
            b'{"candidates":[],"usage":{"prompt_tokens":10,"completion_tokens":5,"cost":0.02,"cache_discount":0.003}}',
        )

    h._forward = _fake_forward
    p = h._request_policy("POST", "generativelanguage.googleapis.com", raw_path, b'{"contents":[]}')
    h._serve_miss(
        "POST", "generativelanguage.googleapis.com", raw_path, "https", b'{"contents":[]}', p
    )

    assert seen_forward_paths == [raw_path]
    store_cmds = [c for c in cmds if c.get("cmd") == "cached_api_store"]
    assert len(store_cmds) == 1
    assert "AIzaSySecret123" not in store_cmds[0]["path"]
    assert "key=REDACTED" in store_cmds[0]["path"]

    rows = list(csv.DictReader(open(csv_path)))
    assert len(rows) == 1
    assert "AIzaSySecret123" not in rows[0]["target_path"]
    assert "key=REDACTED" in rows[0]["target_path"]


def test_hit_logs_zero_cost_and_skips_dedup_stats(tmp_path, monkeypatch):
    csv_path = tmp_path / "usage.csv"
    with open(csv_path, "w", newline="") as f:
        f.write(proxy_usage._lane.USAGE_LOG_HEADER)
    monkeypatch.setattr(proxy_usage, "_USAGE_LOG_PATH", str(csv_path))

    proxy_usage._log_proxy_usage(
        "HIT",
        "openrouter.ai",
        "/v1/chat/completions",
        "h_hit",
        usage={"prompt_tokens": 500, "completion_tokens": 20, "cost": 0.42, "cache_discount": 0.05},
    )
    rows = list(csv.DictReader(open(csv_path)))
    assert float(rows[-1]["cost_usd"]) == 0.0
    assert float(rows[-1]["cache_discount_usd"]) == 0.0

    # Cache HIT path in handler does NOT record into dedup_stats
    recorded: list = []
    monkeypatch.setattr("toolrecall.dedup_stats.record", lambda *a, **kw: recorded.append(a))
    big = "repeated text\n" * 100
    body = json.dumps(
        {
            "messages": [
                {"role": "user", "content": big},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": big},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "go"},
            ]
        }
    ).encode()
    h = _make_handler(
        {"X-Target-Host": "api.openai.com", "Content-Length": str(len(body))},
        body=body,
    )
    h.path = "/v1/chat/completions"
    h._request_dedup_tokens = 123
    h._request_dedup_by_tool = {"read_file": {"blocks": 1, "chars_saved": 492}}
    h._serve_cache_hit = mock.Mock(return_value=True)
    h._handle("POST")
    assert recorded == []


def test_log_message_redacts_query_secrets():
    h = _make_handler()
    with mock.patch.object(proxy_server.log, "debug") as m_debug:
        h.log_message(
            '"%s" %s %s',
            "POST /v1beta/models/gemini:generateContent?key=AIzaSecret&alt=json HTTP/1.1",
            "200",
            "-",
        )
    m_debug.assert_called_once()
    fmt, logged = m_debug.call_args[0]
    rendered = fmt % logged
    assert "AIzaSecret" not in rendered
    assert "key=REDACTED" in rendered
