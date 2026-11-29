#!/usr/bin/env python3
"""Unified factorial benchmark harness comparing all ToolRecall context-saving levers.

Arms evaluated in one isolated, non-double-measuring harness:
  - ``baseline``      : Standard Hermes (no delegation rule, spill OFF, built-in compressor)
  - ``isolation``     : Exploration Isolation rule (delegate_task >=5-8 non-edit bursts)
  - ``spill``         : Write-time head+tail spill (>4 KB) + lossless recall_get
  - ``compact_spill`` : Write-time semantic/AST compact (toolrecall.compact) + spill fallback
  - ``working_set``   : Retroactive clean file/skill eviction (hermes-working-set plugin)
  - ``combined``      : Exploration Isolation + Compact->Spill
  - ``all_stacked``   : Optional full stack (Exploration Isolation + Compact->Spill + Working-Set)

Modes:
  --replay-db         : $0 read-only counterfactual replay over ~/.hermes/state.db
  --dry-run (default) : $0 workspace + isolated config + plugin staging + synthetic telemetry
  --live              : Real billed Hermes runs (hard-gated on --confirm-spend, --max-spend-usd <= 5)
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench import ab_isolation_spill as base_ab  # noqa: E402
from toolrecall import compact, spill, working_set  # noqa: E402

DEFAULT_ARMS: tuple[str, ...] = (
    "baseline",
    "compact_spill",
    "isolation",
    "combined",
)
DEFAULT_SWEBENCH_DIR = Path("~/bench-data/swe-dj").expanduser()
SWEBENCH_TASKS: tuple[str, ...] = (
    "django__django-15738",
    "django__django-15996",
    "django__django-16595",
    "django__django-16820",
    "django__django-17087",
)

ARM_SPECS: dict[str, dict[str, bool]] = {
    "baseline": {
        "delegation": False,
        "spill_enabled": False,
        "spill_compact": False,
        "working_set": False,
    },
    "isolation": {
        "delegation": True,
        "spill_enabled": False,
        "spill_compact": False,
        "working_set": False,
    },
    "spill": {
        "delegation": False,
        "spill_enabled": True,
        "spill_compact": False,
        "working_set": False,
    },
    "compact_spill": {
        "delegation": False,
        "spill_enabled": True,
        "spill_compact": True,
        "working_set": False,
    },
    "working_set": {
        "delegation": False,
        "spill_enabled": False,
        "spill_compact": False,
        "working_set": True,
    },
    "combined": {
        "delegation": True,
        "spill_enabled": True,
        "spill_compact": True,
        "working_set": False,
    },
    "all_stacked": {
        "delegation": True,
        "spill_enabled": True,
        "spill_compact": True,
        "working_set": True,
    },
}

_NON_EDIT_TOOLS = frozenset(
    {
        "terminal",
        "read_file",
        "search_files",
        "session_search",
        "execute_code",
        "web_search",
        "web_extract",
        "browser_exec",
        "skill_view",
        "grep",
        "find",
        "list_dir",
    }
)
_EDIT_TOOLS = frozenset({"write_file", "patch", "edit_file"})


def assert_factorial_hermetic_isolation(env: Mapping[str, str], proxy_port: int) -> None:
    """Extend base hermetic isolation check with working-set config & decision paths."""
    base_ab.assert_hermetic_isolation(env, proxy_port)
    home_dir = Path.home()
    prod_roots = (
        str(home_dir / ".toolrecall"),
        str(home_dir / ".hermes"),
        str(home_dir / ".config" / "toolrecall"),
        "/run/user",
    )
    for key in ("TOOLRECALL_WORKING_SET_CONFIG", "TOOLRECALL_WORKING_SET_DECISIONS"):
        val = env.get(key, "")
        if not val:
            raise RuntimeError(f"Missing required hermetic env var: {key}")
        for root in prod_roots:
            if base_ab._is_under_root(val, root):
                raise RuntimeError(
                    f"Refusing non-hermetic {key}={val!r}: resolves under production root {root!r}"
                )


def prepare_factorial_arm_env(
    arm: str,
    run_dir: Path | str,
    *,
    proxy_port: int | None = None,
    socket_path: Path | str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Create isolated per-run Hermes + ToolRecall configs and plugins for one factorial arm."""
    if arm not in ARM_SPECS:
        raise ValueError(f"Unknown factorial arm: {arm!r} (valid: {', '.join(ARM_SPECS)})")
    spec = ARM_SPECS[arm]

    base = Path(run_dir)
    port = proxy_port if proxy_port is not None else base_ab.pick_free_port()
    sock_path = (
        Path(socket_path)
        if socket_path is not None
        else Path(tempfile.gettempdir()) / f"tr_fac_dry_{os.getpid()}_{arm}.sock"
    )

    agent_home = base / "hermes_home"
    tr_home = base / "tr_home"
    tr_data = tr_home / ".toolrecall"
    tr_cfg_dir = base / "toolrecall_cfg"
    for d in (agent_home, tr_home, tr_data, tr_cfg_dir):
        d.mkdir(parents=True, exist_ok=True)

    agents_text = (
        base_ab.BASELINE_AGENTS_MD + "\n" + base_ab.DELEGATION_RULE_SNIPPET
        if spec["delegation"]
        else base_ab.BASELINE_AGENTS_MD
    )
    base_ab._write_text(agent_home / "AGENTS.md", agents_text)
    if spec["delegation"]:
        base_ab._write_text(agent_home / "SOUL.md", base_ab.DELEGATION_RULE_SNIPPET)

    resolved_model = model or os.environ.get("TOOLRECALL_AB_MODEL") or base_ab.DEFAULT_LIVE_MODEL
    proxy_base_url = f"http://127.0.0.1:{port}/v1"
    engine_name = "hermes-working-set" if spec["working_set"] else "compressor"
    enabled_plugins: list[str] = []
    if spec["spill_enabled"]:
        enabled_plugins.append("toolrecall-spill")
    if spec["working_set"]:
        enabled_plugins.append("hermes-working-set")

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
        "context:",
        f"  engine: {json.dumps(engine_name)}",
        "plugins:",
        "  enabled:" + ("" if enabled_plugins else " []"),
    ]
    for p_name in enabled_plugins:
        cfg_lines.append(f"    - {json.dumps(p_name)}")
    cfg_lines.append("  disabled: []")

    proxy_csv = tr_data / "proxy_usage.csv"
    cache_db = tr_data / "cache.db"
    knowledge_db = tr_data / "knowledge.db"
    log_file = tr_data / "toolrecall.log"
    state_db = agent_home / "state.db"
    ws_cfg_path = tr_data / "working_set.json"
    ws_decisions_path = tr_data / "working_set_decisions.jsonl"
    toml_path = tr_cfg_dir / "toolrecall.toml"

    if spec["spill_enabled"]:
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
    base_ab._write_text(hermes_cfg_path, "\n".join(cfg_lines))

    spill_plugin_src = REPO_ROOT / "plugins" / "hermes-toolrecall-spill"
    spill_plugin_staged = False
    if spec["spill_enabled"] and spill_plugin_src.is_dir():
        shutil.copytree(
            spill_plugin_src,
            agent_home / "plugins" / "toolrecall-spill",
            dirs_exist_ok=True,
        )
        spill_plugin_staged = True

    ws_plugin_src = REPO_ROOT / "plugins" / "hermes-working-set"
    ws_plugin_staged = False
    if spec["working_set"] and ws_plugin_src.is_dir():
        shutil.copytree(
            ws_plugin_src,
            agent_home / "plugins" / "hermes-working-set",
            dirs_exist_ok=True,
        )
        ws_plugin_staged = True

    base_ab._write_text(
        ws_cfg_path,
        json.dumps(
            {
                "enabled": spec["working_set"],
                "target_tokens": 100_000,
                "min_batch_tokens": 40_000,
                "cache_ratio": 0.36,
                "protect_last": 2,
                "expected_turns": 1,
            },
            indent=2,
        )
        + "\n",
    )

    toml_path = tr_cfg_dir / "toolrecall.toml"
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
                "dedup = false",
                "",
                "[update]",
                "enabled = false",
                "",
                "[spill]",
                f"enabled = {'true' if spec['spill_enabled'] else 'false'}",
                f"compact = {'true' if spec['spill_compact'] else 'false'}",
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
        "TOOLRECALL_SPILL_ENABLED": "true" if spec["spill_enabled"] else "false",
        "TOOLRECALL_SPILL_COMPACT": "true" if spec["spill_compact"] else "false",
        "TOOLRECALL_WORKING_SET_CONFIG": str(ws_cfg_path),
        "TOOLRECALL_WORKING_SET_DECISIONS": str(ws_decisions_path),
        "TOOLRECALL_NO_AUTOSTART": "1",
        "TOOLRECALL_UPDATE_CHECK": "0",
        "TOOLRECALL_HERMETIC": "1",
        "TOOLRECALL_SHIM_DISABLE": "1",
    }
    daemon_env = {
        **env,
        "HOME": str(tr_home),
        "PYTHONPATH": str(REPO_ROOT),
    }
    assert_factorial_hermetic_isolation(env, port)
    assert_factorial_hermetic_isolation(daemon_env, port)

    return {
        "arm": arm,
        "spec": dict(spec),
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
        "spill_plugin_staged": spill_plugin_staged,
        "ws_plugin_staged": ws_plugin_staged,
        "ws_cfg_path": ws_cfg_path,
        "ws_decisions_path": ws_decisions_path,
        "env": env,
        "daemon_env": daemon_env,
    }


