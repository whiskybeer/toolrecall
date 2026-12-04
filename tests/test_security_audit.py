"""Tests for the read-only security posture audit (``toolrecall security-audit``).

The checks are pure functions over (config, facts), so most tests drive them
with a minimal fake config instead of the real ``Config``: the live user config
on this machine legitimately sets ``allow_terminal`` and a broad home path, and
a test that reads it would assert on the developer's own setup.
"""

from __future__ import annotations

import json
import os
import time

import pytest

from toolrecall.engine import db as engine_db
from toolrecall.security_audit import (
    CRITICAL,
    NOT_IMPLEMENTED,
    OK,
    SCOPE_OUT,
    WARN,
    Check,
    collect,
    collect_facts,
    exit_code,
    render,
    run,
)


class FakeCfg:
    """Minimal stand-in for ``Config``: dotted ``get`` plus the knob properties."""

    def __init__(self, **knobs):
        self._k = knobs
        self._nested = {
            "mcp": {
                "require_validator": knobs.pop("require_validator", False),
                "allow_terminal": knobs.pop("allow_terminal", False),
            },
            "security": {"egress_mode": knobs.pop("egress_mode", "allowlist")},
        }

    def get(self, *keys, default=None):
        node = self._nested
        for key in keys:
            if not isinstance(node, dict):
                return default
            node = node.get(key)
            if node is None:
                return default
        return node

    # property-style knobs
    @property
    def mcp_allowed_paths(self):
        return self._k.get("allowed_paths", ["/srv/work"])

    @property
    def mcp_allow_symlink_escapes(self):
        return self._k.get("allow_symlink_escapes", False)

    @property
    def storage_backend(self):
        return "sqlite"

    @property
    def cache_db(self):
        return os.environ.get("TOOLRECALL_CACHE_DB", "")

    @property
    def libsql_sync_enabled(self):
        return self._k.get("libsql_sync_enabled", False)

    @property
    def network_enabled(self):
        return self._k.get("network_enabled", False)

    @property
    def network_tls(self):
        return self._k.get("network_tls", True)

    @property
    def network_token(self):
        return self._k.get("network_token", "t0ken")

    @property
    def network_allow_public(self):
        return self._k.get("network_allow_public", False)

    # method-style knobs
    def mcp_allow_terminal(self):
        return self._nested["mcp"]["allow_terminal"]

    def mcp_cognitive_check_enabled(self):
        return self._k.get("cognitive", True)

    def mcp_ast_check_enabled(self):
        return self._k.get("ast_check", True)

    def mcp_tool_access_control(self):
        return self._k.get("tool_access_control", True)


@pytest.fixture(autouse=True)
def _isolated_db(monkeypatch, tmp_path):
    """Pin cache.db to a fresh temp file so facts come from a known schema."""
    db_file = tmp_path / "audit_test.db"
    monkeypatch.setenv("TOOLRECALL_CACHE_DB", str(db_file))
    engine_db._db_mod.db_reset_connection()
    engine_db._init()
    yield
    engine_db._db_mod.db_reset_connection()


def _insert_file_rows(ages_days: list[float], size_bytes: int = 2048) -> None:
    now = time.time()
    with engine_db._db() as conn:
        for index, age in enumerate(ages_days):
            conn.execute(
                "INSERT OR REPLACE INTO file_cache "
                "(path_hash, path, content, mtime, size, cached_at, hits, client, ns) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"hash-{index}",
                    f"/srv/work/file_{index}.py",
                    "x" * size_bytes,
                    now,
                    size_bytes,
                    now - age * 86_400,
                    1,
                    "",
                    "",
                ),
            )


def _by_prefix(checks: list[Check], prefix: str) -> Check:
    return next(c for c in checks if c.risk.startswith(prefix))


# ─── structure ──────────────────────────────────────────────────────────


def test_covers_all_nine_risks_in_order():
    checks = collect(cfg=FakeCfg())
    assert len(checks) == 9
    assert [c.risk.split(".")[0] for c in checks] == [str(i) for i in range(1, 10)]
    assert all(c.evidence for c in checks), "every verdict must carry evidence"


def test_out_of_scope_risks_do_not_claim_coverage():
    checks = collect(cfg=FakeCfg())
    assert _by_prefix(checks, "7.").verdict == SCOPE_OUT
    assert _by_prefix(checks, "8.").verdict == SCOPE_OUT


def test_loop_guard_is_reported_as_missing_not_safe():
    """The one gap the post is right about: caching cheapens loops, it does not stop them."""
    checks = collect(cfg=FakeCfg())
    loops = _by_prefix(checks, "3.")
    assert loops.verdict == NOT_IMPLEMENTED
    assert "not a guardrail" in loops.fix or "cost curve" in loops.fix


# ─── permissions ────────────────────────────────────────────────────────


def test_broad_path_and_terminal_warn_locally_critical_once_networked():
    local = _by_prefix(collect(cfg=FakeCfg(allowed_paths=["~"], allow_terminal=True)), "2.")
    assert local.verdict == WARN and "local single-user" in local.evidence

    exposed = _by_prefix(
        collect(cfg=FakeCfg(allowed_paths=["~"], allow_terminal=True, network_enabled=True)), "2."
    )
    assert exposed.verdict == CRITICAL


