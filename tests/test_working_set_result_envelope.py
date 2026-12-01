"""Working Set recognises the ``{"result": "<text>"}`` tool-result envelope.

Google ADK (through LiteLLM) wraps every non-dict tool return as
``{"result": <value>}``. Before this was recognised, a long ADK session never
produced a single eviction candidate ("no clean file bodies in the request"),
so the Working Set saved nothing for ADK. The shape is accepted only when it is
the whole payload, the value is a string, and the call is a known file-read
tool — anything else stays untouched.
"""

from __future__ import annotations

import json

from toolrecall import working_set as ws

BODY = "def f():\n    return 1\n" * 2_000  # ~44 KB, well above any minimum


def _call(cid: str, name: str, args: dict) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": cid,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


def _result(cid: str, payload: dict) -> dict:
    return {"role": "tool", "tool_call_id": cid, "content": json.dumps(payload)}


def _adk_session(n_files: int = 4) -> list[dict]:
    """Messages exactly as ADK's LiteLLM converter emits them."""
    msgs: list[dict] = [{"role": "user", "content": "review the files"}]
    for i in range(n_files):
        msgs.append(_call(f"c{i}", "read_file", {"name": f"m{i}.py"}))
        msgs.append(_result(f"c{i}", {"result": BODY + str(i)}))
    msgs.append({"role": "user", "content": "now summarise"})
    return msgs


def test_adk_envelope_is_a_clean_file_body():
    msgs = _adk_session()
    clean = ws.transcript_clean_paths(msgs)
    assert clean == {ws.normalize_path(f"m{i}.py") for i in range(4)}
    cands = ws.find_file_bodies(msgs, clean_paths=clean)
    assert len(cands) == 4 and all(c.clean for c in cands)


def test_adk_session_is_evicted_and_pointer_not_re_detected():
    msgs = _adk_session()
    plan = ws.plan_eviction(
        msgs,
        clean_paths=ws.transcript_clean_paths(msgs),
        trigger_tokens=1_000,
        target_tokens=1_000,
        min_batch_tokens=1_000,
        protect_last=1,
    )
    assert plan.allowed, plan.reason
    new, stats = ws.apply_eviction(msgs, plan)
    assert stats["evicted_messages"] >= 1
    assert stats["resident_after"] < stats["resident_before"]
    evicted = [m for m in new if m.get("role") == "tool" and ws.POINTER_MARKER in m["content"]]
    assert evicted, "at least one ADK file read must become a pointer"
    # an evicted pointer is never a candidate again (idempotent)
    again = ws.find_file_bodies(new, clean_paths=ws.transcript_clean_paths(new))
    assert all(ws.POINTER_MARKER not in c.label for c in again)
    assert len(again) == 4 - len(evicted)


def test_result_with_other_keys_is_not_a_file_body():
    msgs = [
        _call("c0", "read_file", {"name": "m.py"}),
        _result("c0", {"result": BODY, "status": "ok"}),
    ]
    assert ws.find_file_bodies(msgs, clean_paths={"m.py"}) == []


def test_result_envelope_from_non_read_tool_is_not_a_file_body():
    msgs = [
        _call("c0", "lookup_package", {"name": "requests"}),
        _result("c0", {"result": BODY}),
    ]
    assert ws.transcript_clean_paths(msgs) == set()
    assert ws.find_file_bodies(msgs, clean_paths={"requests"}) == []


def test_non_string_result_is_not_a_file_body():
    msgs = [
        _call("c0", "read_file", {"name": "m.py"}),
        _result("c0", {"result": ["line"] * 2_000}),
    ]
    assert ws.find_file_bodies(msgs, clean_paths={"m.py"}) == []


def test_file_written_later_is_not_clean():
    msgs = _adk_session(2)
    msgs.append(_call("w0", "write_file", {"path": "m0.py", "content": "x = 1\n"}))
    msgs.append(_result("w0", {"result": "written"}))
    clean = ws.transcript_clean_paths(msgs)
    assert ws.normalize_path("m0.py") not in clean
    assert ws.normalize_path("m1.py") in clean


def test_existing_content_shape_unchanged():
    msgs = [
        _call("c0", "read_file", {"path": "/repo/a.py"}),
        _result("c0", {"content": BODY, "total_lines": 2}),
    ]
    (cand,) = ws.find_file_bodies(msgs, clean_paths=ws.transcript_clean_paths(msgs))
    assert cand.clean
