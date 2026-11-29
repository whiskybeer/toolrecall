"""MCPClientSession stdio handling against real child processes.

Review 2026-11-18 found four ways the multiplexer's child I/O misbehaves:

1. stderr was a pipe nobody read — a chatty server blocked at ~64 KB and the
   caller saw a 30 s "response timeout";
2. the first line read was treated as THE response, so a notification (log or
   progress message) sent before the answer was returned to the caller instead;
3. ``select()`` on the raw fd followed by a buffered ``readline()`` can miss a
   line that is already in the buffer (two messages in one read);
4. ``notifications/initialized`` was never sent after ``initialize``.
"""

import json
import sys
import textwrap
import time

import pytest

from toolrecall import daemon as daemon_mod
from toolrecall.daemon import MCPClientSession, shutdown_all_mcp_sessions


@pytest.fixture(autouse=True)
def _reap():
    yield
    shutdown_all_mcp_sessions()


def _session(script: str, name: str = "io-test") -> MCPClientSession:
    s = MCPClientSession(name, sys.executable, ["-u", "-c", textwrap.dedent(script)])
    s._max_reconnects = 0  # a misbehaving child must fail the call, not be retried
    return s


ECHO_PRELUDE = """
import sys, json
def reply(msg_id, result=None):
    print(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result or {}}), flush=True)
"""


def test_a_stderr_flood_does_not_stall_the_child():
    s = _session(
        ECHO_PRELUDE
        + """
sys.stderr.write("x" * 300000 + "\\n"); sys.stderr.flush()   # > the 64 KB pipe buffer
req = json.loads(sys.stdin.readline())
reply(req["id"], {"ok": True})
"""
    )
    s._start()
    resp = s._send_raw({"jsonrpc": "2.0", "method": "ping", "params": {}})
    assert resp["result"] == {"ok": True}
    deadline = time.time() + 3
    while not s._stderr_tail and time.time() < deadline:  # drained asynchronously
        time.sleep(0.02)
    assert s._stderr_tail, "the tail of stderr is kept for diagnostics"
    assert len(s._stderr_tail[-1]) <= 500


def test_notification_before_the_response_is_not_returned_as_the_answer():
    s = _session(
        ECHO_PRELUDE
        + """
req = json.loads(sys.stdin.readline())
print(json.dumps({"jsonrpc": "2.0", "method": "notifications/message",
                  "params": {"level": "info", "data": "hello"}}), flush=True)
print(json.dumps({"jsonrpc": "2.0", "id": 999, "method": "ping"}), flush=True)  # server->client request
reply(req["id"], {"answer": 42})
"""
    )
    s._start()
    resp = s._send_raw({"jsonrpc": "2.0", "method": "tools/call", "params": {}})
    assert resp["result"] == {"answer": 42}


def test_a_message_left_in_the_buffer_is_found_by_the_next_call(monkeypatch):
    """Two answers in ONE write: the second must be served from memory.

    The old select()-then-buffered-readline() read the first line, left the
    second in Python's buffer, and the next call's select() saw an empty fd —
    a false 30 s timeout for an answer that had already arrived.
    """
    monkeypatch.setattr(daemon_mod, "_MCP_RESPONSE_TIMEOUT", 3.0)
    s = _session(
        ECHO_PRELUDE
        + """
req = json.loads(sys.stdin.readline())
sys.stdout.write(
    json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"n": 1}}) + "\\n"
    + json.dumps({"jsonrpc": "2.0", "id": req["id"] + 1, "result": {"n": 2}}) + "\\n"
)
sys.stdout.flush()
sys.stdin.readline()  # the second request arrives; nothing more is sent
"""
    )
    s._start()
    first = s._send_raw({"jsonrpc": "2.0", "method": "a", "params": {}})
    assert first["result"] == {"n": 1}
    second = s._send_raw({"jsonrpc": "2.0", "method": "b", "params": {}})
    assert second["result"] == {"n": 2}


def test_initialize_announces_initialized():
    s = _session(
        ECHO_PRELUDE
        + """
req = json.loads(sys.stdin.readline()); reply(req["id"], {"protocolVersion": "2024-11-05"})
note = json.loads(sys.stdin.readline())          # must arrive right after the handshake
assert note["method"] == "notifications/initialized" and "id" not in note, note
req = json.loads(sys.stdin.readline()); reply(req["id"], {"saw": note["method"]})
"""
    )
    s._start()
    s.initialize()
    resp = s._send_raw({"jsonrpc": "2.0", "method": "tools/list", "params": {}})
    assert resp["result"] == {"saw": "notifications/initialized"}


def test_silent_child_times_out_instead_of_hanging(monkeypatch):
    monkeypatch.setattr(daemon_mod, "_MCP_RESPONSE_TIMEOUT", 0.5)
    s = _session("import sys, time; sys.stdin.readline(); time.sleep(30)")
    s._start()
    with pytest.raises(ConnectionError, match="timeout"):
        s._send_raw({"jsonrpc": "2.0", "method": "ping", "params": {}})


def test_child_exit_error_carries_its_stderr_tail():
    s = _session(
        """
import sys
sys.stdin.readline()
sys.stderr.write("fatal: missing GITHUB_TOKEN\\n"); sys.stderr.flush()
"""
    )
    s._start()
    with pytest.raises(ConnectionError, match="missing GITHUB_TOKEN"):
        s._send_raw({"jsonrpc": "2.0", "method": "ping", "params": {}})


def test_child_runs_in_its_own_session():
    """Group kill depends on it; start_new_session replaced the preexec_fn."""
    import os

    s = _session("import time; time.sleep(30)")
    s._start()
    assert os.getsid(s._proc.pid) == s._proc.pid != os.getsid(0)


def test_sent_lines_are_valid_json_rpc():
    s = _session(
        ECHO_PRELUDE
        + """
line = sys.stdin.readline()
req = json.loads(line)
reply(req["id"], {"echo": req})
"""
    )
    s._start()
    resp = s._send_raw({"jsonrpc": "2.0", "method": "ping", "params": {}})
    assert resp["result"]["echo"]["method"] == "ping"
    json.dumps(resp)