def test_narrow_paths_without_terminal_are_ok():
    checks = collect(cfg=FakeCfg(allowed_paths=["/srv/work"], allow_terminal=False))
    assert _by_prefix(checks, "2.").verdict == OK


# ─── data leakage ───────────────────────────────────────────────────────


def test_stale_file_bodies_are_flagged_with_measured_numbers():
    _insert_file_rows([30.0, 20.0, 1.0])
    leakage = _by_prefix(collect(cfg=FakeCfg()), "4.")
    assert leakage.verdict == WARN
    assert "2 rows >7d" in leakage.evidence
    assert "MB" in leakage.evidence


def test_group_readable_database_is_flagged():
    db_path = os.environ["TOOLRECALL_CACHE_DB"]
    os.chmod(db_path, 0o644)
    leakage = _by_prefix(collect(cfg=FakeCfg(), db_path=db_path), "4.")
    assert leakage.verdict == WARN
    assert "readable by group" in leakage.evidence
    assert "chmod 600" in leakage.fix
    os.chmod(db_path, 0o600)


def test_fresh_rows_with_private_perms_do_not_raise_retention_warning():
    _insert_file_rows([1.0, 2.0])
    db_path = os.environ["TOOLRECALL_CACHE_DB"]
    os.chmod(db_path, 0o600)
    leakage = _by_prefix(collect(cfg=FakeCfg(), db_path=db_path), "4.")
    assert leakage.verdict == OK


# ─── tool exploitation / side channels ──────────────────────────────────


def test_unvalidated_cache_behind_a_network_is_critical():
    facts = collect_facts(os.environ["TOOLRECALL_CACHE_DB"])
    assert facts.mcp_ns_supported is False, "schema must be the real one, not assumed"
    exploitation = _by_prefix(
        collect(cfg=FakeCfg(require_validator=False, network_enabled=True)), "5."
    )
    assert exploitation.verdict == CRITICAL
    assert "one shared namespace" in exploitation.evidence


def test_validator_on_is_ok():
    exploitation = _by_prefix(collect(cfg=FakeCfg(require_validator=True)), "5.")
    assert exploitation.verdict == OK


def test_network_without_token_is_critical():
    side = _by_prefix(collect(cfg=FakeCfg(network_enabled=True, network_token=None)), "6.")
    assert side.verdict == CRITICAL
    assert "token=none" in side.evidence


def test_token_value_is_never_echoed():
    secret = "super-secret-token-value"
    checks = collect(cfg=FakeCfg(network_enabled=True, network_token=secret))
    side = _by_prefix(checks, "6.")
    assert "token=set" in side.evidence
    assert secret not in render(checks)
    assert secret not in json.dumps([c.__dict__ for c in checks])


def test_unattributed_access_log_is_flagged():
    with engine_db._db() as conn:
        for _ in range(4):
            conn.execute(
                "INSERT INTO access_log (category, path, hit, tokens, cached_at, client) "
                "VALUES ('file_cache', '/srv/work/a.py', 1, 10, ?, '')",
                (time.time(),),
            )
    side = _by_prefix(collect(cfg=FakeCfg()), "6.")
    assert side.verdict == WARN
    assert "4/4 rows have no client id" in side.evidence


# ─── auditing ───────────────────────────────────────────────────────────


def test_zero_security_events_is_a_warning_not_a_pass():
    auditing = _by_prefix(collect(cfg=FakeCfg()), "9.")
    assert auditing.verdict == WARN
    assert "zero events" in auditing.evidence


def test_recorded_events_flip_auditing_to_ok():
    with engine_db._db() as conn:
        conn.execute(
            "INSERT INTO security_events (ts, rule, action, agent_id, surface, target) "
            "VALUES (?, 'path_denied', 'block', 'a1', 'mcp', '/etc/shadow')",
            (time.time(),),
        )
    auditing = _by_prefix(collect(cfg=FakeCfg()), "9.")
    assert auditing.verdict == OK
    assert "path_denied ×1" in auditing.evidence


# ─── robustness and output contract ─────────────────────────────────────


def test_missing_database_does_not_crash(tmp_path):
    checks = collect(cfg=FakeCfg(), db_path=str(tmp_path / "nope" / "cache.db"))
    assert len(checks) == 9
    assert "absent" in render(checks, collect_facts(str(tmp_path / "nope" / "cache.db")))


def test_exit_codes():
    clean = collect(cfg=FakeCfg(require_validator=True), db_path="/nonexistent/cache.db")
    clean = [c for c in clean if c.verdict not in (WARN, CRITICAL)]
    assert exit_code(clean) == 0
    assert exit_code([Check("x", WARN, "e")]) == 0
    assert exit_code([Check("x", WARN, "e")], strict=True) == 2
    assert exit_code([Check("x", CRITICAL, "e")]) == 1


def test_json_output_shape(capsys):
    code = run(["--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["exit_code"] == code
    assert len(payload["checks"]) == 9
    assert set(payload["counts"]) == {OK, WARN, CRITICAL, SCOPE_OUT, NOT_IMPLEMENTED}
    assert (
        payload["counts"][OK]
        + payload["counts"][WARN]
        + payload["counts"][CRITICAL]
        + (payload["counts"][SCOPE_OUT])
        + payload["counts"][NOT_IMPLEMENTED]
        == 9
    )


def test_render_writes_no_ansi_escape_codes():
    text = render(collect(cfg=FakeCfg()))
    assert "\x1b[" not in text
