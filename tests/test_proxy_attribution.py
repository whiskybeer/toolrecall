"""Attribution helpers (proxy/attribution.py) — model + session id extraction.

Claude Code declares its session inside metadata.user_id as a semicolon-delimited
pseudo-JSON blob, which is not valid JSON; dropping it to "unattributed" silently
breaks per-session accounting, so the regex fallback is pinned here.
"""

import json

from toolrecall.proxy.attribution import extract_model_session, normalize_session_id

CC_BLOB = (
    '{"device_id":"bab74fe6";"account_uuid":"0672d14c-94e6-40d4-bc6a-88102ed93699";'
    '"session_id":"3a532c89-7cb0-4249-ad37-05261f7b89b8"}'
)


def test_cc_pseudo_json_blob_yields_session_id():
    assert normalize_session_id(CC_BLOB) == "3a532c89-7cb0-4249-ad37-05261f7b89b8"


def test_valid_json_object_yields_session_id():
    assert normalize_session_id(json.dumps({"session_id": "abc-1"})) == "abc-1"
    assert normalize_session_id(json.dumps({"sessionId": "abc-2"})) == "abc-2"


def test_plain_ids_pass_through():
    assert normalize_session_id("gwk_f52726f3d90ea454751efeaf") == "gwk_f52726f3d90ea454751efeaf"
    assert normalize_session_id("  cc-1234  ") == "cc-1234"


def test_empty_and_broken_are_empty_not_guessed():
    assert normalize_session_id("") == ""
    assert normalize_session_id(None) == ""
    assert normalize_session_id("{broken") == ""


def test_extract_model_session_from_anthropic_body():
    body = json.dumps(
        {
            "model": "claude-sonnet-5-5",
            "metadata": {"user_id": CC_BLOB},
            "messages": [],
        }
    ).encode()
    assert extract_model_session(body) == (
        "claude-sonnet-5-5",
        "3a532c89-7cb0-4249-ad37-05261f7b89b8",
    )


def test_extract_model_session_declines_to_invent():
    assert extract_model_session(b"not json") == ("", "")
    assert extract_model_session(json.dumps({"model": "m"}).encode()) == ("m", "")
    assert extract_model_session(json.dumps({"messages": []}).encode()) == ("", "")