def read_working_set_decisions(decisions_path: Path) -> dict[str, int]:
    """Summarize working-set eviction events and refusals from a JSONL log."""
    out = {
        "ws_eviction_events": 0,
        "ws_evicted_msgs": 0,
        "ws_evicted_tokens": 0,
        "ws_refusals": 0,
    }
    if not decisions_path.exists():
        return out
    for line in decisions_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("allowed") is True:
            out["ws_eviction_events"] += 1
            out["ws_evicted_msgs"] += int(obj.get("evicted_messages") or 0)
            out["ws_evicted_tokens"] += int(obj.get("saved_tokens") or 0)
        elif obj.get("allowed") is False:
            out["ws_refusals"] += 1
    return out


def _write_dry_run_telemetry(
    arm_ctx: Mapping[str, Any], *, arm: str, run_idx: int
) -> tuple[int, int]:
    csv_path = Path(arm_ctx["proxy_usage_csv"])
    db_path = Path(arm_ctx["state_db"])
    decisions_path = Path(arm_ctx["ws_decisions_path"])
    spec = arm_ctx["spec"]

    profiles = {
        "baseline": (160_000, 0.92, 0.042, 34, 1, 0, 0, 0),
        "isolation": (94_000, 0.91, 0.025, 26, 0, 2, 0, 0),
        "spill": (122_000, 0.925, 0.032, 32, 0, 0, 6, 1),
        "compact_spill": (114_000, 0.925, 0.030, 31, 0, 0, 6, 1),
        "working_set": (160_000, 0.92, 0.042, 34, 1, 0, 0, 0),
        "combined": (78_000, 0.915, 0.021, 25, 0, 2, 3, 0),
        "all_stacked": (78_000, 0.915, 0.021, 25, 0, 2, 3, 0),
    }
    base_pt, cr_ratio, base_cost, turns, compactions, dels, spilled, pageins = profiles[arm]
    prompt_tok = base_pt + run_idx * 2_000
    cache_read = int(prompt_tok * cr_ratio)
    cost_usd = base_cost + run_idx * 0.0005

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
                f"dry-fac-{arm}-{run_idx}",
                prompt_tok,
                550,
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
        for _ in range(dels):
            con.execute("INSERT INTO messages (role, tool_name) VALUES ('tool', 'delegate_task')")
        con.commit()
    finally:
        con.close()

    if spec["working_set"]:
        decisions_path.write_text(
            json.dumps(
                {
                    "ts": round(time.time(), 3),
                    "session": "hermes:dryrun",
                    "pid": os.getpid(),
                    "allowed": False,
                    "reason": "below target_tokens (100,000)",
                }
            )
            + "\n",
            encoding="utf-8",
        )

    return spilled, pageins


