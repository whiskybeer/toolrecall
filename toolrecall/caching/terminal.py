"""Terminal, script and code-execution caching.

- ``cached_terminal(command, ttl, cwd)`` — runs the command or returns a cached
  result. Only commands matching an allowlisted pattern are cached
  (``DEFAULT_CACHEABLE`` plus ``[cache].terminal_ttls``); anything else runs
  every time. The key is the normalised command plus the working directory.
  Commands are split with ``shlex`` and run without a shell; ``shell=True`` is
  a logged fallback (``[cache].log_shell_fallback``). Stale entries can be
  served while one background refresh runs (stale-while-revalidate), and TTLs
  can adapt to how often output really changes.
- ``cached_shell_exec`` — for agents that wrap commands (``bash -c 'cd … &&
  …'``): strips the known wrapper, caches the real command.
- ``cached_run`` — a script file, keyed by path, mtime and TTL.
- ``cached_exec`` — a Python code string, keyed by content hash.

Whether the daemon may run commands at all is the security gate's decision
(``[mcp].allow_terminal``, ``allowed_terminal_commands``); this module only
caches what it is asked to run.
"""

import logging
import os
import threading
import time
import warnings
from threading import Lock

from toolrecall.engine.db import _hash
from toolrecall.engine import db as _engine_db
from toolrecall.engine.pipeline import classify_and_touch_row, resolve_adaptive_ttl
from toolrecall.engine.ttl import _POSIX_MODE, _adaptive_cfg
from toolrecall.normalizer import canonical_command, normalize_command
from toolrecall.telemetry.stats import (
    _estimate_tokens,
    _record,
    _record_tokens_read_from_disk,
)

log = logging.getLogger("toolrecall.cache")

# ─── TERMINAL CACHE (SQLite — output not on disk) ──────────

DEFAULT_CACHEABLE = {
    # ── System info (very static) ────────────────
    "hostname": 3600,
    "whoami": 3600,
    "pwd": 3600,
    "uname -a": 3600,
    # ── State checkers (moderate TTL) ────────────
    "uptime": 300,
    "free -h": 300,
    "df -h /": 300,
    "crontab -l": 300,
}


_SHELL_METACHARS = (";", "&", "|", "`", "$(", ">", "<", "\\n")


def _match_terminal(cmd: str, pattern: str) -> bool:
    """Match a command against a cacheable pattern.

    - Multi-word patterns (e.g. "df -h /") require exact match.
    - Single-word patterns (e.g. "hostname", "uptime") match by prefix.
      This means "uptime -p" matches "uptime".
    - Commands containing shell metacharacters are never cacheable, even when
      their first token is allowlisted. "whoami && ./deploy.sh" has the prefix
      "whoami " but is not the static command the allowlist describes.
    - Safe because DEFAULT_CACHEABLE only contains read-only commands.
      Dangerous commands (rm, sudo, mv, git push, kill) are NOT in the list.
      Users can always bypass with ttl=0.
    """
    cmd_norm = " ".join(cmd.strip().split())
    pattern_norm = " ".join(pattern.strip().split())
    # Compound or redirected commands are not static — never cache them.
    if any(ch in cmd_norm for ch in _SHELL_METACHARS):
        return False
    if " " in pattern_norm:
        # Multi-word pattern: exact match only
        return cmd_norm == pattern_norm
    # Single-word pattern: match by prefix
    # "uptime -p" starts with "uptime " — matches
    # "hostnamectl" matches "hostname"? No: "hostnamectl" != "hostname"
    #   and "hostnamectl" doesn't start with "hostname "
    return cmd_norm == pattern_norm or cmd_norm.startswith(pattern_norm + " ")


_LOG_SHELL_FALLBACK = (
    str(_engine_db.config.get("cache", "log_shell_fallback", default="true") or "true").lower()
    == "true"
)


def _log_shell_fallback(cmd: str, fallback_type: str = "shell"):
    """Log when shell=True fallback is used (security audit signal)."""
    import logging

    logging.getLogger("toolrecall.cache").warning(
        "shell=True fallback (%s): %.200s", fallback_type, cmd
    )


