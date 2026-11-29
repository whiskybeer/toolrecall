#!/usr/bin/env python3
"""Multi-agent 4-arm SWE-bench Lite sprint benchmark (Hermes, Antigravity, Claude Code CLI).

Evaluates 4 session structures across N (default 5) real Django SWE-bench Lite issues:
  1. ``continuous_baseline`` : 1 continuous session across all N issues (unmodified agent)
  2. ``separate_5_sessions`` : N fresh sessions (1 issue per session — manual /clear reference)
  3. ``continuous_compact``  : 1 continuous session + native Recall Compaction (zero MCP tax)
  4. ``continuous_isolation``: 1 continuous session + Recall Compaction + subagent-per-issue rule

Modes:
  --dry-run (default): $0 LLM spend. Clones real checkouts, stages real agent configs/hooks,
      applies gold patches, runs official `grade_dj.py` hidden tests, and writes synthetic
      telemetry bannered as DRY RUN.
  --live: Requires explicit --confirm-spend and --max-spend-usd <= 15.0.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import logging
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench import ab_antigravity_swebench as agy_ab  # noqa: E402
from bench import ab_commit0_crossover as c0  # noqa: E402
from bench import ab_factorial_all as fac  # noqa: E402
from bench import ab_isolation_spill as base_ab  # noqa: E402
from toolrecall.adapters import antigravity_hooks, claude_code  # noqa: E402

AGENTS: tuple[str, ...] = ("hermes", "antigravity", "claude")
SPRINT_ARMS: tuple[str, ...] = (
    "continuous_baseline",
    "separate_5_sessions",
    "continuous_compact",
    "continuous_isolation",
)
MAX_SPRINT_SPEND_USD = 15.0
DEFAULT_CLAUDE_MODEL = "sonnet"
DEFAULT_ISSUE_TIMEOUT = 480
_HERMES_STRIP_PREFIXES: tuple[str, ...] = (
    "TELEGRAM_",
    "DISCORD_",
    "SLACK_",
    "WHATSAPP_",
    "SIGNAL_",
    "MATRIX_",
    "DINGTALK_",
    "FEISHU_",
    "WECOM_",
    "BLUEBUBBLES_",
    "HOMEASSISTANT_",
    "EMAIL_",
    "HERMES_",
    "TOOLRECALL_",
    "CLAUDE",
)


def _sanitize_hermes_env(
    base_env: Mapping[str, str],
    arm_env: Mapping[str, str],
    api_key: str,
) -> dict[str, str]:
    """Build an isolated Hermes subprocess env stripped of platform tokens and host Hermes/Claude vars."""
    env = {k: v for k, v in base_env.items() if not k.upper().startswith(_HERMES_STRIP_PREFIXES)}
    env.update(arm_env)
    env["OPENROUTER_API_KEY"] = api_key
    return env


def _find_claude_bin() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "claude"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def delegation_prompt_for(agent: str) -> str:
    """Return the native subagent-isolation instruction for ``agent``."""
    tool_name = {
        "hermes": "delegate_task",
        "antigravity": "invoke_subagent",
        "claude": "Agent",
    }.get(agent, "delegate_task")
    return (
        f"Context hygiene for multi-issue sprint: before running multi-step exploration or large test "
        f"suites directly in this parent session, spawn `{tool_name}` for each ticket's codebase "
        f"investigation/triage and have it return a <=400-word summary (root cause, exact file:line, "
        f"test result) before applying focused edits in the parent."
    )


def parse_claude_json_output(stdout_text: str) -> dict[str, Any]:
    """Parse `claude -p --output-format json` stdout into normalized token & cost fields."""
    parsed: dict[str, Any] = {}
    raw = (stdout_text or "").strip()
    if raw:
        for candidate in (raw, *reversed(raw.splitlines())):
            candidate = candidate.strip()
            if not candidate.startswith("{"):
                continue
            try:
                obj = json.loads(candidate)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except ValueError:
                continue

    raw_usage = parsed.get("usage")
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    inp = int(usage.get("input_tokens") or 0)
    cw = int(usage.get("cache_creation_input_tokens") or 0)
    cr = int(usage.get("cache_read_input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    total_prompt = inp + cw + cr
    fresh_inp = inp + cw
    weighted = round(inp + 1.25 * cw + 0.1 * cr + 5.0 * out, 2)
    return {
        "session_id": str(parsed.get("session_id") or ""),
        "turns": int(parsed.get("num_turns") or parsed.get("turns") or 0),
        "input_tokens": total_prompt,
        "fresh_input_tokens": fresh_inp,
        "cache_read_tokens": cr,
        "cache_creation_tokens": cw,
        "output_tokens": out,
        "weighted_tokens": weighted,
        "cost_usd": round(float(parsed.get("total_cost_usd") or parsed.get("cost_usd") or 0.0), 6),
    }


def _snapshot_out_files(out_root: Path, seen: set[str]) -> None:
    """Record existing compacted/outlined files under ``out_root`` before cleanup."""
    if not out_root.is_dir():
        return
    for p in out_root.rglob("*"):
        if p.is_file():
            seen.add(str(p))


def _run_logged_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout: int,
    logs_dir: Path,
    idx: int,
    task_id: str,
) -> tuple[str, str, bool]:
    """Run an agent command, handle TimeoutExpired cleanly, and archive stdout/stderr logs."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    stdout_txt = ""
    stderr_txt = ""
    timed_out = False
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd),
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        stdout_txt = proc.stdout or ""
        stderr_txt = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout_txt = (
            exc.stdout.decode("utf-8", "replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr_txt = (
            exc.stderr.decode("utf-8", "replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
    (logs_dir / f"issue_{idx}_{task_id}.stdout.txt").write_text(stdout_txt, encoding="utf-8")
    (logs_dir / f"issue_{idx}_{task_id}.stderr.txt").write_text(stderr_txt, encoding="utf-8")
    return stdout_txt, stderr_txt, timed_out


def _read_claude_session_jsonl_metrics(
    sprint_root: Path,
    session_ids: Sequence[str],
    *,
    projects_root: Path | None = None,
) -> dict[str, int]:
    """Read deduplicated token, subagent, and compaction metrics from Claude session JSONLs."""
    root = projects_root if projects_root is not None else (Path.home() / ".claude" / "projects")
    unique_sids = list(dict.fromkeys(str(s) for s in session_ids if s))
    if not unique_sids or not root.is_dir():
        return {
            "subagent_calls": 0,
            "compactions": 0,
            "jsonl_prompt_tokens": 0,
            "jsonl_fresh_input_tokens": 0,
            "jsonl_cache_read_tokens": 0,
            "jsonl_output_tokens": 0,
        }

    escaped_dir = root / re.sub(r"[^A-Za-z0-9]", "-", str(sprint_root))
    jsonl_files: list[Path] = []
    seen_files: set[Path] = set()
    for sid in unique_sids:
        candidates: list[Path] = []
        primary = escaped_dir / f"{sid}.jsonl"
        if primary.is_file():
            candidates.append(primary)
        else:
            candidates.extend(root.glob(f"*/{sid}.jsonl"))
        for f in candidates:
            if f not in seen_files:
                seen_files.add(f)
                jsonl_files.append(f)
            sub_dir = f.parent / sid / "subagents"
            if sub_dir.is_dir():
                for sf in sorted(sub_dir.glob("*.jsonl")):
                    if sf not in seen_files:
                        seen_files.add(sf)
                        jsonl_files.append(sf)

    seen_tool_ids: set[str] = set()
    usage_by_req: dict[str, dict[str, Any]] = {}
    subagent_calls = 0
    compactions = 0

    for f_path in jsonl_files:
        try:
            lines = f_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for ln_idx, ln in enumerate(lines):
            ln = ln.strip()
            if not ln:
                continue
            try:
                row = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("type") == "compact_boundary" or row.get("subtype") == "compact_boundary":
                compactions += 1
            if row.get("type") == "assistant" and isinstance(row.get("message"), dict):
                msg = row["message"]
                for blk in msg.get("content") or []:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use":
                        tid = str(blk.get("id") or "")
                        if tid and tid in seen_tool_ids:
                            continue
                        if tid:
                            seen_tool_ids.add(tid)
                        if blk.get("name") in ("Agent", "Task"):
                            subagent_calls += 1
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    req_id = str(row.get("requestId") or "")
                    msg_id = str(msg.get("id") or "")
                    ukey = f"{req_id}:{msg_id}" if (req_id or msg_id) else f"{f_path}:{ln_idx}"
                    prev = usage_by_req.get(ukey)
                    if prev is None or int(usage.get("output_tokens") or 0) >= int(
                        prev.get("output_tokens") or 0
                    ):
                        usage_by_req[ukey] = usage

    fresh_tot = 0
    cr_tot = 0
    out_tot = 0
    for u in usage_by_req.values():
        fresh_tot += int(u.get("input_tokens") or 0) + int(
            u.get("cache_creation_input_tokens") or 0
        )
        cr_tot += int(u.get("cache_read_input_tokens") or 0)
        out_tot += int(u.get("output_tokens") or 0)

    return {
        "subagent_calls": subagent_calls,
        "compactions": compactions,
        "jsonl_prompt_tokens": fresh_tot + cr_tot,
        "jsonl_fresh_input_tokens": fresh_tot,
        "jsonl_cache_read_tokens": cr_tot,
        "jsonl_output_tokens": out_tot,
    }


def _count_files_and_bytes(root: Path) -> tuple[int, int]:
    if not root.is_dir():
        return 0, 0
    count = 0
    total_bytes = 0
    for p in root.rglob("*"):
        if p.is_file():
            count += 1
            total_bytes += p.stat().st_size
    return count, total_bytes


def prepare_sprint_workspaces(
    arm_dir: Path | str,
    instances: Sequence[str],
    *,
    swe_dir: Path | str = fac.DEFAULT_SWEBENCH_DIR,
) -> tuple[Path, list[base_ab.TaskSpec]]:
    """Clone all ``instances`` at their base commits under ``arm_dir/repos``."""
    repos_root = Path(arm_dir) / "repos"
    repos_root.mkdir(parents=True, exist_ok=True)
    specs: list[base_ab.TaskSpec] = []
    for iid in instances:
        task = fac.build_swebench_workspace(iid, repos_root, swe_dir=swe_dir)
        explicit_prompt = (
            f"Work strictly inside repository directory `{task.workspace_dir}`.\n\n{task.prompt}"
        )
        specs.append(
            base_ab.TaskSpec(
                task_id=task.task_id,
                workspace_dir=task.workspace_dir,
                prompt=explicit_prompt,
            )
        )
    return repos_root, specs


_DEFAULT_WS_THRESHOLDS: Mapping[str, tuple[int, int, int]] = {
    "hermes": (60_000, 20_000, 25_000),
    "claude": (30_000, 10_000, 15_000),
}


def _working_set_config(
    agent: str,
    ws_evict_dir: Path,
    *,
    trigger_tokens: int | None = None,
    target_tokens: int | None = None,
    min_batch_tokens: int | None = None,
) -> dict[str, Any]:
    """Build ``working_set.json`` config using agent-calibrated defaults and optional overrides."""
    def_trig, def_tgt, def_batch = _DEFAULT_WS_THRESHOLDS[agent]
    cfg: dict[str, Any] = {
        "enabled": True,
        "trigger_tokens": int(trigger_tokens) if trigger_tokens is not None else def_trig,
        "target_tokens": int(target_tokens) if target_tokens is not None else def_tgt,
        "min_batch_tokens": int(min_batch_tokens) if min_batch_tokens is not None else def_batch,
        "cache_ratio": 0.10,
        "protect_last": 6,
        "expected_turns": 20,
        "evict_ephemeral": True,
        "evict_superseded_files": True,
        "evict_tool_inputs": True,
        "min_ephemeral_chars": 384,
        "min_tool_input_chars": 384,
        "evict_dir": str(ws_evict_dir),
    }
    if agent == "claude":
        cfg["pin_anthropic_breakpoint"] = True
    return cfg


def prepare_sprint_arm_env(
    agent: str,
    arm: str,
    arm_dir: Path | str,
    sprint_root: Path | str,
    issue_dirs: Sequence[Path],
    *,
    proxy_port: int | None = None,
    socket_path: Path | str | None = None,
    model: str | None = None,
    hermes_spill_max_bytes: int = 4096,
    hermes_dedup: bool = False,
    hermes_working_set: bool = False,
    claude_working_set: bool = False,
    ws_trigger_tokens: int | None = None,
    ws_target_tokens: int | None = None,
    ws_min_batch_tokens: int | None = None,
) -> dict[str, Any]:
    """Create isolated per-arm configs, hook files, and env vars for ``agent`` & ``arm``."""
    if agent not in AGENTS:
        raise ValueError(f"Unknown agent: {agent!r}")
    if arm not in SPRINT_ARMS:
        raise ValueError(f"Unknown sprint arm: {arm!r}")

    base = Path(arm_dir)
    compact_on = arm in ("continuous_compact", "continuous_isolation")
    isolation_on = arm == "continuous_isolation"
    continuous = arm != "separate_5_sessions"

    if agent == "hermes":
        port = proxy_port if proxy_port is not None else base_ab.pick_free_port()
        sock_path = (
            Path(socket_path)
            if socket_path is not None
            else Path(tempfile.gettempdir()) / f"tr_spr_h_{os.getpid()}_{arm}.sock"
        )
        agent_home = base / "hermes_home"
        tr_home = base / "tr_home"
        tr_data = tr_home / ".toolrecall"
        tr_cfg_dir = base / "toolrecall_cfg"
        compact_out = tr_data / "compact_out"
        for d in (agent_home, tr_home, tr_data, tr_cfg_dir, compact_out):
            d.mkdir(parents=True, exist_ok=True)

        agents_text = (
            base_ab.BASELINE_AGENTS_MD + "\n" + delegation_prompt_for("hermes")
            if isolation_on
            else base_ab.BASELINE_AGENTS_MD
        )
        base_ab._write_text(agent_home / "AGENTS.md", agents_text)
        if isolation_on:
            base_ab._write_text(agent_home / "SOUL.md", delegation_prompt_for("hermes") + "\n")

        resolved_model = (
            model or os.environ.get("TOOLRECALL_AB_MODEL") or base_ab.DEFAULT_LIVE_MODEL
        )
        proxy_base_url = f"http://127.0.0.1:{port}/v1"
        ws_on = bool(hermes_working_set and compact_on)
        engine_name = "hermes-working-set" if ws_on else "compressor"
        enabled_plugins: list[str] = []
        if compact_on:
            enabled_plugins.append("toolrecall-spill")
        if ws_on:
            enabled_plugins.append("hermes-working-set")

        hermes_cfg_path = agent_home / "config.yaml"
        # Deliberately omit mcp_servers.toolrecall -> zero MCP schema tax;
        # full outputs are written to compact_out for native read_file slicing.
        cfg_lines = [
            "model:",
            f"  default: {json.dumps(resolved_model)}",
            '  provider: "openrouter"',
            f"  base_url: {json.dumps(proxy_base_url)}",
            "fallback_providers: []",
            "toolsets:",
            "  - hermes-cli",
            "agent:",
            "  max_turns: 50",
            "context:",
            f"  engine: {json.dumps(engine_name)}",
            "plugins:",
            "  enabled:" if enabled_plugins else "  enabled: []",
        ]
        for p_name in enabled_plugins:
            cfg_lines.append(f"    - {json.dumps(p_name)}")
        cfg_lines.extend(["  disabled: []", ""])
        base_ab._write_text(hermes_cfg_path, "\n".join(cfg_lines))

        spill_plugin_staged = False
        plugin_src = REPO_ROOT / "plugins" / "hermes-toolrecall-spill"
        if compact_on and plugin_src.is_dir():
            shutil.copytree(
                plugin_src, agent_home / "plugins" / "toolrecall-spill", dirs_exist_ok=True
            )
            spill_plugin_staged = True

        ws_plugin_staged = False
        ws_plugin_src = REPO_ROOT / "plugins" / "hermes-working-set"
        if ws_on and ws_plugin_src.is_dir():
            shutil.copytree(
                ws_plugin_src, agent_home / "plugins" / "hermes-working-set", dirs_exist_ok=True
            )
            ws_plugin_staged = True

        ws_cfg_path = tr_data / "working_set.json"
        ws_decisions_path = tr_data / "working_set_decisions.jsonl"
        ws_state_path = tr_data / "working_set_state.json"
        ws_evict_dir = tr_data / "ws_evicted"
        if ws_on:
            ws_cfg = _working_set_config(
                "hermes",
                ws_evict_dir,
                trigger_tokens=ws_trigger_tokens,
                target_tokens=ws_target_tokens,
                min_batch_tokens=ws_min_batch_tokens,
            )
        else:
            ws_cfg = {"enabled": False}
        base_ab._write_text(ws_cfg_path, json.dumps(ws_cfg, indent=2) + "\n")

        cache_db = tr_data / "cache.db"
        knowledge_db = tr_data / "knowledge.db"
        proxy_csv = tr_data / "proxy_usage.csv"
        log_file = tr_data / "toolrecall.log"
        state_db = agent_home / "state.db"
        toml_path = tr_cfg_dir / "toolrecall.toml"
        dedup_enabled = bool(hermes_dedup and compact_on)
        spill_bytes = max(512, int(hermes_spill_max_bytes))
        base_ab._write_text(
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
                    f"dedup = {'true' if dedup_enabled else 'false'}",
                    'canonicalize_default = "hermes"'
                    if dedup_enabled
                    else 'canonicalize_default = ""',
                    f"stabilize_prefix = {'true' if dedup_enabled else 'false'}",
                    "",
                    "[update]",
                    "enabled = false",
                    "",
                    "[spill]",
                    f"enabled = {'true' if compact_on else 'false'}",
                    f"compact = {'true' if compact_on else 'false'}",
                    f"max_bytes = {spill_bytes}",
                    "ttl = 86400",
                    f"file_dir = {json.dumps(str(compact_out))}",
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
            "TOOLRECALL_SPILL_ENABLED": "true" if compact_on else "false",
            "TOOLRECALL_SPILL_COMPACT": "true" if compact_on else "false",
            "TOOLRECALL_SPILL_MAX_BYTES": str(spill_bytes),
            "TOOLRECALL_SPILL_MIN_BYTES": str(spill_bytes),
            "TOOLRECALL_SPILL_FILE_DIR": str(compact_out),
            "TOOLRECALL_WORKING_SET_CONFIG": str(ws_cfg_path),
            "TOOLRECALL_WORKING_SET_DECISIONS": str(ws_decisions_path),
            "TOOLRECALL_WORKING_SET_STATE": str(ws_state_path),
            "TOOLRECALL_NO_AUTOSTART": "1",
            "TOOLRECALL_UPDATE_CHECK": "0",
            "TOOLRECALL_HERMETIC": "1",
            "TOOLRECALL_SHIM_DISABLE": "1",
        }
        daemon_env = {
            **env,
            "HOME": str(tr_home),
            "PYTHONPATH": str(REPO_ROOT),
            "TOOLRECALL_FORWARD_DEDUP": "true" if dedup_enabled else "false",
            "TOOLRECALL_DEDUP_PROTECT_LAST": "0",
            "TOOLRECALL_DEDUP_MIN_CHARS": "800",
            "TOOLRECALL_DEDUP_NORMALIZE": "1" if dedup_enabled else "0",
            "TOOLRECALL_STABILIZE_PREFIX": "true" if dedup_enabled else "false",
            "TOOLRECALL_CANONICALIZE_DEFAULT": "hermes" if dedup_enabled else "",
        }
        base_ab.assert_hermetic_isolation(env, port)
        base_ab.assert_hermetic_isolation(daemon_env, port)
        return {
            "agent": agent,
            "arm": arm,
            "arm_dir": base,
            "continuous": continuous,
            "compact_on": compact_on,
            "isolation_on": isolation_on,
            "ws_on": ws_on,
            "agent_home": agent_home,
            "tr_home": tr_home,
            "tr_data": tr_data,
            "compact_out": compact_out,
            "hermes_config": hermes_cfg_path,
            "toolrecall_config": toml_path,
            "proxy_usage_csv": proxy_csv,
            "cache_db": cache_db,
            "knowledge_db": knowledge_db,
            "socket_path": sock_path,
            "proxy_port": port,
            "state_db": state_db,
            "model": resolved_model,
            "spill_plugin_staged": spill_plugin_staged,
            "ws_plugin_staged": ws_plugin_staged,
            "ws_cfg_path": ws_cfg_path,
            "ws_decisions_path": ws_decisions_path,
            "ws_state_path": ws_state_path,
            "env": env,
            "daemon_env": daemon_env,
        }

    if agent == "antigravity":
        agy_state = base / "agy_state"
        tr_data = base / "tr_data"
        agy_state.mkdir(parents=True, exist_ok=True)
        tr_data.mkdir(parents=True, exist_ok=True)
        sock_path = Path(tempfile.gettempdir()) / f"tr_spr_a_{os.getpid()}_{arm}.sock"

        hook_cmd = (
            f"PYTHONPATH={shlex.quote(str(REPO_ROOT))} "
            f"{shlex.quote(sys.executable)} -m toolrecall hook antigravity"
        )
        hooks_files: list[Path] = []
        if compact_on:
            cfg = antigravity_hooks.hooks_config(command=hook_cmd)
            cfg.get("toolrecall", {}).pop("SessionStart", None)
            cfg_text = json.dumps(cfg, indent=2) + "\n"
            for target_dir in (Path(sprint_root), *(Path(p) for p in issue_dirs)):
                hf = target_dir / ".agents" / "hooks.json"
                hf.parent.mkdir(parents=True, exist_ok=True)
                hf.write_text(cfg_text, encoding="utf-8")
                hooks_files.append(hf)

        env = {
            "PYTHONPATH": str(REPO_ROOT),
            "TOOLRECALL_AGY_HOOK_DIR": str(agy_state),
            "TOOLRECALL_AGY_COMPACT_RUNNER": hook_cmd,
            "TOOLRECALL_DATA_DIR": str(tr_data),
            "TOOLRECALL_CACHE_DB": str(tr_data / "cache.db"),
            "TOOLRECALL_KNOWLEDGE_DB": str(tr_data / "knowledge.db"),
            "TOOLRECALL_TRANSPORT": str(sock_path),
            "TOOLRECALL_NO_AUTOSTART": "1",
            "TOOLRECALL_HERMETIC": "1",
            "TOOLRECALL_AGY_COMPACT": "1" if compact_on else "0",
            "TOOLRECALL_AGY_COMPACT_FILES": "1" if compact_on else "0",
            "TOOLRECALL_AGY_WAF": "1" if compact_on else "0",
        }
        return {
            "agent": agent,
            "arm": arm,
            "arm_dir": base,
            "continuous": continuous,
            "compact_on": compact_on,
            "isolation_on": isolation_on,
            "agy_state": agy_state,
            "tr_data": tr_data,
            "hooks_files": hooks_files,
            "model": model,
            "env": env,
        }

    # Claude Code CLI
    cc_state = base / "cc_state"
    tr_data = base / "tr_data"
    cc_state.mkdir(parents=True, exist_ok=True)
    tr_data.mkdir(parents=True, exist_ok=True)
    sock_path = Path(tempfile.gettempdir()) / f"tr_spr_c_{os.getpid()}_{arm}.sock"
    settings_path = base / "claude_settings.json"
    cc_runner = (
        f"PYTHONPATH={shlex.quote(str(REPO_ROOT))} "
        f"{shlex.quote(sys.executable)} -m toolrecall.adapters.claude_code"
    )
    if compact_on:
        settings_path.write_text(
            json.dumps(claude_code.hooks_config(cc_runner), indent=2) + "\n",
            encoding="utf-8",
        )
    else:
        settings_path.write_text(json.dumps({"hooks": {}}, indent=2) + "\n", encoding="utf-8")

    ws_on = bool(claude_working_set and compact_on)
    env = {
        "PYTHONPATH": str(REPO_ROOT),
        "TOOLRECALL_CC_HOOK_DIR": str(cc_state),
        "TOOLRECALL_CC_COMPACT": "1" if compact_on else "0",
        "TOOLRECALL_CC_COMPACT_FILES": "1" if compact_on else "0",
        "TOOLRECALL_CC_COMPACT_RUNNER": cc_runner,
        "TOOLRECALL_DATA_DIR": str(tr_data),
        "TOOLRECALL_CACHE_DB": str(tr_data / "cache.db"),
        "TOOLRECALL_KNOWLEDGE_DB": str(tr_data / "knowledge.db"),
        "TOOLRECALL_TRANSPORT": str(sock_path),
        "TOOLRECALL_NO_AUTOSTART": "1",
        "TOOLRECALL_HERMETIC": "1",
    }
    extra_ctx: dict[str, Any] = {"ws_on": ws_on}
    if ws_on:
        port = proxy_port if proxy_port is not None else base_ab.pick_free_port()
        tr_home = base / "tr_home"
        tr_data = tr_home / ".toolrecall"
        tr_cfg_dir = base / "toolrecall_cfg"
        daemon_home = base / "daemon_home"
        ws_evict_dir = tr_data / "ws_evicted"
        for d in (tr_home, tr_data, tr_cfg_dir, daemon_home, ws_evict_dir):
            d.mkdir(parents=True, exist_ok=True)

        ws_cfg_path = tr_data / "working_set.json"
        ws_decisions_path = tr_data / "working_set_decisions.jsonl"
        ws_state_path = tr_data / "working_set_state.json"
        toml_path = tr_cfg_dir / "toolrecall.toml"
        proxy_csv = tr_data / "proxy_usage.csv"
        cache_db = tr_data / "cache.db"
        knowledge_db = tr_data / "knowledge.db"
        log_file = tr_data / "toolrecall.log"

        base_ab._write_text(
            toml_path,
            "\n".join(
                [
                    "[paths]",
                    f"data_dir = {json.dumps(str(tr_data))}",
                    f"cache_db = {json.dumps(str(cache_db))}",
                    f"knowledge_db = {json.dumps(str(knowledge_db))}",
                    f"agent_home = {json.dumps(str(daemon_home))}",
                    "",
                    "[forward_proxy]",
                    f"port = {port}",
                    "working_set = true",
                    "dedup = false",
                    "stabilize_prefix = false",
                    "",
                    "[update]",
                    "enabled = false",
                    "",
                    "[spill]",
                    "enabled = false",
                    "",
                ]
            ),
        )
        base_ab._write_text(
            ws_cfg_path,
            json.dumps(
                _working_set_config(
                    "claude",
                    ws_evict_dir,
                    trigger_tokens=ws_trigger_tokens,
                    target_tokens=ws_target_tokens,
                    min_batch_tokens=ws_min_batch_tokens,
                ),
                indent=2,
            )
            + "\n",
        )
        env.update(
            {
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                "TOOLRECALL_DATA_DIR": str(tr_data),
                "TOOLRECALL_CACHE_DB": str(cache_db),
                "TOOLRECALL_KNOWLEDGE_DB": str(knowledge_db),
                "TOOLRECALL_WORKING_SET_CONFIG": str(ws_cfg_path),
                "TOOLRECALL_WORKING_SET_DECISIONS": str(ws_decisions_path),
                "TOOLRECALL_WORKING_SET_STATE": str(ws_state_path),
            }
        )
        daemon_env = {
            "HOME": str(tr_home),
            "PYTHONPATH": str(REPO_ROOT),
            "HERMES_HOME": str(daemon_home),
            "AGENT_HOME": str(daemon_home),
            "TOOLRECALL_FORWARD_PORT": str(port),
            "TOOLRECALL_FORWARD_WORKING_SET": "true",
            "TOOLRECALL_FORWARD_DEDUP": "false",
            "TOOLRECALL_STABILIZE_PREFIX": "false",
            "TOOLRECALL_CONFIG": str(toml_path),
            "TOOLRECALL_DATA_DIR": str(tr_data),
            "TOOLRECALL_CACHE_DB": str(cache_db),
            "TOOLRECALL_KNOWLEDGE_DB": str(knowledge_db),
            "TOOLRECALL_TRANSPORT": str(sock_path),
            "TOOLRECALL_LOG_FILE": str(log_file),
            "TOOLRECALL_WORKING_SET_CONFIG": str(ws_cfg_path),
            "TOOLRECALL_WORKING_SET_DECISIONS": str(ws_decisions_path),
            "TOOLRECALL_WORKING_SET_STATE": str(ws_state_path),
            "TOOLRECALL_NO_AUTOSTART": "1",
            "TOOLRECALL_UPDATE_CHECK": "0",
            "TOOLRECALL_HERMETIC": "1",
        }
        base_ab.assert_hermetic_isolation(daemon_env, port)
        extra_ctx.update(
            {
                "proxy_port": port,
                "socket_path": sock_path,
                "daemon_env": daemon_env,
                "proxy_usage_csv": proxy_csv,
                "ws_cfg_path": ws_cfg_path,
                "ws_decisions_path": ws_decisions_path,
                "ws_state_path": ws_state_path,
                "toolrecall_config": toml_path,
            }
        )

    return {
        "agent": agent,
        "arm": arm,
        "arm_dir": base,
        "continuous": continuous,
        "compact_on": compact_on,
        "isolation_on": isolation_on,
        "cc_state": cc_state,
        "tr_data": tr_data,
        "claude_settings": settings_path,
        "model": model or DEFAULT_CLAUDE_MODEL,
        "env": env,
        **extra_ctx,
    }


def _issue_prompt(task: base_ab.TaskSpec, agent: str, arm: str, idx: int, total: int) -> str:
    header = f"[Sprint Issue {idx + 1}/{total}: {task.task_id}]\n"
    extra = f"\n{delegation_prompt_for(agent)}\n" if arm == "continuous_isolation" else ""
    return f"{header}{extra}\n{task.prompt}"


def _build_hermes_issue_cmd(
    hermes_bin: str,
    prompt: str,
    *,
    resolved_model: str,
    continuous: bool,
    issue_idx: int,
    max_turns: int = 50,
) -> list[str]:
    """Build Hermes CLI command: normal launch on issue 0 or separate sessions; --resume latest on follow-ups."""
    if continuous and issue_idx > 0:
        return [
            hermes_bin,
            "chat",
            "-q",
            prompt,
            "--oneshot",
            "--resume",
            "latest",
        ]
    return [
        hermes_bin,
        "chat",
        "-q",
        prompt,
        "--oneshot",
        "--yolo",
        "--max-turns",
        str(max_turns),
        "-m",
        resolved_model,
    ]


def _run_hermes_sprint_live(
    arm_ctx: Mapping[str, Any],
    tasks: Sequence[base_ab.TaskSpec],
    sprint_root: Path,
    arm: str,
    *,
    issue_timeout: int = DEFAULT_ISSUE_TIMEOUT,
) -> dict[str, Any]:
    hermes_bin = base_ab._find_hermes_bin()
    if not hermes_bin:
        raise RuntimeError("hermes CLI not found")
    api_key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("TOOLRECALL_AB_KEY_A")
    if not api_key:
        raise RuntimeError("Missing OPENROUTER_API_KEY or TOOLRECALL_AB_KEY_A for live Hermes")

    env = _sanitize_hermes_env(os.environ, arm_ctx["env"], api_key)

    # One-time isolated HERMES_HOME dependency warm-up excluded from solve wall time
    t_boot0 = time.monotonic()
    boot_proc = subprocess.run(
        [hermes_bin, "pm", "repair"],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if boot_proc.returncode != 0:
        raise RuntimeError(
            f"hermes pm repair failed (rc={boot_proc.returncode}): "
            f"{(boot_proc.stderr or boot_proc.stdout)[-600:]}"
        )
    bootstrap_s = round(time.monotonic() - t_boot0, 3)

    per_issue_wall_s: list[float] = []
    timeouts = 0
    resolved_model = str(arm_ctx.get("model") or base_ab.DEFAULT_LIVE_MODEL)
    continuous = bool(arm_ctx["continuous"])
    logs_dir = Path(arm_ctx["arm_dir"]) / "logs"

    with base_ab.HermeticToolRecallStack(arm_ctx) as stack:
        if arm_ctx["compact_on"]:
            if (
                stack.ping_info.get("spill_enabled") is not True
                or stack.ping_info.get("spill_compact") is not True
            ):
                raise RuntimeError(
                    "Hermetic Hermes daemon did not report spill_enabled + spill_compact"
                )
            if not arm_ctx.get("spill_plugin_staged"):
                raise RuntimeError("plugins/hermes-toolrecall-spill not staged")
            if arm_ctx.get("ws_on") and not arm_ctx.get("ws_plugin_staged"):
                raise RuntimeError("plugins/hermes-working-set not staged")

        try:
            for idx, task in enumerate(tasks):
                prompt = _issue_prompt(task, "hermes", arm, idx, len(tasks))
                cmd = _build_hermes_issue_cmd(
                    hermes_bin,
                    prompt,
                    resolved_model=resolved_model,
                    continuous=continuous,
                    issue_idx=idx,
                )

                print(
                    f"[hermes:{arm}] issue {idx + 1}/{len(tasks)} {task.task_id} start",
                    flush=True,
                )
                t_i0 = time.monotonic()
                _, _, timed_out = _run_logged_subprocess(
                    cmd,
                    cwd=sprint_root,
                    env=env,
                    timeout=issue_timeout,
                    logs_dir=logs_dir,
                    idx=idx,
                    task_id=task.task_id,
                )
                elapsed = round(time.monotonic() - t_i0, 3)
                if timed_out:
                    timeouts += 1
                per_issue_wall_s.append(elapsed)
                print(
                    f"[hermes:{arm}] issue {idx + 1}/{len(tasks)} {task.task_id} done in "
                    f"{elapsed:.1f}s{' TIMEOUT' if timed_out else ''}",
                    flush=True,
                )
        finally:
            try:
                subprocess.run(
                    [hermes_bin, "gateway", "stop"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except Exception as exc:
                logging.getLogger(__name__).debug("hermes gateway stop failed: %s", exc)

    usage = base_ab.parse_proxy_usage_csv(Path(arm_ctx["proxy_usage_csv"]))
    turn_series = c0.extract_hermes_turn_series(Path(arm_ctx["proxy_usage_csv"]))
    db_m = base_ab.read_state_db_metrics(Path(arm_ctx["state_db"]))
    spilled, _ = base_ab.read_spill_db_metrics(Path(arm_ctx["cache_db"]))
    prompt_tok = int(usage["prompt_tokens"])
    cache_read_tok = int(usage["cache_read_tokens"])
    out_tok = int(usage.get("output_tokens") or 0)
    fresh_tok = max(0, prompt_tok - cache_read_tok)
    weighted_tok = round(fresh_tok + 0.1 * cache_read_tok + 4.0 * out_tok, 2)
    max_pt = max((int(t["prompt_tokens"]) for t in turn_series), default=0)
    dedup_tok = sum(int(t.get("dedup_tokens") or 0) for t in turn_series)
    ws_stats = (
        fac.read_working_set_decisions(Path(arm_ctx["ws_decisions_path"]))
        if arm_ctx.get("ws_decisions_path")
        else {}
    )
    return {
        "bootstrap_s": bootstrap_s,
        "per_issue_wall_s": per_issue_wall_s,
        "solve_wall_s": round(sum(per_issue_wall_s), 3),
        "total_wall_s": round(bootstrap_s + sum(per_issue_wall_s), 3),
        "timeouts": timeouts,
        "cost_usd": float(usage["cost_usd"]),
        "prompt_tokens": prompt_tok,
        "max_prompt_tokens": max_pt,
        "cache_read_tokens": cache_read_tok,
        "fresh_input_tokens": fresh_tok,
        "output_tokens": out_tok,
        "weighted_tokens": weighted_tok,
        "cache_read_ratio": float(usage["cache_read_ratio"]),
        "turns": len(turn_series) if turn_series else int(db_m["turns"]),
        "compactions": int(db_m["compactions"]),
        "subagent_calls": int(db_m["delegate_task_calls"]),
        "compacted_count": spilled,
        "dedup_tokens": dedup_tok,
        **ws_stats,
        "_turn_series": turn_series,
    }


def _run_agy_sprint_live(
    arm_ctx: Mapping[str, Any],
    tasks: Sequence[base_ab.TaskSpec],
    sprint_root: Path,
    arm: str,
    *,
    issue_timeout: int = DEFAULT_ISSUE_TIMEOUT,
) -> dict[str, Any]:
    agy_bin = agy_ab._find_agy_bin()
    if not agy_bin:
        raise RuntimeError("agy CLI not found")

    env = dict(os.environ)
    env.update(arm_ctx["env"])
    continuous = bool(arm_ctx["continuous"])
    conv_id = ""
    seen_conv_ids: list[str] = []
    compacted_files_seen: set[str] = set()
    per_issue_wall_s: list[float] = []
    timeouts = 0
    total_inp = total_cr = total_fresh = total_out = total_turns = 0
    total_weighted = total_cost = 0.0
    logs_dir = Path(arm_ctx["arm_dir"]) / "logs"
    out_root = Path(arm_ctx["agy_state"]) / "out"
    brain_root = Path.home() / ".gemini" / "antigravity-cli" / "brain"

    for idx, task in enumerate(tasks):
        prompt = _issue_prompt(task, "antigravity", arm, idx, len(tasks))
        cmd = [
            agy_bin,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--dangerously-skip-permissions",
            "--mode",
            "accept-edits",
        ]
        if arm_ctx.get("model"):
            cmd.extend(["--model", str(arm_ctx["model"])])
        if continuous and conv_id:
            cmd.extend(["--conversation", conv_id])

        expect_new = (not continuous) or (not conv_id)
        before_dirs = (
            {p.name for p in brain_root.iterdir() if p.is_dir()}
            if (expect_new and brain_root.is_dir())
            else set()
        )

        print(f"[antigravity:{arm}] issue {idx + 1}/{len(tasks)} {task.task_id} start", flush=True)
        t_i0 = time.monotonic()
        stdout_txt, _, timed_out = _run_logged_subprocess(
            cmd,
            cwd=sprint_root,
            env=env,
            timeout=issue_timeout,
            logs_dir=logs_dir,
            idx=idx,
            task_id=task.task_id,
        )
        elapsed = round(time.monotonic() - t_i0, 3)
        if timed_out:
            timeouts += 1
        per_issue_wall_s.append(elapsed)
        print(
            f"[antigravity:{arm}] issue {idx + 1}/{len(tasks)} {task.task_id} done in "
            f"{elapsed:.1f}s{' TIMEOUT' if timed_out else ''}",
            flush=True,
        )

        _snapshot_out_files(out_root, compacted_files_seen)
        parsed = agy_ab.parse_agy_json_output(stdout_txt)
        cid = str(parsed["conversation_id"] or "")
        if not cid and expect_new and brain_root.is_dir():
            new_dirs = [
                p
                for p in brain_root.iterdir()
                if p.is_dir()
                and p.name not in before_dirs
                and (p / ".system_generated" / "logs" / "transcript.jsonl").is_file()
            ]
            if new_dirs:
                cid = max(new_dirs, key=lambda p: p.stat().st_mtime).name
        if cid and cid not in seen_conv_ids:
            seen_conv_ids.append(cid)
        if continuous and not conv_id and cid:
            conv_id = cid
        total_inp += parsed["input_tokens"]
        total_cr += parsed["cache_read_tokens"]
        total_fresh += parsed["fresh_input_tokens"]
        total_out += parsed["output_tokens"]
        total_weighted += parsed["weighted_tokens"]
        total_cost += parsed["cost_usd"]
        total_turns += parsed["turns"]

    tree = agy_ab.analyse_agy_conversation_tree(seen_conv_ids) if seen_conv_ids else None
    if tree and (tree["turns"] > 0 or tree["input_tokens"] > 0):
        final_inp = int(tree["input_tokens"])
        final_cr = int(tree["cache_read_tokens"])
        final_fresh = int(tree["fresh_input_tokens"])
        final_out = int(tree["output_tokens"])
        final_weighted = float(tree["weighted_tokens"])
        final_turns = int(tree["turns"])
        subagent_calls = int(tree["subagent_calls"])
        compactions = int(tree["compactions"])
        child_convs = int(tree["child_conversations"])
    else:
        final_inp = total_inp
        final_cr = total_cr
        final_fresh = total_fresh
        final_out = total_out
        final_weighted = round(total_weighted, 2)
        final_turns = total_turns
        subagent_calls = 0
        compactions = 0
        child_convs = 0

    comp_art = agy_ab.count_compacted_artifacts(Path(arm_ctx["agy_state"]))
    compacted_count = max(len(compacted_files_seen), int(comp_art["compacted_artifacts"]))
    ratio = (final_cr / final_inp) if final_inp > 0 else 0.0
    return {
        "bootstrap_s": 0.0,
        "per_issue_wall_s": per_issue_wall_s,
        "solve_wall_s": round(sum(per_issue_wall_s), 3),
        "total_wall_s": round(sum(per_issue_wall_s), 3),
        "timeouts": timeouts,
        "cost_usd": round(total_cost, 6),
        "prompt_tokens": final_inp,
        "cache_read_tokens": final_cr,
        "fresh_input_tokens": final_fresh,
        "output_tokens": final_out,
        "weighted_tokens": round(final_weighted, 2),
        "cache_read_ratio": round(ratio, 4),
        "turns": final_turns,
        "compactions": compactions,
        "subagent_calls": subagent_calls,
        "child_conversations": child_convs,
        "compacted_count": compacted_count,
    }


def _run_claude_sprint_live(
    arm_ctx: Mapping[str, Any],
    tasks: Sequence[base_ab.TaskSpec],
    sprint_root: Path,
    arm: str,
    *,
    per_issue_budget: float | None = None,
    issue_timeout: int = DEFAULT_ISSUE_TIMEOUT,
) -> dict[str, Any]:
    claude_bin = _find_claude_bin()
    if not claude_bin:
        raise RuntimeError("claude CLI not found")

    env = dict(os.environ)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID"):
        env.pop(k, None)
    env.update(arm_ctx["env"])

    continuous = bool(arm_ctx["continuous"])
    session_id = ""
    seen_session_ids: list[str] = []
    compacted_files_seen: set[str] = set()
    per_issue_wall_s: list[float] = []
    timeouts = 0
    total_inp = total_cr = total_fresh = total_out = total_turns = 0
    total_weighted = 0.0
    cost_by_session: dict[str, float] = {}
    logs_dir = Path(arm_ctx["arm_dir"]) / "logs"
    out_root = Path(arm_ctx["cc_state"]) / "out"

    with contextlib.ExitStack() as stack:
        if arm_ctx.get("ws_on"):
            stack.enter_context(base_ab.HermeticToolRecallStack(arm_ctx))

        for idx, task in enumerate(tasks):
            prompt = _issue_prompt(task, "claude", arm, idx, len(tasks))
            cmd = [
                claude_bin,
                "-p",
                prompt,
                "--output-format",
                "json",
                "--dangerously-skip-permissions",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--settings",
                str(arm_ctx["claude_settings"]),
                "--model",
                str(arm_ctx.get("model") or DEFAULT_CLAUDE_MODEL),
            ]
            if per_issue_budget is not None and per_issue_budget > 0:
                cmd.extend(["--max-budget-usd", f"{per_issue_budget:.2f}"])
            if arm_ctx["isolation_on"]:
                cmd.extend(["--append-system-prompt", delegation_prompt_for("claude")])
            if continuous and session_id:
                cmd.extend(["--resume", session_id])

            print(f"[claude:{arm}] issue {idx + 1}/{len(tasks)} {task.task_id} start", flush=True)
            t_i0 = time.monotonic()
            stdout_txt, _, timed_out = _run_logged_subprocess(
                cmd,
                cwd=sprint_root,
                env=env,
                timeout=issue_timeout,
                logs_dir=logs_dir,
                idx=idx,
                task_id=task.task_id,
            )
            elapsed = round(time.monotonic() - t_i0, 3)
            if timed_out:
                timeouts += 1
            per_issue_wall_s.append(elapsed)
            print(
                f"[claude:{arm}] issue {idx + 1}/{len(tasks)} {task.task_id} done in "
                f"{elapsed:.1f}s{' TIMEOUT' if timed_out else ''}",
                flush=True,
            )

            _snapshot_out_files(out_root, compacted_files_seen)
            parsed = parse_claude_json_output(stdout_txt)
            sid = str(parsed["session_id"] or "")
            if sid and sid not in seen_session_ids:
                seen_session_ids.append(sid)
            if continuous and not session_id and sid:
                session_id = sid
            total_inp += parsed["input_tokens"]
            total_cr += parsed["cache_read_tokens"]
            total_fresh += parsed["fresh_input_tokens"]
            total_out += parsed["output_tokens"]
            total_weighted += parsed["weighted_tokens"]
            cost_key = sid or f"_anon_{idx}"
            cost_by_session[cost_key] = max(
                cost_by_session.get(cost_key, 0.0), float(parsed["cost_usd"])
            )
            total_turns += parsed["turns"]

    total_cost = sum(cost_by_session.values())
    jsonl_m = _read_claude_session_jsonl_metrics(sprint_root, seen_session_ids)
    turn_series, _ = c0.extract_claude_turn_series(
        sprint_root,
        seen_session_ids,
        total_cost_usd=total_cost,
    )
    jsonl_api_est_usd = round(sum(float(t.get("raw_api_est_usd") or 0.0) for t in turn_series), 6)
    max_pt = max((int(t["prompt_tokens"]) for t in turn_series), default=0)
    comp_count, _ = _count_files_and_bytes(out_root)
    compacted_count = max(len(compacted_files_seen), comp_count)
    ratio = (total_cr / total_inp) if total_inp > 0 else 0.0
    ws_stats = (
        fac.read_working_set_decisions(Path(arm_ctx["ws_decisions_path"]))
        if arm_ctx.get("ws_decisions_path")
        else {}
    )
    return {
        "bootstrap_s": 0.0,
        "per_issue_wall_s": per_issue_wall_s,
        "solve_wall_s": round(sum(per_issue_wall_s), 3),
        "total_wall_s": round(sum(per_issue_wall_s), 3),
        "timeouts": timeouts,
        "cost_usd": round(total_cost, 6),
        "jsonl_api_est_usd": jsonl_api_est_usd,
        "prompt_tokens": total_inp,
        "max_prompt_tokens": max_pt,
        "cache_read_tokens": total_cr,
        "fresh_input_tokens": total_fresh,
        "output_tokens": total_out,
        "weighted_tokens": round(total_weighted, 2),
        "cache_read_ratio": round(ratio, 4),
        "turns": len(turn_series) if turn_series else total_turns,
        "compactions": int(jsonl_m["compactions"]),
        "subagent_calls": int(jsonl_m["subagent_calls"]),
        "compacted_count": compacted_count,
        "dedup_tokens": 0,
        "jsonl_prompt_tokens": int(jsonl_m["jsonl_prompt_tokens"]),
        "jsonl_fresh_input_tokens": int(jsonl_m["jsonl_fresh_input_tokens"]),
        "jsonl_cache_read_tokens": int(jsonl_m["jsonl_cache_read_tokens"]),
        "jsonl_output_tokens": int(jsonl_m["jsonl_output_tokens"]),
        **ws_stats,
        "_turn_series": turn_series,
    }


def _synthetic_dry_run_telemetry(agent: str, arm: str, n_issues: int) -> dict[str, Any]:
    scale = max(1, n_issues) / 5.0
    table = {
        "continuous_baseline": (
            0.28 * scale,
            4_200_000 * scale,
            3_650_000 * scale,
            550_000 * scale,
            0,
            2,
            0,
            0,
            520.0 * scale,
            1.2 if agent == "hermes" else 0.0,
        ),
        "separate_5_sessions": (
            0.14 * scale,
            1_900_000 * scale,
            1_610_000 * scale,
            290_000 * scale,
            0,
            0,
            0,
            0,
            410.0 * scale,
            1.2 if agent == "hermes" else 0.0,
        ),
        "continuous_compact": (
            0.17 * scale,
            2_450_000 * scale,
            2_140_000 * scale,
            310_000 * scale,
            22,
            1,
            0,
            int(18 * scale),
            430.0 * scale,
            1.2 if agent == "hermes" else 0.0,
        ),
        "continuous_isolation": (
            0.13 * scale,
            1_750_000 * scale,
            1_490_000 * scale,
            260_000 * scale,
            14,
            0,
            int(5 * scale),
            int(12 * scale),
            460.0 * scale,
            1.2 if agent == "hermes" else 0.0,
        ),
    }
    cost, pt, cr, fresh, comp_cnt, cmp_ev, sub_cnt, _, solve_s, boot_s = table[arm]
    if agent == "antigravity":
        cost = 0.0
    per_issue = [round(solve_s / max(1, n_issues), 3) for _ in range(n_issues)]
    return {
        "bootstrap_s": boot_s,
        "per_issue_wall_s": per_issue,
        "solve_wall_s": round(solve_s, 3),
        "total_wall_s": round(boot_s + solve_s, 3),
        "timeouts": 0,
        "cost_usd": round(cost, 6),
        "prompt_tokens": int(pt),
        "cache_read_tokens": int(cr),
        "fresh_input_tokens": int(fresh),
        "output_tokens": int(14_000 * scale),
        "weighted_tokens": round(fresh + 0.1 * cr + 4.0 * 14_000 * scale, 2),
        "cache_read_ratio": round((cr / pt) if pt > 0 else 0.0, 4),
        "turns": int(95 * scale),
        "compactions": cmp_ev,
        "subagent_calls": sub_cnt,
        "compacted_count": comp_cnt,
        "max_prompt_tokens": int(pt // max(1, int(20 * scale))),
        "dedup_tokens": int(260_000 * scale)
        if (agent == "hermes" and arm in ("continuous_compact", "continuous_isolation"))
        else 0,
    }


def _annotate_deltas(records: list[dict[str, Any]]) -> None:
    by_agent: dict[str, dict[str, dict[str, Any]]] = {}
    for rec in records:
        by_agent.setdefault(rec["agent"], {})[rec["arm"]] = rec

    for arm_map in by_agent.values():
        cont_base = arm_map.get("continuous_baseline")
        sep_base = arm_map.get("separate_5_sessions")
        for rec in arm_map.values():
            use_weighted = float(rec["cost_usd"]) == 0.0
            metric_key = "weighted_tokens" if use_weighted else "cost_usd"
            val = float(rec[metric_key])

            if cont_base and float(cont_base[metric_key]) > 0:
                bval = float(cont_base[metric_key])
                rec["delta_vs_continuous_pct"] = round((bval - val) / bval * 100.0, 2)
            else:
                rec["delta_vs_continuous_pct"] = 0.0

            if sep_base and float(sep_base[metric_key]) > 0:
                sval = float(sep_base[metric_key])
                rec["delta_vs_separate_pct"] = round((sval - val) / sval * 100.0, 2)
            else:
                rec["delta_vs_separate_pct"] = 0.0

            if cont_base and float(cont_base["prompt_tokens"]) > 0:
                rec["tok_vs_continuous_pct"] = round(
                    (cont_base["prompt_tokens"] - rec["prompt_tokens"])
                    / cont_base["prompt_tokens"]
                    * 100.0,
                    2,
                )
            else:
                rec["tok_vs_continuous_pct"] = 0.0

            if sep_base and float(sep_base["prompt_tokens"]) > 0:
                rec["tok_vs_separate_pct"] = round(
                    (sep_base["prompt_tokens"] - rec["prompt_tokens"])
                    / sep_base["prompt_tokens"]
                    * 100.0,
                    2,
                )
            else:
                rec["tok_vs_separate_pct"] = 0.0

            if sep_base and float(sep_base["total_wall_s"]) > 0:
                rec["wall_vs_separate_pct"] = round(
                    (sep_base["total_wall_s"] - rec["total_wall_s"])
                    / sep_base["total_wall_s"]
                    * 100.0,
                    2,
                )
            else:
                rec["wall_vs_separate_pct"] = 0.0


def _write_sprint_checkpoint(
    out_path: Path,
    records: list[dict[str, Any]],
    selected_agents: Sequence[str],
    selected_instances: Sequence[str],
    *,
    dry_run: bool,
    cumulative_cost: float,
    halted_reason: str | None,
    turns_by_key: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]] | None = None,
) -> tuple[Path, Path]:
    """Recompute relative deltas and flush results.jsonl, summary.md, and crossover SVGs."""
    _annotate_deltas(records)

    jsonl_path = out_path / "results.jsonl"
    content = "\n".join(json.dumps(r) for r in records)
    jsonl_path.write_text((content + "\n") if content else "", encoding="utf-8")

    md_lines: list[str] = []
    if dry_run:
        md_lines.extend(["> **DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS**", ""])
    md_lines.extend(
        [
            f"# {len(selected_instances)}-Issue SWE-bench Lite Sprint Benchmark",
            "",
            f"- **Timestamp (UTC):** {dt.datetime.now(dt.timezone.utc).isoformat()}",
            f"- **Mode:** `{'dry-run' if dry_run else 'live'}`",
            f"- **Instances:** `{', '.join(selected_instances)}`",
            f"- **Cumulative cost:** `${cumulative_cost:.4f}`",
        ]
    )
    if halted_reason:
        md_lines.append(f"- **Stopped early:** `{halted_reason}`")
    md_lines.append("")

    for ag in selected_agents:
        ag_rows = [r for r in records if r["agent"] == ag]
        if not ag_rows:
            continue
        md_lines.extend(
            [
                f"## Agent: `{ag}`",
                "",
                "| Arm | Pass | Cost / Weighted | vs Cont Base | vs 5-Sess | Prompt Tok | vs Cont | vs 5-Sess | Turns | Max PT | Native Comp | Compacted | Dedup Tok | Solve Wall (s) | Boot (s) | Subagents |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for r in ag_rows:
            cost_disp = (
                f"{r['weighted_tokens']:,.0f} wtok"
                if float(r["cost_usd"]) == 0.0
                else f"${r['cost_usd']:.4f}"
            )
            md_lines.append(
                f"| `{r['arm']}` | {r['passed_issues']}/{r['total_issues']} | {cost_disp} | "
                f"{r['delta_vs_continuous_pct']:+.1f}% | {r['delta_vs_separate_pct']:+.1f}% | "
                f"{r['prompt_tokens']:,} | {r['tok_vs_continuous_pct']:+.1f}% | "
                f"{r['tok_vs_separate_pct']:+.1f}% | {int(r.get('turns') or 0)} | "
                f"{int(r.get('max_prompt_tokens') or 0):,} | {int(r.get('compactions') or 0)} | "
                f"{r['compacted_count']} | {int(r.get('dedup_tokens') or 0):,} | "
                f"{r['solve_wall_s']:.1f}s | {r['bootstrap_s']:.1f}s | {r['subagent_calls']} |"
            )
        md_lines.append("")

        if turns_by_key:
            b_turns = turns_by_key.get((ag, "continuous_baseline"), ())
            tr_turns = turns_by_key.get((ag, "continuous_compact"), ())
            if b_turns and tr_turns:
                xover = c0.compute_crossover_summary(b_turns, tr_turns)
                svg_p = out_path / f"crossover_{ag}.svg"
                svg_p.write_text(
                    c0.render_crossover_svg(ag, b_turns, tr_turns, xover, dry_run=dry_run),
                    encoding="utf-8",
                )
                xover_turn = xover["crossover_turn"]
                md_lines.append(
                    f"- **Sustained cost crossover (`continuous_compact < continuous_baseline`):** "
                    f"{f'Turn {xover_turn}' if xover_turn else 'None observed'}"
                )
                md_lines.append(f"- **Chart:** `crossover_{ag}.svg`")
                md_lines.extend(
                    [
                        "",
                        "| Turn Bucket | Baseline Cum $ | ToolRecall Cum $ | Delta ($) | Savings % | Base Cache % | TR Cache % | TR Dedup Tok |",
                        "|---|---:|---:|---:|---:|---:|---:|---:|",
                    ]
                )
                for bk in xover["buckets"]:
                    md_lines.append(
                        f"| `{bk['bucket']}` | ${bk['baseline_cum_cost']:.4f} | "
                        f"${bk['toolrecall_cum_cost']:.4f} | ${bk['delta_usd']:+.4f} | "
                        f"{bk['savings_pct']:+.1f}% | {100.0 * bk['baseline_cache_read_ratio']:.1f}% | "
                        f"{100.0 * bk['toolrecall_cache_read_ratio']:.1f}% | {bk['toolrecall_dedup_tokens']:,} |"
                    )
                md_lines.extend(
                    [
                        "",
                        "```text",
                        c0._ascii_curve(b_turns, tr_turns),
                        "```",
                        "",
                    ]
                )

    md_path = out_path / "summary.md"
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    return jsonl_path, md_path


def run_sprint_benchmark(
    *,
    agents: Sequence[str] = AGENTS,
    arms: Sequence[str] = SPRINT_ARMS,
    issues: int = 5,
    dry_run: bool = True,
    confirm_spend: bool = False,
    max_spend_usd: float = base_ab.MAX_ALLOWED_SPEND_USD,
    out_dir: Path | str = "/tmp/tr-sprint-out",
    swe_dir: Path | str = fac.DEFAULT_SWEBENCH_DIR,
    models: Mapping[str, str] | None = None,
    issue_timeout: int = DEFAULT_ISSUE_TIMEOUT,
    cleanup_arm_repos: bool = False,
    hermes_spill_max_bytes: int = 4096,
    hermes_dedup: bool = False,
    hermes_working_set: bool = False,
    claude_working_set: bool = False,
    ws_trigger_tokens: int | None = None,
    ws_target_tokens: int | None = None,
    ws_min_batch_tokens: int | None = None,
    issue_offset: int = 0,
    shuffle_seed: int | None = None,
) -> dict[str, Any]:
    """Run the 4-arm multi-issue SWE-bench Lite sprint benchmark across selected agents."""
    selected_agents = tuple(agents)
    selected_arms = tuple(arms)
    for ag in selected_agents:
        if ag not in AGENTS:
            raise ValueError(f"Unknown agent: {ag!r}")
    for arm in selected_arms:
        if arm not in SPRINT_ARMS:
            raise ValueError(f"Unknown arm: {arm!r}")

    if not dry_run:
        if not confirm_spend:
            raise ValueError("Refusing --live run without explicit --confirm-spend flag")
        if max_spend_usd < 0 or max_spend_usd > MAX_SPRINT_SPEND_USD:
            raise ValueError(
                f"Refusing --live run with --max-spend-usd={max_spend_usd} outside [0, {MAX_SPRINT_SPEND_USD}]"
            )
        for ag in selected_agents:
            if ag == "hermes" and not base_ab._find_hermes_bin():
                raise RuntimeError("hermes CLI not found")
            if ag == "antigravity" and not agy_ab._find_agy_bin():
                raise RuntimeError("agy CLI not found")
            if ag == "claude" and not _find_claude_bin():
                raise RuntimeError("claude CLI not found")

    all_instances = list(fac.list_swebench_instances(swe_dir))
    if shuffle_seed is not None:
        random.Random(int(shuffle_seed)).shuffle(all_instances)
    start = max(0, min(int(issue_offset), max(0, len(all_instances) - 1)))
    selected_instances = all_instances[start : start + max(1, int(issues))]

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    work_root = out_path / "runs"

    records: list[dict[str, Any]] = []
    turns_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    cumulative_cost = 0.0
    halted_reason: str | None = None
    model_map = dict(models or {})
    jsonl_path = out_path / "results.jsonl"
    md_path = out_path / "summary.md"

    for agent in selected_agents:
        if halted_reason:
            break
        for arm in selected_arms:
            if (
                not dry_run
                and max_spend_usd > 0
                and base_ab.should_halt_for_spend(cumulative_cost, max_spend_usd)
            ):
                halted_reason = (
                    f"spend_cap_reached (${cumulative_cost:.4f} >= ${max_spend_usd:.2f})"
                )
                break

            arm_dir = work_root / agent / arm
            if arm_dir.exists():
                shutil.rmtree(arm_dir)
            arm_dir.mkdir(parents=True, exist_ok=True)

            sprint_root, tasks = prepare_sprint_workspaces(
                arm_dir, selected_instances, swe_dir=swe_dir
            )
            issue_dirs = [t.workspace_dir for t in tasks]
            turn_series: list[dict[str, Any]] = []

            if dry_run:
                arm_ctx = prepare_sprint_arm_env(
                    agent,
                    arm,
                    arm_dir,
                    sprint_root,
                    issue_dirs,
                    model=model_map.get(agent),
                    hermes_spill_max_bytes=hermes_spill_max_bytes,
                    hermes_dedup=hermes_dedup,
                    hermes_working_set=hermes_working_set,
                    claude_working_set=claude_working_set,
                    ws_trigger_tokens=ws_trigger_tokens,
                    ws_target_tokens=ws_target_tokens,
                    ws_min_batch_tokens=ws_min_batch_tokens,
                )
                for task in tasks:
                    fac.apply_swebench_gold_patch(task.task_id, task.workspace_dir, swe_dir=swe_dir)
                telemetry = _synthetic_dry_run_telemetry(agent, arm, len(tasks))
                turn_series = c0._synthetic_dry_run_turns(
                    "claude" if agent == "claude" else "hermes",
                    "baseline"
                    if arm in ("continuous_baseline", "separate_5_sessions")
                    else "toolrecall",
                    max(40, len(tasks) * 10),
                )
            else:
                if agent == "hermes":
                    with tempfile.TemporaryDirectory(prefix="tr_spr_") as sock_dir:
                        sock_path = Path(sock_dir) / "tr.sock"
                        arm_ctx = prepare_sprint_arm_env(
                            agent,
                            arm,
                            arm_dir,
                            sprint_root,
                            issue_dirs,
                            proxy_port=base_ab.pick_free_port(),
                            socket_path=sock_path,
                            model=model_map.get(agent),
                            hermes_spill_max_bytes=hermes_spill_max_bytes,
                            hermes_dedup=hermes_dedup,
                            hermes_working_set=hermes_working_set,
                            ws_trigger_tokens=ws_trigger_tokens,
                            ws_target_tokens=ws_target_tokens,
                            ws_min_batch_tokens=ws_min_batch_tokens,
                        )
                        telemetry = _run_hermes_sprint_live(
                            arm_ctx, tasks, sprint_root, arm, issue_timeout=issue_timeout
                        )
                elif agent == "antigravity":
                    arm_ctx = prepare_sprint_arm_env(
                        agent,
                        arm,
                        arm_dir,
                        sprint_root,
                        issue_dirs,
                        model=model_map.get(agent),
                    )
                    telemetry = _run_agy_sprint_live(
                        arm_ctx, tasks, sprint_root, arm, issue_timeout=issue_timeout
                    )
                else:
                    per_issue_budget: float | None = None
                    if max_spend_usd > 0:
                        remaining = max(0.25, max_spend_usd - cumulative_cost)
                        per_issue_budget = max(0.10, remaining / max(1, len(tasks)))
                    if claude_working_set:
                        with tempfile.TemporaryDirectory(prefix="tr_spr_c_") as sock_dir:
                            sock_path = Path(sock_dir) / "tr.sock"
                            arm_ctx = prepare_sprint_arm_env(
                                agent,
                                arm,
                                arm_dir,
                                sprint_root,
                                issue_dirs,
                                proxy_port=base_ab.pick_free_port(),
                                socket_path=sock_path,
                                model=model_map.get(agent),
                                claude_working_set=True,
                                ws_trigger_tokens=ws_trigger_tokens,
                                ws_target_tokens=ws_target_tokens,
                                ws_min_batch_tokens=ws_min_batch_tokens,
                            )
                            telemetry = _run_claude_sprint_live(
                                arm_ctx,
                                tasks,
                                sprint_root,
                                arm,
                                per_issue_budget=per_issue_budget,
                                issue_timeout=issue_timeout,
                            )
                    else:
                        arm_ctx = prepare_sprint_arm_env(
                            agent,
                            arm,
                            arm_dir,
                            sprint_root,
                            issue_dirs,
                            model=model_map.get(agent),
                        )
                        telemetry = _run_claude_sprint_live(
                            arm_ctx,
                            tasks,
                            sprint_root,
                            arm,
                            per_issue_budget=per_issue_budget,
                            issue_timeout=issue_timeout,
                        )

            popped_series = telemetry.pop("_turn_series", None)
            if isinstance(popped_series, list) and popped_series:
                turn_series = popped_series
            turns_jsonl_path = ""
            if turn_series:
                turns_jsonl_path = str(c0._write_turns_jsonl(out_path, agent, arm, turn_series))
                turns_by_key[(agent, arm)] = turn_series

            grades = [
                {
                    "task_id": t.task_id,
                    **fac.grade_swebench_task(t.task_id, t.workspace_dir, swe_dir=swe_dir),
                }
                for t in tasks
            ]
            passed_count = sum(1 for g in grades if g["passed"])
            cumulative_cost += float(telemetry["cost_usd"])

            records.append(
                {
                    "dry_run": dry_run,
                    "agent": agent,
                    "arm": arm,
                    "instances": list(selected_instances),
                    "total_issues": len(tasks),
                    "passed_issues": passed_count,
                    "grades": grades,
                    **({"turns_jsonl": turns_jsonl_path} if turns_jsonl_path else {}),
                    **telemetry,
                }
            )
            jsonl_path, md_path = _write_sprint_checkpoint(
                out_path,
                records,
                selected_agents,
                selected_instances,
                dry_run=dry_run,
                cumulative_cost=cumulative_cost,
                halted_reason=halted_reason,
                turns_by_key=turns_by_key,
            )
            print(
                f"[{agent}:{arm}] graded pass={passed_count}/{len(tasks)} "
                f"cost=${float(telemetry['cost_usd']):.4f} tok={int(telemetry['prompt_tokens']):,} "
                f"compacted={telemetry['compacted_count']} dedup_tok={int(telemetry.get('dedup_tokens') or 0):,} "
                f"ws_ev={int(telemetry.get('ws_eviction_events') or 0)}({int(telemetry.get('ws_evicted_msgs') or 0)}) "
                f"subagents={telemetry['subagent_calls']}",
                flush=True,
            )
            if cleanup_arm_repos:
                for heavy in (
                    arm_dir / "repos",
                    arm_dir / "hermes_home" / "installs",
                    arm_dir / "hermes_home" / "cache",
                ):
                    if heavy.exists():
                        shutil.rmtree(heavy, ignore_errors=True)

    jsonl_path, md_path = _write_sprint_checkpoint(
        out_path,
        records,
        selected_agents,
        selected_instances,
        dry_run=dry_run,
        cumulative_cost=cumulative_cost,
        halted_reason=halted_reason,
        turns_by_key=turns_by_key,
    )
    return {
        "dry_run": dry_run,
        "records": records,
        "total_cost_usd": round(cumulative_cost, 6),
        "halted_reason": halted_reason,
        "jsonl_path": str(jsonl_path),
        "summary_path": str(md_path),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run 4-arm 5-issue SWE-bench Lite sprint benchmark across Hermes, Antigravity, and Claude Code."
    )
    parser.add_argument("--agents", default=",".join(AGENTS))
    parser.add_argument("--arms", default=",".join(SPRINT_ARMS))
    parser.add_argument("--issues", type=int, default=5)
    parser.add_argument("--issue-offset", type=int, default=0)
    parser.add_argument("--shuffle-seed", type=int, default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--confirm-spend", action="store_true")
    parser.add_argument("--max-spend-usd", type=float, default=base_ab.MAX_ALLOWED_SPEND_USD)
    parser.add_argument("--issue-timeout", type=int, default=DEFAULT_ISSUE_TIMEOUT)
    parser.add_argument("--cleanup-arm-repos", action="store_true")
    parser.add_argument("--hermes-spill-max-bytes", type=int, default=4096)
    parser.add_argument("--hermes-dedup", action="store_true")
    parser.add_argument("--hermes-working-set", action="store_true")
    parser.add_argument("--claude-working-set", action="store_true")
    parser.add_argument("--ws-trigger-tokens", type=int, default=None)
    parser.add_argument("--ws-target-tokens", type=int, default=None)
    parser.add_argument("--ws-min-batch-tokens", type=int, default=None)
    parser.add_argument("--out-dir", default="/tmp/tr-sprint-out")
    parser.add_argument("--swe-dir", default=str(fac.DEFAULT_SWEBENCH_DIR))
    parser.add_argument("--hermes-model", default=None)
    parser.add_argument("--agy-model", default=None)
    parser.add_argument("--claude-model", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    agents = tuple(a.strip() for a in str(args.agents).split(",") if a.strip())
    arms = tuple(a.strip() for a in str(args.arms).split(",") if a.strip())
    models = {
        k: v
        for k, v in {
            "hermes": args.hermes_model,
            "antigravity": args.agy_model,
            "claude": args.claude_model,
        }.items()
        if v
    }

    try:
        res = run_sprint_benchmark(
            agents=agents,
            arms=arms,
            issues=max(1, args.issues),
            dry_run=not args.live,
            confirm_spend=args.confirm_spend,
            max_spend_usd=args.max_spend_usd,
            out_dir=args.out_dir,
            swe_dir=args.swe_dir,
            models=models,
            issue_timeout=max(10, int(args.issue_timeout)),
            cleanup_arm_repos=bool(args.cleanup_arm_repos),
            hermes_spill_max_bytes=max(512, int(args.hermes_spill_max_bytes)),
            hermes_dedup=bool(args.hermes_dedup),
            hermes_working_set=bool(args.hermes_working_set),
            claude_working_set=bool(args.claude_working_set),
            ws_trigger_tokens=args.ws_trigger_tokens,
            ws_target_tokens=args.ws_target_tokens,
            ws_min_batch_tokens=args.ws_min_batch_tokens,
            issue_offset=max(0, int(args.issue_offset)),
            shuffle_seed=args.shuffle_seed,
        )
    except (ValueError, RuntimeError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    if res["dry_run"]:
        print("DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS")
    for rec in res["records"]:
        print(
            f"[{rec['agent']}:{rec['arm']}] pass={rec['passed_issues']}/{rec['total_issues']} "
            f"cost=${rec['cost_usd']:.4f} tok={rec['prompt_tokens']:,} "
            f"vs_cont={rec['tok_vs_continuous_pct']:+.1f}% vs_sep={rec['tok_vs_separate_pct']:+.1f}% "
            f"solve={rec['solve_wall_s']:.1f}s"
        )
    print(f"Wrote {res['jsonl_path']} and {res['summary_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
