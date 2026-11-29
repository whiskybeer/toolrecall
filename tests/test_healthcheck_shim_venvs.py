"""The shim verdict must be PER-VENV, not "a shim works somewhere".

Live failure this pins (2026-11-11): three venvs discovered, one shimmed, the
interpreter that actually ran the agent missing the package entirely — and
``toolrecall healthcheck`` reported ``shim=active`` because the old probe did
``"applied: yes" in out`` over the whole multi-venv output.
"""

import toolrecall.healthcheck as hc

MIXED = """Discovered 3 venv(s):
  /opt/a/bin/python3.14
  /opt/b/bin/python3.14
❌ /opt/a
     python: /opt/a/bin/python3.14
     package: MISSING | shim: missing | applied: no | probe: FAIL
✅ /opt/b
     python: /opt/b/bin/python3.14
     package: ok | shim: present | applied: yes | probe: pass
❌ /srv/agent-runtime
     python: /srv/agent-runtime/bin/python3.11
     package: MISSING | shim: missing | applied: no | probe: FAIL
"""

ALL_GOOD = """Discovered 1 venv(s):
✅ /opt/b
     python: /opt/b/bin/python3.14
     package: ok | shim: present | applied: yes | probe: pass
"""


def test_parser_splits_venvs_and_keeps_bare_rows():
    rows = hc._parse_shim_venvs(MIXED)
    assert [r["root"] for r in rows] == ["/opt/a", "/opt/b", "/srv/agent-runtime"]
    assert [r["applied"] for r in rows] == [False, True, False]
    assert [r["probe_ok"] for r in rows] == [False, True, False]


def test_aggregate_is_active_but_bare_venvs_are_reported(monkeypatch):
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: [])
    probe = hc._classify_shim_output(MIXED, 1.0)
    assert probe["shim_state"] == hc.SHIM_ACTIVE
    assert probe["shim_bare"] == ["/opt/a", "/srv/agent-runtime"]
    assert probe["shim_bare_required"] == []


def test_required_venv_bare_is_a_failure(monkeypatch):
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: ["/srv/agent-*"])
    probe = hc._classify_shim_output(MIXED, 1.0)
    assert probe["shim_state"] == hc.SHIM_INACTIVE
    assert probe["shim_reason"] == "required_venv_bare"
    assert probe["shim_bare_required"] == ["/srv/agent-runtime"]


def test_all_working_required_venv_is_active(monkeypatch):
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: ["/opt/b"])
    probe = hc._classify_shim_output(ALL_GOOD, 1.0)
    assert probe["shim_state"] == hc.SHIM_ACTIVE
    assert probe["shim_bare"] == []
    assert len(probe["shim_venvs"]) == 1


def test_unparseable_output_falls_back_to_substring(monkeypatch):
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: [])
    probe = hc._classify_shim_output("applied: yes\nprobe: pass\n", 0.5)
    assert probe["shim_state"] == hc.SHIM_ACTIVE
    assert probe["shim_venvs"] == []
    assert probe["shim_bare"] == []


def test_applied_but_probe_failing_is_inactive(monkeypatch):
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: [])
    out = """✅ /opt/b
     package: ok | shim: present | applied: yes | probe: FAIL
"""
    probe = hc._classify_shim_output(out, 1.0)
    assert probe["shim_state"] == hc.SHIM_INACTIVE
    assert probe["shim_reason"] == "probe_failed"


SPLIT_MARKERS = """✅ /opt/a
     package: ok | shim: present | applied: yes | probe: FAIL
✅ /opt/b
     package: ok | shim: present | applied: no | probe: pass
"""


def test_markers_split_across_venvs_is_not_active(monkeypatch):
    """`any(applied)` + `any(probe_ok)` is not a working shim.

    Aggregating each marker separately let one venv supply `applied: yes` and
    another supply `probe: pass`, so a host where NO venv actually works still
    reported `shim=active` — and the bare list proved the code knew. `active`
    must mean at least one venv has BOTH, which is also what makes the
    aggregate verdict (with bare rows reported) honest.
    """
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: [])
    probe = hc._classify_shim_output(SPLIT_MARKERS, 1.0)
    assert probe["shim_state"] == hc.SHIM_INACTIVE
    assert probe["shim_reason"] == "probe_failed"
    assert probe["shim_bare"] == ["/opt/a", "/opt/b"]
    assert probe["shim_venvs"] == [
        {"root": "/opt/a", "applied": True, "probe_ok": False},
        {"root": "/opt/b", "applied": False, "probe_ok": True},
    ]


