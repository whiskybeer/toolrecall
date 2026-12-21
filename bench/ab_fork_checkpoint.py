#!/usr/bin/env python3
"""Fork-from-Checkpoint paired A/B live benchmark harness for ToolRecall Working Set.

Eliminates early-turn trajectory divergence by running one shared trunk per task
up to the active policy's ``trigger_tokens`` (resolved dynamically), saving an
immutable checkpoint (transcript + repo patch + untracked files), and branching
``AB / BA`` alternating pairs from identical state.
"""

from __future__ import annotations

import argparse
import copy
import csv
import datetime as dt
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bench"))

import ab_deepswe  # noqa: E402
import stats_ab  # noqa: E402
from toolrecall import working_set as ws  # noqa: E402
from toolrecall.proxy import working_set_policy as wsp  # noqa: E402

DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_DEEPSWE_DIR = Path.home() / "bench-data" / "deep-swe"

DEEPSWE_TASKS: tuple[str, ...] = (
    "vulture-persistent-analysis-cache",
    "cattrs-partial-structuring-recovery",
    "tomlkit-toml-table-converters",
    "bandit-incremental-cache-control",
    "aiomonitor-task-snapshots-diff",
    "bandit-interprocedural-taint-checks",
    "returns-validated-error-accumulation",
    "boltons-iterutils-window-step",
    "cerberus-schema-registry-merge",
    "click-shell-completion-grouping",
    "cookiecutter-replay-override-merge",
    "croniter-dst-fold-boundary",
    "dask-bag-partition-coalesce",
    "dateutil-rrule-until-tz",
    "diskcache-eviction-tag-index",
    "dunamai-vcs-pattern-fallback",
    "dynaconf-env-nested-override",
    "entrypoints-group-dedup",
    "faker-locale-provider-merge",
    "filelock-timeout-reacquire",
    "flake8-plugin-option-scope",
    "flit-core-sdist-repro-mtime",
    "freezegun-tick-manual-advance",
    "fsspec-memory-glob-depth",
)


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def arm_order_for_index(idx: int) -> tuple[str, str]:
    """Alternate AB / BA order across even and odd task indices."""
    return ("armA", "armB") if idx % 2 == 0 else ("armB", "armA")


def resolve_dynamic_trigger_tokens(
    *,
    provider: str = "openrouter",
    model: str = DEFAULT_MODEL,
) -> int:
    """Resolve trigger_tokens dynamically from env override or active WorkingSetPolicy."""
    env_override = os.environ.get("TOOLRECALL_WORKING_SET_TRIGGER_TOKENS", "").strip()
    if env_override:
        try:
            val = int(env_override)
            if val > 0:
                return val
        except ValueError:
            pass
    is_anthropic = "anthropic" in provider.lower() or "claude" in model.lower()
    cfg = wsp._load_ws_config(is_anthropic=is_anthropic)
    return int(cfg.get("trigger_tokens", 60_000))


