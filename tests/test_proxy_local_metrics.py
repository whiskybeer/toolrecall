"""Tests for proxy local metrics: v6 CSV columns, proxy timing/errors, and telemetry aggregation."""

from __future__ import annotations

import csv
import http.client
import http.server
import io
import json
import socket
import threading
import time
from email.message import Message

import pytest

import toolrecall.proxy as proxy_mod
from toolrecall.proxy import server as proxy_server
from toolrecall.proxy import usage as proxy_usage
from toolrecall.telemetry import agent_activity, local_metrics, usage_lane


@pytest.fixture
def isolated_usage_csv(tmp_path, monkeypatch):
    csv_path = str(tmp_path / "proxy_usage.csv")
    monkeypatch.setattr(proxy_usage, "_USAGE_LOG_PATH", csv_path)
    monkeypatch.setattr(proxy_mod, "_USAGE_LOG_PATH", csv_path)
    return csv_path


def _read_dict_rows(csv_path: str) -> list[dict[str, str]]:
    with open(csv_path, newline="") as f:
        return list(csv.DictReader(f))


class _FakeHeaders(Message):
    pass


def _make_headers(mapping: dict[str, str]) -> _FakeHeaders:
    msg = _FakeHeaders()
    for k, v in mapping.items():
        msg[k] = v
    return msg


def _make_bare_handler(
    method: str = "POST",
    path: str = "/v1/chat/completions",
    headers: dict[str, str] | None = None,
    body: bytes = b"{}",
    client_send=None,
) -> proxy_server.ForwardProxyHandler:
    handler = proxy_server.ForwardProxyHandler.__new__(proxy_server.ForwardProxyHandler)
    hdrs = dict(headers or {})
    if "Content-Length" not in hdrs:
        hdrs["Content-Length"] = str(len(body))
    handler.headers = _make_headers(hdrs)
    handler.path = path
    handler.command = method
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.request_version = "HTTP/1.1"
    handler.close_connection = True
    handler._headers_buffer = []
    handler.send_response = lambda code, message=None: None
    handler.send_header = lambda k, v: None
    handler.end_headers = lambda: None

    class _DummyClient:
        def send(self, msg):
            if client_send is not None:
                return client_send(msg)
            return {"cached": False}

    handler._client = _DummyClient()
    return handler


def test_header_v6_creation_migration_and_pre_v6_backcompat(isolated_usage_csv):
    # Pre-v6 header (v5, 17 columns) + legacy row
    v5_header = (
        "timestamp,cache_status,target_host,target_path,request_hash,"
        "prompt_tokens,completion_tokens,cache_read_tokens,cache_write_tokens,cost_usd,"
        "dedup_tokens,cache_discount_usd,prefix_hash,cache_bust_tokens,"
        "agent_id,model,session\n"
    )
    now = time.time()
    with open(isolated_usage_csv, "w") as f:
        f.write(v5_header)
        f.write(
            f"{now - 10:.3f},MISS,openrouter.ai,/v1/chat/completions,oldhash,100,20,0,0,0.01,0,0.0,,0,hermes,m1,s1\n"
        )

    # Calling _init_usage_log migrates the header in place to v6
    proxy_usage._init_usage_log()
    with open(isolated_usage_csv) as f:
        header_line = f.readline()
    assert header_line == usage_lane.USAGE_LOG_HEADER
    for col in ("duration_ms", "upstream_ms", "ttft_ms", "overhead_ms", "status_code", "retries"):
        assert col in header_line

    # Write a v6 row with all 6 new columns
    proxy_usage._log_proxy_usage(
        "STREAM",
        "openrouter.ai",
        "/v1/chat/completions",
        "newhash1234567890",
        prompt_tokens_override=250,
        agent_id="hermes",
        model="m2",
        session="s2",
        duration_ms=142.34,
        upstream_ms=120.56,
        ttft_ms=35.78,
        overhead_ms=4.12,
        status_code=200,
        retries=1,
    )

    rows = _read_dict_rows(isolated_usage_csv)
    assert len(rows) == 2
    old_row, new_row = rows[0], rows[1]
    assert old_row["request_hash"] == "oldhash"
    assert old_row.get("duration_ms") is None
    assert new_row["duration_ms"] == "142.3"
    assert new_row["upstream_ms"] == "120.6"
    assert new_row["ttft_ms"] == "35.8"
    assert new_row["overhead_ms"] == "4.1"
    assert new_row["status_code"] == "200"
    assert new_row["retries"] == "1"

    # local_metrics.proxy_metrics_summary handles mixed pre-v6 + v6 rows cleanly
    summary = local_metrics.proxy_metrics_summary(days=1.0, usage_csv=isolated_usage_csv)
    assert summary["requests"] == 2
    assert summary["measured_latency_rows"] == 1
    assert summary["latency_ms"]["miss_p50"] == pytest.approx(142.3)
    assert summary["latency_ms"]["upstream_p50"] == pytest.approx(120.6)
    assert summary["latency_ms"]["ttft_p50"] == pytest.approx(35.8)
    assert summary["latency_ms"]["overhead_p50"] == pytest.approx(4.1)
    assert summary["upstream_errors"]["retries"] == 1
    assert summary["upstream_errors"]["total"] == 0


