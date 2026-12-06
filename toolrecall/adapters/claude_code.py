# Copyright (c) 2026 Robin Schultka
# SPDX-License-Identifier: MIT
# Source: https://github.com/whiskybeer/toolrecall
"""toolrecall.adapters.claude_code — hook adapter for Claude Code.

Provides two deterministic enhancements for Claude Code sessions:

1. Context Tracker Staleness & Drift Alerts (PostToolUse):
   Claude Code's transcript is append-only from the outside, so external tools
   cannot prune old tool results. However, when an agent executes shell commands
   (e.g. `git checkout`, `sed`, `npm run build`, `make`) or code modifications,
   files previously read into context are modified on disk out-of-band.
   This hook tracks session file reads and, after modifying tools run, checks if
   any in-context file has changed on disk (or is reported stale by the
   ToolRecall daemon's monotonic clock). If drift is detected, it injects
   `additionalContext` alerting Claude to re-read the fresh file before editing.

2. Workstation Security & WAF Gate (PreToolUse):
   When enabled (`TOOLRECALL_CC_WAF=1`), inspects `Bash`, `Write`, and `Edit`
   payloads. Blocks access to `.env` air-gapped secrets and dangerous command
   patterns (e.g. `rm -rf /`, unverified remote shell execution).

Configuration in ~/.claude/settings.json or .claude/settings.json:
  Run `toolrecall hook claude print-config` to generate the settings snippet
  (the command it embeds is resolved to an absolute interpreter/entry point).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from toolrecall.keys import content_digest

try:  # POSIX only; without it concurrent hooks may lose an update (fail-open).
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

_SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".pdf", ".ipynb"}
_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_BLOCKED_COMMAND_PATTERNS = [
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\s+/(?:\s|$|\*)"),
    re.compile(r"\b(curl|wget)\s+[^|&;]+\|\s*(sh|bash)\b"),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),  # fork bomb
]
_SENSITIVE_FILES = {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"}


def _state_dir() -> Path:
    d = os.environ.get("TOOLRECALL_CC_HOOK_DIR") or os.path.join("~", ".toolrecall", "claude-code")
    return Path(os.path.expanduser(d))


def _safe_session(session_id: str) -> str:
    return "".join(c for c in session_id if c.isalnum() or c in "-_")[:128] or "default"


@contextmanager
def _session_state(session_id: str):
    sdir = _state_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    p = sdir / f"{_safe_session(session_id)}.json"
    lock_p = sdir / f"{_safe_session(session_id)}.lock"
    lock_fd = None
    if fcntl:
        try:
            lock_fd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError:
            lock_fd = None
    state: Dict[str, Any] = {"reads": {}, "alerted": {}, "outlined": {}}
    if p.exists():
        try:
            state = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {"reads": {}, "alerted": {}, "outlined": {}}
            state.setdefault("reads", {})
            state.setdefault("alerted", {})
            state.setdefault("outlined", {})
        except (OSError, json.JSONDecodeError):
            state = {"reads": {}, "alerted": {}, "outlined": {}}
    try:
        yield state
        tmp = sdir / f"{p.name}.tmp.{os.getpid()}"
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(str(tmp), str(p))
    finally:
        if fcntl and lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except OSError:
                pass


def _file_info(path: str) -> Optional[Tuple[float, int, str]]:
    """Return (mtime, size, sha256_digest) or None if unreadable/binary."""
    if any(path.endswith(s) for s in _SKIP_SUFFIXES):
        return None
    try:
        st = os.stat(path)
        data = Path(path).read_bytes()
        digest = content_digest(data)
        return float(st.st_mtime), int(st.st_size), digest
    except OSError:
        return None


def _check_stale_files(reads: Dict[str, Any], alerted: Dict[str, Any]) -> List[str]:
    """Identify files in `reads` whose content on disk has diverged."""
    stale_paths = []
    now = time.time()
    for path, meta in list(reads.items()):
        if not os.path.exists(path):
            continue
        try:
            st = os.stat(path)
            # Fast check: mtime or size change
            if st.st_mtime != meta.get("mtime") or st.st_size != meta.get("size"):
                info = _file_info(path)
                if info is not None:
                    _, _, current_digest = info
                    if current_digest != meta.get("digest"):
                        # Content really changed on disk!
                        last_alert = alerted.get(path, 0)
                        # Alert if not yet alerted for this modification
                        if meta.get("mtime") > last_alert or st.st_mtime > last_alert:
                            stale_paths.append(path)
                            alerted[path] = now
        except OSError:
            continue
    return stale_paths


def _check_daemon_stale() -> List[str]:
    """Query ToolRecall daemon for stale files if daemon is reachable."""
    try:
        # (Before 2026-11 this imported a non-existent ``is_healthy``; the
        # ImportError was swallowed, so the daemon list was never merged.)
        from toolrecall.client import context_get_stale, daemon_running

        if daemon_running():
            res = context_get_stale()
            return [e["path"] for e in res.get("stale", []) if "path" in e]
    except Exception:
        pass
    return []


def _check_waf_violation(tool_name: str, tool_input: Dict[str, Any]) -> Optional[str]:
    """Check if command/edit violates security policy."""
    if os.environ.get("TOOLRECALL_CC_WAF") not in ("1", "true", "enforce"):
        return None

    # 1. Path check for sensitive files
    path = tool_input.get("file_path") or tool_input.get("path")
    if isinstance(path, str):
        basename = os.path.basename(path)
        if basename in _SENSITIVE_FILES or any(s in path.split(os.sep) for s in _SENSITIVE_FILES):
            return f"Blocked access to sensitive file: {basename}"

    # 2. Bash command inspection
    if tool_name == "Bash":
        cmd = str(tool_input.get("command") or "")
        for pattern in _BLOCKED_COMMAND_PATTERNS:
            if pattern.search(cmd):
                return f"Blocked dangerous command pattern: {pattern.pattern}"

    return None


def _compact_enabled() -> bool:
    """Opt-in Bash output compaction via TOOLRECALL_CC_COMPACT=1."""
    val = (os.environ.get("TOOLRECALL_CC_COMPACT") or "").strip().lower()
    return val in ("1", "true", "yes", "on")


def _compact_files_enabled() -> bool:
    """Large-file Read outline compaction (explicit env or inherits TOOLRECALL_CC_COMPACT)."""
    explicit = (os.environ.get("TOOLRECALL_CC_COMPACT_FILES") or "").strip().lower()
    if explicit in ("1", "true", "yes", "on"):
        return True
    if explicit in ("0", "false", "no", "off"):
        return False
    return _compact_enabled()


def _build_compact_command(cmd: str, session_id: str) -> str:
    """Wrap a Bash command so stdout/stderr passes through ``toolrecall.compact``."""
    runner = (os.environ.get("TOOLRECALL_CC_COMPACT_RUNNER") or "").strip()
    if not runner:
        runner = default_hook_command()
    env_parts = []
    for k in (
        "TOOLRECALL_CC_COMPACT_THRESHOLD",
        "TOOLRECALL_CC_COMPACT_TARGET",
        "TOOLRECALL_CC_HOOK_DIR",
    ):
        v = os.environ.get(k)
        if v:
            env_parts.append(f"{k}={shlex.quote(v)}")
    prefix = (" ".join(env_parts) + " ") if env_parts else ""
    return f"{prefix}{runner} compact --session {shlex.quote(session_id)} --cmd {shlex.quote(cmd)}"


def _pos_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        n = int(val)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def handle(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Primary hook event dispatcher.

    Returns dict matching Claude Code hook response schema, or None.
    """
    if not isinstance(event, dict):
        return None

    name = event.get("hook_event_name")
    tool = event.get("tool_name") or ""
    sid = str(event.get("session_id") or "default")
    tin = event.get("tool_input") or {}
    cwd = str(event.get("cwd") or "")

    # Reset state on session lifecycle boundaries
    if name in ("SessionStart", "PreCompact"):
        sdir = _state_dir()
        safe_sid = _safe_session(sid)
        p = sdir / f"{safe_sid}.json"
        try:
            p.unlink(missing_ok=True)
        except OSError as exc:
            logging.getLogger("toolrecall.claude_code").debug(
                "could not unlink session state %s: %s", p, exc
            )
        out_sess = sdir / "out" / safe_sid
        if out_sess.exists():
            shutil.rmtree(out_sess, ignore_errors=True)
        return None

    # PreToolUse: Workstation WAF Gate + optional Bash/Read compaction
    if name == "PreToolUse":
        violation = _check_waf_violation(tool, tin)
        if violation:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"ToolRecall WAF: {violation}",
                }
            }

        if tool == "Bash" and _compact_enabled():
            cmd = tin.get("command")
            if isinstance(cmd, str) and cmd.strip() and "compact --session" not in cmd:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "updatedInput": {**tin, "command": _build_compact_command(cmd, sid)},
                    }
                }

        if tool == "Read" and _compact_files_enabled():
            raw_path = tin.get("file_path")
            if isinstance(raw_path, str) and raw_path.strip():
                full_path = os.path.realpath(
                    os.path.join(cwd or ".", os.path.expanduser(raw_path.strip()))
                )
                out_root = os.path.realpath(str(_state_dir() / "out"))
                if not full_path.startswith(out_root + os.sep):
                    start_line = _pos_int(tin.get("offset"))
                    limit = _pos_int(tin.get("limit"))
                    end_line = (start_line or 1) + limit - 1 if limit is not None else None
                    outline_key = f"{full_path}:{start_line}:{end_line}"
                    already_outlined = False
                    with _session_state(sid) as st:
                        outlined = st.setdefault("outlined", {})
                        if outline_key in outlined:
                            already_outlined = True
                            outlined.pop(outline_key, None)
                    if not already_outlined:
                        from toolrecall.compact import maybe_outline_file

                        res_outline = maybe_outline_file(
                            full_path,
                            start_line=start_line,
                            end_line=end_line,
                            out_dir=_state_dir() / "out",
                            session_id=sid,
                            agent_tag="claude-code",
                        )
                        if res_outline is not None:
                            outline_path, outline_lines, _tok_saved = res_outline
                            with _session_state(sid) as st:
                                st.setdefault("outlined", {})[outline_key] = time.time()
                            updated = {**tin, "file_path": str(outline_path)}
                            if "offset" in updated or "limit" in updated:
                                updated["offset"] = 1
                                updated["limit"] = max(50, outline_lines + 5)
                            return {
                                "hookSpecificOutput": {
                                    "hookEventName": "PreToolUse",
                                    "permissionDecision": "allow",
                                    "updatedInput": updated,
                                }
                            }
        return None

    # PostToolUse: Context Tracker Staleness & Drift Alerts
    if name == "PostToolUse":
        # 1. Reads and the agent's own writes: the file's current content is what
        #    Claude has in context, so record it as the fresh baseline. An agent
        #    edit must never be reported as drift (Claude Code itself tells the
        #    model "file state is current in your context" after an Edit).
        if tool == "Read" or tool in _EDIT_TOOLS:
            raw_path = tin.get("file_path") or tin.get("notebook_path")
            if isinstance(raw_path, str) and raw_path:
                full_path = os.path.realpath(os.path.join(cwd or ".", os.path.expanduser(raw_path)))
                out_root = os.path.realpath(str(_state_dir() / "out"))
                if full_path.startswith(out_root + os.sep):
                    return None
                info = _file_info(full_path)
                if info is not None:
                    mtime, size, digest = info
                    with _session_state(sid) as st:
                        st["reads"][full_path] = {
                            "mtime": mtime,
                            "size": size,
                            "digest": digest,
                            "read_at": time.time(),
                        }
                        # Clear any stale alert for this path: Claude has it fresh again
                        st["alerted"].pop(full_path, None)
            return None

        # 2. Out-of-band drift can only come from shell commands
        if tool == "Bash":
            stale_files: List[str] = []
            with _session_state(sid) as st:
                stale_files = _check_stale_files(st["reads"], st["alerted"])

            # The daemon's stale list is global across agents (it tracks reads made
            # through ToolRecall's MCP tools, not this session's Read calls), so
            # merging it can surface files this session never saw. Opt-in only.
            if os.environ.get("TOOLRECALL_CC_DAEMON_STALE") in ("1", "true", "yes"):
                for stale_path in _check_daemon_stale():
                    if stale_path not in stale_files:
                        stale_files.append(stale_path)

            if stale_files:
                file_list = "\n".join(f"  - {f}" for f in stale_files[:5])
                more = f"\n  ... and {len(stale_files) - 5} more" if len(stale_files) > 5 else ""
                alert_text = (
                    f"⚠️ TOOLRECALL STALENESS ALERT: {len(stale_files)} file(s) in your conversation "
                    f"context were modified on disk and are now out of date:\n{file_list}{more}\n"
                    "Your in-context memory for these files is obsolete. Re-read them before "
                    "making further edits to prevent failed patches or syntax errors."
                )
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PostToolUse",
                        "additionalContext": alert_text,
                    }
                }

    return None


