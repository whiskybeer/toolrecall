"""Tests for unified factorial benchmark harness, compact+spill mode, and hermetic working-set plugin."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bench import ab_factorial_all as fac  # noqa: E402
from bench import ab_isolation_spill as base_ab  # noqa: E402
from toolrecall import _db, recall, spill  # noqa: E402
from toolrecall.cache import _init as _init_cache_db  # noqa: E402
from toolrecall.transport import TransportClient  # noqa: E402


def _pin_test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_file = tmp_path / "cache.db"
    monkeypatch.setenv("TOOLRECALL_CACHE_DB", str(db_file))
    _db._conn = None
    _db._last_db_path = None
    _db._db_initialized = False
    _init_cache_db()
    return db_file


def test_spill_compact_mode_python_outline_and_cmd_summary_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _pin_test_db(tmp_path, monkeypatch)

    # 1. Noisy pytest output (>4 KB) compacted semantically inside [toolrecall spill] preview
    pytest_lines = [f"tests/test_item_{i:03d}.py::test_ok PASSED" for i in range(180)]
    pytest_lines.extend(["FAILED tests/test_core.py::test_tax - AssertionError: -1 != 3"])
    pytest_raw = "\n".join(pytest_lines) + "\n"
    res_cmd = spill.spill_payload(
        pytest_raw,
        tool_name="terminal",
        max_bytes=4096,
        compact_mode=True,
        command="pytest -v",
    )
    assert res_cmd["spilled"] is True
    assert spill.SPILL_MARKER in res_cmd["preview"]
    assert "compacted+spilled" in res_cmd["preview"]
    assert "FAILED tests/test_core.py::test_tax" in res_cmd["preview"]
    assert len(res_cmd["preview"].encode("utf-8")) <= 4096

    restored_cmd = recall.get(res_cmd["node_id"])
    assert restored_cmd is not None
    assert restored_cmd["content"] == pytest_raw

    # 2. Large Python source read_file (>4 KB max_bytes) produces AST outline + lossless recall_get
    py_funcs = [
        f"def handler_{i:03d}(order_id: int, tax_bps: int = 800) -> int:\n    return order_id + {i}\n"
        for i in range(95)
    ]
    py_raw = '"""Commerce handlers."""\n\n' + "\n".join(py_funcs)
    res_file = spill.spill_payload(
        py_raw,
        tool_name="read_file",
        max_bytes=4096,
        compact_mode=True,
        file_path="pkg/handlers.py",
    )
    assert res_file["spilled"] is True
    assert "compacted+spilled" in res_file["preview"]
    assert "def handler_000(" in res_file["preview"]
    assert len(res_file["preview"].encode("utf-8")) <= 4096

    restored_file = recall.get(res_file["node_id"], start_line=1, end_line=4)
    assert restored_file is not None
    assert "Commerce handlers" in restored_file["content"]


def test_hermetic_stack_compact_spill_end_to_end_rpc(tmp_path: Path):
    port = base_ab.pick_free_port()
    run_dir = tmp_path / "run_cs"
    with tempfile.TemporaryDirectory(prefix="tr_fac_test_") as sock_dir:
        sock = Path(sock_dir) / "tr.sock"
        arm_ctx = fac.prepare_factorial_arm_env(
            "compact_spill", run_dir, proxy_port=port, socket_path=sock
        )
        assert arm_ctx["spill_plugin_staged"] is True

        with base_ab.HermeticToolRecallStack(arm_ctx, startup_timeout=15.0) as stack:
            assert stack.ping_info.get("spill_enabled") is True
            assert stack.ping_info.get("spill_compact") is True

            client = TransportClient(path=str(sock))
            payload_text = "\n".join(
                f"[2026-11-22] FAILED check_{i:03d}: assertion failed"
                if i == 175
                else f"[2026-11-22] step_{i:03d}: nominal ok padding line"
                for i in range(190)
            )
            spilled = client.send(
                {
                    "cmd": "spill_output",
                    "tool_name": "terminal",
                    "command": "pytest -q",
                    "content": payload_text,
                },
                timeout=3.0,
            )
            assert spilled.get("spilled") is True
            nid = spilled["node_id"]
            assert "compacted+spilled" in spilled["preview"]

            got = client.send(
                {"cmd": "recall_get", "node_id": nid, "query": "assertion failed"},
                timeout=3.0,
            )
            assert "assertion failed" in got["entry"]["content"]

        assert base_ab.read_spill_db_metrics(Path(arm_ctx["cache_db"])) == (1, 1)


def test_working_set_arm_hermetic_plugin_and_decisions_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    run_dir = tmp_path / "run_ws"
    arm_ctx = fac.prepare_factorial_arm_env("working_set", run_dir)
    assert arm_ctx["ws_plugin_staged"] is True

    cfg_yaml = Path(arm_ctx["hermes_config"]).read_text(encoding="utf-8")
    assert 'engine: "hermes-working-set"' in cfg_yaml

    ws_cfg = json.loads(Path(arm_ctx["ws_cfg_path"]).read_text(encoding="utf-8"))
    assert ws_cfg["enabled"] is True

    # Guard must refuse production working-set paths
    with pytest.raises(RuntimeError, match="non-hermetic"):
        fac.assert_factorial_hermetic_isolation(
            {
                **arm_ctx["env"],
                "TOOLRECALL_WORKING_SET_CONFIG": str(Path.home() / ".toolrecall" / "ws.json"),
            },
            int(arm_ctx["proxy_port"]),
        )

    # Verify staged hermetic plugin resolves env overrides instead of ~/.toolrecall or /run/user
    fake_agent = types.ModuleType("agent")
    fake_cc = types.ModuleType("agent.context_compressor")
    fake_ce = types.ModuleType("agent.context_engine")

    class _DummyCompressor:
        def __init__(self, model: str = "") -> None:
            self.model = model

    fake_cc.ContextCompressor = _DummyCompressor  # type: ignore[attr-defined]
    fake_ce.ContextEngine = object  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agent", fake_agent)
    monkeypatch.setitem(sys.modules, "agent.context_compressor", fake_cc)
    monkeypatch.setitem(sys.modules, "agent.context_engine", fake_ce)

    for k, v in arm_ctx["env"].items():
        monkeypatch.setenv(k, v)

    plugin_dir = Path(arm_ctx["agent_home"]) / "plugins" / "hermes-working-set"
    spec = importlib.util.spec_from_file_location(
        "hermes_working_set_test_pkg",
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_working_set_test_pkg"] = mod
    try:
        spec.loader.exec_module(mod)
        assert mod._resolve_config_path() == Path(arm_ctx["ws_cfg_path"])
        assert mod._resolve_decisions_path() == Path(arm_ctx["ws_decisions_path"])
        assert mod._resolve_socket_path() == str(arm_ctx["socket_path"])
        eng = mod.WorkingSetEngine()
        eng._log_decision(None, "below target_tokens")
        eng._log_decision({"evicted_messages": 2, "saved_tokens": 9500}, "evict 2 bodies")
    finally:
        sys.modules.pop("hermes_working_set_test_pkg", None)

    parsed = fac.read_working_set_decisions(Path(arm_ctx["ws_decisions_path"]))
    assert parsed == {
        "ws_eviction_events": 1,
        "ws_evicted_msgs": 2,
        "ws_evicted_tokens": 9500,
        "ws_refusals": 1,
    }


def test_factorial_dry_run_all_6_arms_and_live_safety_gates(tmp_path: Path, capsys):
    # Default 4 core arms
    core_dir = tmp_path / "fac_core"
    assert fac.main(["--runs", "1", "--dry-run", "--out-dir", str(core_dir)]) == 0
    core_records = [
        json.loads(ln)
        for ln in (core_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert {r["arm"] for r in core_records} == {
        "baseline",
        "compact_spill",
        "isolation",
        "combined",
    }

    # Full 6-arm sweep via --arms
    out_dir = tmp_path / "fac_dry"
    rc = fac.main(
        [
            "--arms",
            "baseline,isolation,spill,compact_spill,working_set,combined",
            "--runs",
            "2",
            "--dry-run",
            "--out-dir",
            str(out_dir),
        ]
    )
    assert rc == 0

    jsonl = out_dir / "results.jsonl"
    summary_md = out_dir / "summary.md"
    assert jsonl.exists()
    assert summary_md.exists()

    summary_text = summary_md.read_text(encoding="utf-8")
    assert "DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS" in summary_text

    records = [
        json.loads(ln) for ln in jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    assert len(records) == 12  # 6 arms * 2 runs
    assert {r["arm"] for r in records} == {
        "baseline",
        "isolation",
        "spill",
        "compact_spill",
        "working_set",
        "combined",
    }
    assert all(r["dry_run"] is True and r["rubric_passed"] is True for r in records)

    # Verify per-arm plugin & config artifacts on run_00
    run0 = out_dir / "runs" / "run_00"
    assert 'engine: "hermes-working-set"' in (
        run0 / "working_set" / "hermes_home" / "config.yaml"
    ).read_text(encoding="utf-8")
    assert (run0 / "working_set" / "hermes_home" / "plugins" / "hermes-working-set").is_dir()
    assert (run0 / "compact_spill" / "hermes_home" / "plugins" / "toolrecall-spill").is_dir()
    assert "compact = true" in (
        run0 / "compact_spill" / "toolrecall_cfg" / "toolrecall.toml"
    ).read_text(encoding="utf-8")
    compact_cfg = (run0 / "compact_spill" / "hermes_home" / "config.yaml").read_text(
        encoding="utf-8"
    )
    assert '"toolrecall-spill"' in compact_cfg
    assert "mcp_servers:" in compact_cfg
    assert "delegate_task" in (run0 / "combined" / "hermes_home" / "AGENTS.md").read_text(
        encoding="utf-8"
    )
    assert "delegate_task" in (run0 / "combined" / "hermes_home" / "SOUL.md").read_text(
        encoding="utf-8"
    )

    # --live safety gates
    rc_live = fac.main(["--live", "--out-dir", str(tmp_path / "refused_live")])
    assert rc_live != 0
    assert "confirm-spend" in capsys.readouterr().err

    rc_cap = fac.main(
        ["--live", "--confirm-spend", "--max-spend-usd", "9.5", "--out-dir", str(tmp_path / "cap")]
    )
    assert rc_cap != 0
    assert "max-spend-usd" in capsys.readouterr().err


def test_offline_replay_db_on_synthetic_state_db(tmp_path: Path):
    db_path = tmp_path / "synthetic_state.db"
    now = time.time()
    big_cmd = "\n".join(f"tests/t_{i:03d}.py PASSED" for i in range(260))
    big_file = "\n".join(
        f"def fn_{i:03d}(x: int) -> int:\n    return x + {i}\n" for i in range(180)
    )

    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                tool_name TEXT,
                tool_call_id TEXT,
                tool_calls TEXT,
                content TEXT,
                timestamp REAL,
                active INTEGER DEFAULT 1,
                compacted INTEGER DEFAULT 0
            );
            """
        )
        rows = [
            ("s1", "user", None, None, None, "audit repo", now),
            ("s1", "assistant", None, None, None, "running", now),
            ("s1", "tool", "terminal", "c1", None, big_cmd, now),
            ("s1", "assistant", None, None, None, "next", now),
            ("s1", "tool", "read_file", "c2", None, big_file, now),
            ("s1", "assistant", None, None, None, "recheck", now),
            ("s1", "tool", "read_file", "c3", None, big_file, now),
            ("s1", "assistant", None, None, None, "more", now),
            ("s1", "tool", "search_files", "c4", None, big_cmd, now),
            ("s1", "assistant", None, None, None, "more2", now),
            ("s1", "tool", "grep", "c5", None, big_cmd, now),
            ("s1", "assistant", None, None, None, "more3", now),
            ("s1", "tool", "find", "c6", None, "file1.py\nfile2.py", now),
            ("s1", "assistant", None, None, None, "patching file1", now),
            ("s1", "tool", "edit_file", "c7", None, '{"ok": true}', now),
            ("s1", "assistant", None, None, None, "verifying fix", now),
            ("s1", "tool", "terminal", "c8", None, big_cmd, now),
            ("s1", "assistant", None, None, None, "re-verifying", now),
            ("s1", "tool", "terminal", "c9", None, big_cmd, now),
            ("s1", "assistant", None, None, None, "done", now),
        ]
        con.executemany(
            "INSERT INTO messages (session_id, role, tool_name, tool_call_id, tool_calls, content, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        con.close()

    out_dir = tmp_path / "replay_out"
    res = fac.run_offline_replay(db_path, days=7, out_dir=out_dir)
    assert res["totals"]["sessions"] == 1
    assert res["totals"]["baseline"] > 0
    assert res["reduction_pct"]["compact_spill"] > 0
    assert res["reduction_pct"]["compact_isolation"] >= res["reduction_pct"]["isolation"]
    assert res["reduction_pct"]["all_combined"] >= res["reduction_pct"]["compact_spill"]

    md_text = Path(res["md_path"]).read_text(encoding="utf-8")
    assert "OFFLINE COUNTERFACTUAL REPLAY — NOT BILLED LIVE RUNS" in md_text


def test_swebench_suite_workspace_and_grader_plumbing(tmp_path: Path):
    import subprocess

    swe_dir = tmp_path / "swe_dj"
    repo_dir = swe_dir / "django"
    repo_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=str(repo_dir), check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo_dir), check=True)
    (repo_dir / "mod.py").write_text("def val():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "mod.py"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo_dir), check=True)
    sha = subprocess.check_output(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
    ).strip()

    inst = swe_dir / "inst" / "django__django-99999"
    inst.mkdir(parents=True)
    (inst / "base_commit").write_text(sha + "\n", encoding="utf-8")
    (inst / "problem_statement").write_text("val() should return 2", encoding="utf-8")
    (inst / "labels.json").write_text('{"f2p": ["test_val"], "p2p": []}', encoding="utf-8")
    (inst / "patch").write_text(
        "diff --git a/mod.py b/mod.py\n"
        "--- a/mod.py\n"
        "+++ b/mod.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def val():\n"
        "-    return 1\n"
        "+    return 2\n",
        encoding="utf-8",
    )
    (swe_dir / "grade_dj.py").write_text(
        "import pathlib, sys\n"
        "txt = (pathlib.Path(sys.argv[2]) / 'mod.py').read_text()\n"
        "ok = 'return 2' in txt\n"
        "print(f'f2p={0 if ok else 1} p2p=0')\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "swe_out"
    res = fac.run_factorial_experiment(
        arms=("baseline", "combined"),
        runs=1,
        dry_run=True,
        out_dir=out_dir,
        suite="swebench",
        swe_dir=swe_dir,
    )
    assert len(res["records"]) == 2
    assert all(
        r["task_id"] == "django__django-99999" and r["rubric_passed"] is True
        for r in res["records"]
    )