def save_checkpoint(
    ckpt_dir: Path,
    *,
    repo_dir: Path,
    base_sha: str,
    messages: Sequence[Mapping[str, Any]],
    model: str,
    resident_tokens: int,
    turn_index: int,
) -> Path:
    """Persist immutable trunk checkpoint (messages + tracked diff + untracked files)."""
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    (ckpt_dir / "messages.json").write_text(
        json.dumps(list(messages), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    diff_out = subprocess.check_output(["git", "diff", "HEAD"], cwd=repo_dir, text=False)
    (ckpt_dir / "tracked.patch").write_bytes(diff_out)

    untracked_raw = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=repo_dir,
        text=False,
    )
    untracked_dir = ckpt_dir / "untracked"
    if untracked_dir.exists():
        shutil.rmtree(untracked_dir)
    untracked_dir.mkdir(parents=True, exist_ok=True)
    untracked_list: list[str] = []
    for raw_rel in untracked_raw.split(b"\x00"):
        if not raw_rel:
            continue
        rel = raw_rel.decode("utf-8", errors="replace")
        src = repo_dir / rel
        if src.is_file():
            dst = untracked_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            untracked_list.append(rel)

    meta = {
        "base_sha": base_sha,
        "model": model,
        "resident_tokens": int(resident_tokens),
        "turn_index": int(turn_index),
        "untracked_files": untracked_list,
    }
    (ckpt_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return ckpt_dir


def restore_checkpoint(
    ckpt_dir: Path,
    *,
    source_repo: Path,
    dest_repo: Path,
) -> list[dict[str, Any]]:
    """Restore byte-identical repo working tree + messages from ``ckpt_dir`` into ``dest_repo``."""
    meta = json.loads((ckpt_dir / "meta.json").read_text(encoding="utf-8"))
    if dest_repo.exists():
        shutil.rmtree(dest_repo)
    subprocess.run(
        ["git", "clone", "--quiet", str(source_repo), str(dest_repo)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "--quiet", str(meta["base_sha"])],
        cwd=dest_repo,
        check=True,
        capture_output=True,
    )
    patch_bytes = (ckpt_dir / "tracked.patch").read_bytes()
    if patch_bytes:
        subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            cwd=dest_repo,
            input=patch_bytes,
            check=True,
            capture_output=True,
        )
    untracked_dir = ckpt_dir / "untracked"
    for rel in meta.get("untracked_files", []):
        src = untracked_dir / rel
        if src.is_file():
            dst = dest_repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    messages = json.loads((ckpt_dir / "messages.json").read_text(encoding="utf-8"))
    return copy.deepcopy(messages)


def scan_transcript_canaries(
    messages: Sequence[Mapping[str, Any]],
    decisions: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    """Scan assistant tool calls for stub imitation, re-opens, and wave counts."""
    evicted_paths: set[str] = set()
    archive_hashes: set[str] = set()
    eviction_waves = 0
    evicted_messages = 0
    saved_tokens = 0
    for d in decisions:
        if d.get("allowed") is True:
            eviction_waves += 1
            evicted_messages += int(d.get("evicted_messages") or 0)
            saved_tokens += int(d.get("saved_tokens") or 0)
        for p in d.get("evicted_paths") or ():
            if isinstance(p, str) and p:
                evicted_paths.add(ws.normalize_path(p))
        for h in d.get("archive_hashes") or ():
            if isinstance(h, str) and h:
                archive_hashes.add(h)

    stub_imitation_count = 0
    reopened_items: set[str] = set()
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or ():
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") if isinstance(fn, dict) else ""
            args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {})
            if "[toolrecall" in args_str or "ws_evicted/" in args_str:
                stub_imitation_count += 1
            for h in archive_hashes:
                if h in args_str:
                    reopened_items.add(f"hash:{h}")
            try:
                args_obj = json.loads(args_str) if args_str.strip().startswith("{") else {}
            except ValueError:
                args_obj = {}
            if isinstance(args_obj, dict):
                for key in ("path", "file_path", "filename"):
                    val = args_obj.get(key)
                    if isinstance(val, str) and val.strip():
                        norm = ws.normalize_path(val)
                        if norm in evicted_paths:
                            reopened_items.add(f"path:{norm}")

    evicted_total = max(len(evicted_paths) + len(archive_hashes), evicted_messages)
    return {
        "stub_imitation_count": stub_imitation_count,
        "reopened": len(reopened_items),
        "evicted_total": evicted_total,
        "eviction_waves": eviction_waves,
        "evicted_messages": evicted_messages,
        "saved_tokens": saved_tokens,
    }


def _git_sha_and_dirty() -> tuple[str, bool]:
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=REPO_ROOT, text=True
            ).strip()
        )
        return sha, dirty
    except Exception:
        return "unknown", False


def _load_openrouter_key() -> str:
    for var in ("OPENROUTER_API_KEY",):
        v = os.environ.get(var, "").strip()
        if v:
            return v
    env_file = Path.home() / ".hermes" / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("OPENROUTER_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _tool_schemas() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a file inside the repository.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "Write content to a file inside the repository.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "edit_file",
                "description": "Replace exact old_text with new_text in a file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "run_command",
                "description": "Run a shell command in the repository root.",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
            },
        },
    ]