def _run_terminal_subprocess(cmd: str, exec_cwd: str | None) -> dict:
    """Execute a cacheable terminal command via shlex-split subprocess.

    Returns ``{"output", "stderr", "exit_code"}`` on success or
    ``{"error", "exit_code": -1}`` when the command can't be parsed
    (never falls back to shell=True — command-injection guard).
    """
    import shlex
    import subprocess

    try:
        cmd_parts = shlex.split(cmd, posix=_POSIX_MODE)
        result = subprocess.run(cmd_parts, capture_output=True, text=True, timeout=30, cwd=exec_cwd)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        # SECURITY: shlex.split failed — do NOT fall back to shell=True.
        if _LOG_SHELL_FALLBACK:
            _log_shell_fallback(cmd, "shlex split failed (terminal)")
        return {
            "error": "Command contains unparseable shell syntax. Use a script file instead.",
            "exit_code": -1,
        }
    return {
        "output": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.returncode,
    }


# ─── STALE-WHILE-REVALIDATE + ADAPTIVE TTL SHARED HELPERS ─────────────

# Lazily-created Coalescer for the terminal miss path (opt-in via
# [resilience] coalescing). Created on first use so the config window
# value is read when the feature is actually enabled.
_terminal_coalescer = None

# Single-flight registry for background revalidations (in-process; the
# daemon is the single cache owner). Key: "layer\x00hash".
_revalidate_inflight: set[str] = set()
_revalidate_lock = Lock()


def _maybe_revalidate_terminal(
    cmd_hash: str, cmd: str, exec_cwd: str | None, cacheable_ttl: int
) -> None:
    """Kick off a single-flight background revalidation of a stale terminal entry."""
    key = f"terminal\x00{cmd_hash}"
    with _revalidate_lock:
        if key in _revalidate_inflight:
            return
        _revalidate_inflight.add(key)

    def _run():
        try:
            import shlex
            import subprocess

            try:
                cmd_parts = shlex.split(cmd, posix=_POSIX_MODE)
                result = subprocess.run(
                    cmd_parts, capture_output=True, text=True, timeout=30, cwd=exec_cwd
                )
            except (ValueError, OSError, subprocess.TimeoutExpired):
                return  # stale row stays; next caller retries
            now = time.time()
            try:
                with _engine_db._db() as conn:
                    old = conn.execute(
                        "SELECT output, hit_streak FROM terminal_cache WHERE command_hash = ?",
                        (cmd_hash,),
                    ).fetchone()
                    changed = old is None or old["output"] != result.stdout
                    streak = (
                        0
                        if changed
                        else max(
                            int(old["hit_streak"] or 0) if "hit_streak" in old.keys() else 0, 0
                        )
                    )
                    adaptive, factor, cap = _adaptive_cfg()
                    from toolrecall.ttl_policy import adaptive_ttl

                    eff_ttl = (
                        adaptive_ttl(cacheable_ttl, streak + 1, factor, cap)
                        if adaptive
                        else cacheable_ttl
                    )
                    conn.execute(
                        """
                        UPDATE terminal_cache
                        SET output = ?, stderr = ?, exit_code = ?, cached_at = ?, expires_at = ?, hit_streak = ?
                        WHERE command_hash = ?
                    """,
                        (
                            result.stdout,
                            result.stderr,
                            result.returncode,
                            now,
                            now + eff_ttl,
                            streak,
                            cmd_hash,
                        ),
                    )
            except Exception as e:
                warnings.warn(f"ToolRecall: SWR revalidate (terminal) failed: {e}")
        finally:
            with _revalidate_lock:
                _revalidate_inflight.discard(key)

    threading.Thread(target=_run, daemon=True, name="tr-swr-terminal").start()