def _run_live_hermes_factorial(
    task: base_ab.TaskSpec,
    arm_ctx: Mapping[str, Any],
    *,
    key_slot: str,
) -> tuple[int, int]:
    """Execute one live Hermes run in isolated hermetic daemon + proxy stack."""
    hermes_bin = base_ab._find_hermes_bin()
    if not hermes_bin:
        raise RuntimeError("hermes CLI not found on PATH or ~/.local/bin/hermes for --live mode")
    key_env = "TOOLRECALL_AB_KEY_A" if key_slot == "A" else "TOOLRECALL_AB_KEY_B"
    api_key = os.environ.get(key_env)
    if not api_key:
        raise RuntimeError(f"Missing required separate arm key env var: {key_env}")

    spec = arm_ctx["spec"]
    if spec["spill_enabled"] and not arm_ctx.get("spill_plugin_staged"):
        raise RuntimeError(f"Arm {arm_ctx['arm']} requires plugins/hermes-toolrecall-spill")
    if spec["working_set"] and not arm_ctx.get("ws_plugin_staged"):
        raise RuntimeError(f"Arm {arm_ctx['arm']} requires plugins/hermes-working-set")

    assert_factorial_hermetic_isolation(arm_ctx["env"], int(arm_ctx["proxy_port"]))
    resolved_model = str(arm_ctx.get("model") or base_ab.DEFAULT_LIVE_MODEL)

    with base_ab.HermeticToolRecallStack(arm_ctx) as stack:
        if spec["spill_enabled"] and stack.ping_info.get("spill_enabled") is not True:
            raise RuntimeError(f"Arm {arm_ctx['arm']} daemon reported spill_enabled != True")
        if spec["spill_compact"] and stack.ping_info.get("spill_compact") is not True:
            raise RuntimeError(f"Arm {arm_ctx['arm']} daemon reported spill_compact != True")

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

    return base_ab.read_spill_db_metrics(Path(arm_ctx["cache_db"]))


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


def summarize_factorial(
    records: Sequence[Mapping[str, Any]], arms: Sequence[str]
) -> dict[str, Any]:
    """Compute median + IQR across arms and relative deltas vs ``baseline``."""
    by_arm: dict[str, list[Mapping[str, Any]]] = {a: [] for a in arms}
    for r in records:
        arm = str(r.get("arm") or "")
        if arm in by_arm:
            by_arm[arm].append(r)

    per_arm: dict[str, Any] = {}
    for arm in arms:
        items = by_arm[arm]
        per_arm[arm] = {
            "n": len(items),
            "cost_usd": _median_iqr([float(x["cost_usd"]) for x in items]),
            "prompt_tokens": _median_iqr([float(x["prompt_tokens"]) for x in items]),
            "cache_read_ratio": _median_iqr([float(x["cache_read_ratio"]) for x in items]),
            "turns": _median_iqr([float(x["turns"]) for x in items]),
            "compactions": _median_iqr([float(x["compactions"]) for x in items]),
            "delegate_task_calls": _median_iqr([float(x["delegate_task_calls"]) for x in items]),
            "spilled_count": _median_iqr([float(x["spilled_count"]) for x in items]),
            "recall_pagein_rate": _median_iqr([float(x["recall_pagein_rate"]) for x in items]),
            "ws_eviction_events": _median_iqr([float(x["ws_eviction_events"]) for x in items]),
            "ws_evicted_tokens": _median_iqr([float(x["ws_evicted_tokens"]) for x in items]),
            "wall_s": _median_iqr([float(x["wall_s"]) for x in items]),
            "rubric_pass_rate": round(
                (sum(1 for x in items if x["rubric_passed"]) / len(items)) if items else 0.0, 4
            ),
        }

    base_cost = per_arm["baseline"]["cost_usd"]["median"] if "baseline" in per_arm else 0.0
    base_tok = per_arm["baseline"]["prompt_tokens"]["median"] if "baseline" in per_arm else 0.0
    for stats in per_arm.values():
        c = stats["cost_usd"]["median"]
        t = stats["prompt_tokens"]["median"]
        stats["cost_delta_vs_baseline_pct"] = (
            round((base_cost - c) / base_cost * 100.0, 2) if base_cost > 0 else 0.0
        )
        stats["prompt_tokens_delta_vs_baseline_pct"] = (
            round((base_tok - t) / base_tok * 100.0, 2) if base_tok > 0 else 0.0
        )

    return {"arms": list(arms), "summary": per_arm}


