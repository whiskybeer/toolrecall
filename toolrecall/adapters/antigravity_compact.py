# Copyright (c) 2026 Robin Schultka
# SPDX-License-Identifier: MIT
# Source: https://github.com/whiskybeer/toolrecall
"""toolrecall.adapters.antigravity_compact — Antigravity facade over ``toolrecall.compact``.

Preserves all Antigravity-specific environment variable overrides
(``TOOLRECALL_AGY_COMPACT_THRESHOLD``, ``TOOLRECALL_AGY_COMPACT_TARGET``,
``TOOLRECALL_AGY_FILE_THRESHOLD``) and ``agent_tag="antigravity"`` defaults
while delegating the compaction and outline engine to :mod:`toolrecall.compact`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Tuple

from toolrecall.compact import (
    DEFAULT_FILE_OUTLINE_TARGET,
    DEFAULT_FILE_THRESHOLD_CHARS,
    DEFAULT_TARGET_CHARS,
    DEFAULT_THRESHOLD_CHARS,
    build_file_outline,
    classify_command,
    compact_output as _shared_compact_output,
    maybe_outline_file as _shared_maybe_outline_file,
    resolve_file_threshold as _shared_resolve_file_threshold,
    resolve_target as _shared_resolve_target,
    resolve_threshold as _shared_resolve_threshold,
    run_and_compact as _shared_run_and_compact,
)

__all__ = [
    "DEFAULT_THRESHOLD_CHARS",
    "DEFAULT_TARGET_CHARS",
    "DEFAULT_FILE_THRESHOLD_CHARS",
    "DEFAULT_FILE_OUTLINE_TARGET",
    "classify_command",
    "compact_output",
    "run_and_compact",
    "build_file_outline",
    "maybe_outline_file",
]

_AGENT = "antigravity"


def _resolve_threshold() -> int:
    return _shared_resolve_threshold(_AGENT)


def _resolve_target(threshold: int) -> int:
    return _shared_resolve_target(threshold, _AGENT)


def _resolve_file_threshold() -> int:
    return _shared_resolve_file_threshold(_AGENT)


def compact_output(
    cmd: str,
    output: str,
    *,
    exit_code: int = 0,
    threshold: int = DEFAULT_THRESHOLD_CHARS,
    target_chars: int = DEFAULT_TARGET_CHARS,
    out_dir: Optional[Path] = None,
    session_id: str = "default",
) -> Tuple[str, Optional[Path], int]:
    """Compact command output for Antigravity if it exceeds ``threshold``."""
    return _shared_compact_output(
        cmd,
        output,
        exit_code=exit_code,
        threshold=threshold,
        target_chars=target_chars,
        out_dir=out_dir,
        session_id=session_id,
        agent_tag=_AGENT,
    )


def run_and_compact(
    cmd: str, *, session_id: str = "default", out_dir: Optional[Path] = None
) -> int:
    """Execute ``cmd`` via bash, compact stdout+stderr if above threshold, return exact exit code."""
    return _shared_run_and_compact(
        cmd,
        session_id=session_id,
        out_dir=out_dir,
        agent_tag=_AGENT,
    )


def maybe_outline_file(
    full_path: str,
    *,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    out_dir: Path,
    session_id: str = "default",
    threshold: Optional[int] = None,
    target_chars: int = DEFAULT_FILE_OUTLINE_TARGET,
) -> Optional[Tuple[Path, int, int]]:
    """Generate an outline file if the requested ``read_file`` slice exceeds threshold."""
    return _shared_maybe_outline_file(
        full_path,
        start_line=start_line,
        end_line=end_line,
        out_dir=out_dir,
        session_id=session_id,
        threshold=threshold,
        target_chars=target_chars,
        agent_tag=_AGENT,
    )