def test_required_venvs_is_a_known_config_key(tmp_path, monkeypatch):
    """The schema must accept the key, or the whole gate is silently inert.

    Regression caught live: a config with [shim].required_venvs loaded fine but
    emitted "unknown config key ... key ignored, default in effect", so the
    healthcheck stayed aggregate while the operator believed it was strict.
    """
    import warnings

    from toolrecall.config import load_config

    cfg_path = tmp_path / "toolrecall.toml"
    cfg_path.write_text('[shim]\nrequired_venvs = ["/opt/agent-*"]\n', encoding="utf-8")
    monkeypatch.delenv("TOOLRECALL_SHIM_REQUIRED_VENVS", raising=False)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cfg = load_config(str(cfg_path))
        values = cfg.shim_required_venvs

    assert values == ["/opt/agent-*"]
    assert not [w for w in caught if "unknown config key" in str(w.message)], (
        "required_venvs must be part of the config schema"
    )


# ── A probe that did not complete is not "no shim installed" ──────────────
#
# 2026-11-27: the daily report printed `shim=inactive` plus "run --install
# --venv" for a host whose probe passed 5/5 venvs minutes later. The classifier
# only ever saw stdout, so a probe killed by the OOM killer (rc -9, empty
# stdout) and a crashed one (rc 1, traceback) both parsed to "no working venv"
# — indistinguishable from a host where the shim is genuinely absent, and the
# operator was pointed at a reinstall instead of the load spike.


def test_empty_output_from_a_killed_probe_is_unknown(monkeypatch):
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: [])
    probe = hc._classify_shim_output("", 0.5, rc=-9)
    assert probe["shim_state"] == hc.SHIM_UNKNOWN
    assert probe["shim_reason"] == "probe_empty"


def test_traceback_from_a_crashed_probe_is_unknown(monkeypatch):
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: [])
    out = "Traceback (most recent call last):\nMemoryError\n"
    probe = hc._classify_shim_output(out, 0.5, rc=1)
    assert probe["shim_state"] == hc.SHIM_UNKNOWN
    assert probe["shim_reason"] == "probe_crashed"


def test_nonzero_rc_with_a_working_venv_stays_active(monkeypatch):
    """rc only downgrades when nothing working was found.

    A CLI that exits 1 because a *different* discovered venv is bare still
    reported a working shim; `active` must win over the exit code.
    """
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: [])
    probe = hc._classify_shim_output(ALL_GOOD, 1.0, rc=1)
    assert probe["shim_state"] == hc.SHIM_ACTIVE


def test_parsed_bare_venvs_with_nonzero_rc_keep_their_verdict(monkeypatch):
    """Rows are evidence: a failing-but-installed shim stays inactive."""
    monkeypatch.setattr(hc, "_required_venv_globs", lambda: [])
    probe = hc._classify_shim_output(MIXED, 1.0, rc=1)  # /opt/b still works
    assert probe["shim_state"] == hc.SHIM_ACTIVE

    all_bare = """❌ /opt/a
     package: ok | shim: present | applied: yes | probe: FAIL
"""
    probe = hc._classify_shim_output(all_bare, 1.0, rc=1)
    assert probe["shim_state"] == hc.SHIM_INACTIVE
    assert probe["shim_reason"] == "probe_failed"


def test_probe_retries_once_after_an_empty_result(monkeypatch):
    calls = []

    def fake_once(timeout_s):
        calls.append(timeout_s)
        if len(calls) == 1:
            return {
                "shim_state": hc.SHIM_UNKNOWN,
                "shim_reason": "probe_empty",
                "shim_probe_s": 0.1,
                "shim_venvs": [],
                "shim_bare": [],
                "shim_bare_required": [],
            }
        return hc._classify_shim_output(ALL_GOOD, 0.4)

    monkeypatch.setattr(hc, "_probe_shim_once", fake_once)
    probe = hc._probe_shim_state()
    assert probe["shim_state"] == hc.SHIM_ACTIVE
    assert len(calls) == 2


def test_probe_does_not_retry_a_timeout(monkeypatch):
    """Retrying the expensive failure would double the caller's wait."""
    calls = []

    def fake_once(timeout_s):
        calls.append(timeout_s)
        return {
            "shim_state": hc.SHIM_UNKNOWN,
            "shim_reason": "probe_timeout",
            "shim_probe_s": timeout_s,
            "shim_venvs": [],
            "shim_bare": [],
            "shim_bare_required": [],
        }

    monkeypatch.setattr(hc, "_probe_shim_once", fake_once)
    probe = hc._probe_shim_state()
    assert probe["shim_state"] == hc.SHIM_UNKNOWN
    assert len(calls) == 1


def test_probe_does_not_retry_a_genuine_inactive(monkeypatch):
    calls = []

    def fake_once(timeout_s):
        calls.append(timeout_s)
        out = """❌ /opt/a
     package: ok | shim: present | applied: yes | probe: FAIL
"""
        return hc._classify_shim_output(out, 0.3)

    monkeypatch.setattr(hc, "_probe_shim_once", fake_once)
    probe = hc._probe_shim_state()
    assert probe["shim_state"] == hc.SHIM_INACTIVE
    assert len(calls) == 1