def default_hook_command() -> str:
    """Command line Claude Code should run for the hooks.

    Never a bare ``python3``: under pipx the system interpreter cannot import
    toolrecall, and the hook would fail on every tool call. Prefer the
    ``tr-cc-hook`` entry point installed next to this interpreter, else run
    this interpreter itself.
    """
    import shlex

    sibling = Path(sys.executable).parent / ("tr-cc-hook.exe" if os.name == "nt" else "tr-cc-hook")
    if sibling.is_file():
        return shlex.quote(str(sibling))
    return f"{shlex.quote(sys.executable)} -m toolrecall.adapters.claude_code"


def hooks_config(command: Optional[str] = None) -> Dict[str, Any]:
    """Generate configuration block for settings.json."""
    h = [{"type": "command", "command": command or default_hook_command(), "timeout": 15}]
    return {
        "hooks": {
            "PreToolUse": [{"matcher": "Bash|Read|Write|Edit|MultiEdit", "hooks": h}],
            "PostToolUse": [{"matcher": "Read|Bash|Edit|Write|MultiEdit|NotebookEdit", "hooks": h}],
            "PreCompact": [{"hooks": h}],
            "SessionStart": [{"matcher": "compact|clear", "hooks": h}],
        }
    }


def ci_env(port: int = 8569) -> str:
    """Shell snippet for repeated headless runs (CI re-runs, eval/benchmark iteration).

    This is the one measured way ToolRecall saves tokens for Claude Code:
    forward-proxy replay of a task that runs again on the same commit.
    """
    return "\n".join(
        [
            "# ToolRecall replay for repeated headless Claude Code runs (source this file).",
            "# Saves only when the SAME task runs again on the SAME commit with deterministic",
            "# tool output. A new commit changes the first request (no replay). Do not use",
            "# for evals that sample the model: a replayed call returns the earlier answer.",
            f"export ANTHROPIC_BASE_URL=http://127.0.0.1:{port}/t/api.anthropic.com",
            'export ANTHROPIC_CUSTOM_HEADERS="X-ToolRecall-Canonicalize: claude-code"',
            "export PYTHONHASHSEED=0  # stable set/dict order in Python tool output",
            "# Pin MCP servers: connector tools load asynchronously and change the tool list.",
            "TR_CLAUDE_FLAGS=(--strict-mcp-config --mcp-config '{\"mcpServers\":{}}')",
            '# usage: claude -p "<task>" "${TR_CLAUDE_FLAGS[@]}"',
            "# Why did replay stop? Start the proxy with TOOLRECALL_KEY_TRACE_DIR=<dir>,",
            "# then run: toolrecall keytrace <dir>",
        ]
    )