def _render_factorial_markdown(
    *,
    dry_run: bool,
    factorial_summary: Mapping[str, Any],
    total_cost_usd: float,
    halted_reason: str | None,
) -> str:
    lines: list[str] = []
    if dry_run:
        lines.append("> **DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS**")
        lines.append("")
    lines.append("# Unified Factorial Benchmark Summary")
    lines.append("")
    lines.append(f"- **Timestamp (UTC):** {dt.datetime.now(dt.timezone.utc).isoformat()}")
    lines.append(f"- **Mode:** `{'dry-run' if dry_run else 'live'}`")
    lines.append(f"- **Cumulative cost:** `${total_cost_usd:.4f}`")
    if halted_reason:
        lines.append(f"- **Stopped early:** `{halted_reason}`")
    lines.append("")
    lines.append(
        "| Arm | n | Cost USD (med / IQR) | Cost vs Base | Prompt Tok (med) | "
        "Tok vs Base | Cache Read | Delegate | Spilled | WS Evicts | Pass |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for arm in factorial_summary["arms"]:
        s = factorial_summary["summary"][arm]
        lines.append(
            f"| `{arm}` | {s['n']} | ${s['cost_usd']['median']:.4f} / {s['cost_usd']['iqr']:.4f} | "
            f"{s['cost_delta_vs_baseline_pct']:+.1f}% | {s['prompt_tokens']['median']:,.0f} | "
            f"{s['prompt_tokens_delta_vs_baseline_pct']:+.1f}% | "
            f"{s['cache_read_ratio']['median']:.3f} | "
            f"{s['delegate_task_calls']['median']:.1f} | {s['spilled_count']['median']:.1f} | "
            f"{s['ws_eviction_events']['median']:.1f} | {s['rubric_pass_rate']:.0%} |"
        )
    lines.append("")
    return "\n".join(lines)


def _extract_cmd_and_path(tc_args: Any, content: str) -> tuple[str, str]:
    cmd = ""
    path = ""
    if isinstance(tc_args, dict):
        cmd = str(tc_args.get("command") or tc_args.get("cmd") or "")
        path = str(tc_args.get("path") or tc_args.get("file_path") or "")
    if not path and content.lstrip().startswith("{"):
        try:
            obj = json.loads(content)
            if isinstance(obj, dict):
                path = str(obj.get("path") or obj.get("file_path") or "")
        except ValueError:
            pass
    return cmd, path


def _compact_raw_for_replay(tool_name: str, cmd: str, path: str, text: str) -> tuple[str, bool]:
    if not text:
        return text, False
    inner = text
    wrapped_key: str | None = None
    parsed: dict[str, Any] | None = None
    if text.lstrip().startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for key in ("output", "stdout", "content", "text", "result"):
                    if isinstance(obj.get(key), str):
                        inner = obj[key]
                        wrapped_key = key
                        parsed = obj
                        break
        except ValueError:
            pass

    if tool_name == "read_file" and len(inner) > compact.DEFAULT_FILE_THRESHOLD_CHARS:
        lines = inner.splitlines()
        outline = compact.build_file_outline(
            path or "file.txt", lines, budget=compact.DEFAULT_FILE_OUTLINE_TARGET
        )
        new_inner = f"[toolrecall compact outline {path} ({len(lines)} lines)]\n{outline}"
        if len(new_inner) < len(inner):
            if parsed is not None and wrapped_key:
                parsed[wrapped_key] = new_inner
                return json.dumps(parsed), True
            return new_inner, True

    compactable_tools = {
        "terminal",
        "execute_code",
        "search_files",
        "session_search",
        "web_extract",
        "web_search",
        "browser_exec",
    }
    if tool_name in compactable_tools and len(inner) > compact.DEFAULT_THRESHOLD_CHARS:
        out_txt, _, _ = compact.compact_output(
            cmd or tool_name,
            inner,
            threshold=compact.DEFAULT_THRESHOLD_CHARS,
            target_chars=compact.DEFAULT_TARGET_CHARS,
            out_dir=None,
        )
        if len(out_txt) < len(inner):
            if parsed is not None and wrapped_key:
                parsed[wrapped_key] = out_txt
                return json.dumps(parsed), True
            return out_txt, True
    return text, False


def _sum_turn_weighted(lengths: Sequence[int], turn_indices: set[int]) -> int:
    total = 0
    running = 0
    for i, length in enumerate(lengths):
        if i in turn_indices:
            total += running // 4
        running += length
    return total


def run_offline_replay(
    db_path: Path | str,
    *,
    days: int = 14,
    out_dir: Path | str = "/tmp/tr-factorial-replay",
) -> dict[str, Any]:
    """Read-only counterfactual replay across all mechanisms on live/synthetic Hermes state.db."""
    src = Path(db_path).expanduser()
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    rows: list[tuple[Any, ...]] = []
    if src.exists():
        con = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True)
        try:
            has_tbl = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'"
            ).fetchone()
            if has_tbl:
                cols = {r[1] for r in con.execute("PRAGMA table_info(messages)").fetchall()}
                active_expr = "COALESCE(active, 1)" if "active" in cols else "1"
                comp_expr = "COALESCE(compacted, 0)" if "compacted" in cols else "0"
                ts_filter = "timestamp >= ?" if days > 0 and "timestamp" in cols else "1=1"
                params: tuple[Any, ...] = (
                    (time.time() - days * 86400,) if "timestamp" in ts_filter else ()
                )
                sql = (
                    f"SELECT session_id, id, role, tool_name, tool_call_id, tool_calls, content "
                    f"FROM messages WHERE {ts_filter} AND {active_expr} = 1 AND {comp_expr} = 0 "
                    f"ORDER BY session_id, id"
                )
                rows = con.execute(sql, params).fetchall()
        finally:
            con.close()

    sessions: dict[str, list[tuple[Any, ...]]] = {}
    for row in rows:
        sessions.setdefault(str(row[0]), []).append(row)

    mem_store = lambda **kw: "node_" + hashlib.sha256(kw["fingerprint"].encode()).hexdigest()[:12]  # noqa: E731

    totals: dict[str, int] = {
        "sessions": len(sessions),
        "raw_tool_bytes": 0,
        "baseline": 0,
        "dedup": 0,
        "working_set_default": 0,
        "working_set_relaxed": 0,
        "spill": 0,
        "compact": 0,
        "compact_spill": 0,
        "isolation": 0,
        "spill_isolation": 0,
        "compact_isolation": 0,
        "all_combined": 0,
        "dedup_msgs": 0,
        "spill_msgs": 0,
        "compact_msgs": 0,
        "compact_spill_msgs": 0,
        "ws_default_sessions": 0,
        "ws_relaxed_sessions": 0,
        "iso_bursts": 0,
    }

    for srows in sessions.values():
        tc_map: dict[str, tuple[str, dict[str, Any]]] = {}
        for _, _, _, _, _, tcalls, _ in srows:
            if not tcalls:
                continue
            try:
                parsed_tc = json.loads(tcalls) if isinstance(tcalls, str) else tcalls
            except ValueError:
                continue
            if not isinstance(parsed_tc, list):
                continue
            for tc in parsed_tc:
                if not isinstance(tc, dict):
                    continue
                cid = tc.get("id")
                raw_fn = tc.get("function")
                fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else tc
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args)
                    except ValueError:
                        raw_args = {}
                if cid:
                    tc_map[str(cid)] = (name, raw_args if isinstance(raw_args, dict) else {})

        msgs: list[dict[str, Any]] = []
        for _, _, role, tname, tcid, _, content in srows:
            text = (
                content
                if isinstance(content, str)
                else (json.dumps(content) if content is not None else "")
            )
            mapped_name, mapped_args = tc_map.get(str(tcid), ("", {})) if tcid else ("", {})
            msgs.append(
                {
                    "role": str(role),
                    "tool_name": str(tname or mapped_name),
                    "tc_args": mapped_args,
                    "content": text,
                }
            )

        turn_indices = {i for i, m in enumerate(msgs) if m["role"] == "assistant"}
        if not turn_indices:
            continue

        n = len(msgs)
        base_len = [len(m["content"]) for m in msgs]
        dedup_len = list(base_len)
        spill_len = list(base_len)
        compact_len = list(base_len)
        cs_len = list(base_len)

        seen_hashes: set[str] = set()
        for i, m in enumerate(msgs):
            if m["role"] != "tool":
                continue
            totals["raw_tool_bytes"] += base_len[i]
            tname = m["tool_name"] or "terminal"
            if base_len[i] >= 400:
                h = hashlib.sha256(
                    (tname + "\0" + m["content"]).encode("utf-8", "replace")
                ).hexdigest()
                if h in seen_hashes:
                    dedup_len[i] = 90
                    totals["dedup_msgs"] += 1
                else:
                    seen_hashes.add(h)

            if base_len[i] > 4096:
                res_s = spill.spill_payload(
                    m["content"],
                    tool_name=tname,
                    max_bytes=4096,
                    store_fn=mem_store,
                    compact_mode=False,
                )
                if res_s.get("spilled"):
                    spill_len[i] = len(str(res_s["preview"]))
                    totals["spill_msgs"] += 1

            cmd, path = _extract_cmd_and_path(m["tc_args"], m["content"])
            if base_len[i] > 4000:
                c_txt, changed = _compact_raw_for_replay(tname, cmd, path, m["content"])
                if changed:
                    compact_len[i] = len(c_txt)
                    totals["compact_msgs"] += 1

            if base_len[i] > 4096:
                res_cs = spill.spill_payload(
                    m["content"],
                    tool_name=tname,
                    max_bytes=4096,
                    store_fn=mem_store,
                    compact_mode=True,
                    command=cmd,
                    file_path=path,
                )
                if res_cs.get("spilled"):
                    cs_len[i] = len(str(res_cs["preview"]))
                    totals["compact_spill_msgs"] += 1

        burst_spans: list[list[int]] = []
        cur_burst: list[int] = []
        for i, m in enumerate(msgs):
            if m["role"] == "tool":
                if m["tool_name"] in _NON_EDIT_TOOLS:
                    cur_burst.append(i)
                else:
                    if len(cur_burst) >= 5:
                        burst_spans.append(list(cur_burst))
                    cur_burst = []
            elif m["role"] == "user":
                if len(cur_burst) >= 5:
                    burst_spans.append(list(cur_burst))
                cur_burst = []
        if len(cur_burst) >= 5:
            burst_spans.append(list(cur_burst))

        iso_len = list(base_len)
        spill_iso_len = list(spill_len)
        cs_iso_len = list(cs_len)
        child_b = child_s = child_cs = 0
        for span in burst_spans:
            totals["iso_bursts"] += 1
            acc_b = acc_s = acc_cs = 1500
            for idx in span:
                acc_b += base_len[idx]
                acc_s += spill_len[idx]
                acc_cs += cs_len[idx]
                child_b += acc_b // 4
                child_s += acc_s // 4
                child_cs += acc_cs // 4
                iso_len[idx] = spill_iso_len[idx] = cs_iso_len[idx] = 0
            iso_len[span[-1]] = spill_iso_len[span[-1]] = cs_iso_len[span[-1]] = 1600

        ws_msgs = [{"role": m["role"], "content": m["content"]} for m in msgs]
        dirty: set[str] = set()
        read_keys: set[str] = set()
        for m in msgs:
            if m["role"] == "tool" and m["content"].lstrip().startswith("{"):
                try:
                    parsed = json.loads(m["content"])
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    key_val = parsed.get("path") or parsed.get("file_path") or parsed.get("name")
                    if isinstance(key_val, str):
                        norm_k = working_set.normalize_path(key_val)
                        if m["tool_name"] in _EDIT_TOOLS:
                            dirty.add(norm_k)
                        elif "content" in parsed or "text" in parsed:
                            read_keys.add(norm_k)
        clean_set = read_keys - dirty

        ws_def_len = list(base_len)
        plan_def = working_set.plan_eviction(
            ws_msgs,
            target_tokens=100_000,
            clean_paths=clean_set,
            cache_ratio=0.36,
            min_batch_tokens=40_000,
            protect_last=2,
            expected_turns=10,
        )
        if plan_def.allowed:
            totals["ws_default_sessions"] += 1
            ev_def, _ = working_set.apply_eviction(ws_msgs, plan_def)
            ws_def_len = [len(str(x["content"])) for x in ev_def]

        ws_rel_len = list(base_len)
        plan_rel = working_set.plan_eviction(
            ws_msgs,
            target_tokens=40_000,
            clean_paths=clean_set,
            cache_ratio=0.36,
            min_batch_tokens=10_000,
            protect_last=2,
            expected_turns=10,
        )
        if plan_rel.allowed:
            totals["ws_relaxed_sessions"] += 1
            ev_rel, _ = working_set.apply_eviction(ws_msgs, plan_rel)
            ws_rel_len = [len(str(x["content"])) for x in ev_rel]

        totals["baseline"] += _sum_turn_weighted(base_len, turn_indices)
        totals["dedup"] += _sum_turn_weighted(dedup_len, turn_indices)
        totals["working_set_default"] += _sum_turn_weighted(ws_def_len, turn_indices)
        totals["working_set_relaxed"] += _sum_turn_weighted(ws_rel_len, turn_indices)
        totals["spill"] += _sum_turn_weighted(spill_len, turn_indices)
        totals["compact"] += _sum_turn_weighted(compact_len, turn_indices)
        totals["compact_spill"] += _sum_turn_weighted(cs_len, turn_indices)
        totals["isolation"] += _sum_turn_weighted(iso_len, turn_indices) + child_b
        totals["spill_isolation"] += _sum_turn_weighted(spill_iso_len, turn_indices) + child_s
        totals["compact_isolation"] += _sum_turn_weighted(cs_iso_len, turn_indices) + child_cs
        all_len = [
            min(cs_iso_len[i], spill_iso_len[i], dedup_len[i], ws_def_len[i]) for i in range(n)
        ]
        totals["all_combined"] += _sum_turn_weighted(all_len, turn_indices) + min(child_cs, child_s)

    base_tok = totals["baseline"]
    levers = (
        "baseline",
        "dedup",
        "working_set_default",
        "working_set_relaxed",
        "spill",
        "compact",
        "compact_spill",
        "isolation",
        "spill_isolation",
        "compact_isolation",
        "all_combined",
    )
    reductions = {
        k: (round((base_tok - totals[k]) / base_tok * 100.0, 2) if base_tok > 0 else 0.0)
        for k in levers
    }
    report = {
        "offline_replay": True,
        "db_path": str(src),
        "days": days,
        "totals": totals,
        "reduction_pct": reductions,
    }

    json_path = out_path / "replay_summary.json"
    md_path = out_path / "replay_summary.md"
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    md_lines = [
        "> **OFFLINE COUNTERFACTUAL REPLAY — NOT BILLED LIVE RUNS**",
        "",
        f"# Offline Multi-Branch Replay Summary ({totals['sessions']} sessions, "
        f"{totals['raw_tool_bytes'] / 1_000_000:.2f} MB tool bytes)",
        "",
        "| Mechanism | Weighted Prompt Tokens | Reduction vs Baseline |",
        "|---|---:|---:|",
    ]
    for k in levers:
        md_lines.append(f"| `{k}` | {totals[k]:,} | {reductions[k]:+.2f}% |")
    md_lines.append("")
    md_path.write_text("\n".join(md_lines), encoding="utf-8")

    report["json_path"] = str(json_path)
    report["md_path"] = str(md_path)
    return report


