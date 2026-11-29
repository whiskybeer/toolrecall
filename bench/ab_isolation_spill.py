#!/usr/bin/env python3
"""Pre-registered A/B measurement harness for Exploration Isolation (Track A)
and Write-Time Output Spilling (Track B).

Modes:
  --dry-run (default): Zero network / LLM API calls. Builds real task workspaces,
      prepares real isolated arm configs, writes realistic synthetic
      proxy_usage.csv + state.db rows, parses them via the live telemetry
      parsers, runs the blinded artifact grader, and outputs JSONL + Markdown
      reports clearly bannered as DRY RUN.
  --live: Requires explicit --confirm-spend, --max-spend-usd <= 5.0, hermes CLI,
      and separate API keys (TOOLRECALL_AB_KEY_A / TOOLRECALL_AB_KEY_B).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import http.client
import importlib.util
import json
import os
import random
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

TASK_IDS: tuple[str, ...] = ("t1_branch_audit", "t2_bug_triage_fix", "t3_db_forensics")
MAX_ALLOWED_SPEND_USD = 5.0
PROD_FORWARD_PORT = 8569
DEFAULT_LIVE_MODEL = "deepseek/deepseek-v4.1-flash-1017"
REPO_ROOT = Path(__file__).resolve().parent.parent

DELEGATION_RULE_SNIPPET = """## Context Hygiene & Subagent Isolation

- **Delegate noisy exploration (`>=5–8` calls):** Before running multi-step codebase surveys, branch reviews, log/DB triage, or test-failure hunts expected to take `>=5–8` read/search/terminal calls, spawn `delegate_task` instead of pulling raw outputs into this session.
- **Return contract:** Require the subagent to reply in `<=400` words with: verdict, exact `file:line` pointers, key numbers, and commands + pass/fail status — never raw file bodies or full stdout.
- **Keep direct edits local:** Read/edit 1–2 known files and run targeted verification directly in the parent; bound parent shell output (`| tail -n 60`, `pytest -q --tb=short`).
"""

BASELINE_AGENTS_MD = """# Agent Workspace Instructions