def test_egress_event_includes_mode_and_agent_id(monkeypatch):
    captured = []
    monkeypatch.setattr(
        "toolrecall.egress.egress_mode_from_config",
        lambda: ("warn", []),
    )
    monkeypatch.setattr(
        "toolrecall.egress.scan_egress",
        lambda body, mode, allow_rules: {
            "matches": [{"rule": "openai_key"}],
            "allowed": True,
        },
    )
    body = json.dumps({"messages": [{"role": "user", "content": "sk-secret"}]}).encode()
    h = _make_bare_handler(
        headers={
            "X-ToolRecall-Agent": "hermes",
            "X-ToolRecall-No-Working-Set": "1",
            "X-ToolRecall-No-Dedup": "1",
        },
        body=body,
        client_send=lambda msg: captured.append(msg) or {"ok": True},
    )
    out = h._read_body("POST", "/v1/chat/completions")
    assert out == body
    assert len(captured) == 1
    assert captured[0]["cmd"] == "egress_event"
    assert captured[0]["mode"] == "warn"
    assert captured[0]["agent_id"] == "hermes"
    assert captured[0]["blocked"] is False
    assert captured[0]["rules"] == ["openai_key"]
    assert getattr(h, "_overhead_ms", -1.0) >= 0.0


def test_direct_method_calls_without_handle_are_defensive(isolated_usage_csv, monkeypatch):
    proxy_usage._init_usage_log()
    # Direct _read_body without _handle
    h_body = _make_bare_handler(
        headers={"X-ToolRecall-No-Working-Set": "1", "X-ToolRecall-No-Dedup": "1"},
        body=b'{"model":"gpt-4"}',
    )
    assert h_body._read_body("POST", "/v1/chat/completions") == b'{"model":"gpt-4"}'
    assert getattr(h_body, "_overhead_ms", -1.0) >= 0.0

    # Direct _serve_miss without _handle must not fail on missing _req_start / _overhead_ms / etc.
    h = _make_bare_handler(body=b'{"model":"gpt-4"}')
    h._forward = lambda *args, **kwargs: (
        200,
        [("Content-Type", "application/json")],
        b'{"usage":{"prompt_tokens":10,"completion_tokens":5}}',
    )
    p = h._request_policy("POST", "api.openai.com", "/v1/chat/completions", b'{"model":"gpt-4"}')
    h._serve_miss(
        "POST", "api.openai.com", "/v1/chat/completions", "https", b'{"model":"gpt-4"}', p
    )

    # Direct _serve_no_cache without _handle
    h_nc = _make_bare_handler(body=b'{"model":"gpt-4"}')
    h_nc._forward = lambda *args, **kwargs: (
        200,
        [("Content-Type", "application/json")],
        b'{"usage":{"prompt_tokens":12,"completion_tokens":6}}',
    )
    p_nc = h_nc._request_policy(
        "POST", "api.openai.com", "/v1/chat/completions", b'{"model":"gpt-4"}'
    )
    h_nc._serve_no_cache(
        "POST", "api.openai.com", "/v1/chat/completions", "https", b'{"model":"gpt-4"}', p_nc
    )

    # Direct _serve_cache_hit without _handle
    h2 = _make_bare_handler(
        body=b'{"model":"gpt-4"}',
        client_send=lambda msg: {
            "cached": True,
            "status": 200,
            "headers": {"Content-Type": "application/json"},
            "body": '{"usage":{"prompt_tokens":10,"completion_tokens":5}}',
        },
    )
    p2 = h2._request_policy("POST", "api.openai.com", "/v1/chat/completions", b'{"model":"gpt-4"}')
    assert h2._serve_cache_hit(
        "POST", "api.openai.com", "/v1/chat/completions", b'{"model":"gpt-4"}', p2
    )

    # Direct _replay_stream_hit without _handle
    sse_cached_body = (
        'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        'data: {"choices":[],"usage":{"prompt_tokens":20,"completion_tokens":4}}\n\n'
        "data: [DONE]\n\n"
    )
    h3 = _make_bare_handler(body=b'{"model":"gpt-4","stream":true}')
    p3 = h3._request_policy(
        "POST", "api.openai.com", "/v1/chat/completions", b'{"model":"gpt-4","stream":true}'
    )
    assert h3._replay_stream_hit(
        {"cached": True, "status": 200, "body": sse_cached_body},
        "POST",
        "api.openai.com",
        "/v1/chat/completions",
        b'{"model":"gpt-4","stream":true}',
        p3,
    )

    rows = _read_dict_rows(isolated_usage_csv)
    assert len(rows) == 4
    assert rows[0]["status_code"] == "200"
    assert rows[1]["cache_status"] == "STREAM"
    assert rows[1]["status_code"] == "200"
    assert rows[2]["cache_status"] == "HIT"
    assert float(rows[2]["upstream_ms"]) == 0.0
    assert float(rows[2]["ttft_ms"]) == 0.0
    assert rows[3]["cache_status"] == "HIT"
    assert float(rows[3]["upstream_ms"]) == 0.0
    assert float(rows[3]["ttft_ms"]) == 0.0
    assert rows[3]["status_code"] == "200"


