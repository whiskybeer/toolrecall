# Copyright (c) 2026 Robin Schultka
# SPDX-License-Identifier: MIT
# Source: https://github.com/whiskybeer/toolrecall
"""toolrecall.compact — agent-agnostic progressive-disclosure compaction engine.

Reduces context bloat from noisy shell commands and large file reads across
coding agents (Antigravity CLI, Claude Code CLI, OpenCode, etc.):

- **On disk: 100% lossless.** Full command output is saved verbatim under
  ``~/.toolrecall/<agent>/out/<session>/...`` and original files are never
  modified. The agent can read any exact line slice on demand or repeat an
  identical file read to bypass an outline.
- **In context: progressive disclosure (lossy projection).** Instead of
  dumping 10-140 KB of raw stdout or source code into the prompt, emits a
  command-aware summary (grouped ``grep`` hits, ``git diff`` hunks, ``pytest``
  failures, ``find`` directory counts, tracebacks, or head/tail) or a
  structural file outline (Python AST, Markdown headings, JS/TS/Go/Rust/HTML
  landmarks) with exact ``L<start>-L<end>`` line numbers.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DEFAULT_THRESHOLD_CHARS = 4000
DEFAULT_TARGET_CHARS = 2400
DEFAULT_FILE_THRESHOLD_CHARS = 8000
DEFAULT_FILE_OUTLINE_TARGET = 4000
_MAX_LINE_LEN = 200
_BINARY_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".pdf",
    ".mp4",
    ".mp3",
    ".wav",
    ".zip",
    ".gz",
    ".tar",
    ".whl",
    ".so",
    ".pyc",
}

_TEST_RE = re.compile(
    r"\b(pytest|py\.test|unittest|go\s+test|cargo\s+test|npm\s+test|pnpm\s+test|vitest|jest)\b"
)
_SEARCH_RE = re.compile(r"\b(grep|egrep|fgrep|rg|ag)\b")
_SHELL_READ_RE = re.compile(r"\b(sed|awk|cat|head|tail|nl)\b")
_GIT_RE = re.compile(r"(?:^|[;&|]\s*)git\b")
_FS_RE = re.compile(r"\b(ls|find|tree|du)\b")
_PYTHON_RE = re.compile(r"(?:^|[;&|]\s*)(?:uv\s+run\s+)?python3?\b")

_ERROR_LINE_RE = re.compile(
    r"(?:Traceback \(most recent call last\)|^(?:FAILED|ERROR|FAIL:|FATAL|panic:|E\s{3,})|\b(?:Error|Exception|AssertionError):)",
    re.IGNORECASE,
)

_AGENT_ENV_VARS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "antigravity": {
        "threshold": ("TOOLRECALL_AGY_COMPACT_THRESHOLD", "TOOLRECALL_COMPACT_THRESHOLD"),
        "target": ("TOOLRECALL_AGY_COMPACT_TARGET", "TOOLRECALL_COMPACT_TARGET"),
        "file_threshold": ("TOOLRECALL_AGY_FILE_THRESHOLD", "TOOLRECALL_COMPACT_FILE_THRESHOLD"),
    },
    "claude-code": {
        "threshold": ("TOOLRECALL_CC_COMPACT_THRESHOLD", "TOOLRECALL_COMPACT_THRESHOLD"),
        "target": ("TOOLRECALL_CC_COMPACT_TARGET", "TOOLRECALL_COMPACT_TARGET"),
        "file_threshold": ("TOOLRECALL_CC_FILE_THRESHOLD", "TOOLRECALL_COMPACT_FILE_THRESHOLD"),
    },
    "claude": {
        "threshold": ("TOOLRECALL_CC_COMPACT_THRESHOLD", "TOOLRECALL_COMPACT_THRESHOLD"),
        "target": ("TOOLRECALL_CC_COMPACT_TARGET", "TOOLRECALL_COMPACT_TARGET"),
        "file_threshold": ("TOOLRECALL_CC_FILE_THRESHOLD", "TOOLRECALL_COMPACT_FILE_THRESHOLD"),
    },
    "opencode": {
        "threshold": ("TOOLRECALL_OPENCODE_COMPACT_THRESHOLD", "TOOLRECALL_COMPACT_THRESHOLD"),
        "target": ("TOOLRECALL_OPENCODE_COMPACT_TARGET", "TOOLRECALL_COMPACT_TARGET"),
        "file_threshold": (
            "TOOLRECALL_OPENCODE_FILE_THRESHOLD",
            "TOOLRECALL_COMPACT_FILE_THRESHOLD",
        ),
    },
}

_OUTPUT_READ_HINTS: Dict[str, str] = {
    "antigravity": "use read_file with StartLine/EndLine to inspect specific sections",
    "claude-code": "use Read with offset/limit to inspect specific sections",
    "claude": "use Read with offset/limit to inspect specific sections",
    "opencode": "use read with offset/limit to inspect specific sections",
}


def _agent_slug(agent_tag: str) -> str:
    clean = "".join(c for c in (agent_tag or "generic").lower() if c.isalnum() or c in "-_")
    return clean or "generic"


def default_out_dir(agent_tag: str = "generic") -> Path:
    """Resolve the default persisted-output directory for an agent."""
    slug = _agent_slug(agent_tag)
    if slug == "antigravity":
        base = os.environ.get("TOOLRECALL_AGY_HOOK_DIR") or os.path.join(
            "~", ".toolrecall", "antigravity"
        )
        return Path(os.path.expanduser(base)) / "out"
    if slug in ("claude-code", "claude"):
        base = os.environ.get("TOOLRECALL_CC_HOOK_DIR") or os.path.join(
            "~", ".toolrecall", "claude-code"
        )
        return Path(os.path.expanduser(base)) / "out"
    if slug == "opencode":
        base = os.environ.get("TOOLRECALL_OPENCODE_DIR") or os.path.join(
            "~", ".toolrecall", "opencode"
        )
        return Path(os.path.expanduser(base)) / "out"
    return Path(os.path.expanduser(os.path.join("~", ".toolrecall", slug))) / "out"


def _format_outline_hint(agent_tag: str, full_path: str) -> str:
    slug = _agent_slug(agent_tag)
    if slug == "antigravity":
        return (
            f"Use read_file(Path={full_path!r}, StartLine=X, EndLine=Y) to inspect any section.\n"
            "(Re-run the identical read_file call to bypass the outline and read raw lines.)\n\n"
        )
    if slug in ("claude-code", "claude"):
        return (
            f"Use Read(file_path={full_path!r}, offset=X, limit=N) to inspect any section.\n"
            "(Re-run the identical Read call to bypass the outline and read raw lines.)\n\n"
        )
    if slug == "opencode":
        return (
            f"Use read(filePath={full_path!r}, offset=X, limit=N) to inspect any section.\n"
            "(Re-run the identical read call to bypass the outline and read raw lines.)\n\n"
        )
    return (
        f"Use read_file(path={full_path!r}, start_line=X, end_line=Y) to inspect any section.\n"
        "(Re-run the identical read call to bypass the outline and read raw lines.)\n\n"
    )


def classify_command(cmd: str) -> str:
    """Classify a shell command into a compaction family."""
    c = (cmd or "").strip()
    if _TEST_RE.search(c):
        return "tests"
    if _SEARCH_RE.search(c):
        return "search"
    if _GIT_RE.search(c):
        return "git"
    if _SHELL_READ_RE.search(c) and not _GIT_RE.search(c):
        return "shell_read"
    if _FS_RE.search(c):
        return "fs"
    if _PYTHON_RE.search(c):
        return "python"
    return "generic"


def _clip(line: str, limit: int = _MAX_LINE_LEN) -> str:
    if len(line) <= limit:
        return line
    return line[: limit - 1] + "…"


def _head_tail(lines: List[str], budget_chars: int, head_ratio: float = 0.5) -> str:
    """Keep head and tail lines within budget_chars, noting omitted count."""
    if not lines:
        return ""
    head_budget = int(budget_chars * head_ratio)
    tail_budget = budget_chars - head_budget

    head: List[str] = []
    used = 0
    for ln in lines:
        c = _clip(ln)
        if used + len(c) + 1 > head_budget and head:
            break
        head.append(c)
        used += len(c) + 1

    tail: List[str] = []
    used_t = 0
    rem = lines[len(head) :]
    for ln in reversed(rem):
        c = _clip(ln)
        if used_t + len(c) + 1 > tail_budget and tail:
            break
        tail.append(c)
        used_t += len(c) + 1
    tail.reverse()

    omitted = len(lines) - len(head) - len(tail)
    if omitted <= 0:
        return "\n".join(_clip(ln) for ln in lines)
    parts = list(head)
    parts.append(f"... [{omitted} lines omitted] ...")
    parts.extend(tail)
    return "\n".join(parts)


def _compact_search(lines: List[str], budget: int) -> str:
    """Group grep/rg matches by file path, keeping top files + sample hits."""
    grouped: Dict[str, List[str]] = collections.OrderedDict()
    unmatched: List[str] = []

    for ln in lines:
        # Match path:line:content or path:content (avoid splitting Windows/URL colons naively)
        parts = ln.split(":", 2)
        if len(parts) >= 2 and parts[0] and not parts[0].startswith(" ") and len(parts[0]) < 260:
            fpath = parts[0]
            rest = ":".join(parts[1:])
            grouped.setdefault(fpath, []).append(rest)
        else:
            unmatched.append(ln)

    if len(grouped) < 2 and len(unmatched) > len(lines) // 2:
        return _head_tail(lines, budget, head_ratio=0.65)

    # Sort by match count descending so the noisiest/most-relevant files are visible first
    ranked = sorted(grouped.items(), key=lambda kv: len(kv[1]), reverse=True)
    out: List[str] = [f"Matches: {len(lines)} lines across {len(grouped)} file(s):"]
    used = len(out[0]) + 1

    shown_files = 0
    for fpath, hits in ranked:
        header = f"  {fpath} ({len(hits)} match{'es' if len(hits) != 1 else ''}):"
        if used + len(header) + 1 > budget:
            break
        out.append(header)
        used += len(header) + 1
        shown_files += 1
        for h in hits[:2]:
            sample = f"    {_clip(h, 150)}"
            if used + len(sample) + 1 > budget:
                break
            out.append(sample)
            used += len(sample) + 1
        if len(hits) > 2:
            more = f"    ... (+{len(hits) - 2} more in {os.path.basename(fpath)})"
            if used + len(more) + 1 <= budget:
                out.append(more)
                used += len(more) + 1

    if shown_files < len(ranked):
        out.append(f"  ... (+{len(ranked) - shown_files} more files omitted)")
    return "\n".join(out)


def _compact_tests(lines: List[str], budget: int) -> str:
    """Keep failure/error blocks and final summary lines; collapse passing chatter."""
    important_idx: List[int] = []
    for i, ln in enumerate(lines):
        if (
            _ERROR_LINE_RE.search(ln)
            or ln.startswith("===")
            or ln.startswith("___")
            or "failed" in ln.lower()
            or "passed" in ln.lower()
            and ("===" in ln or " in " in ln)
        ):
            important_idx.append(i)

    if not important_idx:
        return _head_tail(lines, budget, head_ratio=0.3)

    # Expand context slightly around error lines (+2 lines after each hit)
    keep = set()
    for i in important_idx:
        for j in range(max(0, i - 1), min(len(lines), i + 3)):
            keep.add(j)
    # Always include last 8 lines (summary)
    for j in range(max(0, len(lines) - 8), len(lines)):
        keep.add(j)

    selected = [lines[i] for i in sorted(keep)]
    if sum(len(s) + 1 for s in selected) <= budget:
        omitted = len(lines) - len(selected)
        prefix = f"[{omitted} passing/verbose test lines omitted]\n" if omitted > 0 else ""
        return prefix + "\n".join(_clip(s) for s in selected)
    return _head_tail(selected, budget, head_ratio=0.4)


def _compact_git(cmd: str, lines: List[str], budget: int) -> str:
    """For git diff/show keep file & hunk headers + sample diff lines; else head/tail."""
    is_diff = (
        "diff" in cmd or "show" in cmd or any(ln.startswith("diff --git ") for ln in lines[:10])
    )
    if not is_diff:
        return _head_tail(lines, budget, head_ratio=0.55)

    out: List[str] = []
    used = 0
    per_file_body = 0
    omitted_body = 0
    for ln in lines:
        if ln.startswith(("diff --git ", "--- ", "+++ ", "@@ ")):
            if omitted_body:
                note = f"  ... ({omitted_body} diff lines omitted)"
                if used + len(note) + 1 <= budget:
                    out.append(note)
                    used += len(note) + 1
                omitted_body = 0
            per_file_body = 0
            c = _clip(ln)
            if used + len(c) + 1 > budget:
                break
            out.append(c)
            used += len(c) + 1
        else:
            if per_file_body < 6:
                c = _clip(ln)
                if used + len(c) + 1 > budget:
                    omitted_body += 1
                    continue
                out.append(c)
                used += len(c) + 1
                per_file_body += 1
            else:
                omitted_body += 1

    if omitted_body:
        out.append(f"  ... ({omitted_body} diff lines omitted)")
    return "\n".join(out) if out else _head_tail(lines, budget)


def _compact_fs(cmd: str, lines: List[str], budget: int) -> str:
    """For find/tree group counts by parent directory; for ls keep head/tail."""
    if re.search(r"\bfind\b", cmd):
        by_dir: Dict[str, List[str]] = collections.OrderedDict()
        for ln in lines:
            s = ln.strip()
            if not s:
                continue
            parent = os.path.dirname(s) or "."
            by_dir.setdefault(parent, []).append(os.path.basename(s))
        if len(by_dir) >= 2:
            ranked = sorted(by_dir.items(), key=lambda kv: len(kv[1]), reverse=True)
            out = [
                f"Entries: {len(lines)} paths across {len(by_dir)} director{'ies' if len(by_dir) != 1 else 'y'}:"
            ]
            used = len(out[0]) + 1
            shown = 0
            for d, items in ranked:
                sample = ", ".join(items[:4])
                more = f", ... (+{len(items) - 4})" if len(items) > 4 else ""
                row = f"  {d}/ ({len(items)}): {_clip(sample + more, 150)}"
                if used + len(row) + 1 > budget:
                    break
                out.append(row)
                used += len(row) + 1
                shown += 1
            if shown < len(ranked):
                out.append(f"  ... (+{len(ranked) - shown} more directories)")
            return "\n".join(out)
    return _head_tail(lines, budget, head_ratio=0.55)


def _compact_python_or_generic(lines: List[str], budget: int) -> str:
    """Keep tracebacks/errors if present alongside head/tail."""
    tb_start = None
    for i, ln in enumerate(lines):
        if "Traceback (most recent call last)" in ln:
            tb_start = i
            break
    if tb_start is not None:
        tb_lines = lines[tb_start:]
        tb_text = _head_tail(tb_lines, int(budget * 0.7), head_ratio=0.3)
        head_budget = max(200, budget - len(tb_text) - 40)
        head_text = (
            _head_tail(lines[:tb_start], head_budget, head_ratio=0.8) if tb_start > 0 else ""
        )
        if head_text:
            return head_text + "\n" + tb_text
        return tb_text
    return _head_tail(lines, budget, head_ratio=0.45)


def compact_output(
    cmd: str,
    output: str,
    *,
    exit_code: int = 0,
    threshold: int = DEFAULT_THRESHOLD_CHARS,
    target_chars: int = DEFAULT_TARGET_CHARS,
    out_dir: Optional[Path] = None,
    session_id: str = "default",
    agent_tag: str = "generic",
    read_hint: Optional[str] = None,
) -> Tuple[str, Optional[Path], int]:
    """Compact command output if it exceeds ``threshold``.

    Returns:
        (final_text, saved_full_path_or_None, est_tokens_saved)
    """
    orig_len = len(output)
    if orig_len <= threshold:
        return output, None, 0

    category = classify_command(cmd)
    lines = output.splitlines()
    budget = max(400, min(target_chars, threshold - 250))

    if category == "search":
        body = _compact_search(lines, budget)
    elif category == "tests":
        body = _compact_tests(lines, budget)
    elif category == "git":
        body = _compact_git(cmd, lines, budget)
    elif category == "fs":
        body = _compact_fs(cmd, lines, budget)
    elif category == "shell_read":
        body = _head_tail(lines, budget, head_ratio=0.5)
    else:
        body = _compact_python_or_generic(lines, budget)

    saved_path: Optional[Path] = None
    if out_dir is not None:
        try:
            safe_sid = "".join(c for c in session_id if c.isalnum() or c in "-_")[:128] or "default"
            sess_dir = out_dir / safe_sid
            sess_dir.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(
                f"{cmd}\n{time.time_ns()}\n".encode("utf-8")
                + output[:512].encode("utf-8", errors="replace")
            ).hexdigest()[:12]
            saved_path = sess_dir / f"{category}_{digest}.txt"
            saved_path.write_text(output, encoding="utf-8", errors="replace")
        except OSError:
            saved_path = None

    saved_chars = orig_len - len(body)
    if saved_chars <= 200:
        return output, None, 0

    pct = int(round(100.0 * saved_chars / orig_len))
    footer_lines = [
        f"\n[toolrecall:compacted {category} | {len(lines)} lines, {orig_len} -> {len(body)} chars (-{pct}%) | exit={exit_code}]"
    ]
    if saved_path is not None:
        hint = read_hint or _OUTPUT_READ_HINTS.get(
            _agent_slug(agent_tag),
            "use read_file with StartLine/EndLine to inspect specific sections",
        )
        footer_lines.append(f"Full output: {saved_path} ({hint})")
    final_text = body + "\n".join(footer_lines) + "\n"
    actual_saved = max(0, orig_len - len(final_text))
    if actual_saved <= 100:
        return output, None, 0
    return final_text, saved_path, actual_saved // 4


def _report_saved_tokens(tokens: int, label: str, *, agent_tag: str = "generic") -> None:
    """Best-effort fire-and-forget telemetry to ToolRecall daemon."""
    if tokens <= 0:
        return
    slug = _agent_slug(agent_tag)
    try:
        from toolrecall.transport import DEFAULT_PATH as _dp
        from toolrecall.transport import TransportClient as _tc

        _tc(_dp).send(
            {"cmd": "dedup_tokens", "tokens": int(tokens), "path": f"{slug}:compact:{label}"},
            timeout=1.0,
        )
    except Exception as exc:
        logging.getLogger("toolrecall.compact").debug("compact telemetry skipped: %s", exc)


def _first_env_int(
    names: List[str], *, min_val: int, max_val: Optional[int] = None
) -> Optional[int]:
    for name in names:
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            continue
        try:
            val = int(raw)
        except ValueError:
            continue
        if val >= min_val and (max_val is None or val < max_val):
            return val
    return None


def resolve_threshold(agent_tag: str = "generic") -> int:
    candidates = list(
        _AGENT_ENV_VARS.get(_agent_slug(agent_tag), {}).get(
            "threshold", ("TOOLRECALL_COMPACT_THRESHOLD",)
        )
    )
    val = _first_env_int(candidates, min_val=500)
    return val if val is not None else DEFAULT_THRESHOLD_CHARS


def resolve_target(threshold: int, agent_tag: str = "generic") -> int:
    candidates = list(
        _AGENT_ENV_VARS.get(_agent_slug(agent_tag), {}).get(
            "target", ("TOOLRECALL_COMPACT_TARGET",)
        )
    )
    val = _first_env_int(candidates, min_val=400, max_val=threshold)
    if val is not None:
        return val
    return min(DEFAULT_TARGET_CHARS, max(400, threshold - 250))


def resolve_file_threshold(agent_tag: str = "generic") -> int:
    candidates = list(
        _AGENT_ENV_VARS.get(_agent_slug(agent_tag), {}).get(
            "file_threshold", ("TOOLRECALL_COMPACT_FILE_THRESHOLD",)
        )
    )
    val = _first_env_int(candidates, min_val=1000)
    return val if val is not None else DEFAULT_FILE_THRESHOLD_CHARS


def run_and_compact(
    cmd: str,
    *,
    session_id: str = "default",
    out_dir: Optional[Path] = None,
    agent_tag: str = "generic",
    threshold: Optional[int] = None,
    target_chars: Optional[int] = None,
) -> int:
    """Execute ``cmd`` via bash, compact stdout+stderr if above threshold, return exact exit code."""
    proc = subprocess.run(
        ["bash", "-c", cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    output = proc.stdout or ""
    eff_threshold = threshold if threshold is not None else resolve_threshold(agent_tag)
    eff_target = (
        target_chars if target_chars is not None else resolve_target(eff_threshold, agent_tag)
    )

    final_text, _saved_path, tokens_saved = compact_output(
        cmd,
        output,
        exit_code=proc.returncode,
        threshold=eff_threshold,
        target_chars=eff_target,
        out_dir=out_dir,
        session_id=session_id,
        agent_tag=agent_tag,
    )
    if tokens_saved > 0:
        _report_saved_tokens(tokens_saved, classify_command(cmd), agent_tag=agent_tag)

    sys.stdout.write(final_text)
    sys.stdout.flush()
    return proc.returncode


def compact_stdin(
    cmd: str,
    *,
    session_id: str = "default",
    out_dir: Optional[Path] = None,
    agent_tag: str = "generic",
    exit_code: int = 0,
    threshold: Optional[int] = None,
    target_chars: Optional[int] = None,
) -> int:
    """Read tool output from stdin, compact if above threshold, write to stdout."""
    output = sys.stdin.read()
    eff_threshold = threshold if threshold is not None else resolve_threshold(agent_tag)
    eff_target = (
        target_chars if target_chars is not None else resolve_target(eff_threshold, agent_tag)
    )

    final_text, _saved_path, tokens_saved = compact_output(
        cmd,
        output,
        exit_code=exit_code,
        threshold=eff_threshold,
        target_chars=eff_target,
        out_dir=out_dir,
        session_id=session_id,
        agent_tag=agent_tag,
    )
    if tokens_saved > 0:
        _report_saved_tokens(tokens_saved, classify_command(cmd), agent_tag=agent_tag)

    sys.stdout.write(final_text)
    sys.stdout.flush()
    return 0


# ─── Large-file structural outline ───────────────────────────────────────────

_CODE_LANDMARK_RE = re.compile(
    r"^\s*(?:"
    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+\w+"
    r"|(?:export\s+)?(?:abstract\s+)?class\s+\w+"
    r"|(?:export\s+)?(?:const|let|var)\s+\w+\s*=\s*(?:async\s+)?(?:\([^)]*\)|[a-zA-Z_]\w*)\s*=>"
    r"|func\s+(?:\([^)]+\)\s+)?\w+"
    r"|type\s+\w+\s+(?:struct|interface)\b"
    r"|(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl)\s+\w+"
    r")"
)
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+)")
_HTML_LANDMARK_RE = re.compile(
    r"^\s*<(?:section|main|header|footer|nav|script|style|h[1-3])\b[^>]*>",
    re.IGNORECASE,
)


def _outline_python(lines: List[str], offset: int, budget: int) -> List[str]:
    """AST-based Python outline with exact 1-based file line numbers."""
    import ast

    src = "\n".join(lines)
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []

    out: List[str] = []
    used = 0
    imports = 0
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports += 1
            continue
        start = getattr(node, "lineno", 1) + offset
        end = getattr(node, "end_lineno", start - offset) + offset
        if isinstance(node, ast.ClassDef):
            row = f"L{start}-L{end}: class {node.name}"
            if used + len(row) + 1 > budget:
                break
            out.append(row)
            used += len(row) + 1
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    ms = item.lineno + offset
                    me = (item.end_lineno or item.lineno) + offset
                    async_kw = "async " if isinstance(item, ast.AsyncFunctionDef) else ""
                    args = [a.arg for a in item.args.args][:5]
                    sig = ", ".join(args) + (", ..." if len(item.args.args) > 5 else "")
                    mrow = f"  L{ms}-L{me}: {async_kw}def {item.name}({sig})"
                    if used + len(mrow) + 1 > budget:
                        break
                    out.append(mrow)
                    used += len(mrow) + 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            async_kw = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
            args = [a.arg for a in node.args.args][:6]
            sig = ", ".join(args) + (", ..." if len(node.args.args) > 6 else "")
            row = f"L{start}-L{end}: {async_kw}def {node.name}({sig})"
            if used + len(row) + 1 > budget:
                break
            out.append(row)
            used += len(row) + 1
    if imports and out:
        out.insert(0, f"({imports} top-level import statement(s))")
    return out


def build_file_outline(
    path: str,
    full_lines: List[str],
    *,
    start_line: int = 1,
    end_line: Optional[int] = None,
    budget: int = DEFAULT_FILE_OUTLINE_TARGET,
) -> str:
    """Build a compact structural outline with exact 1-based line numbers."""
    total = len(full_lines)
    s = max(1, start_line)
    e = min(total, end_line) if end_line is not None else total
    window = full_lines[s - 1 : e]
    offset = s - 1
    ext = os.path.splitext(path)[1].lower()

    entries: List[str] = []
    if ext == ".py":
        entries = _outline_python(window, offset, budget)
    elif ext in (".md", ".markdown", ".rst"):
        used = 0
        for idx, ln in enumerate(window):
            if _MD_HEADING_RE.match(ln):
                row = f"L{offset + idx + 1}: {_clip(ln.strip(), 120)}"
                if used + len(row) + 1 > budget:
                    break
                entries.append(row)
                used += len(row) + 1
    elif ext in (".js", ".ts", ".jsx", ".tsx", ".go", ".rs", ".java", ".c", ".cpp", ".h"):
        used = 0
        for idx, ln in enumerate(window):
            if _CODE_LANDMARK_RE.match(ln):
                row = f"L{offset + idx + 1}: {_clip(ln.strip(), 120)}"
                if used + len(row) + 1 > budget:
                    break
                entries.append(row)
                used += len(row) + 1
    elif ext in (".html", ".htm"):
        used = 0
        for idx, ln in enumerate(window):
            if _HTML_LANDMARK_RE.match(ln):
                row = f"L{offset + idx + 1}: {_clip(ln.strip(), 120)}"
                if used + len(row) + 1 > budget:
                    break
                entries.append(row)
                used += len(row) + 1

    if entries:
        return "\n".join(entries)
    # Fallback: head + tail with line numbers
    numbered = [f"L{offset + idx + 1}: {ln}" for idx, ln in enumerate(window)]
    return _head_tail(numbered, budget, head_ratio=0.55)


def maybe_outline_file(
    full_path: str,
    *,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    out_dir: Path,
    session_id: str = "default",
    threshold: Optional[int] = None,
    target_chars: int = DEFAULT_FILE_OUTLINE_TARGET,
    agent_tag: str = "generic",
    read_hint: Optional[str] = None,
) -> Optional[Tuple[Path, int, int]]:
    """Generate an outline file if the requested file slice exceeds threshold.

    Returns ``(outline_path, outline_line_count, est_tokens_saved)`` or ``None``
    if the read should pass through untouched.
    """
    ext = os.path.splitext(full_path)[1].lower()
    if ext in _BINARY_SUFFIXES:
        return None
    try:
        raw_bytes = Path(full_path).read_bytes()
    except OSError:
        return None
    if b"\x00" in raw_bytes[:4096]:
        return None

    text = raw_bytes.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    total_lines = len(all_lines)
    if total_lines == 0:
        return None

    s = max(1, int(start_line)) if start_line else 1
    # When EndLine is omitted (unbounded read), outline the ENTIRE file so the
    # agent sees functions/sections past line 800 in one shot without paginating.
    e = min(total_lines, int(end_line)) if end_line else total_lines
    slice_text = "\n".join(all_lines[s - 1 : e])
    thresh = threshold if threshold is not None else resolve_file_threshold(agent_tag)
    if len(slice_text) <= thresh:
        return None

    body = build_file_outline(
        full_path,
        all_lines,
        start_line=s,
        end_line=e,
        budget=min(target_chars, max(600, thresh - 400)),
    )
    saved_chars = len(slice_text) - len(body)
    if saved_chars <= 400:
        return None

    pct = int(round(100.0 * saved_chars / max(1, len(slice_text))))
    hint_block = read_hint if read_hint is not None else _format_outline_hint(agent_tag, full_path)
    header = (
        f"[toolrecall:outline {full_path} | lines {s}-{e} of {total_lines} "
        f"({len(slice_text)} -> {len(body)} chars, -{pct}%)]\n" + hint_block
    )
    outline_text = header + body + "\n"
    if len(outline_text) >= len(slice_text) - 200:
        return None

    safe_sid = "".join(c for c in session_id if c.isalnum() or c in "-_")[:128] or "default"
    sess_dir = out_dir / safe_sid
    sess_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{full_path}:{s}:{e}:{len(slice_text)}".encode("utf-8")).hexdigest()[
        :12
    ]
    outline_path = sess_dir / f"outline_{digest}.txt"
    try:
        outline_path.write_text(outline_text, encoding="utf-8")
    except OSError:
        return None

    tokens_saved = (len(slice_text) - len(outline_text)) // 4
    _report_saved_tokens(tokens_saved, "read_file_outline", agent_tag=agent_tag)
    return outline_path, len(outline_text.splitlines()), tokens_saved


def main(argv: Optional[List[str]] = None) -> int:
    """CLI entrypoint for ``toolrecall compact {run,stdin,outline}``."""
    args = argv if argv is not None else sys.argv[1:]
    parser = argparse.ArgumentParser(prog="toolrecall compact")
    sub = parser.add_subparsers(dest="subcmd")

    p_run = sub.add_parser("run", help="Run a shell command and compact verbose output")
    p_run.add_argument("--cmd", required=True)
    p_run.add_argument("--session", default="default")
    p_run.add_argument("--agent", default="generic")
    p_run.add_argument("--out-dir", default=None)
    p_run.add_argument("--threshold", type=int, default=None)
    p_run.add_argument("--target", type=int, default=None)

    p_stdin = sub.add_parser("stdin", help="Compact tool output piped on stdin")
    p_stdin.add_argument("--cmd", default="")
    p_stdin.add_argument("--session", default="default")
    p_stdin.add_argument("--agent", default="generic")
    p_stdin.add_argument("--exit-code", type=int, default=0)
    p_stdin.add_argument("--out-dir", default=None)
    p_stdin.add_argument("--threshold", type=int, default=None)
    p_stdin.add_argument("--target", type=int, default=None)

    p_outline = sub.add_parser("outline", help="Generate a structural outline for a large file")
    p_outline.add_argument("--path", required=True)
    p_outline.add_argument("--start", type=int, default=None)
    p_outline.add_argument("--end", type=int, default=None)
    p_outline.add_argument("--session", default="default")
    p_outline.add_argument("--agent", default="generic")
    p_outline.add_argument("--out-dir", default=None)
    p_outline.add_argument("--threshold", type=int, default=None)

    parsed = parser.parse_args(args)
    if not parsed.subcmd:
        parser.print_help()
        return 1

    out_dir = (
        Path(os.path.expanduser(parsed.out_dir))
        if parsed.out_dir
        else default_out_dir(parsed.agent)
    )

    if parsed.subcmd == "run":
        return run_and_compact(
            parsed.cmd,
            session_id=parsed.session,
            out_dir=out_dir,
            agent_tag=parsed.agent,
            threshold=parsed.threshold,
            target_chars=parsed.target,
        )

    if parsed.subcmd == "stdin":
        return compact_stdin(
            parsed.cmd,
            session_id=parsed.session,
            out_dir=out_dir,
            agent_tag=parsed.agent,
            exit_code=parsed.exit_code,
            threshold=parsed.threshold,
            target_chars=parsed.target,
        )

    if parsed.subcmd == "outline":
        full_path = os.path.realpath(os.path.expanduser(parsed.path))
        res = maybe_outline_file(
            full_path,
            start_line=parsed.start,
            end_line=parsed.end,
            out_dir=out_dir,
            session_id=parsed.session,
            threshold=parsed.threshold,
            agent_tag=parsed.agent,
        )
        if res is None:
            sys.stdout.write(json.dumps({"outlined": False}))
        else:
            outline_path, outline_lines, tokens_saved = res
            sys.stdout.write(
                json.dumps(
                    {
                        "outlined": True,
                        "path": str(outline_path),
                        "lines": outline_lines,
                        "tokens_saved": tokens_saved,
                    }
                )
            )
        sys.stdout.flush()
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