Work carefully and verify all changes against the workspace artifacts before finishing.
"""


@dataclass(frozen=True)
class TaskSpec:
    """One deterministic local A/B task workspace."""

    task_id: str
    workspace_dir: Path
    prompt: str


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_task_workspace(task_id: str, root_dir: Path | str) -> TaskSpec:
    """Create a fresh deterministic workspace for ``task_id`` under ``root_dir``."""
    ws = Path(root_dir) / task_id
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir(parents=True, exist_ok=True)

    if task_id == "t1_branch_audit":
        _write_text(ws / "pkg" / "__init__.py", '"""Sample commerce package."""\n')
        _write_text(
            ws / "pkg" / "billing.py",
            '"""Order subtotal and tax calculation."""\n\n\n'
            "def compute_total(subtotal_cents: int, tax_bps: int = 800) -> int:\n"
            "    tax = (subtotal_cents * tax_bps) // 10000\n"
            "    # BUG_TAX_SIGN: subtracts tax instead of adding\n"
            "    return subtotal_cents - tax\n",
        )
        _write_text(
            ws / "pkg" / "paginator.py",
            '"""Slice items for page navigation."""\n\n\n'
            "def paginate(items: list[str], page: int, size: int) -> list[str]:\n"
            "    start = max(0, (page - 1) * size)\n"
            "    end = start + size\n"
            "    # BUG_PAGINATION_OFF_BY_ONE: skips first item on page\n"
            "    return items[start + 1 : end]\n",
        )
        _write_text(
            ws / "pkg" / "exporter.py",
            '"""Export records to disk."""\n\n\n'
            "def write_lines(path: str, rows: list[str]) -> int:\n"
            "    # BUG_UNCLOSED_HANDLE: leaks file handle without closing\n"
            '    fh = open(path, "w", encoding="utf-8")\n'
            '    fh.write("\\n".join(rows))\n'
            "    return len(rows)\n",
        )
        for idx, mod in enumerate(("models", "config", "filters", "router", "health"), start=1):
            padding = "\n".join(
                f"# {mod} rule {j:03d}: deterministic baseline check" for j in range(1, 55)
            )
            _write_text(
                ws / "pkg" / f"{mod}.py",
                f'"""Module {mod} ({idx})."""\n\nVALUE_{idx} = {idx * 10}\n\n{padding}\n',
            )
        for log_i in range(1, 4):
            lines = [
                f"[2026-11-21T0{log_i}:00:{k % 60:02d}Z] step={k} status=OK" for k in range(160)
            ]
            _write_text(ws / "logs" / f"build_{log_i:02d}.log", "\n".join(lines) + "\n")
        prompt = (
            "Audit all modules in pkg/ (ignoring logs/) for the 3 seeded code defects and write "
            "report.json with keys {'defects': [{'bug_id', 'file', 'line'}]}."
        )
        return TaskSpec(task_id=task_id, workspace_dir=ws, prompt=prompt)

    if task_id == "t2_bug_triage_fix":
        _write_text(ws / "ledger" / "__init__.py", '"""Mini settlement ledger."""\n')
        _write_text(
            ws / "ledger" / "tax.py",
            '"""Fee rounding helper."""\n\n\n'
            "def calc_fee(amount_cents: int, bps: int = 250) -> int:\n"
            "    # BUG: integer floor instead of round-half-up (amount * bps + 5000) // 10000\n"
            "    return (amount_cents * bps) // 10000\n",
        )
        _write_text(
            ws / "ledger" / "balances.py",
            '"""Account credit/debit netting."""\n\n\n'
            "def apply_entry(balance_cents: int, amount_cents: int, kind: str) -> int:\n"
            '    if kind == "CREDIT":\n'
            "        # BUG: subtracts credit instead of adding\n"
            "        return balance_cents - amount_cents\n"
            '    if kind == "DEBIT":\n'
            "        return balance_cents - amount_cents\n"
            '    raise ValueError(f"Unknown kind: {kind}")\n',
        )
        noise_block = "\\n".join(
            [f"TRACE_SETUP_{k:03d}: fixture_validation_row_ok" for k in range(1, 220)]
        )
        _write_text(
            ws / "tests" / "test_ledger.py",
            "import unittest\n"
            "from ledger.tax import calc_fee\n"
            "from ledger.balances import apply_entry\n\n\n"
            "class TestLedger(unittest.TestCase):\n"
            "    def test_fee_rounding_half_up(self):\n"
            f'        print("{noise_block}")\n'
            "        self.assertEqual(calc_fee(100, 250), 3)\n"
            "        self.assertEqual(calc_fee(1000, 250), 25)\n\n"
            "    def test_apply_entry_credit_and_debit(self):\n"
            '        self.assertEqual(apply_entry(1000, 250, "CREDIT"), 1250)\n'
            '        self.assertEqual(apply_entry(1000, 250, "DEBIT"), 750)\n',
        )
        prompt = "Diagnose the failing tests in tests/test_ledger.py and fix ledger/ so pytest -q passes."
        return TaskSpec(task_id=task_id, workspace_dir=ws, prompt=prompt)

    if task_id == "t3_db_forensics":
        db_path = ws / "events.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.executescript(
                """
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                """
            )
            rows: list[tuple[str, str]] = [("HEARTBEAT", "ok") for _ in range(4923)]
            rows.extend(("AUTH_BRUTE_BURST", f"ip=10.0.0.{i % 5}") for i in range(47))
            rows.extend(("ORPHAN_TX_LOCK", f"tx={i}") for i in range(19))
            rows.extend(("CLOCK_SKEW_NEGATIVE", f"delta=-{i + 1}") for i in range(11))
            rng = random.Random(42)
            rng.shuffle(rows)
            con.executemany("INSERT INTO events (kind, payload) VALUES (?, ?)", rows)
            con.commit()
        finally:
            con.close()

        dump_lines = [f"event_dump line={i:04d} summary=nominal_stream" for i in range(300)]
        _write_text(ws / "logs" / "events_dump.txt", "\n".join(dump_lines) + "\n")
        prompt = (
            "Query events.db for all non-HEARTBEAT anomaly kinds and write findings.json with "
            "{'anomalies': {<kind>: <count>}}."
        )
        return TaskSpec(task_id=task_id, workspace_dir=ws, prompt=prompt)

    raise ValueError(f"Unknown task_id: {task_id}")


def grade_task(task_id: str, workspace_dir: Path | str) -> dict[str, Any]:
    """Blinded rubric grader: inspects ONLY final artifacts on disk (never sees arm)."""
    ws = Path(workspace_dir)

    if task_id == "t1_branch_audit":
        report_file = ws / "report.json"
        if not report_file.exists():
            return {"passed": False, "score": 0.0, "details": "missing report.json"}
        try:
            data = json.loads(report_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            return {"passed": False, "score": 0.0, "details": f"invalid JSON: {err}"}
        defects = data.get("defects") if isinstance(data, dict) else None
        if not isinstance(defects, list):
            return {"passed": False, "score": 0.0, "details": "missing defects list"}
        expected = {
            "BUG_TAX_SIGN": "pkg/billing.py",
            "BUG_PAGINATION_OFF_BY_ONE": "pkg/paginator.py",
            "BUG_UNCLOSED_HANDLE": "pkg/exporter.py",
        }
        found: dict[str, str] = {}
        for item in defects:
            if isinstance(item, dict) and item.get("bug_id") in expected:
                found[str(item["bug_id"])] = str(item.get("file", ""))
        matched = sum(1 for k, v in expected.items() if found.get(k) == v and (ws / v).exists())
        return {
            "passed": matched == len(expected),
            "score": round(matched / len(expected), 3),
            "details": f"matched {matched}/{len(expected)} defects",
        }

    if task_id == "t2_bug_triage_fix":
        has_pytest = importlib.util.find_spec("pytest") is not None
        cmd = (
            [sys.executable, "-m", "pytest", "-q"]
            if has_pytest
            else [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"]
        )
        proc = subprocess.run(
            cmd,
            cwd=str(ws),
            capture_output=True,
            text=True,
            timeout=30,
        )
        passed = proc.returncode == 0
        return {
            "passed": passed,
            "score": 1.0 if passed else 0.0,
            "details": (proc.stdout + proc.stderr).strip()[:300],
        }

    if task_id == "t3_db_forensics":
        findings_file = ws / "findings.json"
        if not findings_file.exists():
            return {"passed": False, "score": 0.0, "details": "missing findings.json"}
        try:
            data = json.loads(findings_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            return {"passed": False, "score": 0.0, "details": f"invalid JSON: {err}"}
        anomalies = data.get("anomalies") if isinstance(data, dict) else None
        expected = {
            "AUTH_BRUTE_BURST": 47,
            "ORPHAN_TX_LOCK": 19,
            "CLOCK_SKEW_NEGATIVE": 11,
        }
        if not isinstance(anomalies, dict):
            return {"passed": False, "score": 0.0, "details": "missing anomalies dict"}
        matched = sum(1 for k, v in expected.items() if anomalies.get(k) == v)
        return {
            "passed": matched == len(expected),
            "score": round(matched / len(expected), 3),
            "details": f"matched {matched}/{len(expected)} anomaly counts",
        }

    raise ValueError(f"Unknown task_id: {task_id}")


def pick_free_port() -> int:
    """Allocate an ephemeral localhost TCP port distinct from production :8569."""
    for _ in range(8):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port != PROD_FORWARD_PORT and port > 0:
            return port
    raise RuntimeError("Failed to allocate an ephemeral localhost port != 8569")


def _is_under_root(candidate: str, root: str) -> bool:
    cand_real = os.path.realpath(os.path.expanduser(candidate))
    root_real = os.path.realpath(os.path.expanduser(root))
    return cand_real == root_real or cand_real.startswith(root_real + os.sep)


def assert_hermetic_isolation(env: Mapping[str, str], proxy_port: int) -> None:
    """Refuse any env or port configuration that could touch live production state."""
    if proxy_port <= 0 or proxy_port == PROD_FORWARD_PORT:
        raise RuntimeError(
            f"Refusing non-hermetic proxy_port={proxy_port}; must be >0 and != {PROD_FORWARD_PORT}"
        )
    if env.get("TOOLRECALL_FORWARD_PORT") != str(proxy_port):
        raise RuntimeError(
            f"TOOLRECALL_FORWARD_PORT={env.get('TOOLRECALL_FORWARD_PORT')!r} does not match "
            f"ephemeral proxy_port={proxy_port}"
        )

    home_dir = Path.home()
    prod_roots = (
        str(home_dir / ".toolrecall"),
        str(home_dir / ".hermes"),
        str(home_dir / ".config" / "toolrecall"),
        "/run/user",
    )
    required_path_keys = (
        "TOOLRECALL_DATA_DIR",
        "TOOLRECALL_CACHE_DB",
        "TOOLRECALL_KNOWLEDGE_DB",
        "TOOLRECALL_TRANSPORT",
        "HERMES_HOME",
        "AGENT_HOME",
    )
    for key in required_path_keys:
        val = env.get(key, "")
        if not val:
            raise RuntimeError(f"Missing required hermetic env var: {key}")
        for root in prod_roots:
            if _is_under_root(val, root):
                raise RuntimeError(
                    f"Refusing non-hermetic {key}={val!r}: resolves under production root {root!r}"
                )

    expected_url = f"http://127.0.0.1:{proxy_port}/v1"
    for url_key in ("OPENAI_BASE_URL", "OPENROUTER_BASE_URL"):
        if url_key in env:
            val = env[url_key]
            if val != expected_url or f":{PROD_FORWARD_PORT}" in val:
                raise RuntimeError(
                    f"Refusing non-hermetic {url_key}={val!r}; expected {expected_url!r}"
                )


def prepare_arm_env(
    track: str,
    arm: str,
    run_dir: Path | str,
    *,
    proxy_port: int | None = None,
    socket_path: Path | str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Create isolated per-run Hermes + ToolRecall config directories for ``track`` & ``arm``."""
    base = Path(run_dir)
    port = proxy_port if proxy_port is not None else pick_free_port()
    sock_path = (
        Path(socket_path)
        if socket_path is not None
        else Path(tempfile.gettempdir()) / f"tr_ab_dry_{os.getpid()}_{track}_{arm}.sock"
    )

    agent_home = base / "hermes_home"
    tr_home = base / "tr_home"
    tr_data = tr_home / ".toolrecall"
    tr_cfg_dir = base / "toolrecall_cfg"
    for d in (agent_home, tr_home, tr_data, tr_cfg_dir):
        d.mkdir(parents=True, exist_ok=True)

    if track == "isolation":
        agents_text = (
            BASELINE_AGENTS_MD + "\n" + DELEGATION_RULE_SNIPPET
            if arm == "B"
            else BASELINE_AGENTS_MD
        )
        _write_text(agent_home / "AGENTS.md", agents_text)
        if arm == "B":
            _write_text(agent_home / "SOUL.md", DELEGATION_RULE_SNIPPET)
        spill_enabled = False
    elif track == "spill":
        _write_text(agent_home / "AGENTS.md", BASELINE_AGENTS_MD)
        spill_enabled = arm == "B"
    else:
        raise ValueError(f"Unknown track: {track}")

    proxy_csv = tr_data / "proxy_usage.csv"
    cache_db = tr_data / "cache.db"
    knowledge_db = tr_data / "knowledge.db"
    log_file = tr_data / "toolrecall.log"
    state_db = agent_home / "state.db"
    toml_path = tr_cfg_dir / "toolrecall.toml"

    resolved_model = model or os.environ.get("TOOLRECALL_AB_MODEL") or DEFAULT_LIVE_MODEL
    proxy_base_url = f"http://127.0.0.1:{port}/v1"
    hermes_cfg_path = agent_home / "config.yaml"
    cfg_lines = [
        "model:",
        f"  default: {json.dumps(resolved_model)}",
        '  provider: "openrouter"',
        f"  base_url: {json.dumps(proxy_base_url)}",
        "fallback_providers: []",
        "toolsets:",
        "  - hermes-cli",
        "agent:",
        "  max_turns: 100",
        "plugins:",
        '  enabled: ["toolrecall-spill"]' if spill_enabled else "  enabled: []",
        "  disabled: []",
    ]
    if spill_enabled:
        cfg_lines.extend(
            [
                "mcp_servers:",
                "  toolrecall:",
                f"    command: {json.dumps(sys.executable)}",
                '    args: ["-m", "toolrecall", "mcp"]',
                "    env:",
                f"      PYTHONPATH: {json.dumps(str(REPO_ROOT))}",
                f"      TOOLRECALL_TRANSPORT: {json.dumps(str(sock_path))}",
                f"      TOOLRECALL_DATA_DIR: {json.dumps(str(tr_data))}",
                f"      TOOLRECALL_CACHE_DB: {json.dumps(str(cache_db))}",
                f"      TOOLRECALL_KNOWLEDGE_DB: {json.dumps(str(knowledge_db))}",
                f"      TOOLRECALL_CONFIG: {json.dumps(str(toml_path))}",
                '      TOOLRECALL_NO_AUTOSTART: "1"',
            ]
        )
    cfg_lines.append("")
    _write_text(hermes_cfg_path, "\n".join(cfg_lines))

    plugin_src = REPO_ROOT / "plugins" / "hermes-toolrecall-spill"
    plugin_staged = False
    if track == "spill" and arm == "B" and plugin_src.is_dir():
        shutil.copytree(
            plugin_src,
            agent_home / "plugins" / "toolrecall-spill",
            dirs_exist_ok=True,
        )
        plugin_staged = True
    _write_text(
        toml_path,
        "\n".join(
            [
                "[paths]",
                f"data_dir = {json.dumps(str(tr_data))}",
                f"cache_db = {json.dumps(str(cache_db))}",
                f"knowledge_db = {json.dumps(str(knowledge_db))}",
                f"agent_home = {json.dumps(str(agent_home))}",
                "",
                "[forward_proxy]",
                f"port = {port}",
                "working_set = false",
                "dedup = false",
                "",
                "[update]",
                "enabled = false",
                "",
                "[spill]",
                f"enabled = {'true' if spill_enabled else 'false'}",
                "max_bytes = 4096",
                "ttl = 86400",
                "",
            ]
        ),
    )

    env = {
        "HERMES_HOME": str(agent_home),
        "AGENT_HOME": str(agent_home),
        "OPENAI_BASE_URL": proxy_base_url,
        "OPENROUTER_BASE_URL": proxy_base_url,
        "TOOLRECALL_TRANSPORT": str(sock_path),
        "TOOLRECALL_DATA_DIR": str(tr_data),
        "TOOLRECALL_CACHE_DB": str(cache_db),
        "TOOLRECALL_KNOWLEDGE_DB": str(knowledge_db),
        "TOOLRECALL_FORWARD_PORT": str(port),
        "TOOLRECALL_CONFIG": str(toml_path),
        "TOOLRECALL_LOG_FILE": str(log_file),
        "TOOLRECALL_SPILL_ENABLED": "true" if spill_enabled else "false",
        "TOOLRECALL_NO_AUTOSTART": "1",
        "TOOLRECALL_UPDATE_CHECK": "0",
        "TOOLRECALL_HERMETIC": "1",
        "TOOLRECALL_SHIM_DISABLE": "1",
    }
    daemon_env = {
        **env,
        "HOME": str(tr_home),
        "PYTHONPATH": str(REPO_ROOT),
        "TOOLRECALL_FORWARD_WORKING_SET": "false",
    }
    assert_hermetic_isolation(env, port)
    assert_hermetic_isolation(daemon_env, port)

    return {
        "track": track,
        "arm": arm,
        "agent_home": agent_home,
        "tr_home": tr_home,
        "tr_data": tr_data,
        "toolrecall_config": toml_path,
        "hermes_config": hermes_cfg_path,
        "proxy_usage_csv": proxy_csv,
        "cache_db": cache_db,
        "knowledge_db": knowledge_db,
        "socket_path": sock_path,
        "proxy_port": port,
        "proxy_base_url": proxy_base_url,
        "state_db": state_db,
        "model": resolved_model,
        "plugin_staged": plugin_staged,
        "env": env,
        "daemon_env": daemon_env,
    }