def list_swebench_instances(swe_dir: Path | str = DEFAULT_SWEBENCH_DIR) -> tuple[str, ...]:
    """Return available SWE-bench Lite instance IDs prepared under ``swe_dir/inst``."""
    base = Path(swe_dir).expanduser()
    inst_root = base / "inst"
    if not inst_root.is_dir():
        raise RuntimeError(f"SWE-bench instance directory not found: {inst_root}")
    found = sorted(
        p.name
        for p in inst_root.iterdir()
        if p.is_dir()
        and (p / "base_commit").is_file()
        and (p / "problem_statement").is_file()
        and (p / "labels.json").is_file()
    )
    if not found:
        raise RuntimeError(f"No SWE-bench instances found under: {inst_root}")
    return tuple(found)


def build_swebench_workspace(
    instance_id: str,
    root_dir: Path | str,
    *,
    swe_dir: Path | str = DEFAULT_SWEBENCH_DIR,
) -> base_ab.TaskSpec:
    """Clone an isolated SWE-bench Lite Django checkout at ``base_commit``."""
    swe_base = Path(swe_dir).expanduser()
    repo_src = swe_base / "django"
    inst_dir = swe_base / "inst" / instance_id
    if not repo_src.is_dir():
        raise RuntimeError(f"SWE-bench source repo not found: {repo_src}")
    if not inst_dir.is_dir():
        raise RuntimeError(f"SWE-bench instance not found: {inst_dir}")

    base_commit = (inst_dir / "base_commit").read_text(encoding="utf-8").strip()
    problem_statement = (inst_dir / "problem_statement").read_text(encoding="utf-8").strip()

    ws = Path(root_dir) / instance_id
    if ws.exists():
        shutil.rmtree(ws)
    ws.parent.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        ["git", "clone", "--local", "--no-checkout", str(repo_src), str(ws)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    subprocess.run(
        ["git", "-C", str(ws), "checkout", "-f", base_commit],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    subprocess.run(
        ["git", "-C", str(ws), "clean", "-fdx"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )

    dj_test = swe_base / "bin" / "dj-test"
    test_cmd = (
        f"{dj_test} <module labels, e.g. migrations.test_writer>"
        if dj_test.is_file()
        else "cd tests && PYTHONPATH=.. python runtests.py --parallel 1 <module labels>"
    )
    prompt = (
        "You are working in a checkout of the django/django repository. Fix the GitHub issue "
        "below by changing the library source code. Do not modify or add tests under tests/ — "
        "hidden tests will grade your fix.\n\n"
        f"Run tests with:\n  {test_cmd}\n\n"
        "When the fix is complete, stop and give a one-paragraph summary.\n\n"
        f"<issue>\n{problem_statement}\n</issue>"
    )
    return base_ab.TaskSpec(task_id=instance_id, workspace_dir=ws, prompt=prompt)


def apply_swebench_gold_patch(
    instance_id: str,
    workspace_dir: Path | str,
    *,
    swe_dir: Path | str = DEFAULT_SWEBENCH_DIR,
) -> None:
    """Apply the instance's gold patch during ``--dry-run`` to verify the hidden grader."""
    patch_file = Path(swe_dir).expanduser() / "inst" / instance_id / "patch"
    if not patch_file.is_file():
        return
    subprocess.run(
        ["patch", "-p1", "-s", "-i", str(patch_file)],
        cwd=str(workspace_dir),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


def grade_swebench_task(
    instance_id: str,
    workspace_dir: Path | str,
    *,
    swe_dir: Path | str = DEFAULT_SWEBENCH_DIR,
) -> dict[str, Any]:
    """Run the official hidden-test SWE-bench grader (``grade_dj.py``)."""
    swe_base = Path(swe_dir).expanduser()
    grader = swe_base / "grade_dj.py"
    if not grader.is_file():
        raise RuntimeError(f"SWE-bench grader script not found: {grader}")

    proc = subprocess.run(
        [sys.executable, str(grader), instance_id, str(workspace_dir)],
        capture_output=True,
        text=True,
        timeout=600,
    )
    combined = (proc.stdout + "\n" + proc.stderr).strip()
    passed = proc.returncode == 0 and "f2p=0" in combined and "p2p=0" in combined
    return {
        "passed": passed,
        "score": 1.0 if passed else 0.0,
        "details": combined[-300:] if combined else f"rc={proc.returncode}",
    }


def run_factorial_experiment(
    *,
    arms: Sequence[str] = DEFAULT_ARMS,
    runs: int = 2,
    dry_run: bool = True,
    confirm_spend: bool = False,
    max_spend_usd: float = base_ab.MAX_ALLOWED_SPEND_USD,
    out_dir: Path | str = "/tmp/tr-factorial-dryrun",
    model: str | None = None,
    suite: str = "fixtures",
    swe_dir: Path | str = DEFAULT_SWEBENCH_DIR,
) -> dict[str, Any]:
    """Run cyclic-ordered factorial comparison across selected arms."""
    selected_arms = tuple(arms)
    for a in selected_arms:
        if a not in ARM_SPECS:
            raise ValueError(f"Unknown arm: {a!r}")
    if suite not in ("fixtures", "swebench"):
        raise ValueError(f"Unknown suite: {suite!r}")

    task_pool = list_swebench_instances(swe_dir) if suite == "swebench" else base_ab.TASK_IDS

    if not dry_run:
        if not confirm_spend:
            raise ValueError("Refusing --live run without explicit --confirm-spend flag")
        if max_spend_usd > base_ab.MAX_ALLOWED_SPEND_USD:
            raise ValueError(
                f"Refusing --live run with --max-spend-usd={max_spend_usd} > "
                f"{base_ab.MAX_ALLOWED_SPEND_USD}"
            )
        if not base_ab._find_hermes_bin():
            raise RuntimeError("hermes CLI not found on PATH or ~/.local/bin/hermes for --live")
        if not (os.environ.get("TOOLRECALL_AB_KEY_A") and os.environ.get("TOOLRECALL_AB_KEY_B")):
            raise RuntimeError(
                "TOOLRECALL_AB_KEY_A and TOOLRECALL_AB_KEY_B are required for --live"
            )

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    work_root = out_path / "runs"

    records: list[dict[str, Any]] = []
    cumulative_cost = 0.0
    halted_reason: str | None = None

    for run_idx in range(runs):
        if halted_reason:
            break
        shift = run_idx % len(selected_arms)
        ordered_arms = selected_arms[shift:] + selected_arms[:shift]
        task_id = task_pool[run_idx % len(task_pool)]

        for order_idx, arm in enumerate(ordered_arms):
            if base_ab.should_halt_for_spend(cumulative_cost, max_spend_usd):
                halted_reason = (
                    f"spend_cap_reached (${cumulative_cost:.4f} >= ${max_spend_usd:.2f})"
                )
                break

            run_dir = work_root / f"run_{run_idx:02d}" / arm
            if run_dir.exists():
                shutil.rmtree(run_dir)
            run_dir.mkdir(parents=True, exist_ok=True)

            t0 = time.monotonic()
            if suite == "swebench":
                task = build_swebench_workspace(task_id, run_dir / "workspace", swe_dir=swe_dir)
            else:
                task = base_ab.build_task_workspace(task_id, run_dir / "workspace")

            if dry_run:
                arm_ctx = prepare_factorial_arm_env(arm, run_dir, model=model)
                if suite == "swebench":
                    apply_swebench_gold_patch(task_id, task.workspace_dir, swe_dir=swe_dir)
                else:
                    base_ab._apply_dry_run_solution(task_id, task.workspace_dir)
                spilled_count, pagein_count = _write_dry_run_telemetry(
                    arm_ctx, arm=arm, run_idx=run_idx
                )
            else:
                key_slot = "A" if order_idx % 2 == 0 else "B"
                with tempfile.TemporaryDirectory(prefix="tr_fac_") as sock_dir:
                    sock_path = Path(sock_dir) / "tr.sock"
                    arm_ctx = prepare_factorial_arm_env(
                        arm,
                        run_dir,
                        proxy_port=base_ab.pick_free_port(),
                        socket_path=sock_path,
                        model=model,
                    )
                    spilled_count, pagein_count = _run_live_hermes_factorial(
                        task, arm_ctx, key_slot=key_slot
                    )

            wall_s = round(time.monotonic() - t0, 4)
            grade = (
                grade_swebench_task(task_id, task.workspace_dir, swe_dir=swe_dir)
                if suite == "swebench"
                else base_ab.grade_task(task_id, task.workspace_dir)
            )
            usage = base_ab.parse_proxy_usage_csv(Path(arm_ctx["proxy_usage_csv"]))
            db_m = base_ab.read_state_db_metrics(Path(arm_ctx["state_db"]))
            ws_m = read_working_set_decisions(Path(arm_ctx["ws_decisions_path"]))

            cumulative_cost += float(usage["cost_usd"])
            pagein_rate = (pagein_count / spilled_count) if spilled_count > 0 else 0.0
            records.append(
                {
                    "dry_run": dry_run,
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
                    "ws_eviction_events": ws_m["ws_eviction_events"],
                    "ws_evicted_tokens": ws_m["ws_evicted_tokens"],
                    "ws_refusals": ws_m["ws_refusals"],
                    "wall_s": wall_s,
                    "rubric_passed": bool(grade["passed"]),
                    "rubric_score": float(grade["score"]),
                    "rubric_details": grade["details"],
                }
            )

    summary = summarize_factorial(records, selected_arms)
    jsonl_path = out_path / "results.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")

    md_text = _render_factorial_markdown(
        dry_run=dry_run,
        factorial_summary=summary,
        total_cost_usd=cumulative_cost,
        halted_reason=halted_reason,
    )
    md_path = out_path / "summary.md"
    md_path.write_text(md_text, encoding="utf-8")

    return {
        "dry_run": dry_run,
        "arms": list(selected_arms),
        "records": records,
        "factorial": summary,
        "total_cost_usd": round(cumulative_cost, 6),
        "halted_reason": halted_reason,
        "jsonl_path": str(jsonl_path),
        "summary_path": str(md_path),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unified factorial benchmark harness (replay, dry-run, or live)."
    )
    parser.add_argument(
        "--arms",
        default=",".join(DEFAULT_ARMS),
        help=f"Comma-separated arm names (default: {','.join(DEFAULT_ARMS)})",
    )
    parser.add_argument("--runs", type=int, default=2, help="Runs per arm (default: 2)")
    parser.add_argument(
        "--days",
        type=int,
        default=14,
        help="Lookback days for --replay-db (default: 14)",
    )
    parser.add_argument(
        "--state-db",
        default="~/.hermes/state.db",
        help="Hermes state.db path for --replay-db (default: ~/.hermes/state.db)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--replay-db",
        action="store_true",
        help="Run read-only offline replay over state.db ($0 spend)",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Run hermetic fixture staging + synthetic telemetry ($0 spend; default)",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Run real billed Hermes sessions (requires --confirm-spend)",
    )
    parser.add_argument("--confirm-spend", action="store_true")
    parser.add_argument(
        "--max-spend-usd",
        type=float,
        default=base_ab.MAX_ALLOWED_SPEND_USD,
    )
    parser.add_argument("--out-dir", default="/tmp/tr-factorial-out")
    parser.add_argument("--model", default=base_ab.DEFAULT_LIVE_MODEL)
    parser.add_argument(
        "--suite",
        choices=("fixtures", "swebench"),
        default="fixtures",
        help="Task suite: synthetic fixtures or real SWE-bench Lite (default: fixtures)",
    )
    parser.add_argument(
        "--swe-dir",
        default=str(DEFAULT_SWEBENCH_DIR),
        help="Prepared SWE-bench directory (default: ~/bench-data/swe-dj)",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.replay_db:
        res = run_offline_replay(args.state_db, days=max(0, args.days), out_dir=args.out_dir)
        print("OFFLINE COUNTERFACTUAL REPLAY — NOT BILLED LIVE RUNS")
        for lever, pct in res["reduction_pct"].items():
            print(f"[{lever}] weighted_prompt_tokens={res['totals'][lever]:,} delta={pct:+.2f}%")
        print(f"Wrote {res['json_path']} and {res['md_path']}")
        return 0

    arms = tuple(a.strip() for a in str(args.arms).split(",") if a.strip())
    is_dry = not args.live
    try:
        res = run_factorial_experiment(
            arms=arms,
            runs=max(1, args.runs),
            dry_run=is_dry,
            confirm_spend=args.confirm_spend,
            max_spend_usd=args.max_spend_usd,
            out_dir=args.out_dir,
            model=args.model,
            suite=args.suite,
            swe_dir=args.swe_dir,
        )
    except (ValueError, RuntimeError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    if res["dry_run"]:
        print("DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS")
    for arm in res["arms"]:
        s = res["factorial"]["summary"][arm]
        print(
            f"[{arm}] cost=${s['cost_usd']['median']:.4f} ({s['cost_delta_vs_baseline_pct']:+.1f}%) "
            f"tok={s['prompt_tokens']['median']:,.0f} ({s['prompt_tokens_delta_vs_baseline_pct']:+.1f}%)"
        )
    print(f"Wrote {res['jsonl_path']} and {res['summary_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