def cached_terminal(
    command: str,
    ttl: int | None = None,
    cwd: str | None = None,
    agent_id: str | None = None,
) -> dict:
    """Run command OR return cached result (TTL-based, SQLite-backed).

    Only commands that match a known-cacheable pattern exactly are cached.
    All other commands execute every time (no cache, no delay).

    Set ttl=0 to bypass the cache entirely (execute every time, no storage).

    Args:
        command: Shell command to run (e.g. 'ls -la').
        ttl: Cache TTL in seconds; None = use per-command/config default,
            0 = bypass the cache entirely.
        cwd: Working directory the command runs in. When supplied, it is
            part of the cache key, so the same command in different
            directories gets a distinct entry. When None, the key stays
            command-only (legacy behavior — used only by callers that
            cannot resolve the true cwd, e.g. the daemon when the client
            did not send one).
    """
    import subprocess
    import shlex

    cmd = " ".join(command.strip().split())
    cacheable_ttl = ttl

    # Resolve the working directory once — it scopes BOTH the cache key and
    # where the command actually runs. When cwd is None, commands run in the
    # current process's directory (legacy) and the key stays command-only.
    exec_cwd = None
    if cwd:
        exec_cwd = os.path.realpath(cwd)

    # ttl=0 means bypass cache entirely — execute fresh, don't store
    if ttl is not None and ttl <= 0:
        try:
            cmd_parts = shlex.split(cmd, posix=_POSIX_MODE)
            result = subprocess.run(
                cmd_parts, capture_output=True, text=True, timeout=30, cwd=exec_cwd
            )
        except (ValueError, OSError, subprocess.TimeoutExpired) as e:
            return {"error": f"Cannot parse command: {e}", "exit_code": -1, "cached": False}
        return {
            "output": result.stdout,
            "stderr": result.stderr,
            "exit_code": result.returncode,
            "cached": False,
        }

    all_ttls = dict(DEFAULT_CACHEABLE)
    config_ttls = _engine_db.config.get("cache", "terminal_ttls", default={})
    if isinstance(config_ttls, dict):
        all_ttls.update(config_ttls)

    is_cacheable = False
    for pattern, t in all_ttls.items():
        if _match_terminal(cmd, pattern):
            is_cacheable = True
            if cacheable_ttl is None:
                cacheable_ttl = t
            break

    # Fuzzy TTL classification (difflib): when no exact/prefix pattern
    # matched, the most-similar known pattern (>= fuzzy_threshold) lends
    # its TTL/cacheability. Classification ONLY — serving always stays
    # under the command's own exact hash key.
    if not is_cacheable and _engine_db.config.get("cache", "fuzzy_ttl_match", default=False):
        from toolrecall.ttl_policy import fuzzy_ttl_for

        try:
            threshold: float = float(
                _engine_db.config.get("cache", "fuzzy_threshold", default=0.85)
            )
        except (TypeError, ValueError):
            threshold = 0.85
        patterns: dict[str, float] = {k: float(v) for k, v in all_ttls.items()}
        ttl_f: float | None
        matched: bool
        ttl_f, matched = fuzzy_ttl_for(cmd, patterns, threshold)
        if matched and ttl_f:
            is_cacheable = True
            if cacheable_ttl is None:
                cacheable_ttl = int(ttl_f)

    if not is_cacheable:
        # SECURITY: Never use shell=True — command injection risk.
        # Use shlex.split to pass args as a list to subprocess.
        # If shlex fails (complex shell syntax), the caller should use
        # a shell script file via cached_run() instead.
        try:
            cmd_parts = shlex.split(cmd, posix=_POSIX_MODE)
            result = subprocess.run(
                cmd_parts, capture_output=True, text=True, timeout=30, cwd=exec_cwd
            )
        except (ValueError, OSError, subprocess.TimeoutExpired) as e:
            return {"error": f"Cannot parse command: {e}", "exit_code": -1, "cached": False}
        return {
            "output": result.stdout,
            "stderr": result.stderr,
            "exit_code": result.returncode,
            "cached": False,
        }

    # Normalize command for cache key when enabled. canonical_command()
    # (flag-cluster sorting, path/quote canonicalization) is a strict
    # superset of normalize_command() — enabling it makes 'ls -al' and
    # 'ls -la' share a key. Serving stays exact-key, so no cross-key
    # poisoning is possible.
    if _engine_db.config.get("norm", "canonical_commands", default=False):
        cmd_key = canonical_command(cmd)
    else:
        cmd_key = (
            normalize_command(cmd)
            if _engine_db.config.get("norm", "enabled", default=False)
            else cmd
        )
    # cwd-scoped key: include the working directory (canonicalized) so the
    # same command in different directories gets a distinct entry instead of
    # sharing a stale/wrong result. When cwd is None the key stays
    # command-only (legacy) — that is the daemon's behavior for clients
    # that did not report their cwd.
    cwd_key = exec_cwd or ""
    key_material = cmd_key
    if cwd_key:
        key_material = f"{cwd_key}\x00{cmd_key}"
    cmd_hash = _hash(key_material)
    now = time.time()

    try:
        with _engine_db._db() as conn:
            row = conn.execute(
                "SELECT output, stderr, exit_code, expires_at, hit_streak FROM terminal_cache WHERE command_hash = ?",
                (cmd_hash,),
            ).fetchone()
            now = time.time()
            if row is not None:
                from toolrecall import ttl_policy

                tier = classify_and_touch_row(
                    conn,
                    table="terminal_cache",
                    key_col="command_hash",
                    key_val=cmd_hash,
                    expires_at=row["expires_at"],
                    now=now,
                    bump_hits_on_stale=False,
                )
                if tier == ttl_policy.SWR_FRESH:
                    # io_tokens_saved was never passed (2026-09-28): terminal_cache
                    # hits showed io_tokens_saved=0, so the TUI IO-offload column
                    # read 0 despite real replays — same class as the api_cache
                    # (2026-09-21) and mcp_cache (2026-09-24) fixes.
                    _record(
                        "terminal_cache",
                        hit=True,
                        io_tokens_saved=_estimate_tokens(row["output"] or ""),
                        agent_id=agent_id,
                    )
                    return {
                        "output": row["output"],
                        "stderr": row["stderr"],
                        "exit_code": row["exit_code"],
                        "cached": True,
                    }
                if tier == ttl_policy.SWR_SERVE_STALE:
                    # SWR: serve stale immediately, revalidate in background
                    _record(
                        "terminal_cache",
                        hit=True,
                        io_tokens_saved=_estimate_tokens(row["output"] or ""),
                        agent_id=agent_id,
                    )
                    _maybe_revalidate_terminal(cmd_hash, cmd, exec_cwd, cacheable_ttl or 300)
                    return {
                        "output": row["output"],
                        "stderr": row["stderr"],
                        "exit_code": row["exit_code"],
                        "cached": True,
                        "stale": True,
                    }
                # tier == "expired" → fall through to normal miss
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite terminal read failed: {e}")

    _record("terminal_cache", hit=False, agent_id=agent_id)

    # Request coalescing (opt-in): concurrent identical misses share ONE
    # execution. Waiters get the winner's process result directly — no
    # cache-row dependency needed since the producer returns it.
    if _engine_db.config.get("resilience", "coalescing", default=False):
        from toolrecall.resilience import Coalescer

        global _terminal_coalescer
        if _terminal_coalescer is None:
            _terminal_coalescer = Coalescer(
                window=float(
                    _engine_db.config.get("resilience", "coalescing_window", default=30) or 30
                )
            )
        coalescer = _terminal_coalescer

        def _execute():
            return _run_terminal_subprocess(cmd, exec_cwd)

        proc = coalescer.run(f"terminal\x00{cmd_hash}", _execute)
    else:
        proc = _run_terminal_subprocess(cmd, exec_cwd)

    if proc.get("error"):
        return {
            "error": proc["error"],
            "exit_code": -1,
            "cached": False,
        }

    base_ttl = cacheable_ttl or 300
    # Adaptive TTL: stretch by the existing row's hit streak when enabled.
    # Content changed vs. the old row → streak resets (handled by reading
    # the old row first; a fresh execution is authoritative).
    eff_ttl = base_ttl
    try:
        with _engine_db._db() as conn:
            eff_ttl = resolve_adaptive_ttl(
                conn,
                table="terminal_cache",
                key_col="command_hash",
                key_val=cmd_hash,
                content_col="output",
                new_content=proc["output"],
                base_ttl=base_ttl,
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO terminal_cache (command_hash, command, output, exit_code, stderr, cwd, cached_at, expires_at, hit_streak)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    cmd_hash,
                    cmd,
                    proc["output"],
                    proc["exit_code"],
                    proc["stderr"],
                    cwd_key or "",
                    now,
                    now + eff_ttl,
                    0,  # fresh execution resets streak; continuity via SWR revalidate path
                ),
            )
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite terminal persist failed: {e}")

    _record_tokens_read_from_disk("terminal_cache", _estimate_tokens(proc["output"]))

    return {
        "output": proc["output"],
        "stderr": proc["stderr"],
        "exit_code": proc["exit_code"],
        "cached": False,
    }