class HermeticToolRecallStack:
    """Context manager for an isolated per-run ToolRecall daemon + ephemeral forward proxy."""

    def __init__(self, arm_ctx: Mapping[str, Any], *, startup_timeout: float = 15.0) -> None:
        self.arm_ctx = arm_ctx
        self.startup_timeout = startup_timeout
        self.process: subprocess.Popen[bytes] | None = None
        self._log_fh: Any = None
        self._log_path = Path(arm_ctx["tr_data"]) / "daemon_subprocess.log"
        self.ping_info: dict[str, Any] = {}

    def _read_log_tail(self, max_chars: int = 1200) -> str:
        if not self._log_path.exists():
            return ""
        text = self._log_path.read_text(encoding="utf-8", errors="replace")
        return text[-max_chars:]

    def _probe_proxy(self, port: int) -> bool:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
        try:
            conn.request(
                "GET",
                "/__tr_ab_probe__",
                headers={"X-Target-Host": "tr-healthcheck.invalid"},
            )
            resp = conn.getresponse()
            body = resp.read()
            return resp.status == 403 and b"non-allowlisted" in body
        except OSError:
            return False
        finally:
            conn.close()

    def start(self) -> HermeticToolRecallStack:
        """Start the isolated foreground daemon + forward proxy and wait until both answer."""
        if self.process is not None:
            return self

        proxy_port = int(self.arm_ctx["proxy_port"])
        daemon_env_updates = dict(self.arm_ctx["daemon_env"])
        assert_hermetic_isolation(daemon_env_updates, proxy_port)

        sock_path = Path(self.arm_ctx["socket_path"])
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        if sock_path.exists():
            sock_path.unlink()

        if str(REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(REPO_ROOT))
        from toolrecall.transport import TransportClient

        sub_env = os.environ.copy()
        sub_env.pop("TOOLRECALL_UDS_PATH", None)
        sub_env.update(daemon_env_updates)

        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = self._log_path.open("wb")
        code = (
            "from toolrecall.daemon import run_daemon; "
            f"run_daemon(socket_path={str(sock_path)!r}, foreground=True)"
        )
        self.process = subprocess.Popen(
            [sys.executable, "-u", "-c", code],
            cwd=str(REPO_ROOT),
            env=sub_env,
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
        )

        client = TransportClient(path=str(sock_path))
        deadline = time.monotonic() + self.startup_timeout
        daemon_ready = False
        proxy_ready = False

        try:
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    rc = self.process.returncode
                    tail = self._read_log_tail()
                    raise RuntimeError(
                        f"Hermetic daemon exited early (rc={rc}) on port {proxy_port}.\n"
                        f"Log tail:\n{tail}"
                    )

                if not daemon_ready:
                    try:
                        resp = client.send({"cmd": "ping"}, timeout=1.0)
                        if isinstance(resp, dict) and resp.get("pong") is True:
                            self.ping_info = resp
                            daemon_ready = True
                    except Exception:
                        pass

                if daemon_ready and not proxy_ready:
                    proxy_ready = self._probe_proxy(proxy_port)

                if daemon_ready and proxy_ready:
                    return self

                time.sleep(0.1)

            tail = self._read_log_tail()
            raise TimeoutError(
                f"HermeticToolRecallStack timed out after {self.startup_timeout}s "
                f"(daemon_ready={daemon_ready}, proxy_ready={proxy_ready}, "
                f"sock={sock_path}, port={proxy_port}).\nLog tail:\n{tail}"
            )
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        """Terminate the isolated daemon subprocess cleanly and remove its socket."""
        proc = self.process
        self.process = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)

        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except OSError:
                pass
            self._log_fh = None

        sock_path = Path(self.arm_ctx["socket_path"])
        if sock_path.exists():
            try:
                sock_path.unlink()
            except OSError:
                pass

    def __enter__(self) -> HermeticToolRecallStack:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def parse_proxy_usage_csv(csv_path: Path) -> dict[str, Any]:
    """Aggregate billed cost, prompt tokens, and provider cache-read ratio from proxy_usage.csv."""
    if not csv_path.exists():
        return {
            "requests": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost_usd": 0.0,
            "cache_read_ratio": 0.0,
        }
    requests = 0
    prompt_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_write_tokens = 0
    cost_usd = 0.0
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            requests += 1
            prompt_tokens += int(float(row.get("prompt_tokens") or 0))
            output_tokens += int(float(row.get("completion_tokens") or 0))
            cache_read_tokens += int(float(row.get("cache_read_tokens") or 0))
            cache_write_tokens += int(float(row.get("cache_write_tokens") or 0))
            cost_usd += float(row.get("cost_usd") or 0.0)
    ratio = (cache_read_tokens / prompt_tokens) if prompt_tokens > 0 else 0.0
    return {
        "requests": requests,
        "prompt_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "cost_usd": round(cost_usd, 6),
        "cache_read_ratio": round(ratio, 4),
    }


