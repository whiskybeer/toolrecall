"""Provider-measured working-set waves (usage.note_wave -> decisions log).

The decision record can only carry the chars/4 estimate because the provider's
token counts arrive with the next response. These tests pin the loop that closes
it: arm a wave, log the next response, and the log gains a ``wave_measured``
record carrying the real drop and the real tail rewrite.
"""

import json

import pytest

from toolrecall.proxy import usage


@pytest.fixture(autouse=True)
def _clean_state():
    usage._LAST_PROMPT.clear()
    usage._PENDING_WAVE.clear()
    yield
    usage._LAST_PROMPT.clear()
    usage._PENDING_WAVE.clear()


def _log(csv_path, monkeypatch, *, prompt_cache_write, session="s1", status="STREAM"):
    monkeypatch.setattr(usage, "_USAGE_LOG_PATH", str(csv_path))
    usage._log_proxy_usage(
        status,
        "api.anthropic.com",
        "/v1/messages",
        "h",
        usage={
            "input_tokens": 2,
            "cache_creation_input_tokens": prompt_cache_write,
            "output_tokens": 10,
        },
        agent_id="claude-code",
        model="claude-opus-5-5",
        session=session,
    )


def test_next_response_records_measured_drop(tmp_path, monkeypatch):
    csv_path = tmp_path / "usage.csv"
    dec = tmp_path / "decisions.jsonl"
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    _log(csv_path, monkeypatch, prompt_cache_write=225_000)  # prompt = 225,002
    usage.note_wave("s1", 60_553, 34_890)
    _log(csv_path, monkeypatch, prompt_cache_write=120_000)  # prompt = 120,002

    recs = [json.loads(line) for line in open(dec)]
    m = [r for r in recs if r.get("type") == "wave_measured"]
    assert len(m) == 1
    assert m[0]["measured_drop"] == 225_002 - 120_002
    assert m[0]["measured_tail"] == 120_000
    assert m[0]["saved_tokens"] == 60_553  # estimate kept beside the measurement
    assert m[0]["session"] == "s1"
    assert m[0]["model"] == "claude-opus-5-5"


def test_measurement_fires_once_per_wave(tmp_path, monkeypatch):
    csv_path = tmp_path / "usage.csv"
    dec = tmp_path / "decisions.jsonl"
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    _log(csv_path, monkeypatch, prompt_cache_write=225_000)
    usage.note_wave("s1", 60_553, 34_890)
    _log(csv_path, monkeypatch, prompt_cache_write=120_000)
    _log(csv_path, monkeypatch, prompt_cache_write=90_000)
    recs = [json.loads(line) for line in open(dec)]
    assert len([r for r in recs if r.get("type") == "wave_measured"]) == 1


def test_unattributed_sessions_are_never_measured(tmp_path, monkeypatch):
    """No session identity => no measurement: a wrong attribution is worse than none."""
    csv_path = tmp_path / "usage.csv"
    dec = tmp_path / "decisions.jsonl"
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    _log(csv_path, monkeypatch, prompt_cache_write=225_000, session="")
    usage.note_wave("", 60_553, 34_890)
    _log(csv_path, monkeypatch, prompt_cache_write=120_000, session="")
    assert not dec.exists() or not [
        r for r in (json.loads(x) for x in open(dec)) if r.get("type") == "wave_measured"
    ]


def test_hit_rows_do_not_close_a_wave(tmp_path, monkeypatch):
    csv_path = tmp_path / "usage.csv"
    dec = tmp_path / "decisions.jsonl"
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    _log(csv_path, monkeypatch, prompt_cache_write=225_000)
    usage.note_wave("s1", 60_553, 34_890)
    _log(csv_path, monkeypatch, prompt_cache_write=120_000, status="HIT")
    assert not dec.exists()


def test_lane_prefers_the_proxy_measurement(tmp_path, monkeypatch):
    """A wave_measured record beats both the estimate and neighbour matching."""
    import csv
    import time

    from toolrecall.proxy import usage as u

    csv_path = tmp_path / "usage.csv"
    with open(csv_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(u._USAGE_LOG_COLUMNS)
        w.writerow(
            [
                time.time() - 60,
                "STREAM",
                "api.anthropic.com",
                "/v1/messages",
                "h",
                100_000,
                10,
                0,
                0,
                0.0,
                0,
                0.0,
                "p",
                0,
                "claude-code",
                "claude-opus-5-5",
                "s1",
            ]
        )
    dec = tmp_path / "decisions.jsonl"
    now = time.time()
    with open(dec, "w") as f:
        f.write(
            json.dumps(
                {
                    "ts": now - 45,
                    "allowed": True,
                    "provider": "anthropic",
                    "saved_tokens": 60_553,
                    "tail_tokens": 34_890,
                    "session": "s1",
                }
            )
            + "\n"
        )
        f.write(
            json.dumps(
                {
                    "ts": now - 45,
                    "type": "wave_measured",
                    "session": "s1",
                    "measured_drop": 105_223,
                    "measured_tail": 76_938,
                    "saved_tokens": 60_553,
                    "tail_tokens": 34_890,
                }
            )
            + "\n"
        )
    monkeypatch.setattr(u, "_USAGE_LOG_PATH", str(csv_path))
    monkeypatch.setattr("toolrecall.proxy.working_set_policy._resolve_decisions_path", lambda: dec)
    lane = u.anthropic_lane(1.0)
    assert lane["evicted_estimated"] == 60_553
    assert lane["evicted"] == 105_223
    assert lane["calibration"] == 1.74
    assert lane["waves_measured"] == 1