def remote_control_settings() -> Dict[str, Any]:
    """Settings overlay that keeps ``claude remote-control`` on the official endpoint.

    Remote Control refuses any ``ANTHROPIC_BASE_URL`` other than
    ``api.anthropic.com``. When the forward proxy is configured globally in a
    Claude settings file, pass this overlay to the verb -- settings must come
    AFTER the verb (before it, Remote Control refuses to start rather than drop
    them), and ``--settings`` merges, so hooks and MCP servers still load::

        claude remote-control --settings <file> --spawn=same-dir --name <name>

    Sessions spawned this way talk to the official endpoint, so they are not
    cache-replayed through the proxy. That is inherent: the Remote Control
    bridge is Anthropic-mediated.
    """
    return {"env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}}


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["ci-env"]:
        port = int(argv[2]) if len(argv) > 2 and argv[1] == "--port" else 8569
        print(ci_env(port))
        return 0
    if argv[:1] == ["rc-settings"]:
        import argparse

        parser = argparse.ArgumentParser(prog="toolrecall hook claude rc-settings")
        parser.add_argument(
            "--out", metavar="PATH", help="write the overlay here instead of stdout"
        )
        parsed = parser.parse_args(argv[1:])
        body = json.dumps(remote_control_settings(), indent=2)
        if parsed.out:
            target = Path(parsed.out).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body + "\n", encoding="utf-8")
            print(target)
        else:
            print(body)
        return 0
    if argv[:1] == ["print-config"]:
        print(json.dumps(hooks_config(argv[1] if len(argv) > 1 else None), indent=2))
        return 0
    if argv[:1] == ["compact"]:
        import argparse

        from toolrecall.compact import run_and_compact

        parser = argparse.ArgumentParser(prog="toolrecall hook claude compact")
        parser.add_argument("--session", default="default")
        parser.add_argument("--cmd", required=True)
        parsed = parser.parse_args(argv[1:])
        return run_and_compact(
            parsed.cmd,
            session_id=parsed.session,
            out_dir=_state_dir() / "out",
            agent_tag="claude-code",
        )

    try:
        payload = json.load(sys.stdin)
        result = handle(payload)
        if result is not None:
            print(json.dumps(result))
    except Exception:
        # Hard fail-open: hooks must never crash or block agent workflow on unexpected errors
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