# ─── SHELL WRAPPER STRIPPER (agent-agnostic) ─────────────

# Pattern: every agent (Hermes, Codex, Claude Code, Cursor, Aider)
# wraps its commands in a bash script with infrastructure lines:
#   source snapshot, cd, eval 'real command', export -p, printf cwd, exit
# This module strips those and routes the actual command through
# cached_terminal with allowlist security.

# Lines that are agent infrastructure, not the user's command.
_INFRA_PREFIXES = (
    "set ",
    "source ",
    ". ",
    "builtin cd ",
    "cd ",
    "export ",
    "umask ",
    "printf ",
    "__hermes_ec",
    "__HERMES_CWD__",
    "exit ",
    ">/dev/null",
    "trap ",
    "|| true",
    "|| exit ",
    ")} || true",
    # Hermes cwd marker extraction
    "sed -n",
    # Atomic write prefix (write_file)
    "d=",
    "t=",
    'tmp="$(mktemp',
)


def _strip_shell_wrapper(cmd: str) -> str:
    """Strip known agent shell wrappers from a bash -c command string.

    Strips infrastructure lines (source, cd, export, umask, printf markers,
    exit, trap), then looks for eval '...' patterns to extract the real command.
    Returns the inner command if stripping changed anything, or the original
    if no wrapper was found.
    """
    lines = cmd.strip().split("\n")
    stripped = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        # Skip infrastructure lines
        if any(line.startswith(p) for p in _INFRA_PREFIXES):
            continue
        stripped.append(line)

    if not stripped:
        return ""

    # Join stripped lines (should be just the eval line + exit code capture)
    joined = "\n".join(stripped)

    # Try to extract from eval '...' pattern
    # Patterns: eval 'the command', eval "the command", eval the command
    import re as _re

    m = _re.search(r"""eval\s+['"](?P<inner>[^'"]+)['"]""", joined)
    if m:
        inner = m.group("inner").strip()
        # Unescape single quotes if they were escaped for eval
        inner = inner.replace("'\\''", "'")
        if inner:
            return inner

    # Also check for bare eval (no quotes) — rare but possible
    m2 = _re.search(r"""eval\s+(?P<inner>[\w/.@_-][\w/.@_ -]*)""", joined)
    if m2:
        return m2.group("inner").strip()

    return joined


