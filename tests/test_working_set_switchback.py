"""TDD tests for opt-in per-session Working Set switchback (Task 5, $0)."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bench"))

import stats_ab  # noqa: E402
from toolrecall.proxy import working_set_policy as wsp  # noqa: E402


def test_switchback_disabled_by_default() -> None:
    assert wsp.switchback_arm("sess-123", "") is None
    assert wsp.switchback_arm("", "salt-abc") is None


def test_switchback_deterministic_50_50_split() -> None:
    salt = "exp-2026-12"
    arms = {f"sess-{i}": wsp.switchback_arm(f"sess-{i}", salt) for i in range(100)}
    # Deterministic on repeat
    for sid, arm in arms.items():
        assert arm in ("on", "off")
        assert wsp.switchback_arm(sid, salt) == arm
    # Roughly balanced 50/50 split across 100 sessions
    n_on = sum(1 for a in arms.values() if a == "on")
    assert 30 <= n_on <= 70


def test_maybe_working_set_respects_switchback_off_and_logs_arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decisions_path = tmp_path / "working_set_decisions.jsonl"
    state_path = tmp_path / "working_set_state.json"
    monkeypatch.setenv("TOOLRECALL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_STATE", str(state_path))
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_DECISIONS", str(decisions_path))

    # Pick a session guaranteed to hash to "off" under our test salt
    salt = "test-salt-42"
    monkeypatch.setenv("TOOLRECALL_WORKING_SET_SWITCHBACK_SALT", salt)
    off_sid = next(f"s-{i}" for i in range(200) if wsp.switchback_arm(f"s-{i}", salt) == "off")
    on_sid = next(f"s-{i}" for i in range(200) if wsp.switchback_arm(f"s-{i}", salt) == "on")

    body = json.dumps(
        {
            "model": "deepseek/deepseek-v4.1-flash-1214",
            "session_id": off_sid,
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "read file"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "x" * 2000},
            ],
        }
    ).encode("utf-8")
    out_bytes, stats = wsp._maybe_working_set_body(body, "/v1/chat/completions", run_id=off_sid)
    assert out_bytes == body
    assert stats is not None and stats.get("ws_switchback") == "off"

    # ON session logs ws_switchback="on"
    body_on = json.dumps(
        {
            "model": "deepseek/deepseek-v4.1-flash-1214",
            "session_id": on_sid,
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "read file"},
                {"role": "assistant", "content": "ok"},
            ],
        }
    ).encode("utf-8")
    wsp._maybe_working_set_body(body_on, "/v1/chat/completions", run_id=on_sid)

    rows = [json.loads(ln) for ln in decisions_path.read_text(encoding="utf-8").splitlines() if ln]
    by_sess = {r.get("session"): r.get("ws_switchback") for r in rows if r.get("ws_switchback")}
    assert by_sess[off_sid] == "off"
    assert by_sess[on_sid] == "on"


def test_stats_ab_switchback_summary(tmp_path: Path) -> None:
    dec = tmp_path / "working_set_decisions.jsonl"
    dec.write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {"session": "s_on_1", "ws_switchback": "on", "allowed": True, "saved_tokens": 5000},
                {"session": "s_on_2", "ws_switchback": "on", "allowed": False},
                {"session": "s_off_1", "ws_switchback": "off", "allowed": False},
                {"session": "s_off_2", "ws_switchback": "off", "allowed": False},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    usage = tmp_path / "proxy_usage.csv"
    with usage.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(
            fh,
            fieldnames=[
                "session",
                "prompt_tokens",
                "fresh_tokens",
                "cache_read_tokens",
                "cost_usd",
            ],
        )
        w.writeheader()
        w.writerows(
            [
                {
                    "session": "s_on_1",
                    "prompt_tokens": 1000,
                    "fresh_tokens": 200,
                    "cache_read_tokens": 800,
                    "cost_usd": 0.010,
                },
                {
                    "session": "s_on_2",
                    "prompt_tokens": 1200,
                    "fresh_tokens": 250,
                    "cache_read_tokens": 950,
                    "cost_usd": 0.012,
                },
                {
                    "session": "s_off_1",
                    "prompt_tokens": 1800,
                    "fresh_tokens": 300,
                    "cache_read_tokens": 1500,
                    "cost_usd": 0.018,
                },
                {
                    "session": "s_off_2",
                    "prompt_tokens": 2000,
                    "fresh_tokens": 350,
                    "cache_read_tokens": 1650,
                    "cost_usd": 0.020,
                },
            ]
        )
    summary = stats_ab.compute_switchback_summary(usage, dec, seed=42, n_boot=500)
    assert summary["n_on"] == 2
    assert summary["n_off"] == 2
    assert summary["metrics"]["cost_usd"]["rel_median"] < 0
    assert summary["metrics"]["prompt_tokens"]["rel_median"] < 0
    assert summary["eviction_waves_on"] == 1