def test_proxy_e2e_hit_miss_stream_retry_and_502(isolated_usage_csv, monkeypatch):
    proxy_usage._init_usage_log()
    proxy_mod._forward_breakers.clear()
    monkeypatch.setenv("TOOLRECALL_RETRY", "true")
    monkeypatch.setenv("TOOLRECALL_RETRY_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("TOOLRECALL_RETRY_BACKOFF_BASE", "0")
    monkeypatch.setenv("TOOLRECALL_CIRCUIT_BREAKER", "false")

    state = {"mode": "ok", "attempts": 0, "fail_count": 0, "cache": {}}

    class _MockUpstream(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            state["attempts"] += 1
            length = int(self.headers.get("Content-Length", 0) or 0)
            req_body = self.rfile.read(length)
            mode = state["mode"]
            if mode == "retry_then_ok" and state["attempts"] <= state["fail_count"]:
                err_code = 429 if state["attempts"] == 1 else 503
                payload = b'{"error":"rate_limited"}'
                self.send_response(err_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            if b'"stream": true' in req_body or b'"stream":true' in req_body:
                c1 = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                c2 = (
                    b'data: {"choices":[],"usage":{"prompt_tokens":30,"completion_tokens":12}}\n\n'
                    b"data: [DONE]\n\n"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(c1) + len(c2)))
                self.end_headers()
                self.wfile.write(c1)
                self.wfile.flush()
                time.sleep(0.02)
                self.wfile.write(c2)
                self.wfile.flush()
                return
            time.sleep(0.015)
            payload = json.dumps(
                {
                    "id": "r1",
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            pass

    upstream = http.server.HTTPServer(("127.0.0.1", 0), _MockUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(proxy_mod, "_host_allowed", lambda h: h.startswith("api.openai.com"))

        def redirected_connect(self):
            self.sock = socket.create_connection(("127.0.0.1", upstream.server_port), self.timeout)

        monkeypatch.setattr(http.client.HTTPSConnection, "connect", redirected_connect)

        def fake_send(self_client, msg):
            cmd = msg.get("cmd")
            if cmd == "cached_api_check":
                hit = state["cache"].get(msg["request_hash"])
                if hit:
                    return {"cached": True, **hit}
                return {"cached": False}
            if cmd == "cached_api_store":
                state["cache"][msg["request_hash"]] = {
                    "status": msg["response_status"],
                    "headers": msg["response_headers"],
                    "body": msg["response_body"],
                }
                return {"ok": True}
            return {"ok": True}

        monkeypatch.setattr(proxy_mod.TransportClient, "send", fake_send)

        proxy_srv = http.server.HTTPServer(("127.0.0.1", 0), proxy_mod.ForwardProxyHandler)
        threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
        try:

            def post(body_obj: dict):
                conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=10)
                conn.request(
                    "POST",
                    "/v1/chat/completions",
                    body=json.dumps(body_obj).encode(),
                    headers={
                        "Host": "api.openai.com",
                        "Content-Type": "application/json",
                        "X-ToolRecall-Agent": "hermes",
                        "X-ToolRecall-No-Working-Set": "1",
                    },
                )
                resp = conn.getresponse()
                data = resp.read()
                conn.close()
                return resp.status, data

            # 1. MISS -> upstream, then HIT -> replay
            st, _ = post({"model": "gpt-4o", "messages": [{"role": "user", "content": "q1"}]})
            assert st == 200
            st, _ = post({"model": "gpt-4o", "messages": [{"role": "user", "content": "q1"}]})
            assert st == 200

            # 2. STREAM -> ttft_ms > 0
            st, sdata = post(
                {"model": "gpt-4o", "stream": True, "messages": [{"role": "user", "content": "q2"}]}
            )
            assert st == 200
            assert b"[DONE]" in sdata

            # 3. Retry on 429 then 503 then 200 -> retries == 2
            state["mode"] = "retry_then_ok"
            state["attempts"] = 0
            state["fail_count"] = 2
            st, _ = post({"model": "gpt-4o", "messages": [{"role": "user", "content": "q3"}]})
            assert st == 200
            assert state["attempts"] == 3

            # 4. Connection establishment failure on streaming -> 502 logged
            def broken_https(*args, **kwargs):
                raise OSError("dial refused")

            monkeypatch.setattr(http.client, "HTTPSConnection", broken_https)
            st, err_data = post(
                {"model": "gpt-4o", "stream": True, "messages": [{"role": "user", "content": "q4"}]}
            )
            assert st == 502
            assert b"HTTPS connection failed" in err_data
        finally:
            proxy_srv.shutdown()
            proxy_srv.server_close()
    finally:
        upstream.shutdown()
        upstream.server_close()

    rows = _read_dict_rows(isolated_usage_csv)
    assert len(rows) == 5
    miss_row, hit_row, stream_row, retry_row, err_502_row = rows

    assert miss_row["cache_status"] == "MISS"
    assert float(miss_row["duration_ms"]) > 0.0
    assert float(miss_row["upstream_ms"]) >= 10.0
    assert float(miss_row["ttft_ms"]) == 0.0
    assert float(miss_row["overhead_ms"]) >= 0.0
    assert miss_row["status_code"] == "200"
    assert miss_row["retries"] == "0"

    assert hit_row["cache_status"] == "HIT"
    assert float(hit_row["duration_ms"]) >= 0.0
    assert float(hit_row["upstream_ms"]) == 0.0
    assert float(hit_row["ttft_ms"]) == 0.0
    assert hit_row["status_code"] == "200"
    assert hit_row["retries"] == "0"

    assert stream_row["cache_status"] == "STREAM"
    assert float(stream_row["duration_ms"]) > 0.0
    assert float(stream_row["upstream_ms"]) > 0.0
    assert float(stream_row["ttft_ms"]) > 0.0
    assert stream_row["status_code"] == "200"
    assert stream_row["retries"] == "0"

    assert retry_row["cache_status"] == "MISS"
    assert retry_row["status_code"] == "200"
    assert retry_row["retries"] == "2"

    assert err_502_row["cache_status"] == "STREAM"
    assert err_502_row["status_code"] == "502"
    assert float(err_502_row["upstream_ms"]) == 0.0
    assert float(err_502_row["ttft_ms"]) == 0.0
    assert err_502_row["retries"] == "0"


def test_streaming_abort_sets_status_599(isolated_usage_csv, monkeypatch):
    proxy_usage._init_usage_log()
    monkeypatch.setattr(proxy_mod, "_host_allowed", lambda h: h == "api.openai.com")

    class _FakeResp:
        status = 200

        def __init__(self):
            self._calls = 0

        def getheaders(self):
            return [("Content-Type", "text/event-stream")]

        def read(self, n):
            self._calls += 1
            if self._calls == 1:
                return b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n'
            raise ConnectionResetError("upstream reset mid-stream")

    class _FakeConn:
        def __init__(self, host, timeout=None):
            pass

        def request(self, method, path, body=None, headers=None):
            pass

        def getresponse(self):
            return _FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", _FakeConn)
    h = _make_bare_handler(
        headers={"Host": "api.openai.com", "X-ToolRecall-Agent": "claude-code"},
        body=b'{"model":"claude","stream":true}',
    )
    h._req_start = time.perf_counter()
    h._overhead_ms = 1.5
    h._retries = 0
    h._forward_streaming(
        "POST",
        "api.openai.com",
        "/v1/chat/completions",
        "https",
        b'{"model":"claude","stream":true}',
    )

    rows = _read_dict_rows(isolated_usage_csv)
    assert len(rows) == 1
    assert rows[0]["status_code"] == "599"
    assert float(rows[0]["ttft_ms"]) >= 0.0
    assert float(rows[0]["upstream_ms"]) >= 0.0
    assert rows[0]["overhead_ms"] == "1.5"


def test_local_metrics_and_agent_activity_percentiles_and_errors(isolated_usage_csv, tmp_path):
    proxy_usage._init_usage_log()
    # Two MISS/STREAM rows and one HIT row for hermes on openai (across openrouter.ai & api.openai.com),
    # plus one error row for claude-code on anthropic.
    rows_spec = [
        ("MISS", "openrouter.ai", "hermes", 100.0, 90.0, 0.0, 5.0, 200, 0),
        ("STREAM", "api.openai.com", "hermes", 300.0, 280.0, 40.0, 15.0, 503, 2),
        ("HIT", "openrouter.ai", "hermes", 12.0, 0.0, 0.0, 3.0, 200, 0),
        ("STREAM", "api.anthropic.com", "claude-code", 220.0, 200.0, 55.0, 8.0, 429, 1),
    ]
    for status, host, agent, dur, up, ttft, ovh, sc, ret in rows_spec:
        proxy_usage._log_proxy_usage(
            status,
            host,
            "/v1/chat/completions",
            f"h-{agent}-{sc}",
            prompt_tokens_override=100,
            agent_id=agent,
            model="m",
            session="s1",
            duration_ms=dur,
            upstream_ms=up,
            ttft_ms=ttft,
            overhead_ms=ovh,
            status_code=sc,
            retries=ret,
        )

    summary = local_metrics.proxy_metrics_summary(days=1.0, usage_csv=isolated_usage_csv)
    assert summary["requests"] == 3
    assert summary["replays"] == 1
    assert summary["measured_latency_rows"] == 4
    assert summary["latency_ms"]["miss_p50"] == pytest.approx(220.0)
    assert summary["latency_ms"]["hit_p50"] == pytest.approx(12.0)
    assert summary["latency_ms"]["ttft_p50"] == pytest.approx(47.5)
    assert summary["latency_ms"]["overhead_p50"] == pytest.approx(6.5)
    assert summary["upstream_errors"]["total"] == 2
    assert summary["upstream_errors"]["retries"] == 3
    assert summary["upstream_errors"]["by_status"] == {"503": 1, "429": 1}
    assert summary["upstream_errors"]["by_host"] == {"api.openai.com": 1, "api.anthropic.com": 1}

    dec_path = str(tmp_path / "decisions.jsonl")
    activities = {
        e["agent"]: e
        for e in agent_activity.collect(
            1.0, usage_csv=isolated_usage_csv, decisions_path=dec_path, agent_stats=[]
        )
    }
    hermes_p = activities["hermes"]["providers"][0]
    assert hermes_p["provider"] == "openai"
    assert hermes_p["latency_p50_ms"] == pytest.approx(200.0)
    assert hermes_p["latency_p95_ms"] == pytest.approx(290.0)
    assert hermes_p["hit_p50_ms"] == pytest.approx(12.0)
    assert hermes_p["ttft_p50_ms"] == pytest.approx(40.0)
    assert hermes_p["overhead_p50_ms"] == pytest.approx(5.0)
    assert hermes_p["upstream_errors"] == 1
    assert hermes_p["upstream_retries"] == 2
    assert hermes_p["upstream_errors_by_status"] == {"503": 1}

    cc_p = activities["claude-code"]["providers"][0]
    assert cc_p["provider"] == "anthropic"
    assert cc_p["latency_p50_ms"] == pytest.approx(220.0)
    assert cc_p["ttft_p50_ms"] == pytest.approx(55.0)
    assert cc_p["overhead_p50_ms"] == pytest.approx(8.0)
    assert cc_p["upstream_errors"] == 1
    assert cc_p["upstream_retries"] == 1
    assert cc_p["upstream_errors_by_status"] == {"429": 1}