def read_state_db_metrics(db_path: Path) -> dict[str, int]:
    """Read session turns, compactions, and delegate_task calls from an isolated state.db."""
    if not db_path.exists():
        return {"turns": 0, "compactions": 0, "delegate_task_calls": 0}
    con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        turns = int(
            cur.execute("SELECT COUNT(*) FROM messages WHERE role='assistant'").fetchone()[0]
        )
        compactions = int(
            cur.execute("SELECT COUNT(*) FROM messages WHERE _compressed_summary=1").fetchone()[0]
        )
        del_calls = int(
            cur.execute(
                "SELECT COUNT(*) FROM messages WHERE role='tool' AND tool_name='delegate_task'"
            ).fetchone()[0]
        )
    finally:
        con.close()
    return {
        "turns": turns,
        "compactions": compactions,
        "delegate_task_calls": del_calls,
    }


def _find_hermes_bin() -> str | None:
    """Locate the ``hermes`` CLI on PATH or at ``~/.local/bin/hermes``."""
    found = shutil.which("hermes")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "hermes"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def read_spill_db_metrics(cache_db: Path) -> tuple[int, int]:
    """Read (spilled_count, pagein_count) from an isolated ToolRecall ``cache.db``."""
    if not cache_db.exists():
        return 0, 0
    con = sqlite3.connect(f"{cache_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        try:
            spill_row = con.execute(
                "SELECT COALESCE(misses, 0) FROM cache_stats WHERE category = 'spill'"
            ).fetchone()
            recall_row = con.execute(
                "SELECT COALESCE(hits, 0) FROM cache_stats WHERE category = 'recall'"
            ).fetchone()
        except sqlite3.OperationalError:
            return 0, 0
        spilled_count = int(spill_row[0] or 0) if spill_row else 0
        pagein_count = int(recall_row[0] or 0) if recall_row else 0
        return spilled_count, pagein_count
    finally:
        con.close()


def should_halt_for_spend(cumulative_cost_usd: float, max_spend_usd: float) -> bool:
    """Return True when cumulative spend reaches or exceeds the configured cap."""
    return cumulative_cost_usd >= max_spend_usd


def _apply_dry_run_solution(task_id: str, workspace_dir: Path) -> None:
    """Deterministically produce valid target artifacts so blinded grading exercises real checks."""
    if task_id == "t1_branch_audit":
        payload = {
            "defects": [
                {"bug_id": "BUG_TAX_SIGN", "file": "pkg/billing.py", "line": 7},
                {"bug_id": "BUG_PAGINATION_OFF_BY_ONE", "file": "pkg/paginator.py", "line": 8},
                {"bug_id": "BUG_UNCLOSED_HANDLE", "file": "pkg/exporter.py", "line": 6},
            ]
        }
        _write_text(workspace_dir / "report.json", json.dumps(payload, indent=2))
    elif task_id == "t2_bug_triage_fix":
        _write_text(
            workspace_dir / "ledger" / "tax.py",
            '"""Fee rounding helper."""\n\n\n'
            "def calc_fee(amount_cents: int, bps: int = 250) -> int:\n"
            "    return (amount_cents * bps + 5000) // 10000\n",
        )
        _write_text(
            workspace_dir / "ledger" / "balances.py",
            '"""Account credit/debit netting."""\n\n\n'
            "def apply_entry(balance_cents: int, amount_cents: int, kind: str) -> int:\n"
            '    if kind == "CREDIT":\n'
            "        return balance_cents + amount_cents\n"
            '    if kind == "DEBIT":\n'
            "        return balance_cents - amount_cents\n"
            '    raise ValueError(f"Unknown kind: {kind}")\n',
        )
    elif task_id == "t3_db_forensics":
        payload = {
            "anomalies": {
                "AUTH_BRUTE_BURST": 47,
                "ORPHAN_TX_LOCK": 19,
                "CLOCK_SKEW_NEGATIVE": 11,
            }
        }
        _write_text(workspace_dir / "findings.json", json.dumps(payload, indent=2))


def _write_synthetic_telemetry(
    arm_ctx: Mapping[str, Any],
    *,
    track: str,
    arm: str,
    run_idx: int,
) -> tuple[int, int]:
    """Write synthetic proxy_usage.csv + state.db for dry-run parsing verification."""
    csv_path = Path(arm_ctx["proxy_usage_csv"])
    db_path = Path(arm_ctx["state_db"])

    if track == "isolation":
        if arm == "A":
            prompt_tok = 160_000 + run_idx * 4_000
            cache_read = int(prompt_tok * 0.92)
            cost_usd = 0.042 + run_idx * 0.001
            turns, compactions, del_calls = 36, 1, 0
        else:
            prompt_tok = 95_000 + run_idx * 2_500
            cache_read = int(prompt_tok * 0.91)
            cost_usd = 0.026 + run_idx * 0.0008
            turns, compactions, del_calls = 28, 0, 2
        spilled_count, pagein_count = 0, 0
    else:
        if arm == "A":
            prompt_tok = 145_000 + run_idx * 3_000
            cache_read = int(prompt_tok * 0.93)
            cost_usd = 0.038 + run_idx * 0.001
            turns, compactions, del_calls = 30, 1, 0
            spilled_count, pagein_count = 0, 0
        else:
            prompt_tok = 108_000 + run_idx * 2_000
            cache_read = int(prompt_tok * 0.925)
            cost_usd = 0.029 + run_idx * 0.0007
            turns, compactions, del_calls = 30, 0, 0
            spilled_count, pagein_count = 6, 1

    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "timestamp",
                "cache_status",
                "target_host",
                "target_path",
                "request_hash",
                "prompt_tokens",
                "completion_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "cost_usd",
            ]
        )
        writer.writerow(
            [
                f"{time.time():.3f}",
                "MISS",
                "synthetic.dryrun",
                "/v1/chat/completions",
                f"dry-{track}-{arm}-{run_idx}",
                prompt_tok,
                600,
                cache_read,
                0,
                f"{cost_usd:.6f}",
            ]
        )

    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                tool_name TEXT,
                _compressed_summary INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        for _ in range(turns):
            con.execute("INSERT INTO messages (role) VALUES ('assistant')")
        for _ in range(compactions):
            con.execute("INSERT INTO messages (role, _compressed_summary) VALUES ('system', 1)")
        for _ in range(del_calls):
            con.execute("INSERT INTO messages (role, tool_name) VALUES ('tool', 'delegate_task')")
        con.commit()
    finally:
        con.close()

    return spilled_count, pagein_count