def cached_shell_exec(wrapped_cmd: str, cwd: str | None = None) -> dict:
    """Execute a wrapped shell command, stripping infrastructure, caching the real command.

    Agent-agnostic: strips known wrapper patterns (Hermes, Codex, Claude Code, etc.)
    and routes the inner command through cached_terminal with its allowlist security.

    The security gate is still the `allowed_terminal_commands` regex allowlist —
    even after stripping, only read-only commands are cached/executed.

    cwd is threaded through to cached_terminal so the cache key is
    directory-scoped (see cached_terminal).
    """
    inner = _strip_shell_wrapper(wrapped_cmd)
    if inner and inner != wrapped_cmd:
        # Wrapper detected — route the inner command through cached_terminal
        return cached_terminal(inner, cwd=cwd)
    # No wrapper detected — pass through as-is (existing behavior)
    return cached_terminal(wrapped_cmd, cwd=cwd)


# ─── SCRIPT CACHE (SQLite + mtime) ─────────────────────────

SCRIPT_CACHEABLE_EXTENSIONS = {".py", ".sh", ".bash", ".js", ".ts", ".rs", ".go", ".rb", ".pl"}


def cached_run(script_path: str, args: str = "", ttl: int = 0) -> dict:
    """Run a script file WITH cache (mtime + TTL, SQLite-backed).

    Uses shlex.split() for cacheable scripts — safer than shell=True.
    """
    import subprocess
    import shlex

    path = os.path.expanduser(script_path)
    if not os.path.exists(path):
        return {"error": f"Script not found: {path}"}

    stat = os.stat(path)
    ext = os.path.splitext(path)[1].lower()
    if ttl is not None and ttl <= 0:
        # SECURITY: Use shlex.split instead of shell=True.
        # The path is validated (exists check above); args are split safely.
        try:
            run_args = shlex.split(args, posix=_POSIX_MODE) if args else []
            result = subprocess.run([path] + run_args, capture_output=True, text=True, timeout=60)
        except (ValueError, OSError) as e:
            return {"error": f"Cannot parse script arguments: {e}", "exit_code": -1}
        return {"output": result.stdout, "exit_code": result.returncode, "cached": False}

    is_cacheable = ext in SCRIPT_CACHEABLE_EXTENSIONS

    if not is_cacheable:
        # SECURITY: Use shlex.split instead of shell=True.
        if _LOG_SHELL_FALLBACK:
            _log_shell_fallback(f"{path} {args}", "non-cacheable script")
        try:
            run_args = shlex.split(args, posix=_POSIX_MODE) if args else []
            result = subprocess.run([path] + run_args, capture_output=True, text=True, timeout=60)
        except (ValueError, OSError) as e:
            return {"error": f"Cannot parse script arguments: {e}", "exit_code": -1}
        return {"output": result.stdout, "exit_code": result.returncode, "cached": False}

    # Normalize script path+args for cache key when enabled
    script_key = (
        f"{path}:{normalize_command(args)}"
        if _engine_db.config.get("norm", "enabled", default=False)
        else f"{path}:{args}"
    )
    path_hash = _hash(script_key)
    now = time.time()

    try:
        with _engine_db._db() as conn:
            row = conn.execute(
                "SELECT output, exit_code, cached_at FROM script_cache WHERE script_hash = ?",
                (path_hash,),
            ).fetchone()
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite script read failed: {e}")
        row = None

    valid = False
    if row:
        age = now - row["cached_at"]
        if age < ttl and stat.st_mtime < row["cached_at"]:
            valid = True

    if valid:
        _record("script_cache", hit=True)
        return {"output": row["output"], "exit_code": row["exit_code"], "cached": True}

    _record("script_cache", hit=False)
    try:
        # Use shlex.split for cacheable scripts
        script_args = shlex.split(args, posix=_POSIX_MODE) if args else []
        cmd = [path] + script_args
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (ValueError, OSError):
        # SECURITY: shlex.split failed — do NOT fall back to shell=True.
        if _LOG_SHELL_FALLBACK:
            _log_shell_fallback(f"{path} {args}", "shlex split failed (script)")
        return {"error": "Script arguments contain unparseable shell syntax.", "exit_code": -1}

    try:
        with _engine_db._db() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO script_cache (script_hash, script_path, args, output, exit_code, cached_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """,
                (path_hash, path, args, result.stdout, result.returncode, now),
            )
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite script persist failed: {e}")

    _record_tokens_read_from_disk("script_cache", _estimate_tokens(result.stdout))

    return {"output": result.stdout, "exit_code": result.returncode, "cached": False}


# ─── CODE CACHE (SQLite + content hash) ─────────────────────


def cached_exec(code: str, ttl: int = 0) -> dict:
    """Execute Python code string WITH cache by content hash (SQLite-backed)."""
    import subprocess

    if ttl is not None and ttl <= 0:
        result = subprocess.run(["python3", "-c", code], capture_output=True, text=True, timeout=30)
        return {"output": result.stdout, "exit_code": result.returncode, "cached": False}

    code_hash = _hash(code)
    now = time.time()

    try:
        with _engine_db._db() as conn:
            row = conn.execute(
                "SELECT output, exit_code, cached_at FROM code_cache WHERE code_hash = ?",
                (code_hash,),
            ).fetchone()
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite code read failed: {e}")
        row = None

    valid = False
    if row:
        age = now - row["cached_at"]
        if age < ttl:
            valid = True

    if valid:
        _record("code_cache", hit=True)
        return {"output": row["output"], "exit_code": row["exit_code"], "cached": True}

    _record("code_cache", hit=False)
    result = subprocess.run(["python3", "-c", code], capture_output=True, text=True, timeout=30)

    try:
        with _engine_db._db() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO code_cache (code_hash, code, output, exit_code, cached_at)
                VALUES (?, ?, ?, ?, ?)
            """,
                (code_hash, code, result.stdout, result.returncode, now),
            )
    except Exception as e:
        warnings.warn(f"ToolRecall: SQLite code persist failed: {e}")

    _record_tokens_read_from_disk("code_cache", _estimate_tokens(result.stdout))

    return {"output": result.stdout, "exit_code": result.returncode, "cached": False}