def _exec_repo_tool(repo_dir: Path, name: str, args: Mapping[str, Any]) -> str:
    try:
        if name == "read_file":
            rel = str(args.get("path", "")).lstrip("/")
            p = (repo_dir / rel).resolve()
            if not str(p).startswith(str(repo_dir.resolve())):
                return "error: path escapes repo"
            if not p.is_file():
                return f"error: file not found: {rel}"
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            s = max(1, int(args.get("start_line") or 1))
            e = min(len(lines), int(args.get("end_line") or len(lines)))
            return "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))[:40_000]
        if name == "write_file":
            rel = str(args.get("path", "")).lstrip("/")
            p = (repo_dir / rel).resolve()
            if not str(p).startswith(str(repo_dir.resolve())):
                return "error: path escapes repo"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(str(args.get("content", "")), encoding="utf-8")
            return f"wrote {rel}"
        if name == "edit_file":
            rel = str(args.get("path", "")).lstrip("/")
            p = (repo_dir / rel).resolve()
            if not str(p).startswith(str(repo_dir.resolve())) or not p.is_file():
                return f"error: file not found: {rel}"
            text = p.read_text(encoding="utf-8", errors="replace")
            old = str(args.get("old_text", ""))
            new = str(args.get("new_text", ""))
            if old not in text:
                return "error: old_text not found"
            p.write_text(text.replace(old, new, 1), encoding="utf-8")
            return f"edited {rel}"
        if name == "run_command":
            cmd = str(args.get("command", ""))
            proc = subprocess.run(
                ["bash", "-lc", cmd],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                timeout=60,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            return f"exit={proc.returncode}\n{out}"[:30_000]
        return f"error: unknown tool {name}"
    except Exception as exc:
        return f"error: {exc}"


def _run_dry_bundle(out_dir: Path, tasks: Sequence[str], model: str, seed: int) -> int:
    raw = out_dir / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    sha, dirty = _git_sha_and_dirty()
    rng = random.Random(seed)
    expected_run_ids: list[str] = []
    outcomes: list[dict[str, Any]] = []
    usage_rows: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []

    for idx, tid in enumerate(tasks):
        order = arm_order_for_index(idx)
        base_pt = 62_000 + rng.randint(0, 12_000)
        for arm in order:
            rid = f"{tid}_{arm}"
            expected_run_ids.append(rid)
            is_b = arm == "armB"
            pt = int(base_pt * (0.66 if is_b else 1.0))
            fresh = int(pt * (0.20 if is_b else 0.25))
            cost = round((fresh * 0.14 + (pt - fresh) * 0.014) / 1_000_000.0, 6)
            outcomes.append(
                {
                    "task_id": tid,
                    "arm": arm,
                    "run_id": rid,
                    "order": list(order),
                    "solved": True,
                    "timeout": False,
                    "turns": 12,
                    "reopened": 0,
                    "evicted_total": 4 if is_b else 0,
                    "stub_imitation_count": 0,
                }
            )
            usage_rows.append(
                {
                    "run_id": rid,
                    "task_id": tid,
                    "arm": arm,
                    "turn": 1,
                    "prompt_tokens": pt,
                    "fresh_tokens": fresh,
                    "cache_read_tokens": pt - fresh,
                    "cache_write_tokens": fresh,
                    "completion_tokens": 900,
                    "cost_usd": cost,
                    "cache_status": "MISS",
                    "replayed": 0,
                }
            )
            if is_b:
                decisions.append(
                    {
                        "run_id": rid,
                        "task_id": tid,
                        "arm": arm,
                        "evicted_msgs": 4,
                        "cache_bust_tokens": 450,
                    }
                )

    (out_dir / "preregistration.md").write_text(
        f"# Dry-Run Preregistration\n\n- Model: `{model}`\n- Tasks: `{len(tasks)}`\n",
        encoding="utf-8",
    )
    (out_dir / "manifest.json").write_text(
        json.dumps(
            {
                "git_sha": sha,
                "dirty": dirty,
                "dry_run": True,
                "model": model,
                "seed": seed,
                "no_cache_expected": True,
                "expected_run_ids": expected_run_ids,
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (raw / "task_outcomes.jsonl").write_text(
        "\n".join(json.dumps(r) for r in outcomes) + "\n", encoding="utf-8"
    )
    (raw / "working_set_decisions.jsonl").write_text(
        "\n".join(json.dumps(r) for r in decisions) + "\n", encoding="utf-8"
    )
    with (raw / "proxy_usage.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(usage_rows[0].keys()))
        writer.writeheader()
        writer.writerows(usage_rows)

    stats_ab.generate_bundle_summary(out_dir, seed=seed)
    return 0


def _call_proxy_chat(
    proxy_url: str,
    api_key: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{proxy_url}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            **headers,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _start_hermetic_proxy(
    tr_data: Path, port: int, api_key: str, *, with_dedup: bool = False
) -> tuple[subprocess.Popen[str], dict[str, str]]:
    tr_data.mkdir(parents=True, exist_ok=True)
    cache_db = tr_data / "cache.db"
    knowledge_db = tr_data / "knowledge.db"
    agent_home = tr_data / "agent_home"
    agent_home.mkdir(parents=True, exist_ok=True)
    toml_path = tr_data / "toolrecall.toml"
    toml_text = ab_deepswe._build_hermetic_toml(
        tr_data=tr_data,
        cache_db=cache_db,
        knowledge_db=knowledge_db,
        agent_home=agent_home,
        port=port,
        ws_on=True,
        ws_anthropic=False,
    )
    toml_path.write_text(toml_text, encoding="utf-8")

    sock_path = str(tr_data / "toolrecall.sock")
    env = dict(os.environ)
    env["HOME"] = str(tr_data)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["TOOLRECALL_HERMETIC"] = "1"
    env["TOOLRECALL_NO_AUTOSTART"] = "1"
    env["TOOLRECALL_SHIM_DISABLE"] = "1"
    env["TOOLRECALL_SHIM_TAG_SOURCE"] = "never"
    env["TOOLRECALL_CONFIG"] = str(toml_path)
    env["TOOLRECALL_DATA_DIR"] = str(tr_data)
    env["TOOLRECALL_CACHE_DB"] = str(cache_db)
    env["TOOLRECALL_KNOWLEDGE_DB"] = str(knowledge_db)
    env["TOOLRECALL_FORWARD_PORT"] = str(port)
    env["TOOLRECALL_TRANSPORT"] = sock_path
    env["TOOLRECALL_WORKING_SET_STATE"] = str(tr_data / "working_set_state.json")
    env["TOOLRECALL_WORKING_SET_DECISIONS"] = str(tr_data / "working_set_decisions.jsonl")
    env["TOOLRECALL_WORKING_SET_EVICT_DIR"] = str(tr_data / "ws_evicted")
    env["TOOLRECALL_PROXY_USAGE_CSV"] = str(tr_data / "proxy_usage.csv")
    env["TOOLRECALL_FORWARD_WORKING_SET"] = "true"
    env["TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC"] = "false"
    env["TOOLRECALL_FORWARD_DEDUP"] = "true" if with_dedup else "false"
    env["OPENROUTER_API_KEY"] = api_key

    code = (
        "from toolrecall.daemon import run_daemon; "
        f"run_daemon(socket_path={sock_path!r}, foreground=True)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Hermetic proxy exited early ({proc.returncode}): {err[-500:]}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return proc, env
        except OSError:
            time.sleep(0.1)
    proc.terminate()
    raise RuntimeError("Timed out waiting for hermetic proxy")


def _run_agent_turns(
    *,
    proxy_url: str,
    api_key: str,
    model: str,
    repo_dir: Path,
    messages: list[dict[str, Any]],
    headers: Mapping[str, str],
    max_turns: int,
    stop_at_tokens: int | None,
    budget_remaining_usd: float,
    wall_timeout_s: float,
    provider_pin: str = "",
) -> dict[str, Any]:
    t0 = time.monotonic()
    turns_run = 0
    spend_usd = 0.0
    usage_rows: list[dict[str, Any]] = []
    finished = False
    timed_out = False
    last_prompt_tokens = 0
    tools = _tool_schemas()

    for turn_idx in range(1, max_turns + 1):
        if time.monotonic() - t0 > wall_timeout_s:
            timed_out = True
            break
        if spend_usd >= budget_remaining_usd:
            break
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "temperature": 0,
            "top_p": 1,
        }
        if provider_pin:
            payload["provider"] = {"order": [provider_pin], "allow_fallbacks": False}
        try:
            resp = _call_proxy_chat(
                proxy_url,
                api_key,
                payload,
                headers,
                timeout_s=min(180.0, max(15.0, wall_timeout_s - (time.monotonic() - t0))),
            )
        except (TimeoutError, urllib.error.URLError, OSError, ValueError):
            time.sleep(2.0)
            try:
                resp = _call_proxy_chat(
                    proxy_url,
                    api_key,
                    payload,
                    headers,
                    timeout_s=min(180.0, max(15.0, wall_timeout_s - (time.monotonic() - t0))),
                )
            except (TimeoutError, urllib.error.URLError, OSError, ValueError):
                timed_out = True
                break
        turns_run += 1
        usage = resp.get("usage") or {}
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        pt_details = usage.get("prompt_tokens_details") or {}
        cached = int(pt_details.get("cached_tokens") or usage.get("cache_read_input_tokens") or 0)
        fresh = max(0, pt - cached)
        cost = float(usage.get("cost") or 0.0)
        if cost <= 0.0:
            # Conservative fallback estimate if upstream omits usage.cost
            cost = (fresh * 0.25 + cached * 0.025 + ct * 0.50) / 1_000_000.0
        spend_usd += cost
        last_prompt_tokens = pt
        usage_rows.append(
            {
                "turn": turn_idx,
                "prompt_tokens": pt,
                "fresh_tokens": fresh,
                "cache_read_tokens": cached,
                "cache_write_tokens": fresh,
                "completion_tokens": ct,
                "cost_usd": round(cost, 8),
                "cache_status": "MISS",
                "replayed": 0,
                "provider": str(resp.get("provider") or ""),
                "system_fingerprint": str(resp.get("system_fingerprint") or ""),
            }
        )

        choice = (resp.get("choices") or [{}])[0]
        asst_msg = dict(choice.get("message") or {"role": "assistant", "content": ""})
        messages.append(asst_msg)
        tcalls = asst_msg.get("tool_calls") or []
        if not tcalls:
            finished = True
            break
        for tc in tcalls:
            cid = str(tc.get("id") or "")
            fn = tc.get("function") or {}
            tname = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            try:
                args_obj = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except ValueError:
                args_obj = {}
            out = _exec_repo_tool(repo_dir, tname, args_obj)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": cid,
                    "tool_name": tname,
                    "content": out,
                }
            )
        if stop_at_tokens is not None and last_prompt_tokens >= stop_at_tokens:
            break

    return {
        "turns": turns_run,
        "spend_usd": spend_usd,
        "usage_rows": usage_rows,
        "finished": finished,
        "timed_out": timed_out,
        "last_prompt_tokens": last_prompt_tokens,
    }


def _discover_deepswe_tasks(deepswe_dir: Path, count: int) -> list[Path]:
    import tomllib

    tasks_dir = deepswe_dir / "tasks"
    if not tasks_dir.is_dir():
        raise FileNotFoundError(f"DeepSWE tasks dir not found: {tasks_dir}")
    selected: list[Path] = []
    seen: set[str] = set()

    def _is_python_task(p: Path) -> bool:
        toml_p = p / "task.toml"
        if not toml_p.is_file():
            return False
        try:
            meta = tomllib.loads(toml_p.read_text(encoding="utf-8")).get("metadata") or {}
            return str(meta.get("language") or "").lower() == "python"
        except Exception:
            return False

    for name in DEEPSWE_TASKS:
        p = tasks_dir / name
        if p.is_dir() and _is_python_task(p):
            selected.append(p)
            seen.add(name)
    for p in sorted(tasks_dir.iterdir()):
        if p.is_dir() and p.name not in seen and _is_python_task(p):
            selected.append(p)
            seen.add(p.name)
    return selected[:count]


def _grade_deepswe_task(task_dir: Path, repo_dir: Path) -> bool:
    grader = task_dir / "tests" / "grader.py"
    if grader.is_file():
        proc = subprocess.run(
            [sys.executable, str(grader), "--repo", str(repo_dir)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return proc.returncode == 0
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc.returncode == 0


def _run_live_bundle(
    *,
    out_dir: Path,
    task_count: int,
    model: str,
    max_spend_usd: float,
    max_turns: int,
    wall_timeout_s: float,
    with_dedup: bool,
    seed: int,
    task_ids: Sequence[str] | None = None,
    provider_pin: str = "",
) -> int:
    api_key = _load_openrouter_key()
    if not api_key:
        print("ERROR: OPENROUTER_API_KEY not found", file=sys.stderr)
        return 1

    raw = out_dir / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    sha, dirty = _git_sha_and_dirty()
    trigger_tokens = resolve_dynamic_trigger_tokens(provider="openrouter", model=model)
    if task_ids:
        candidate_ids = [t.strip() for t in task_ids if t.strip()]
    else:
        candidate_ids = [
            p.name for p in _discover_deepswe_tasks(DEFAULT_DEEPSWE_DIR, task_count + 8)
        ]

    port = pick_free_port()
    tr_data = Path(tempfile.mkdtemp(prefix="tr_hermetic_"))
    proxy_proc, _ = _start_hermetic_proxy(tr_data, port, api_key, with_dedup=with_dedup)
    proxy_url = f"http://127.0.0.1:{port}"

    total_spend = 0.0
    expected_run_ids: list[str] = []
    outcomes: list[dict[str, Any]] = []
    usage_rows: list[dict[str, Any]] = []
    decisions_all: list[dict[str, Any]] = []
    decisions_file = tr_data / "working_set_decisions.jsonl"
    paired_completed = 0

    try:
        with tempfile.TemporaryDirectory(prefix="tr_fork_live_") as tmp_root_str:
            tmp_root = Path(tmp_root_str)
            for tid in candidate_ids:
                if paired_completed >= task_count or total_spend >= max_spend_usd:
                    break
                try:
                    task = ab_deepswe.load_deepswe_task(DEFAULT_DEEPSWE_DIR, tid)
                    repo_source, deps_venv = ab_deepswe.ensure_task_cache(
                        task, ab_deepswe.DEFAULT_CACHE_DIR
                    )
                except Exception as exc:
                    print(f"[skip {tid}] setup failed: {exc}", flush=True)
                    continue

                trunk_repo = tmp_root / f"{tid}_trunk"
                ab_deepswe.checkout_base_repo(repo_source, task.base_commit_hash, trunk_repo)
                base_sha = task.base_commit_hash

                trunk_msgs: list[dict[str, Any]] = [
                    {
                        "role": "system",
                        "content": (
                            "You are an expert Python software engineer. "
                            "Use tools to inspect, fix, and test the repository."
                        ),
                    },
                    {"role": "user", "content": task.instruction},
                ]
                trunk_headers = {
                    "X-ToolRecall-Run-Id": f"{tid}_trunk",
                    "X-ToolRecall-No-Cache": "1",
                    "X-ToolRecall-No-Working-Set": "1",
                    "X-ToolRecall-No-Dedup": "1",
                }
                trunk_res = _run_agent_turns(
                    proxy_url=proxy_url,
                    api_key=api_key,
                    model=model,
                    repo_dir=trunk_repo,
                    messages=trunk_msgs,
                    headers=trunk_headers,
                    max_turns=max(10, max_turns // 2),
                    stop_at_tokens=trigger_tokens,
                    budget_remaining_usd=max_spend_usd - total_spend,
                    wall_timeout_s=wall_timeout_s,
                    provider_pin=provider_pin,
                )
                total_spend += trunk_res["spend_usd"]
                print(
                    f"[trunk {tid}] turns={trunk_res['turns']} "
                    f"pt={trunk_res['last_prompt_tokens']} "
                    f"fin={trunk_res['finished']} "
                    f"spend=${total_spend:.4f}",
                    flush=True,
                )
                if trunk_res["finished"] or trunk_res["last_prompt_tokens"] < trigger_tokens:
                    patch_p = tmp_root / f"{tid}_trunk.patch"
                    ab_deepswe.extract_agent_patch(trunk_repo, base_sha, patch_p)
                    try:
                        grade = ab_deepswe.grade_deepswe_task(
                            task,
                            repo_source,
                            deps_venv,
                            patch_p,
                            tmp_root / f"{tid}_trunk_grade",
                        )
                        trunk_solved = bool(grade.get("reward", 0) == 1)
                    except Exception as exc:
                        print(f"[warn {tid}_trunk] grader failed: {exc}", flush=True)
                        trunk_solved = False
                    outcomes.append(
                        {
                            "task_id": tid,
                            "arm": "trunk",
                            "run_id": f"{tid}_trunk",
                            "pre_trigger_solved": True,
                            "solved": trunk_solved,
                            "turns": trunk_res["turns"],
                        }
                    )
                    continue

                ckpt_dir = tmp_root / f"{tid}_ckpt"
                save_checkpoint(
                    ckpt_dir,
                    repo_dir=trunk_repo,
                    base_sha=base_sha,
                    messages=trunk_msgs,
                    model=model,
                    resident_tokens=trunk_res["last_prompt_tokens"],
                    turn_index=trunk_res["turns"],
                )

                order = arm_order_for_index(paired_completed)
                for arm in order:
                    if total_spend >= max_spend_usd:
                        break
                    rid = f"{tid}_{arm}"
                    expected_run_ids.append(rid)
                    arm_repo = tmp_root / f"{tid}_{arm}"
                    arm_msgs = restore_checkpoint(
                        ckpt_dir, source_repo=repo_source, dest_repo=arm_repo
                    )
                    headers = {
                        "X-ToolRecall-Run-Id": rid,
                        "X-ToolRecall-No-Cache": "1",
                    }
                    if not with_dedup:
                        headers["X-ToolRecall-No-Dedup"] = "1"
                    if arm == "armA":
                        headers["X-ToolRecall-No-Working-Set"] = "1"

                    dec_offset = decisions_file.stat().st_size if decisions_file.is_file() else 0
                    arm_res = _run_agent_turns(
                        proxy_url=proxy_url,
                        api_key=api_key,
                        model=model,
                        repo_dir=arm_repo,
                        messages=arm_msgs,
                        headers=headers,
                        max_turns=max_turns,
                        stop_at_tokens=None,
                        budget_remaining_usd=max_spend_usd - total_spend,
                        wall_timeout_s=wall_timeout_s,
                        provider_pin=provider_pin,
                    )
                    total_spend += arm_res["spend_usd"]
                    print(
                        f"[{rid}] turns={arm_res['turns']} "
                        f"pt={arm_res['last_prompt_tokens']} "
                        f"to={arm_res['timed_out']} "
                        f"spend=${total_spend:.4f}",
                        flush=True,
                    )

                    arm_decisions: list[dict[str, Any]] = []
                    if decisions_file.is_file():
                        with decisions_file.open("r", encoding="utf-8", errors="replace") as dfh:
                            dfh.seek(dec_offset)
                            for line in dfh:
                                s = line.strip()
                                if s:
                                    try:
                                        obj = json.loads(s)
                                        obj.setdefault("task_id", tid)
                                        obj.setdefault("arm", arm)
                                        obj.setdefault("run_id", rid)
                                        arm_decisions.append(obj)
                                        decisions_all.append(obj)
                                    except ValueError:
                                        pass

                    patch_p = tmp_root / f"{rid}.patch"
                    ab_deepswe.extract_agent_patch(arm_repo, base_sha, patch_p)
                    try:
                        grade = ab_deepswe.grade_deepswe_task(
                            task,
                            repo_source,
                            deps_venv,
                            patch_p,
                            tmp_root / f"{rid}_grade",
                        )
                        solved = bool(grade.get("reward", 0) == 1)
                    except Exception as exc:
                        print(f"[warn {rid}] grader failed: {exc}", flush=True)
                        solved = False
                    canaries = scan_transcript_canaries(arm_msgs, arm_decisions)
                    outcomes.append(
                        {
                            "task_id": tid,
                            "arm": arm,
                            "run_id": rid,
                            "order": list(order),
                            "solved": solved,
                            "timeout": arm_res["timed_out"],
                            "turns": arm_res["turns"],
                            "reopened": canaries["reopened"],
                            "evicted_total": canaries["evicted_total"],
                            "eviction_waves": canaries["eviction_waves"],
                            "evicted_messages": canaries["evicted_messages"],
                            "saved_tokens": canaries["saved_tokens"],
                            "stub_imitation_count": canaries["stub_imitation_count"],
                            "early_timeout_outlier": bool(
                                arm_res["timed_out"] and arm_res["turns"] <= 2
                            ),
                        }
                    )
                    for r in arm_res["usage_rows"]:
                        usage_rows.append({"run_id": rid, "task_id": tid, "arm": arm, **r})
                paired_completed += 1
    finally:
        proxy_proc.terminate()
        try:
            proxy_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proxy_proc.kill()
        shutil.rmtree(tr_data, ignore_errors=True)

    (out_dir / "manifest.json").write_text(
        json.dumps(
            {
                "git_sha": sha,
                "dirty": dirty,
                "dry_run": False,
                "model": model,
                "provider_pin": provider_pin,
                "trigger_tokens": trigger_tokens,
                "with_dedup": with_dedup,
                "seed": seed,
                "no_cache_expected": True,
                "expected_run_ids": expected_run_ids,
                "total_spend_usd": round(total_spend, 6),
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (raw / "task_outcomes.jsonl").write_text(
        "\n".join(json.dumps(r) for r in outcomes) + "\n", encoding="utf-8"
    )
    (raw / "working_set_decisions.jsonl").write_text(
        "\n".join(json.dumps(r) for r in decisions_all) + "\n", encoding="utf-8"
    )
    fieldnames = [
        "run_id",
        "task_id",
        "arm",
        "turn",
        "prompt_tokens",
        "fresh_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "completion_tokens",
        "cost_usd",
        "cache_status",
        "replayed",
        "provider",
        "system_fingerprint",
    ]
    with (raw / "proxy_usage.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(usage_rows)

    stats_ab.generate_bundle_summary(out_dir, seed=seed)
    return 0


def run_preflight_scan(deepswe_dir: Path = DEFAULT_DEEPSWE_DIR) -> int:
    """Zero-cost pre-flight check of cached Python DeepSWE tasks (setup + editable install)."""
    task_dirs = _discover_deepswe_tasks(deepswe_dir, 200)
    ok: list[str] = []
    bad: list[tuple[str, str]] = []
    for task_dir in task_dirs:
        tid = task_dir.name
        work_root = Path(tempfile.mkdtemp(prefix=f"tr_preflight_{tid[:10]}_"))
        try:
            task = ab_deepswe.load_deepswe_task(deepswe_dir, tid)
            repo_source, deps_venv = ab_deepswe.ensure_task_cache(
                task, ab_deepswe.DEFAULT_CACHE_DIR
            )
            checkout = work_root / "app"
            ab_deepswe.checkout_base_repo(repo_source, task.base_commit_hash, checkout)
            venv_py = deps_venv / "bin" / "python"
            if not venv_py.is_file():
                raise RuntimeError(f"missing deps_venv python: {venv_py}")
            # Dry-check editable install (catches missing hatchling/Cython/pdm/flat-layout)
            if (checkout / "pyproject.toml").is_file() or (checkout / "setup.py").is_file():
                uv = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
                proc = subprocess.run(
                    [
                        uv,
                        "pip",
                        "install",
                        "--python",
                        str(venv_py),
                        "--no-deps",
                        "--no-build-isolation",
                        "-e",
                        str(checkout),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                if proc.returncode != 0:
                    err_lines = [
                        ln.strip() for ln in (proc.stderr or proc.stdout).splitlines() if ln.strip()
                    ]
                    msg = next(
                        (
                            ln
                            for ln in err_lines
                            if "Error" in ln or "error:" in ln or "No module named" in ln
                        ),
                        err_lines[-1] if err_lines else f"uv rc={proc.returncode}",
                    )
                    raise RuntimeError(msg)
            ok.append(tid)
            print(f"[OK]   {tid}", flush=True)
        except Exception as exc:
            reason = str(exc).splitlines()[0][:140]
            bad.append((tid, reason))
            print(f"[SKIP] {tid}: {reason}", flush=True)
        finally:
            shutil.rmtree(work_root, ignore_errors=True)
    print(
        f"\nPreflight summary: {len(ok)} OK / {len(bad)} SKIP (total {len(task_dirs)})", flush=True
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fork-from-Checkpoint paired A/B benchmark harness."
    )
    parser.add_argument(
        "--preflight-only",
        action="store_true",
        help="Validate cached DeepSWE task venvs & grade formats ($0, no API calls)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Generate deterministic dry-run bundle ($0)"
    )
    parser.add_argument("--live", action="store_true", help="Execute live billed A/B runs")
    parser.add_argument(
        "--confirm-spend", action="store_true", help="Required safety flag for --live"
    )
    parser.add_argument("--max-spend-usd", type=float, default=3.00, help="Hard spend cap in USD")
    parser.add_argument("--tasks", type=int, default=8, help="Number of paired tasks")
    parser.add_argument(
        "--task-ids",
        default="",
        help="Optional comma-separated explicit task IDs (e.g. preflight-clean subset)",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Pinned model snapshot ID")
    parser.add_argument(
        "--provider",
        default="",
        help="Pin OpenRouter upstream provider slug (sets order=[p], allow_fallbacks=false)",
    )
    parser.add_argument("--max-turns", type=int, default=120, help="Max turns per arm")
    parser.add_argument("--timeout-s", type=float, default=1200.0, help="Wall timeout per arm")
    parser.add_argument(
        "--with-dedup", action="store_true", help="Also enable proxy inline dedup on Arm B"
    )
    parser.add_argument("--seed", type=int, default=42, help="Bootstrap RNG seed")
    parser.add_argument("--out-dir", type=Path, required=False, help="Output bundle directory")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.preflight_only:
        return run_preflight_scan()
    if args.out_dir is None:
        parser.error("--out-dir is required unless --preflight-only is set")

    if args.live and not args.confirm_spend:
        print("ERROR: --live requires --confirm-spend", file=sys.stderr)
        return 2
    if not args.dry_run and not args.live:
        parser.error("Specify --dry-run or --live")

    if args.dry_run:
        tasks = list(DEEPSWE_TASKS[: args.tasks])
        return _run_dry_bundle(args.out_dir, tasks, args.model, args.seed)

    explicit_task_ids = [t.strip() for t in args.task_ids.split(",") if t.strip()] or None
    return _run_live_bundle(
        out_dir=args.out_dir,
        task_count=args.tasks,
        model=args.model,
        max_spend_usd=args.max_spend_usd,
        max_turns=args.max_turns,
        wall_timeout_s=args.timeout_s,
        with_dedup=args.with_dedup,
        seed=args.seed,
        task_ids=explicit_task_ids,
        provider_pin=args.provider.strip(),
    )


if __name__ == "__main__":
    raise SystemExit(main())