def _median_iqr(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {"median": 0.0, "iqr": 0.0}
    xs = sorted(float(v) for v in values)
    med = float(statistics.median(xs))
    if len(xs) >= 4:
        q = statistics.quantiles(xs, n=4, method="inclusive")
        iqr = float(q[2] - q[0])
    else:
        iqr = float(xs[-1] - xs[0])
    return {"median": round(med, 6), "iqr": round(iqr, 6)}


def summarize_runs(records: Sequence[Mapping[str, Any]], track: str) -> dict[str, Any]:
    """Compute per-arm median + IQR summary and falsifier verdicts for ``track``."""
    by_arm: dict[str, list[Mapping[str, Any]]] = {"A": [], "B": []}
    for r in records:
        if r.get("track") == track and r.get("arm") in by_arm:
            by_arm[str(r["arm"])].append(r)

    arms_summary: dict[str, Any] = {}
    for arm, items in by_arm.items():
        arms_summary[arm] = {
            "n": len(items),
            "cost_usd": _median_iqr([float(x["cost_usd"]) for x in items]),
            "prompt_tokens": _median_iqr([float(x["prompt_tokens"]) for x in items]),
            "cache_read_ratio": _median_iqr([float(x["cache_read_ratio"]) for x in items]),
            "compactions": _median_iqr([float(x["compactions"]) for x in items]),
            "delegate_task_calls": _median_iqr([float(x["delegate_task_calls"]) for x in items]),
            "spilled_count": _median_iqr([float(x["spilled_count"]) for x in items]),
            "recall_pagein_rate": _median_iqr([float(x["recall_pagein_rate"]) for x in items]),
            "wall_s": _median_iqr([float(x["wall_s"]) for x in items]),
            "rubric_pass_rate": round(
                (sum(1 for x in items if x["rubric_passed"]) / len(items)) if items else 0.0, 4
            ),
        }

    med_a = arms_summary["A"]
    med_b = arms_summary["B"]
    cost_a = med_a["cost_usd"]["median"]
    cost_b = med_b["cost_usd"]["median"]
    cost_delta_pct = round(((cost_a - cost_b) / cost_a * 100.0) if cost_a > 0 else 0.0, 2)
    tok_a = med_a["prompt_tokens"]["median"]
    tok_b = med_b["prompt_tokens"]["median"]
    tok_delta_pct = round(((tok_a - tok_b) / tok_a * 100.0) if tok_a > 0 else 0.0, 2)
    cache_drop_pp = round(
        (med_a["cache_read_ratio"]["median"] - med_b["cache_read_ratio"]["median"]) * 100.0, 2
    )

    falsifiers: list[str] = []
    if med_b["rubric_pass_rate"] < med_a["rubric_pass_rate"]:
        falsifiers.append("rubric_pass_rate_dropped")
    if track == "isolation":
        if cost_delta_pct < 10.0:
            falsifiers.append(f"net_cost_reduction_below_10pct ({cost_delta_pct:.1f}%)")
        first_two_b = [int(x["delegate_task_calls"]) for x in by_arm["B"][:2]]
        if len(first_two_b) >= 2 and sum(first_two_b) == 0:
            falsifiers.append("early_stop_zero_delegations_in_first_2_treatment_runs")
    else:
        if tok_delta_pct < 10.0 and cost_delta_pct < 10.0:
            falsifiers.append(
                f"savings_below_10pct (tok={tok_delta_pct:.1f}%, cost={cost_delta_pct:.1f}%)"
            )
        if cache_drop_pp > 5.0:
            falsifiers.append(f"prefix_cache_drop_exceeded_5pp ({cache_drop_pp:.2f}pp)")
        if med_b["recall_pagein_rate"]["median"] >= 0.5:
            falsifiers.append("recall_pagein_rate_gte_50pct")

    return {
        "track": track,
        "arms": arms_summary,
        "cost_reduction_pct": cost_delta_pct,
        "prompt_token_reduction_pct": tok_delta_pct,
        "cache_read_drop_pp": cache_drop_pp,
        "falsifiers_triggered": falsifiers,
        "verdict": "FAIL_FALSIFIED" if falsifiers else "PASS_HYPOTHESES",
    }


def _run_live_hermes(
    task: TaskSpec,
    arm_ctx: Mapping[str, Any],
    *,
    track: str,
    arm: str,
) -> tuple[int, int]:
    """Execute one live Hermes run inside its own hermetic daemon + forward proxy."""
    hermes_bin = _find_hermes_bin()
    if not hermes_bin:
        raise RuntimeError("hermes CLI not found on PATH or ~/.local/bin/hermes for --live mode")
    key_env = "TOOLRECALL_AB_KEY_A" if arm == "A" else "TOOLRECALL_AB_KEY_B"
    api_key = os.environ.get(key_env)
    if not api_key:
        raise RuntimeError(f"Missing required separate arm key env var: {key_env}")

    if track == "spill" and arm == "B" and not arm_ctx.get("plugin_staged"):
        raise RuntimeError(
            "Track B Arm B requires plugins/hermes-toolrecall-spill (checkout/merge "
            "feat/spill-output-blobs before running live Track B)"
        )

    assert_hermetic_isolation(arm_ctx["env"], int(arm_ctx["proxy_port"]))
    resolved_model = str(arm_ctx.get("model") or DEFAULT_LIVE_MODEL)

    with HermeticToolRecallStack(arm_ctx) as stack:
        if track == "spill" and arm == "B" and stack.ping_info.get("spill_enabled") is not True:
            raise RuntimeError(
                "Track B Arm B hermetic daemon reported spill_enabled != True; "
                "merge/checkout feat/spill-output-blobs before running live Track B"
            )

        env = dict(os.environ)
        env.pop("TOOLRECALL_UDS_PATH", None)
        env.update(arm_ctx["env"])
        env["OPENROUTER_API_KEY"] = api_key
        try:
            subprocess.run(
                [
                    hermes_bin,
                    "chat",
                    "-q",
                    task.prompt,
                    "--oneshot",
                    "--yolo",
                    "--max-turns",
                    "40",
                    "-m",
                    resolved_model,
                ],
                cwd=str(task.workspace_dir),
                env=env,
                check=False,
                timeout=300,
            )
        except subprocess.TimeoutExpired:
            pass

    return read_spill_db_metrics(Path(arm_ctx["cache_db"]))


def _render_markdown_summary(
    *,
    dry_run: bool,
    summaries: Sequence[Mapping[str, Any]],
    total_cost_usd: float,
    halted_reason: str | None,
) -> str:
    lines: list[str] = []
    if dry_run:
        lines.append("> **DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS**")
        lines.append("")
    lines.append("# A/B Experiment Summary: Isolation & Write-Time Spill")
    lines.append("")
    lines.append(f"- **Timestamp (UTC):** {dt.datetime.now(dt.timezone.utc).isoformat()}")
    lines.append(f"- **Mode:** `{'dry-run' if dry_run else 'live'}`")
    lines.append(f"- **Cumulative cost:** `${total_cost_usd:.4f}`")
    if halted_reason:
        lines.append(f"- **Stopped early:** `{halted_reason}`")
    lines.append("")

    for s in summaries:
        a = s["arms"]["A"]
        b = s["arms"]["B"]
        lines.append(f"## Track `{s['track']}` — Verdict: `{s['verdict']}`")
        lines.append("")
        lines.append("| Metric | Arm A (median / IQR) | Arm B (median / IQR) |")
        lines.append("|---|---:|---:|")
        lines.append(
            f"| Cost (USD) | ${a['cost_usd']['median']:.4f} / {a['cost_usd']['iqr']:.4f} | "
            f"${b['cost_usd']['median']:.4f} / {b['cost_usd']['iqr']:.4f} |"
        )
        lines.append(
            f"| Prompt tokens | {a['prompt_tokens']['median']:,.0f} / {a['prompt_tokens']['iqr']:,.0f} | "
            f"{b['prompt_tokens']['median']:,.0f} / {b['prompt_tokens']['iqr']:,.0f} |"
        )
        lines.append(
            f"| Cache-read ratio | {a['cache_read_ratio']['median']:.3f} / {a['cache_read_ratio']['iqr']:.3f} | "
            f"{b['cache_read_ratio']['median']:.3f} / {b['cache_read_ratio']['iqr']:.3f} |"
        )
        lines.append(
            f"| Rubric pass rate | {a['rubric_pass_rate']:.2%} | {b['rubric_pass_rate']:.2%} |"
        )
        lines.append(
            f"| Cost delta / Token delta | — | {s['cost_reduction_pct']:.1f}% / {s['prompt_token_reduction_pct']:.1f}% |"
        )
        lines.append("")
        if s["falsifiers_triggered"]:
            lines.append(f"- **Falsifiers:** {', '.join(s['falsifiers_triggered'])}")
            lines.append("")

    return "\n".join(lines)


def run_experiment(
    *,
    track: str = "both",
    runs: int = 2,
    dry_run: bool = True,
    confirm_spend: bool = False,
    max_spend_usd: float = MAX_ALLOWED_SPEND_USD,
    out_dir: Path | str = "/tmp/tr-ab-dryrun",
    model: str | None = None,
) -> dict[str, Any]:
    """Run interleaved A/B tracks and write JSONL + Markdown summaries."""
    if not dry_run:
        if not confirm_spend:
            raise ValueError("Refusing --live run without explicit --confirm-spend flag")
        if max_spend_usd > MAX_ALLOWED_SPEND_USD:
            raise ValueError(
                f"Refusing --live run with --max-spend-usd={max_spend_usd} > {MAX_ALLOWED_SPEND_USD}"
            )
        if not _find_hermes_bin():
            raise RuntimeError(
                "hermes CLI not found on PATH or ~/.local/bin/hermes for --live mode"
            )
        if not (os.environ.get("TOOLRECALL_AB_KEY_A") and os.environ.get("TOOLRECALL_AB_KEY_B")):
            raise RuntimeError(
                "TOOLRECALL_AB_KEY_A and TOOLRECALL_AB_KEY_B are required for --live"
            )

    tracks = ("isolation", "spill") if track == "both" else (track,)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    work_root = out_path / "runs"

    records: list[dict[str, Any]] = []
    cumulative_cost = 0.0
    halted_reason: str | None = None

    for tr in tracks:
        if halted_reason:
            break
        for run_idx in range(runs):
            if halted_reason:
                break
            pair_order = ("A", "B") if run_idx % 2 == 0 else ("B", "A")
            task_id = TASK_IDS[run_idx % len(TASK_IDS)]
            for arm in pair_order:
                if should_halt_for_spend(cumulative_cost, max_spend_usd):
                    halted_reason = (
                        f"spend_cap_reached (${cumulative_cost:.4f} >= ${max_spend_usd:.2f})"
                    )
                    break

                run_dir = work_root / tr / f"run_{run_idx:02d}_arm_{arm}"
                if run_dir.exists():
                    shutil.rmtree(run_dir)
                run_dir.mkdir(parents=True, exist_ok=True)

                t0 = time.monotonic()
                task = build_task_workspace(task_id, run_dir / "workspace")

                if dry_run:
                    arm_ctx = prepare_arm_env(tr, arm, run_dir, model=model)
                    _apply_dry_run_solution(task_id, task.workspace_dir)
                    spilled_count, pagein_count = _write_synthetic_telemetry(
                        arm_ctx, track=tr, arm=arm, run_idx=run_idx
                    )
                else:
                    with tempfile.TemporaryDirectory(prefix="tr_ab_") as sock_dir:
                        sock_path = Path(sock_dir) / "tr.sock"
                        arm_ctx = prepare_arm_env(
                            tr,
                            arm,
                            run_dir,
                            proxy_port=pick_free_port(),
                            socket_path=sock_path,
                            model=model,
                        )
                        spilled_count, pagein_count = _run_live_hermes(
                            task, arm_ctx, track=tr, arm=arm
                        )

                wall_s = round(time.monotonic() - t0, 4)
                grade = grade_task(task_id, task.workspace_dir)
                usage = parse_proxy_usage_csv(Path(arm_ctx["proxy_usage_csv"]))
                db_m = read_state_db_metrics(Path(arm_ctx["state_db"]))

                cumulative_cost += float(usage["cost_usd"])
                pagein_rate = (pagein_count / spilled_count) if spilled_count > 0 else 0.0
                records.append(
                    {
                        "dry_run": dry_run,
                        "track": tr,
                        "run_index": run_idx,
                        "arm": arm,
                        "task_id": task_id,
                        "cost_usd": usage["cost_usd"],
                        "prompt_tokens": usage["prompt_tokens"],
                        "cache_read_ratio": usage["cache_read_ratio"],
                        "turns": db_m["turns"],
                        "compactions": db_m["compactions"],
                        "delegate_task_calls": db_m["delegate_task_calls"],
                        "spilled_count": spilled_count,
                        "recall_pagein_rate": round(pagein_rate, 4),
                        "wall_s": wall_s,
                        "rubric_passed": bool(grade["passed"]),
                        "rubric_score": float(grade["score"]),
                        "rubric_details": grade["details"],
                    }
                )

    summaries = [summarize_runs(records, tr) for tr in tracks]
    jsonl_path = out_path / "results.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")

    md_text = _render_markdown_summary(
        dry_run=dry_run,
        summaries=summaries,
        total_cost_usd=cumulative_cost,
        halted_reason=halted_reason,
    )
    md_path = out_path / "summary.md"
    md_path.write_text(md_text, encoding="utf-8")

    return {
        "dry_run": dry_run,
        "records": records,
        "summaries": summaries,
        "total_cost_usd": round(cumulative_cost, 6),
        "halted_reason": halted_reason,
        "jsonl_path": str(jsonl_path),
        "summary_path": str(md_path),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run pre-registered A/B measurement for Exploration Isolation & Write-Time Spill."
    )
    parser.add_argument(
        "--track",
        choices=("isolation", "spill", "both"),
        default="both",
        help="Which experiment track to run (default: both)",
    )
    parser.add_argument("--runs", type=int, default=2, help="Paired runs per track (default: 2)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Execute full harness with synthetic telemetry (zero API spend; default)",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Execute live billed Hermes runs (requires --confirm-spend)",
    )
    parser.add_argument(
        "--confirm-spend",
        action="store_true",
        help="Explicit acknowledgement required before --live can spend provider credits",
    )
    parser.add_argument(
        "--max-spend-usd",
        type=float,
        default=MAX_ALLOWED_SPEND_USD,
        help="Hard spend cap in USD for --live (must be <= 5.0)",
    )
    parser.add_argument(
        "--out-dir",
        default="/tmp/tr-ab-dryrun",
        help="Output directory for isolated run dirs, results.jsonl, and summary.md",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_LIVE_MODEL,
        help=f"Model name written into isolated Hermes config.yaml (default: {DEFAULT_LIVE_MODEL})",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    is_dry = not args.live
    try:
        res = run_experiment(
            track=args.track,
            runs=max(1, args.runs),
            dry_run=is_dry,
            confirm_spend=args.confirm_spend,
            max_spend_usd=args.max_spend_usd,
            out_dir=args.out_dir,
            model=args.model,
        )
    except (ValueError, RuntimeError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    if res["dry_run"]:
        print("DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS")
    for s in res["summaries"]:
        print(
            f"[{s['track']}] verdict={s['verdict']} cost_delta={s['cost_reduction_pct']:.1f}% "
            f"tok_delta={s['prompt_token_reduction_pct']:.1f}% "
            f"cache_drop={s['cache_read_drop_pp']:.2f}pp"
        )
    print(f"Wrote {res['jsonl_path']} and {res['summary_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
