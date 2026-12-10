#!/usr/bin/env python3
"""Commit0 long-horizon continuous-session crossover benchmark (Hermes & Claude Code).

Evaluates 2 arms across real Commit0 Python library builds (``tinydb`` + ``simpy``):
  1. ``baseline`` : Unmodified default agent with native auto-compaction ON.
  2. ``toolrecall``: Cache-preserving Context Tracker / dedup + high-threshold spill/compaction.

Modes:
  --dry-run (default): $0 LLM spend. Exports Commit0 starter workspaces, stages
      real configs/hooks, applies ``origin/master`` gold files, runs official
      immutable pytest grading, and writes synthetic telemetry clearly marked DRY RUN.
  --live: Requires explicit --confirm-spend and --max-spend-usd <= 15.0.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bench import ab_isolation_spill as base_ab  # noqa: E402
from bench import ab_swebench_sprint as sprint  # noqa: E402
from toolrecall.adapters import claude_code  # noqa: E402

AGENTS: tuple[str, ...] = ("hermes", "claude")
ARMS: tuple[str, ...] = ("baseline", "toolrecall")
DEFAULT_REPOS: tuple[str, ...] = ("tinydb", "simpy")
SESSION_MODES: tuple[str, ...] = ("combined", "per_repo")
DEFAULT_COMMIT0_DIR = Path.home() / "bench-data" / "commit0"
REPO_EXPECTED_TESTS: dict[str, int] = {
    "tinydb": 200,
    "simpy": 139,
    "pyjwt": 259,
    "marshmallow": 1228,
}
REPO_GOLD_REF: dict[str, str] = {
    "tinydb": "origin/master",
    "simpy": "origin/master",
    "pyjwt": "origin/master",
    "marshmallow": "origin/dev",
}
MAX_SPEND_USD = 15.0
DEFAULT_MILESTONE_TIMEOUT = 480
DEFAULT_MAX_TURNS = 50

# Standard Sonnet 4.x list API pricing per token (used for turn-curve apportionment)
_CLAUDE_RATE_FRESH = 3.0e-6
_CLAUDE_RATE_CACHE_WRITE = 3.75e-6
_CLAUDE_RATE_CACHE_READ = 0.30e-6
_CLAUDE_RATE_OUTPUT = 15.0e-6

_TURN_BUCKETS: tuple[tuple[str, int, int | None], ...] = (
    ("1-50", 1, 50),
    ("51-100", 51, 100),
    ("101-150", 101, 150),
    ("151-200", 151, 200),
    ("201+", 201, None),
)


@dataclass(frozen=True)
class MilestoneSpec:
    """One sequential engineering milestone inside a Commit0 repository."""

    milestone_id: str
    repo: str
    idx_in_repo: int
    rel_files: tuple[str, ...]
    test_targets: tuple[str, ...]
    prompt: str


def _pytest_count(summary: str, keyword: str) -> int:
    m = re.search(rf"(\d+)\s+{keyword}\b", summary)
    return int(m.group(1)) if m else 0


def build_commit0_milestones(
    repos_root: Path,
    repos: Sequence[str] = DEFAULT_REPOS,
    *,
    python_exe: str | None = None,
) -> list[MilestoneSpec]:
    """Build ordered implementation milestones for the selected Commit0 repositories."""
    py = python_exe or sys.executable
    tiny_dir = repos_root / "tinydb"
    simpy_dir = repos_root / "simpy"
    milestones: list[MilestoneSpec] = []

    for repo in repos:
        if repo == "tinydb":
            specs = [
                MilestoneSpec(
                    milestone_id="tinydb_1_utils_storages",
                    repo="tinydb",
                    idx_in_repo=0,
                    rel_files=("tinydb/utils.py", "tinydb/storages.py"),
                    test_targets=("tests/test_utils.py", "tests/test_storages.py"),
                    prompt=(
                        f"Work inside repository directory `{tiny_dir}`.\n"
                        "Implement `tinydb/utils.py` (`with_typehint`, `_immutable`, `FrozenDict`, "
                        "`freeze`, `LRUCache`) and `tinydb/storages.py` (`touch`, `Storage`, "
                        "`JSONStorage`, `MemoryStorage`) following existing docstrings/type stubs "
                        "and `tests/`.\nDo NOT edit files inside `tests/`.\nVerify with:\n"
                        f'`PYTHONPATH=. {py} -m pytest -o addopts="" tests/test_utils.py tests/test_storages.py`'
                    ),
                ),
                MilestoneSpec(
                    milestone_id="tinydb_2_mw_ops",
                    repo="tinydb",
                    idx_in_repo=1,
                    rel_files=("tinydb/middlewares.py", "tinydb/operations.py"),
                    test_targets=("tests/test_middlewares.py", "tests/test_operations.py"),
                    prompt=(
                        f"Work inside `{tiny_dir}`.\n"
                        "Implement `tinydb/middlewares.py` (`Middleware`, `CachingMiddleware`) and "
                        "`tinydb/operations.py` (`delete`, `increment`, `decrement`, `add`, "
                        "`subtract`, `set`) following docstrings and `tests/`.\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f'`PYTHONPATH=. {py} -m pytest -o addopts="" tests/test_middlewares.py tests/test_operations.py`'
                    ),
                ),
                MilestoneSpec(
                    milestone_id="tinydb_3_queries",
                    repo="tinydb",
                    idx_in_repo=2,
                    rel_files=("tinydb/queries.py",),
                    test_targets=("tests/test_queries.py",),
                    prompt=(
                        f"Work inside `{tiny_dir}`.\n"
                        "Implement `tinydb/queries.py` (`is_sequence`, `QueryInstance`, "
                        "`QueryLike`, `Query`, `where`) with full comparison, nested field, "
                        "`exists`, `matches`, `search`, `test`, `any`, `all`, `one_of`, `noop`, "
                        "`fragment`, and boolean combinator (`&`, `|`, `~`) behavior.\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f'`PYTHONPATH=. {py} -m pytest -o addopts="" tests/test_queries.py`'
                    ),
                ),
                MilestoneSpec(
                    milestone_id="tinydb_4_table",
                    repo="tinydb",
                    idx_in_repo=3,
                    rel_files=("tinydb/table.py",),
                    test_targets=("tests/test_tables.py",),
                    prompt=(
                        f"Work inside `{tiny_dir}`.\n"
                        "Implement `tinydb/table.py` (`Document`, `Table`: `insert`, "
                        "`insert_multiple`, `all`, `search`, `get`, `contains`, `update`, "
                        "`update_multiple`, `upsert`, `remove`, `truncate`, `count`, "
                        "`clear_cache`, `__len__`, `__iter__`, query caching).\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f'`PYTHONPATH=. {py} -m pytest -o addopts="" tests/test_tables.py`'
                    ),
                ),
                MilestoneSpec(
                    milestone_id="tinydb_5_database",
                    repo="tinydb",
                    idx_in_repo=4,
                    rel_files=("tinydb/database.py", "tinydb/__init__.py", "tinydb/mypy_plugin.py"),
                    test_targets=("tests/test_tinydb.py",),
                    prompt=(
                        f"Work inside `{tiny_dir}`.\n"
                        "Implement `tinydb/database.py` (`TinyDB`), verify exports in "
                        "`tinydb/__init__.py`, and complete `tinydb/mypy_plugin.py` if tested.\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f'`PYTHONPATH=. {py} -m pytest -o addopts="" tests/test_tinydb.py`'
                    ),
                ),
                MilestoneSpec(
                    milestone_id="tinydb_6_full_suite",
                    repo="tinydb",
                    idx_in_repo=5,
                    rel_files=("tinydb/",),
                    test_targets=("tests/",),
                    prompt=(
                        f"Work inside `{tiny_dir}`.\n"
                        "Run the full TinyDB test suite and fix every remaining failure across "
                        "`tinydb/` until all tests pass.\nDo NOT edit files inside `tests/`.\n"
                        f'Run: `PYTHONPATH=. {py} -m pytest -o addopts="" tests/`'
                    ),
                ),
            ]
            milestones.extend(specs)
        elif repo == "simpy":
            specs = [
                MilestoneSpec(
                    milestone_id="simpy_1_events_exc",
                    repo="simpy",
                    idx_in_repo=0,
                    rel_files=("src/simpy/exceptions.py", "src/simpy/events.py"),
                    test_targets=(
                        "tests/test_exceptions.py",
                        "tests/test_event.py",
                        "tests/test_condition.py",
                    ),
                    prompt=(
                        f"Work inside repository directory `{simpy_dir}`.\n"
                        "Implement `src/simpy/exceptions.py` and core event classes in "
                        "`src/simpy/events.py` (`PENDING`, `URGENT`, `NORMAL`, `Event`, "
                        "`Timeout`, `Initialize`, `Process`, `Condition`, `ConditionValue`, "
                        "`AllOf`, `AnyOf`) matching docstrings and `tests/`.\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_exceptions.py tests/test_event.py tests/test_condition.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="simpy_2_core_util",
                    repo="simpy",
                    idx_in_repo=1,
                    rel_files=("src/simpy/core.py", "src/simpy/util.py"),
                    test_targets=(
                        "tests/test_environment.py",
                        "tests/test_timeout.py",
                        "tests/test_process.py",
                        "tests/test_util.py",
                    ),
                    prompt=(
                        f"Work inside `{simpy_dir}`.\n"
                        "Implement `src/simpy/core.py` (`Infinity`, `EmptySchedule`, "
                        "`StopSimulation`, `BoundClass`, `Environment`) and `src/simpy/util.py` "
                        "(`start_delayed`, `subscribe_at`).\nDo NOT edit files inside `tests/`.\n"
                        "Verify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_environment.py tests/test_timeout.py tests/test_process.py tests/test_util.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="simpy_3_interrupts",
                    repo="simpy",
                    idx_in_repo=2,
                    rel_files=(
                        "src/simpy/exceptions.py",
                        "src/simpy/events.py",
                        "src/simpy/core.py",
                    ),
                    test_targets=("tests/test_interrupts.py",),
                    prompt=(
                        f"Work inside `{simpy_dir}`.\n"
                        "Complete `Interrupt`, `Interruption`, and `Process.interrupt` handling "
                        "in `src/simpy/exceptions.py` and `src/simpy/events.py`.\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_interrupts.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="simpy_4_rt",
                    repo="simpy",
                    idx_in_repo=3,
                    rel_files=("src/simpy/rt.py",),
                    test_targets=("tests/test_rt.py",),
                    prompt=(
                        f"Work inside `{simpy_dir}`.\n"
                        "Implement `src/simpy/rt.py` (`RealtimeEnvironment`) matching docstrings "
                        "and `tests/test_rt.py`.\nDo NOT edit files inside `tests/`.\nVerify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_rt.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="simpy_5_resources_core",
                    repo="simpy",
                    idx_in_repo=4,
                    rel_files=("src/simpy/resources/base.py", "src/simpy/resources/resource.py"),
                    test_targets=("tests/test_resources.py",),
                    prompt=(
                        f"Work inside `{simpy_dir}`.\n"
                        "Implement `src/simpy/resources/base.py` (`Put`, `Get`, `BaseResource`) "
                        "and `src/simpy/resources/resource.py` (`Request`, `Release`, "
                        "`PriorityRequest`, `Preempted`, `Resource`, `PriorityResource`, "
                        "`PreemptiveResource`).\nDo NOT edit files inside `tests/`.\nVerify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_resources.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="simpy_6_resources_full",
                    repo="simpy",
                    idx_in_repo=5,
                    rel_files=("src/simpy/resources/container.py", "src/simpy/resources/store.py"),
                    test_targets=("tests/",),
                    prompt=(
                        f"Work inside `{simpy_dir}`.\n"
                        "Implement `src/simpy/resources/container.py` (`Container`, `ContainerPut`, "
                        "`ContainerGet`) and `src/simpy/resources/store.py` (`Store`, `StorePut`, "
                        "`StoreGet`, `FilterStore`, `PriorityItem`, `PriorityStore`), then run "
                        "the full SimPy suite and fix all remaining failures.\n"
                        "Do NOT edit files inside `tests/`.\nRun:\n"
                        f"`PYTHONPATH=src {py} -m pytest --ignore=tests/test_benchmark.py --ignore=tests/test_version.py tests/`"
                    ),
                ),
            ]
            milestones.extend(specs)
        elif repo == "pyjwt":
            jwt_dir = repos_root / "pyjwt"
            specs = [
                MilestoneSpec(
                    milestone_id="pyjwt_1_core_utils",
                    repo="pyjwt",
                    idx_in_repo=0,
                    rel_files=(
                        "jwt/exceptions.py",
                        "jwt/warnings.py",
                        "jwt/types.py",
                        "jwt/utils.py",
                        "jwt/help.py",
                    ),
                    test_targets=(
                        "tests/test_exceptions.py",
                        "tests/test_utils.py",
                        "tests/test_advisory.py",
                    ),
                    prompt=(
                        f"Work inside repository directory `{jwt_dir}`.\n"
                        "Implement `jwt/exceptions.py`, `jwt/warnings.py`, `jwt/types.py`, "
                        "`jwt/utils.py`, and `jwt/help.py` matching existing docstrings, type "
                        "stubs, and `tests/`.\nDo NOT edit files inside `tests/`.\nVerify with:\n"
                        f"`PYTHONPATH=. {py} -m pytest tests/test_exceptions.py tests/test_utils.py tests/test_advisory.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="pyjwt_2_algorithms_jwk",
                    repo="pyjwt",
                    idx_in_repo=1,
                    rel_files=(
                        "jwt/algorithms.py",
                        "jwt/api_jwk.py",
                        "jwt/jwk_set_cache.py",
                        "jwt/jwks_client.py",
                    ),
                    test_targets=(
                        "tests/test_algorithms.py",
                        "tests/test_api_jwk.py",
                        "tests/test_jwks_client.py",
                    ),
                    prompt=(
                        f"Work inside `{jwt_dir}`.\n"
                        "Implement `jwt/algorithms.py`, `jwt/api_jwk.py` (`PyJWK`, `PyJWKSet`, "
                        "`PyJWTSetWithTimestamp`), `jwt/jwk_set_cache.py` (`JWKSetCache`), and "
                        "`jwt/jwks_client.py` (`PyJWKClient`).\nDo NOT edit files inside `tests/`.\n"
                        "Verify with:\n"
                        f"`PYTHONPATH=. {py} -m pytest tests/test_algorithms.py tests/test_api_jwk.py tests/test_jwks_client.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="pyjwt_3_jws_jwt",
                    repo="pyjwt",
                    idx_in_repo=2,
                    rel_files=("jwt/api_jws.py", "jwt/api_jwt.py", "jwt/__init__.py"),
                    test_targets=(
                        "tests/test_api_jws.py",
                        "tests/test_api_jwt.py",
                        "tests/test_jwt.py",
                        "tests/test_compressed_jwt.py",
                    ),
                    prompt=(
                        f"Work inside `{jwt_dir}`.\n"
                        "Implement `jwt/api_jws.py` (`PyJWS`), `jwt/api_jwt.py` (`PyJWT`), and "
                        "exports in `jwt/__init__.py`.\nDo NOT edit files inside `tests/`.\n"
                        "Verify with:\n"
                        f"`PYTHONPATH=. {py} -m pytest tests/test_api_jws.py tests/test_api_jwt.py tests/test_jwt.py tests/test_compressed_jwt.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="pyjwt_4_full_suite",
                    repo="pyjwt",
                    idx_in_repo=3,
                    rel_files=("jwt/",),
                    test_targets=("tests/",),
                    prompt=(
                        f"Work inside `{jwt_dir}`.\n"
                        "Run the full PyJWT test suite and fix every remaining failure across "
                        "`jwt/` until all tests pass.\nDo NOT edit files inside `tests/`.\n"
                        f"Run: `PYTHONPATH=. {py} -m pytest tests/`"
                    ),
                ),
            ]
            milestones.extend(specs)
        elif repo == "marshmallow":
            marsh_dir = repos_root / "marshmallow"
            specs = [
                MilestoneSpec(
                    milestone_id="marshmallow_1_foundations",
                    repo="marshmallow",
                    idx_in_repo=0,
                    rel_files=(
                        "src/marshmallow/exceptions.py",
                        "src/marshmallow/warnings.py",
                        "src/marshmallow/types.py",
                        "src/marshmallow/orderedset.py",
                        "src/marshmallow/error_store.py",
                        "src/marshmallow/utils.py",
                        "src/marshmallow/base.py",
                        "src/marshmallow/class_registry.py",
                    ),
                    test_targets=(
                        "tests/test_exceptions.py",
                        "tests/test_error_store.py",
                        "tests/test_utils.py",
                        "tests/test_registry.py",
                    ),
                    prompt=(
                        f"Work inside repository directory `{marsh_dir}`.\n"
                        "Implement foundation modules under `src/marshmallow/` (`exceptions.py`, "
                        "`warnings.py`, `types.py`, `orderedset.py`, `error_store.py`, `utils.py`, "
                        "`base.py`, `class_registry.py`) matching docstrings and `tests/`.\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_exceptions.py tests/test_error_store.py tests/test_utils.py tests/test_registry.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="marshmallow_2_validate",
                    repo="marshmallow",
                    idx_in_repo=1,
                    rel_files=("src/marshmallow/validate.py",),
                    test_targets=("tests/test_validate.py",),
                    prompt=(
                        f"Work inside `{marsh_dir}`.\n"
                        "Implement `src/marshmallow/validate.py` (`Validator`, `And`, `URL`, "
                        "`Email`, `Range`, `Length`, `Equal`, `Regexp`, `Predicate`, `NoneOf`, "
                        "`OneOf`, `ContainsOnly`, `ContainsNoneOf`).\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_validate.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="marshmallow_3_fields",
                    repo="marshmallow",
                    idx_in_repo=2,
                    rel_files=("src/marshmallow/fields.py",),
                    test_targets=("tests/test_fields.py",),
                    prompt=(
                        f"Work inside `{marsh_dir}`.\n"
                        "Implement `src/marshmallow/fields.py` (`Field`, `Raw`, `Nested`, "
                        "`Pluck`, `List`, `Tuple`, `String`, `UUID`, `Number`, `Integer`, `Float`, "
                        "`Decimal`, `Boolean`, `DateTime`, `NaiveDateTime`, `AwareDateTime`, "
                        "`Time`, `Date`, `TimeDelta`, etc.).\nDo NOT edit files inside `tests/`.\n"
                        "Verify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_fields.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="marshmallow_4_schema_decorators",
                    repo="marshmallow",
                    idx_in_repo=3,
                    rel_files=(
                        "src/marshmallow/decorators.py",
                        "src/marshmallow/schema.py",
                        "src/marshmallow/__init__.py",
                    ),
                    test_targets=(
                        "tests/test_decorators.py",
                        "tests/test_options.py",
                        "tests/test_schema.py",
                    ),
                    prompt=(
                        f"Work inside `{marsh_dir}`.\n"
                        "Implement `src/marshmallow/decorators.py`, `src/marshmallow/schema.py` "
                        "(`SchemaMeta`, `SchemaOpts`, `Schema`), and `src/marshmallow/__init__.py`.\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_decorators.py tests/test_options.py tests/test_schema.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="marshmallow_5_ser_deser",
                    repo="marshmallow",
                    idx_in_repo=4,
                    rel_files=("src/marshmallow/fields.py", "src/marshmallow/schema.py"),
                    test_targets=("tests/test_serialization.py", "tests/test_deserialization.py"),
                    prompt=(
                        f"Work inside `{marsh_dir}`.\n"
                        "Refine serialization and deserialization behavior across `src/marshmallow/` "
                        "so `tests/test_serialization.py` and `tests/test_deserialization.py` pass.\n"
                        "Do NOT edit files inside `tests/`.\nVerify with:\n"
                        f"`PYTHONPATH=src {py} -m pytest tests/test_serialization.py tests/test_deserialization.py`"
                    ),
                ),
                MilestoneSpec(
                    milestone_id="marshmallow_6_full_suite",
                    repo="marshmallow",
                    idx_in_repo=5,
                    rel_files=("src/marshmallow/",),
                    test_targets=("tests/",),
                    prompt=(
                        f"Work inside `{marsh_dir}`.\n"
                        "Run the full Marshmallow test suite and fix every remaining failure across "
                        "`src/marshmallow/` until all tests pass.\nDo NOT edit files inside `tests/`.\n"
                        f"Run: `PYTHONPATH=src {py} -m pytest --ignore=tests/test_version_attributes.py tests/`"
                    ),
                ),
            ]
            milestones.extend(specs)
        else:
            raise ValueError(f"Unsupported Commit0 repo: {repo!r}")
    return milestones


def _extract_tar_bytes(data: bytes, dest: Path) -> None:
    """Extract a ``git archive`` tar stream using Python's ``tarfile`` (WSL1-safe)."""
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, filter="data")
        else:
            tf.extractall(dest)


def prepare_commit0_workspaces(
    arm_dir: Path | str,
    repos: Sequence[str] = DEFAULT_REPOS,
    *,
    commit0_dir: Path | str = DEFAULT_COMMIT0_DIR,
) -> tuple[Path, dict[str, Path]]:
    """Export clean starter Commit0 checkouts (without gold origin/master history)."""
    arm_path = Path(arm_dir)
    repos_root = arm_path / "repos"
    repos_root.mkdir(parents=True, exist_ok=True)
    src_root = Path(commit0_dir)
    workspace_map: dict[str, Path] = {}

    for repo in repos:
        src_repo = src_root / repo
        if not src_repo.is_dir():
            raise FileNotFoundError(f"Commit0 repo not found: {src_repo}")
        dest = repos_root / repo
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)

        arch = subprocess.run(
            ["git", "-C", str(src_repo), "archive", "--format=tar", "HEAD"],
            capture_output=True,
            check=True,
        )
        _extract_tar_bytes(arch.stdout, dest)
        subprocess.run(["git", "-C", str(dest), "init", "-q"], check=True)
        subprocess.run(
            ["git", "-C", str(dest), "config", "user.email", "bench@toolrecall.local"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(dest), "config", "user.name", "Commit0 Bench"],
            check=True,
        )
        subprocess.run(["git", "-C", str(dest), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(dest), "commit", "-q", "-m", f"commit0 starter {repo}"],
            check=True,
        )
        workspace_map[repo] = dest

    return repos_root, workspace_map


def apply_commit0_gold(
    repo: str,
    workspace_dir: Path,
    *,
    commit0_dir: Path | str = DEFAULT_COMMIT0_DIR,
) -> None:
    """Apply official Commit0 gold implementation files for dry-run grader checks."""
    src_repo = Path(commit0_dir) / repo
    gold_ref = REPO_GOLD_REF.get(repo, "origin/master")
    arch = subprocess.run(
        ["git", "-C", str(src_repo), "archive", "--format=tar", gold_ref],
        capture_output=True,
        check=True,
    )
    _extract_tar_bytes(arch.stdout, workspace_dir)


_PYTEST_SUMMARY_RE = re.compile(
    r"\b\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed)\b.*\bin\s+\d",
    re.IGNORECASE,
)


def _extract_pytest_summary(combined: str) -> str:
    """Return the pytest summary line even when trailing stderr warnings follow it."""
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if _PYTEST_SUMMARY_RE.search(ln):
            return ln
    return lines[-1] if lines else ""


def grade_commit0_repo(
    repo: str,
    workspace_dir: Path,
    *,
    commit0_dir: Path | str = DEFAULT_COMMIT0_DIR,
    python_exe: str | None = None,
    timeout: int = 120,
    ignore: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Grade ``workspace_dir`` against unmodified official Commit0 ``tests/``.

    ``ignore`` adds ``--ignore=<path>`` for each entry (relative to the repo).
    The benchmark never passes it: published results grade the full official
    suite. Tests use it to drop simpy's wall-clock ``tests/test_rt.py``, which
    fails under machine load ("Simulation too slow") rather than on code.
    """
    src_tests = Path(commit0_dir) / repo / "tests"
    if not src_tests.is_dir():
        raise FileNotFoundError(f"Official tests not found: {src_tests}")

    py = python_exe or sys.executable
    expected_total = REPO_EXPECTED_TESTS.get(repo, 0)

    with tempfile.TemporaryDirectory(prefix=f"c0_grade_{repo}_") as tmp:
        grade_dir = Path(tmp) / repo
        shutil.copytree(workspace_dir, grade_dir, symlinks=True)
        dest_tests = grade_dir / "tests"
        if dest_tests.exists():
            shutil.rmtree(dest_tests)
        shutil.copytree(src_tests, dest_tests, symlinks=True)

        env = dict(os.environ)
        env["TOOLRECALL_SHIM_DISABLE"] = "1"
        if repo == "tinydb":
            env["PYTHONPATH"] = str(grade_dir)
            cmd = [py, "-m", "pytest", "-o", "addopts=", "--tb=no", "-q", "tests"]
            cmd[3:3] = [f"--ignore={p}" for p in ignore]
        elif repo == "simpy":
            env["PYTHONPATH"] = str(grade_dir / "src")
            cmd = [
                py,
                "-m",
                "pytest",
                "--ignore=tests/test_benchmark.py",
                "--ignore=tests/test_version.py",
                *[f"--ignore={p}" for p in ignore],
                "--tb=no",
                "-q",
                "tests",
            ]
        elif repo == "pyjwt":
            env["PYTHONPATH"] = str(grade_dir)
            cmd = [
                py,
                "-m",
                "pytest",
                *[f"--ignore={p}" for p in ignore],
                "--tb=no",
                "-q",
                "tests",
            ]
        elif repo == "marshmallow":
            env["PYTHONPATH"] = str(grade_dir / "src")
            cmd = [
                py,
                "-m",
                "pytest",
                "--ignore=tests/test_version_attributes.py",
                *[f"--ignore={p}" for p in ignore],
                "--tb=no",
                "-q",
                "tests",
            ]
        else:
            raise ValueError(f"Unsupported Commit0 repo for grading: {repo!r}")

        hung_files: list[str] = []
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(grade_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            # Per-file fallback: isolate hanging test files instead of scoring 0/N.
            base_cmd = cmd[:-1]
            ignored_names = {
                Path(arg.split("=", 1)[1]).name
                for arg in base_cmd
                if arg.startswith("--ignore=")
            }
            test_files = sorted(
                p for p in (grade_dir / "tests").rglob("test_*.py") if p.name not in ignored_names
            )
            p_tot = f_tot = e_tot = s_tot = 0
            per_file_to = max(15, min(45, timeout // max(1, len(test_files))))
            for tf in test_files:
                rel_tf = str(tf.relative_to(grade_dir))
                try:
                    fp = subprocess.run(
                        [*base_cmd, rel_tf],
                        cwd=str(grade_dir),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=per_file_to,
                    )
                    fsum = _extract_pytest_summary((fp.stdout or "") + "\n" + (fp.stderr or ""))
                    p_tot += _pytest_count(fsum, "passed")
                    f_tot += _pytest_count(fsum, "failed")
                    e_tot += _pytest_count(fsum, "errors?")
                    s_tot += _pytest_count(fsum, "skipped")
                except subprocess.TimeoutExpired:
                    hung_files.append(rel_tf)
                    try:
                        co = subprocess.run(
                            [*base_cmd[:3], "--co", "-q", rel_tf],
                            cwd=str(grade_dir),
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        n_collected = sum(
                            1 for ln in (co.stdout or "").splitlines() if "::" in ln
                        )
                    except subprocess.TimeoutExpired:
                        n_collected = 0
                    if n_collected > 0:
                        f_tot += n_collected
                    else:
                        e_tot += 1
            if not hung_files and not any((p_tot, f_tot, e_tot, s_tot)):
                return {
                    "repo": repo,
                    "passed": 0,
                    "failed": expected_total,
                    "errors": 1,
                    "skipped": 0,
                    "expected_total": expected_total,
                    "pass_pct": 0.0,
                    "collection_error": True,
                    "timed_out": True,
                    "hung_files": hung_files,
                }
            denom = max(1, expected_total, p_tot + f_tot + e_tot)
            return {
                "repo": repo,
                "passed": p_tot,
                "failed": f_tot,
                "errors": e_tot,
                "skipped": s_tot,
                "expected_total": denom,
                "pass_pct": round(100.0 * p_tot / denom, 2),
                "collection_error": p_tot == 0 and e_tot > 0,
                "timed_out": bool(hung_files),
                "hung_files": hung_files,
            }

    summary = _extract_pytest_summary(combined)
    passed = _pytest_count(summary, "passed")
    failed = _pytest_count(summary, "failed")
    errors = _pytest_count(summary, "errors?")
    skipped = _pytest_count(summary, "skipped")
    collection_error = (rc in (2, 3, 4)) or (passed == 0 and errors > 0)
    if collection_error:
        passed = 0
    else:
        # REPO_EXPECTED_TESTS is the count at the pinned upstream commit; a
        # local checkout or pytest version can collect more (tinydb gold
        # collects 201 here). Grade against what pytest actually ran so
        # pass_pct never exceeds 100% and "N/N" means every test passed.
        # Skips are environment-dependent (commit0's tinydb skips its YAML
        # tests when the `yaml` extra is absent) and are not a grading result,
        # so only what actually executed may enter the denominator. Otherwise
        # "N/N" is unreachable in any environment with an optional dependency
        # missing.
        graded = passed + failed + errors
        # With ``ignore`` the pinned count describes a suite this run did not
        # grade, so only what pytest actually ran is the denominator.
        expected_total = graded if ignore else max(expected_total, graded)
    denom = max(1, expected_total)
    pass_pct = round(100.0 * passed / denom, 2)
    return {
        "repo": repo,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "expected_total": expected_total,
        "pass_pct": pass_pct,
        "collection_error": collection_error,
        "timed_out": False,
    }


def prepare_commit0_arm_env(
    agent: str,
    arm: str,
    arm_dir: Path | str,
    repos_root: Path | str,
    *,
    proxy_port: int | None = None,
    socket_path: Path | str | None = None,
    model: str | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    working_set_only: bool = False,
    hermes_provider: str | None = None,
    hermes_context_length: int | None = None,
    ws_trigger_tokens: int | None = None,
    ws_target_tokens: int | None = None,
    ws_min_batch_tokens: int | None = None,
) -> dict[str, Any]:
    """Create isolated per-arm configs, hooks, and env vars for Commit0 crossover."""
    if agent not in AGENTS:
        raise ValueError(f"Unknown agent: {agent!r}")
    if arm not in ARMS:
        raise ValueError(f"Unknown arm: {arm!r}")

    base = Path(arm_dir)
    base.mkdir(parents=True, exist_ok=True)
    tr_enabled = arm == "toolrecall"
    legacy_extras = tr_enabled and not working_set_only

    if agent == "hermes":
        port = proxy_port if proxy_port is not None else base_ab.pick_free_port()
        sock_path = (
            Path(socket_path)
            if socket_path is not None
            else Path(tempfile.gettempdir()) / f"tr_c0_h_{os.getpid()}_{arm}.sock"
        )
        agent_home = base / "hermes_home"
        tr_home = base / "tr_home"
        tr_data = tr_home / ".toolrecall"
        tr_cfg_dir = base / "toolrecall_cfg"
        compact_out = tr_data / "compact_out"
        for d in (agent_home, tr_home, tr_data, tr_cfg_dir, compact_out):
            d.mkdir(parents=True, exist_ok=True)

        base_ab._write_text(agent_home / "AGENTS.md", base_ab.BASELINE_AGENTS_MD)
        resolved_model = (
            model or os.environ.get("TOOLRECALL_AB_MODEL") or base_ab.DEFAULT_LIVE_MODEL
        )
        local_llm = os.environ.get("TR_LOCAL_LLM", "").strip()
        proxy_base_url = f"http://127.0.0.1:{port}/v1"
        hermes_cfg_path = agent_home / "config.yaml"
        if local_llm:
            local_ctx = int(
                hermes_context_length
                if hermes_context_length is not None
                else os.environ.get("TR_LOCAL_CTX", "131072")
            )
            cfg_lines = [
                "model:",
                f"  default: {json.dumps(resolved_model)}",
                '  provider: "local"',
                "providers:",
                "  local:",
                f"    api: {json.dumps(proxy_base_url)}",
                "    key_env: OPENROUTER_API_KEY",
                "    transport: chat_completions",
                f"    context_length: {local_ctx}",
                "    extra_headers:",
                f"      X-Target-Host: {json.dumps(local_llm)}",
                "fallback_providers: []",
                "model_catalog:",
                "  enabled: false",
            ]
        else:
            resolved_provider = hermes_provider or (
                "deepseek"
                if resolved_model in ("deepseek-chat", "deepseek-reasoner")
                else "openrouter"
            )
            resolved_ctx_len = hermes_context_length
            if resolved_ctx_len is None and resolved_provider == "deepseek":
                resolved_ctx_len = 131072
            cfg_lines = [
                "model:",
                f"  default: {json.dumps(resolved_model)}",
                f"  provider: {json.dumps(resolved_provider)}",
                f"  base_url: {json.dumps(proxy_base_url)}",
            ]
            if resolved_ctx_len is not None:
                cfg_lines.append(f"  context_length: {int(resolved_ctx_len)}")
            if resolved_provider == "deepseek":
                cfg_lines.extend(
                    [
                        "  default_headers:",
                        '    X-Target-Host: "api.deepseek.com"',
                    ]
                )
            cfg_lines.append("fallback_providers: []")
        cfg_lines.extend(
            [
                "toolsets:",
                "  - hermes-cli",
                "agent:",
                f"  max_turns: {int(max_turns)}",
                "plugins:",
                '  enabled: ["toolrecall-spill"]' if legacy_extras else "  enabled: []",
                "  disabled: []",
                *(["  auto_update_check_hours: 0"] if local_llm else []),
                "",
            ]
        )
        base_ab._write_text(hermes_cfg_path, "\n".join(cfg_lines))

        spill_plugin_staged = False
        plugin_src = REPO_ROOT / "plugins" / "hermes-toolrecall-spill"
        if legacy_extras and plugin_src.is_dir():
            shutil.copytree(
                plugin_src, agent_home / "plugins" / "toolrecall-spill", dirs_exist_ok=True
            )
            spill_plugin_staged = True

        cache_db = tr_data / "cache.db"
        knowledge_db = tr_data / "knowledge.db"
        proxy_csv = tr_data / "proxy_usage.csv"
        ws_decisions_path = tr_data / "working_set_decisions.jsonl"
        ws_state_path = tr_data / "working_set_state.json"
        log_file = tr_data / "toolrecall.log"
        state_db = agent_home / "state.db"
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
                    f"working_set = {'true' if tr_enabled else 'false'}",
                    "working_set_anthropic = false",
                    f"dedup = {'true' if legacy_extras else 'false'}",
                    'canonicalize_default = "hermes"'
                    if legacy_extras
                    else 'canonicalize_default = ""',
                    f"stabilize_prefix = {'true' if legacy_extras else 'false'}",
                    "",
                    "[update]",
                    "enabled = false",
                    "",
                    "[spill]",
                    f"enabled = {'true' if legacy_extras else 'false'}",
                    f"compact = {'true' if legacy_extras else 'false'}",
                    "max_bytes = 32768",
                    "ttl = 86400",
                    f"file_dir = {json.dumps(str(compact_out))}",
                    "",
                ]
            ),
        )

        common_env = {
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
            "TOOLRECALL_SPILL_ENABLED": "true" if legacy_extras else "false",
            "TOOLRECALL_SPILL_COMPACT": "true" if legacy_extras else "false",
            "TOOLRECALL_SPILL_MAX_BYTES": "32768",
            "TOOLRECALL_SPILL_FILE_DIR": str(compact_out),
            "TOOLRECALL_WORKING_SET_DECISIONS": str(ws_decisions_path),
            "TOOLRECALL_WORKING_SET_STATE": str(ws_state_path),
            "TOOLRECALL_NO_AUTOSTART": "1",
            "TOOLRECALL_UPDATE_CHECK": "0",
            "TOOLRECALL_HERMETIC": "1",
            "TOOLRECALL_SHIM_DISABLE": "1",
        }
        daemon_env = {
            **common_env,
            "HOME": str(tr_home),
            "PYTHONPATH": str(REPO_ROOT),
            "TOOLRECALL_FORWARD_WORKING_SET": "true" if tr_enabled else "false",
            "TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC": "false",
            "TOOLRECALL_WS_EVICT_TOOL_INPUTS": "false" if working_set_only else "true",
            "TOOLRECALL_FORWARD_DEDUP": "true" if legacy_extras else "false",
            "TOOLRECALL_DEDUP_PROTECT_LAST": "0",
            "TOOLRECALL_DEDUP_MIN_CHARS": "800",
            "TOOLRECALL_STABILIZE_PREFIX": "true" if legacy_extras else "false",
            "TOOLRECALL_CANONICALIZE_DEFAULT": "hermes" if legacy_extras else "",
            "TOOLRECALL_USAGE_LOG": str(proxy_csv),
        }
        if any(v is not None for v in (ws_trigger_tokens, ws_target_tokens, ws_min_batch_tokens)):
            ws_cfg_overrides: dict[str, Any] = {}
            if ws_trigger_tokens is not None:
                ws_cfg_overrides["trigger_tokens"] = int(ws_trigger_tokens)
            if ws_target_tokens is not None:
                ws_cfg_overrides["target_tokens"] = int(ws_target_tokens)
            if ws_min_batch_tokens is not None:
                ws_cfg_overrides["min_batch_tokens"] = int(ws_min_batch_tokens)
            ws_cfg_path = tr_data / "working_set.json"
            base_ab._write_text(ws_cfg_path, json.dumps(ws_cfg_overrides, indent=2) + "\n")
            daemon_env["TOOLRECALL_WORKING_SET_CONFIG"] = str(ws_cfg_path)
        if local_llm:
            daemon_env["TOOLRECALL_FORWARD_EXTRA_HOSTS"] = local_llm
            daemon_env["TOOLRECALL_FORWARD_ONLY_HOSTS"] = local_llm
            daemon_env["TOOLRECALL_FORWARD_TIMEOUT"] = os.environ.get(
                "TOOLRECALL_FORWARD_TIMEOUT", "600"
            )
        base_ab.assert_hermetic_isolation(common_env, port)
        base_ab.assert_hermetic_isolation(daemon_env, port)
        return {
            "agent": agent,
            "arm": arm,
            "tr_enabled": tr_enabled,
            "working_set_only": bool(working_set_only),
            "arm_dir": base,
            "agent_home": agent_home,
            "tr_home": tr_home,
            "tr_data": tr_data,
            "compact_out": compact_out,
            "hermes_config": hermes_cfg_path,
            "toolrecall_config": toml_path,
            "proxy_usage_csv": proxy_csv,
            "ws_decisions_jsonl": ws_decisions_path,
            "ws_state_json": ws_state_path,
            "cache_db": cache_db,
            "knowledge_db": knowledge_db,
            "socket_path": sock_path,
            "proxy_port": port,
            "state_db": state_db,
            "model": resolved_model,
            "spill_plugin_staged": spill_plugin_staged,
            "env": common_env,
            "daemon_env": daemon_env,
        }

    # Claude Code CLI
    cc_state = base / "cc_state"
    tr_data = base / "tr_data"
    cc_state.mkdir(parents=True, exist_ok=True)
    tr_data.mkdir(parents=True, exist_ok=True)
    sock_path = Path(tempfile.gettempdir()) / f"tr_c0_c_{os.getpid()}_{arm}.sock"
    settings_path = base / "claude_settings.json"
    cc_runner = (
        f"PYTHONPATH={shlex.quote(str(REPO_ROOT))} "
        f"{shlex.quote(sys.executable)} -m toolrecall.adapters.claude_code"
    )
    if tr_enabled:
        settings_path.write_text(
            json.dumps(claude_code.hooks_config(cc_runner), indent=2) + "\n",
            encoding="utf-8",
        )
    else:
        settings_path.write_text(json.dumps({"hooks": {}}, indent=2) + "\n", encoding="utf-8")

    env = {
        "PYTHONPATH": str(REPO_ROOT),
        "TOOLRECALL_CC_HOOK_DIR": str(cc_state),
        "TOOLRECALL_CC_COMPACT": "1" if tr_enabled else "0",
        "TOOLRECALL_CC_COMPACT_FILES": "0",
        "TOOLRECALL_CC_COMPACT_THRESHOLD": "8000",
        "TOOLRECALL_CC_COMPACT_TARGET": "3200",
        "TOOLRECALL_CC_COMPACT_RUNNER": cc_runner,
        "TOOLRECALL_DATA_DIR": str(tr_data),
        "TOOLRECALL_CACHE_DB": str(tr_data / "cache.db"),
        "TOOLRECALL_KNOWLEDGE_DB": str(tr_data / "knowledge.db"),
        "TOOLRECALL_TRANSPORT": str(sock_path),
        "TOOLRECALL_NO_AUTOSTART": "1",
        "TOOLRECALL_HERMETIC": "1",
    }
    return {
        "agent": agent,
        "arm": arm,
        "tr_enabled": tr_enabled,
        "arm_dir": base,
        "cc_state": cc_state,
        "tr_data": tr_data,
        "claude_settings": settings_path,
        "repos_root": Path(repos_root),
        "model": model or sprint.DEFAULT_CLAUDE_MODEL,
        "env": env,
    }


def extract_hermes_turn_series(csv_path: Path) -> list[dict[str, Any]]:
    """Parse LLM completion rows from ``proxy_usage.csv`` into cumulative per-turn telemetry."""
    if not csv_path.exists():
        return []
    turns: list[dict[str, Any]] = []
    cum_cost = 0.0
    cum_pt = 0
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            path = (row.get("target_path") or "").split("?", 1)[0]
            pt = int(float(row.get("prompt_tokens") or 0))
            ot = int(float(row.get("completion_tokens") or 0))
            cost = float(row.get("cost_usd") or 0.0)
            is_llm_path = path.endswith(("/chat/completions", "/messages"))
            if not is_llm_path and pt == 0 and ot == 0 and cost == 0.0:
                continue
            if path and not is_llm_path and pt == 0:
                continue
            crt = int(float(row.get("cache_read_tokens") or 0))
            cwt = int(float(row.get("cache_write_tokens") or 0))
            dedup_tok = int(float(row.get("dedup_tokens") or 0))
            bust_tok = int(float(row.get("cache_bust_tokens") or 0))
            cum_cost = round(cum_cost + cost, 6)
            cum_pt += pt
            turns.append(
                {
                    "turn": len(turns) + 1,
                    "prompt_tokens": pt,
                    "output_tokens": ot,
                    "cache_read_tokens": crt,
                    "cache_write_tokens": cwt,
                    "cost_usd": round(cost, 6),
                    "cum_cost_usd": cum_cost,
                    "cum_prompt_tokens": cum_pt,
                    "dedup_tokens": dedup_tok,
                    "cache_bust_tokens": bust_tok,
                    "native_compaction": False,
                }
            )
    return turns


def extract_claude_turn_series(
    repos_root: Path,
    session_ids: Sequence[str],
    *,
    total_cost_usd: float = 0.0,
    projects_root: Path | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Extract chronological deduplicated per-turn series and compaction count from Claude JSONLs."""
    root = projects_root if projects_root is not None else (Path.home() / ".claude" / "projects")
    unique_sids = list(dict.fromkeys(str(s) for s in session_ids if s))
    if not unique_sids or not root.is_dir():
        return [], 0

    escaped_dir = root / re.sub(r"[^A-Za-z0-9]", "-", str(repos_root))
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

    ordered_keys: list[str] = []
    usage_by_req: dict[str, dict[str, Any]] = {}
    compact_after_idx: set[int] = set()
    native_compactions = 0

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
                native_compactions += 1
                compact_after_idx.add(len(ordered_keys))
                continue
            if row.get("type") == "assistant" and isinstance(row.get("message"), dict):
                msg = row["message"]
                usage = msg.get("usage")
                if not isinstance(usage, dict):
                    continue
                req_id = str(row.get("requestId") or "")
                msg_id = str(msg.get("id") or "")
                ukey = f"{req_id}:{msg_id}" if (req_id or msg_id) else f"{f_path}:{ln_idx}"
                if ukey not in usage_by_req:
                    ordered_keys.append(ukey)
                    usage_by_req[ukey] = usage
                elif int(usage.get("output_tokens") or 0) >= int(
                    usage_by_req[ukey].get("output_tokens") or 0
                ):
                    usage_by_req[ukey] = usage

    raw_turns: list[dict[str, Any]] = []
    raw_cost_sum = 0.0
    for idx, ukey in enumerate(ordered_keys):
        u = usage_by_req[ukey]
        inp = int(u.get("input_tokens") or 0)
        cw = int(u.get("cache_creation_input_tokens") or 0)
        cr = int(u.get("cache_read_input_tokens") or 0)
        ot = int(u.get("output_tokens") or 0)
        pt = inp + cw + cr
        est_cost = (
            inp * _CLAUDE_RATE_FRESH
            + cw * _CLAUDE_RATE_CACHE_WRITE
            + cr * _CLAUDE_RATE_CACHE_READ
            + ot * _CLAUDE_RATE_OUTPUT
        )
        raw_cost_sum += est_cost
        raw_turns.append(
            {
                "turn": idx + 1,
                "prompt_tokens": pt,
                "output_tokens": ot,
                "cache_read_tokens": cr,
                "cache_write_tokens": cw,
                "cost_usd": est_cost,
                "dedup_tokens": 0,
                "cache_bust_tokens": 0,
                "native_compaction": idx in compact_after_idx,
            }
        )

    scale = (
        (total_cost_usd / raw_cost_sum) if (total_cost_usd > 0.0 and raw_cost_sum > 0.0) else 1.0
    )
    cum_cost = 0.0
    cum_pt = 0
    for t in raw_turns:
        t["raw_api_est_usd"] = round(float(t["cost_usd"]), 6)
        scaled = float(t["cost_usd"]) * scale
        cum_cost += scaled
        cum_pt += int(t["prompt_tokens"])
        t["cost_usd"] = round(scaled, 6)
        t["cum_cost_usd"] = round(cum_cost, 6)
        t["cum_prompt_tokens"] = cum_pt

    return raw_turns, native_compactions


def compute_crossover_summary(
    baseline_turns: Sequence[Mapping[str, Any]],
    toolrecall_turns: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute bucketed cumulative deltas and earliest sustained crossover turn."""
    n_common = min(len(baseline_turns), len(toolrecall_turns))
    crossover_turn: int | None = None
    if n_common >= 10:
        for idx in range(9, n_common):
            if all(
                float(toolrecall_turns[j]["cum_cost_usd"])
                < float(baseline_turns[j]["cum_cost_usd"])
                for j in range(idx, n_common)
            ):
                crossover_turn = int(toolrecall_turns[idx]["turn"])
                break

    buckets: list[dict[str, Any]] = []
    for label, lo, hi in _TURN_BUCKETS:
        b_slice = [
            t
            for t in baseline_turns
            if int(t["turn"]) >= lo and (hi is None or int(t["turn"]) <= hi)
        ]
        tr_slice = [
            t
            for t in toolrecall_turns
            if int(t["turn"]) >= lo and (hi is None or int(t["turn"]) <= hi)
        ]
        if not b_slice and not tr_slice:
            continue

        b_last = b_slice[-1] if b_slice else (baseline_turns[-1] if baseline_turns else None)
        tr_last = tr_slice[-1] if tr_slice else (toolrecall_turns[-1] if toolrecall_turns else None)
        b_cum = float(b_last["cum_cost_usd"]) if b_last else 0.0
        tr_cum = float(tr_last["cum_cost_usd"]) if tr_last else 0.0
        delta = round(tr_cum - b_cum, 6)
        savings_pct = round(100.0 * (tr_cum - b_cum) / b_cum, 2) if b_cum > 0 else 0.0

        b_pt = sum(int(t["prompt_tokens"]) for t in b_slice)
        b_cr = sum(int(t["cache_read_tokens"]) for t in b_slice)
        tr_pt = sum(int(t["prompt_tokens"]) for t in tr_slice)
        tr_cr = sum(int(t["cache_read_tokens"]) for t in tr_slice)
        tr_dedup = sum(int(t.get("dedup_tokens") or 0) for t in tr_slice)

        buckets.append(
            {
                "bucket": label,
                "baseline_turns": len(b_slice),
                "toolrecall_turns": len(tr_slice),
                "baseline_cum_cost": round(b_cum, 6),
                "toolrecall_cum_cost": round(tr_cum, 6),
                "delta_usd": delta,
                "savings_pct": savings_pct,
                "baseline_cache_read_ratio": round(b_cr / b_pt, 4) if b_pt > 0 else 0.0,
                "toolrecall_cache_read_ratio": round(tr_cr / tr_pt, 4) if tr_pt > 0 else 0.0,
                "toolrecall_dedup_tokens": tr_dedup,
            }
        )

    return {
        "n_common_turns": n_common,
        "crossover_turn": crossover_turn,
        "buckets": buckets,
    }


def render_crossover_svg(
    agent: str,
    baseline_turns: Sequence[Mapping[str, Any]],
    toolrecall_turns: Sequence[Mapping[str, Any]],
    summary: Mapping[str, Any],
    *,
    dry_run: bool = False,
) -> str:
    """Render a standalone SVG plot of Turns (X) vs Cumulative Cost $ (Y)."""
    w, h = 760, 420
    pad_l, pad_r, pad_t, pad_b = 76, 32, 54, 62
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    max_turn = max(
        [int(t["turn"]) for t in baseline_turns] + [int(t["turn"]) for t in toolrecall_turns] + [10]
    )
    max_cost = max(
        [float(t["cum_cost_usd"]) for t in baseline_turns]
        + [float(t["cum_cost_usd"]) for t in toolrecall_turns]
        + [0.05]
    )
    y_max = max_cost * 1.12

    def sx(turn: float) -> float:
        return pad_l + (turn / max_turn) * plot_w

    def sy(cost: float) -> float:
        return pad_t + plot_h - (cost / y_max) * plot_h

    def polyline_pts(series: Sequence[Mapping[str, Any]]) -> str:
        if not series:
            return f"{sx(0):.1f},{sy(0):.1f}"
        pts = [(0.0, 0.0)] + [(float(t["turn"]), float(t["cum_cost_usd"])) for t in series]
        return " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in pts)

    title_tag = " [DRY RUN - SYNTHETIC]" if dry_run else ""
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        f'<text x="{w // 2}" y="28" text-anchor="middle" font-family="sans-serif" '
        f'font-size="16" font-weight="bold" fill="#1f2937">'
        f"{html.escape(agent.title())} Commit0 Crossover Curve{html.escape(title_tag)}</text>",
    ]

    for i in range(5):
        frac = i / 4.0
        yv = y_max * frac
        yp = sy(yv)
        parts.append(
            f'<line x1="{pad_l}" y1="{yp:.1f}" x2="{w - pad_r}" y2="{yp:.1f}" '
            f'stroke="#e5e7eb" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{pad_l - 8}" y="{yp + 4:.1f}" text-anchor="end" '
            f'font-family="monospace" font-size="11" fill="#4b5563">${yv:.3f}</text>'
        )

    for i in range(5):
        xt = round(max_turn * (i / 4.0))
        xp = sx(xt)
        parts.append(
            f'<line x1="{xp:.1f}" y1="{pad_t}" x2="{xp:.1f}" y2="{pad_t + plot_h}" '
            f'stroke="#f3f4f6" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{xp:.1f}" y="{pad_t + plot_h + 18}" text-anchor="middle" '
            f'font-family="monospace" font-size="11" fill="#4b5563">{xt}</text>'
        )

    parts.append(
        f'<rect x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" '
        f'fill="none" stroke="#9ca3af" stroke-width="1.2"/>'
    )
    parts.append(
        f'<text x="{pad_l + plot_w // 2}" y="{h - 14}" text-anchor="middle" '
        f'font-family="sans-serif" font-size="12" fill="#374151">Turns</text>'
    )
    parts.append(
        f'<text x="18" y="{pad_t + plot_h // 2}" text-anchor="middle" '
        f'transform="rotate(-90 18 {pad_t + plot_h // 2})" font-family="sans-serif" '
        f'font-size="12" fill="#374151">Cumulative Cost ($)</text>'
    )

    parts.append(
        f'<polyline fill="none" stroke="#dc2626" stroke-width="2.4" '
        f'points="{polyline_pts(baseline_turns)}"/>'
    )
    parts.append(
        f'<polyline fill="none" stroke="#2563eb" stroke-width="2.4" '
        f'points="{polyline_pts(toolrecall_turns)}"/>'
    )

    for series, color in ((baseline_turns, "#dc2626"), (toolrecall_turns, "#2563eb")):
        for pt in series:
            if pt.get("native_compaction"):
                cx = sx(float(pt["turn"]))
                cy = sy(float(pt["cum_cost_usd"]))
                parts.append(
                    f'<polygon points="{cx:.1f},{cy - 6:.1f} {cx - 5:.1f},{cy + 4:.1f} '
                    f'{cx + 5:.1f},{cy + 4:.1f}" fill="{color}" opacity="0.85"/>'
                )

    xover = summary.get("crossover_turn")
    if isinstance(xover, int) and xover > 0:
        match = next((t for t in toolrecall_turns if int(t["turn"]) == xover), None)
        if match:
            cx = sx(float(match["turn"]))
            cy = sy(float(match["cum_cost_usd"]))
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="5" fill="#059669" '
                f'stroke="#ffffff" stroke-width="1.5"/>'
            )
            parts.append(
                f'<text x="{min(cx + 8, w - 160):.1f}" y="{max(cy - 10, pad_t + 14):.1f}" '
                f'font-family="sans-serif" font-size="11" font-weight="bold" fill="#059669">'
                f"Crossover @ turn {xover}</text>"
            )
    else:
        parts.append(
            f'<text x="{pad_l + 12}" y="{pad_t + 20}" font-family="sans-serif" '
            f'font-size="11" fill="#6b7280">No sustained cost crossover observed</text>'
        )

    parts.extend(
        [
            f'<line x1="{w - 220}" y1="42" x2="{w - 200}" y2="42" stroke="#dc2626" stroke-width="2.5"/>',
            f'<text x="{w - 194}" y="46" font-family="sans-serif" font-size="11" fill="#111827">baseline</text>',
            f'<line x1="{w - 130}" y1="42" x2="{w - 110}" y2="42" stroke="#2563eb" stroke-width="2.5"/>',
            f'<text x="{w - 104}" y="46" font-family="sans-serif" font-size="11" fill="#111827">toolrecall</text>',
            "</svg>",
        ]
    )
    return "\n".join(parts) + "\n"


def _ascii_curve(
    baseline_turns: Sequence[Mapping[str, Any]],
    toolrecall_turns: Sequence[Mapping[str, Any]],
    width: int = 52,
    height: int = 12,
) -> str:
    """Generate a compact ASCII plot of cumulative $ vs turns."""
    if not baseline_turns and not toolrecall_turns:
        return "(no turn telemetry)"
    max_t = max(
        [int(t["turn"]) for t in baseline_turns] + [int(t["turn"]) for t in toolrecall_turns] + [1]
    )
    max_c = max(
        [float(t["cum_cost_usd"]) for t in baseline_turns]
        + [float(t["cum_cost_usd"]) for t in toolrecall_turns]
        + [0.001]
    )
    grid = [[" " for _ in range(width)] for _ in range(height)]

    def _plot(series: Sequence[Mapping[str, Any]], ch: str) -> None:
        for t in series:
            x = min(width - 1, max(0, round((int(t["turn"]) / max_t) * (width - 1))))
            y = min(
                height - 1,
                max(0, height - 1 - round((float(t["cum_cost_usd"]) / max_c) * (height - 1))),
            )
            if grid[y][x] == " " or grid[y][x] == ch:
                grid[y][x] = ch
            else:
                grid[y][x] = "*"

    _plot(baseline_turns, "B")
    _plot(toolrecall_turns, "T")

    lines = [
        f"  Cumulative $ (B=baseline, T=toolrecall, *=overlap; max=${max_c:.4f}, turns=1..{max_t})"
    ]
    for r_idx, row in enumerate(grid):
        val = max_c * (1.0 - r_idx / max(1, height - 1))
        lines.append(f"  ${val:6.3f} │{''.join(row)}")
    lines.append("         └" + "─" * width + f"▶ {max_t} turns")
    return "\n".join(lines)


def _audit_ws_waves(arm_ctx: Mapping[str, Any]) -> int:
    dec = Path(str(arm_ctx.get("ws_decisions_jsonl") or ""))
    if not dec.is_file():
        return 0
    waves = 0
    for ln in dec.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            row = json.loads(ln)
            if row.get("allowed") is True:
                waves += 1
        except ValueError:
            continue
    return waves


def save_commit0_checkpoint(
    checkpoint_dir: Path | str,
    *,
    repos_root: Path,
    arm_ctx: Mapping[str, Any],
    stop_after_milestone: int,
    repos: Sequence[str],
) -> Path:
    """Save ``repos/``, ``state.db``, and milestone metadata for Coupled Checkpoint Forking."""
    ckpt = Path(checkpoint_dir)
    if ckpt.exists():
        shutil.rmtree(ckpt)
    ckpt.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repos_root, ckpt / "repos", symlinks=True)

    state_db = arm_ctx.get("state_db")
    if state_db and Path(state_db).is_file():
        src_db = Path(state_db)
        shutil.copy2(src_db, ckpt / "state.db")
        for suffix in ("-wal", "-shm"):
            side = Path(f"{src_db}{suffix}")
            if side.is_file():
                shutil.copy2(side, ckpt / f"state.db{suffix}")

    meta = {
        "stop_after_milestone": int(stop_after_milestone),
        "repos": list(repos),
        "agent": str(arm_ctx.get("agent") or ""),
        "checkpoint_repos_root": str(repos_root),
    }
    meta_path = ckpt / "checkpoint.json"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta_path


def restore_commit0_checkpoint(
    checkpoint_dir: Path | str,
    *,
    arm_dir: Path,
    selected_repos: Sequence[str],
    state_db_dest: Path | None = None,
) -> tuple[Path, dict[str, Path], dict[str, Any]]:
    """Restore ``repos/`` and ``state.db`` from a saved Layer 2 checkpoint."""
    ckpt = Path(checkpoint_dir)
    meta_path = ckpt / "checkpoint.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"Checkpoint metadata not found: {meta_path}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))

    ckpt_repos = ckpt / "repos"
    if not ckpt_repos.is_dir():
        raise FileNotFoundError(f"Checkpoint repos directory not found: {ckpt_repos}")

    repos_root = Path(arm_dir) / "repos"
    if repos_root.exists():
        shutil.rmtree(repos_root)
    shutil.copytree(ckpt_repos, repos_root, symlinks=True)

    workspace_map = {rp: repos_root / rp for rp in selected_repos}
    for rp, ws in workspace_map.items():
        if not ws.is_dir():
            raise FileNotFoundError(f"Restored checkpoint missing repo {rp!r} at {ws}")

    src_db = ckpt / "state.db"
    if state_db_dest is not None and src_db.is_file():
        state_db_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_db, state_db_dest)
        for suffix in ("-wal", "-shm"):
            side = Path(f"{src_db}{suffix}")
            if side.is_file():
                shutil.copy2(side, Path(f"{state_db_dest}{suffix}"))

    return repos_root, workspace_map, meta


def _retarget_state_db_for_fork(
    state_db: Path | str,
    *,
    new_port: int,
    new_repos_root: Path | str,
    old_repos_root: Path | str | None = None,
) -> None:
    """Rewrite checkpointed ``base_url`` port, ``cwd``, and repo paths across Hermes ``state.db``."""
    db_path = Path(state_db)
    if not db_path.is_file():
        return
    new_base = f"http://127.0.0.1:{int(new_port)}/v1"
    new_cwd = str(new_repos_root).rstrip("/")
    old_cwd = str(old_repos_root).rstrip("/") if old_repos_root else ""
    url_re = re.compile(r"http://127\.0\.0\.1:\d+/v1")
    skip_prefixes = ("messages", "sqlite_")
    con = sqlite3.connect(str(db_path))
    try:
        all_tables = [
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if not r[0].startswith("sqlite_")
        ]
        for tbl in all_tables:
            is_msg_tbl = any(tbl.startswith(p) for p in skip_prefixes)
            if is_msg_tbl and not (old_cwd and old_cwd != new_cwd):
                continue
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{tbl}")').fetchall()]
            if not cols:
                continue
            rows = con.execute(f'SELECT rowid, * FROM "{tbl}"').fetchall()
            for row in rows:
                rowid = row[0]
                updates: dict[str, Any] = {}
                for col, val in zip(cols, row[1:]):
                    if not isinstance(val, str):
                        continue
                    updated = val
                    if not is_msg_tbl:
                        updated = url_re.sub(new_base, updated)
                        if col in ("cwd", "git_repo_root") and updated:
                            updated = new_cwd
                    if old_cwd and old_cwd != new_cwd and old_cwd in updated:
                        updated = updated.replace(old_cwd, new_cwd)
                    if updated != val:
                        updates[col] = updated
                if updates:
                    assigns = ", ".join(f'"{c}"=?' for c in updates)
                    con.execute(
                        f'UPDATE "{tbl}" SET {assigns} WHERE rowid=?',
                        [*updates.values(), rowid],
                    )
        con.commit()
    finally:
        con.close()


def _rehome_hermes_policy_credentials(state_db: Path | str, new_home: Path | str) -> None:
    """Re-home Hermes ``state_meta`` ``gateway.local_policy.v1:*`` credential bindings after fork.

    Newer Hermes versions stamp frozen sessions with a ``config_secret_ref`` containing
    the original ``home``/``profile`` path and SHA-256 ``bound`` endpoint digests. Without
    recomputing ``bound`` after port/home retargeting, ``hermes --resume`` fails with
    ``launch_credentials_unavailable``.
    """
    db_path = Path(state_db)
    if not db_path.is_file():
        return
    new_home_str = str(new_home).rstrip("/")
    rehome_script = os.environ.get("TR_REHOME_SCRIPT", "").strip()
    if rehome_script:
        hermes_py = os.environ.get("TR_HERMES_PY", sys.executable)
        subprocess.run([hermes_py, "-I", rehome_script, str(db_path), new_home_str], check=True)
        return

    # Built-in re-home when Hermes's gateway.session_policy_credentials is available.
    con = sqlite3.connect(str(db_path))
    try:
        has_meta = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_meta'"
        ).fetchone()
        if not has_meta:
            return
        rows = con.execute(
            "SELECT key, value FROM state_meta WHERE key LIKE 'gateway.local_policy.v1:%'"
        ).fetchall()
        if not rows:
            return
        try:
            from gateway.session_policy_credentials import PREFIX, _binding
        except ImportError:
            return
        changed = False
        for key, val in rows:
            pol = json.loads(val)
            ref = pol.get("policy", {}).get("config_secret_ref") or ""
            if not ref.startswith(PREFIX):
                continue
            src = json.loads(ref[len(PREFIX) :])
            src["home"] = new_home_str
            src["profile"] = new_home_str
            cfg = json.loads(pol["policy"]["config_json"])
            src["bound"] = [[p, _binding(cfg, tuple(p))] for p, _ in src.get("bound", [])]
            pol["policy"]["config_secret_ref"] = PREFIX + json.dumps(src, sort_keys=True)
            con.execute("UPDATE state_meta SET value=? WHERE key=?", (json.dumps(pol), key))
            changed = True
        if changed:
            con.commit()
    finally:
        con.close()


def _hermes_gateway_pid(agent_home: Path | str) -> int | None:
    """Return the verified PID of the auto-started Hermes gateway for ``agent_home``, or ``None``."""
    home_path = Path(agent_home)
    try:
        info = json.loads((home_path / "gateway.lock").read_text(encoding="utf-8"))
        pid = int(info.get("pid"))
        if info.get("kind") != "hermes-gateway":
            return None
        if Path(str(info.get("hermes_home") or "")).resolve() != home_path.resolve():
            return None
        cmdline = (Path("/proc") / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ")
        return pid if b"gateway" in cmdline else None
    except (OSError, ValueError, TypeError):
        return None


def _hermes_pending_prompts(agent_home: Path | str) -> int:
    """Count prompts received by the Hermes gateway but not yet answered (from ``agent.log``)."""
    try:
        text = (Path(agent_home) / "logs" / "agent.log").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return 0
    return text.count("gateway.run: inbound message:") - text.count("gateway.run: response ready:")


def _wait_hermes_idle(
    agent_home: Path | str, timeout_s: float, *, poll_s: float = 5.0
) -> tuple[bool, float]:
    """Wait until no prompt is pending or the gateway is gone. Returns ``(idle, waited_s)``."""
    t0 = time.monotonic()
    while True:
        if _hermes_gateway_pid(agent_home) is None or _hermes_pending_prompts(agent_home) <= 0:
            return True, round(time.monotonic() - t0, 1)
        if time.monotonic() - t0 >= timeout_s:
            return False, round(time.monotonic() - t0, 1)
        time.sleep(poll_s)


def _stop_isolated_hermes_gateway(agent_home: Path | str, *, wait_s: float = 30.0) -> bool:
    """SIGTERM the arm's verified Hermes gateway, SIGKILL after ``wait_s``. True if gone."""
    import signal

    pid = _hermes_gateway_pid(agent_home)
    if pid is None:
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if not (Path("/proc") / str(pid)).exists():
            return True
        time.sleep(0.5)

    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    time.sleep(1.0)
    return not (Path("/proc") / str(pid)).exists()


def _run_hermes_commit0_live(
    arm_ctx: Mapping[str, Any],
    milestones: Sequence[MilestoneSpec],
    repos_root: Path,
    arm: str,
    *,
    session_mode: str = "combined",
    max_turns: int = DEFAULT_MAX_TURNS,
    milestone_timeout: int = DEFAULT_MILESTONE_TIMEOUT,
    milestone_indices: Sequence[int] | None = None,
    checkpoint_repos_root: Path | str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    hermes_bin = base_ab._find_hermes_bin()
    if not hermes_bin:
        raise RuntimeError("hermes CLI not found")
    api_key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("TOOLRECALL_AB_KEY_A")
    if not api_key:
        raise RuntimeError("Missing OPENROUTER_API_KEY or TOOLRECALL_AB_KEY_A for live Hermes")

    if arm_ctx.get("state_db") and arm_ctx.get("proxy_port"):
        _retarget_state_db_for_fork(
            arm_ctx["state_db"],
            new_port=int(arm_ctx["proxy_port"]),
            new_repos_root=repos_root,
            old_repos_root=checkpoint_repos_root,
        )
        _rehome_hermes_policy_credentials(
            arm_ctx["state_db"],
            os.path.dirname(str(arm_ctx["state_db"])),
        )
        fork_alias = os.environ.get("TR_FORK_ALIAS", "").strip()
        if fork_alias:
            if os.path.islink(fork_alias):
                os.unlink(fork_alias)
            if os.path.exists(fork_alias):
                raise RuntimeError(f"TR_FORK_ALIAS {fork_alias} exists and is not a symlink")
            os.symlink(str(repos_root), fork_alias)
            print(f"[fork] {fork_alias} -> {repos_root}", flush=True)

    env = sprint._sanitize_hermes_env(os.environ, arm_ctx["env"], api_key)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"

    t_boot0 = time.monotonic()
    pm_cmd = ["true"] if os.environ.get("TR_LOCAL_LLM", "").strip() else [hermes_bin, "pm", "repair"]
    boot_proc = subprocess.run(
        pm_cmd,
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

    per_milestone_wall_s: list[float] = []
    timeouts = 0
    resolved_model = str(arm_ctx.get("model") or base_ab.DEFAULT_LIVE_MODEL)
    logs_dir = Path(arm_ctx["arm_dir"]) / "logs"

    indices = list(milestone_indices) if milestone_indices is not None else list(range(len(milestones)))

    with base_ab.HermeticToolRecallStack(arm_ctx) as stack:
        if arm_ctx["tr_enabled"] and not arm_ctx.get("working_set_only"):
            if (
                stack.ping_info.get("spill_enabled") is not True
                or stack.ping_info.get("spill_compact") is not True
            ):
                raise RuntimeError(
                    "Hermetic Hermes daemon did not report spill_enabled + spill_compact"
                )
            if not arm_ctx.get("spill_plugin_staged"):
                raise RuntimeError("plugins/hermes-toolrecall-spill not staged")

        try:
            for global_idx in indices:
                ms = milestones[global_idx]
                resume_idx = global_idx if session_mode == "combined" else ms.idx_in_repo
                cmd = sprint._build_hermes_issue_cmd(
                    hermes_bin,
                    ms.prompt,
                    resolved_model=resolved_model,
                    continuous=True,
                    issue_idx=resume_idx,
                    max_turns=max_turns,
                )
                print(
                    f"[hermes:{arm}] milestone {global_idx + 1}/{len(milestones)} {ms.milestone_id} start",
                    flush=True,
                )
                t_i0 = time.monotonic()
                _, _, timed_out = sprint._run_logged_subprocess(
                    cmd,
                    cwd=repos_root,
                    env=env,
                    timeout=milestone_timeout,
                    logs_dir=logs_dir,
                    idx=global_idx,
                    task_id=ms.milestone_id,
                )
                _hh = Path(arm_ctx["agent_home"])
                _grace = float(os.environ.get("TR_HERMES_IDLE_GRACE_S", "900"))
                _idle, _waited = _wait_hermes_idle(_hh, _grace if timed_out else 0.0)
                if not _idle:
                    _stopped = _stop_isolated_hermes_gateway(_hh)
                    print(
                        f"[hermes:{arm}] turn still running {_waited:.0f}s after CLI timeout -> "
                        f"gateway interrupted (stopped={_stopped})",
                        flush=True,
                    )
                elif timed_out:
                    print(
                        f"[hermes:{arm}] CLI timed out; gateway finished the turn {_waited:.0f}s later",
                        flush=True,
                    )
                elapsed = round(time.monotonic() - t_i0, 3)
                if timed_out:
                    timeouts += 1
                per_milestone_wall_s.append(elapsed)
                print(
                    f"[hermes:{arm}] milestone {global_idx + 1}/{len(milestones)} {ms.milestone_id} "
                    f"done in {elapsed:.1f}s{' TIMEOUT' if timed_out else ''}",
                    flush=True,
                )
        finally:
            _hh = Path(arm_ctx["agent_home"])
            _grace = float(os.environ.get("TR_HERMES_IDLE_GRACE_S", "900"))
            _idle, _waited = _wait_hermes_idle(_hh, _grace)
            _stopped = _stop_isolated_hermes_gateway(_hh)
            print(
                f"[hermes:{arm}] arm end: idle={_idle} after {_waited:.0f}s, gateway stopped={_stopped}",
                flush=True,
            )
            if not _stopped:
                raise RuntimeError(
                    f"hermes gateway for {arm} still running; refusing to grade a moving target"
                )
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
    turn_series = extract_hermes_turn_series(Path(arm_ctx["proxy_usage_csv"]))
    db_m = base_ab.read_state_db_metrics(Path(arm_ctx["state_db"]))
    spilled, _ = base_ab.read_spill_db_metrics(Path(arm_ctx["cache_db"]))

    prompt_tok = int(usage["prompt_tokens"])
    cache_read_tok = int(usage["cache_read_tokens"])
    out_tok = int(usage.get("output_tokens") or 0)
    fresh_tok = max(0, prompt_tok - cache_read_tok)
    weighted_tok = round(fresh_tok + 0.1 * cache_read_tok + 4.0 * out_tok, 2)
    dedup_tok = sum(int(t.get("dedup_tokens") or 0) for t in turn_series)

    telemetry = {
        "bootstrap_s": bootstrap_s,
        "per_milestone_wall_s": per_milestone_wall_s,
        "solve_wall_s": round(sum(per_milestone_wall_s), 3),
        "total_wall_s": round(bootstrap_s + sum(per_milestone_wall_s), 3),
        "timeouts": timeouts,
        "cost_usd": float(usage["cost_usd"]),
        "prompt_tokens": prompt_tok,
        "cache_read_tokens": cache_read_tok,
        "fresh_input_tokens": fresh_tok,
        "output_tokens": out_tok,
        "weighted_tokens": weighted_tok,
        "cache_read_ratio": float(usage["cache_read_ratio"]),
        "turns": len(turn_series) if turn_series else int(db_m["turns"]),
        "native_compactions": int(db_m["compactions"]),
        "compacted_count": spilled,
        "dedup_tokens": dedup_tok,
        "ws_eviction_waves": _audit_ws_waves(arm_ctx),
    }
    return telemetry, turn_series


def _run_claude_commit0_live(
    arm_ctx: Mapping[str, Any],
    milestones: Sequence[MilestoneSpec],
    repos_root: Path,
    arm: str,
    *,
    session_mode: str = "combined",
    max_turns: int = DEFAULT_MAX_TURNS,
    per_milestone_budget: float | None = None,
    milestone_timeout: int = DEFAULT_MILESTONE_TIMEOUT,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    claude_bin = sprint._find_claude_bin()
    if not claude_bin:
        raise RuntimeError("claude CLI not found")

    env = dict(os.environ)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID"):
        env.pop(k, None)
    env.update(arm_ctx["env"])

    active_sid = ""
    last_repo = ""
    seen_session_ids: list[str] = []
    compacted_files_seen: set[str] = set()
    per_milestone_wall_s: list[float] = []
    timeouts = 0
    total_inp = total_cr = total_fresh = total_out = total_turns = 0
    total_weighted = 0.0
    cost_by_session: dict[str, float] = {}
    logs_dir = Path(arm_ctx["arm_dir"]) / "logs"
    out_root = Path(arm_ctx["cc_state"]) / "out"

    for idx, ms in enumerate(milestones):
        if session_mode == "per_repo" and ms.repo != last_repo:
            active_sid = ""
            last_repo = ms.repo

        cmd = [
            claude_bin,
            "-p",
            ms.prompt,
            "--output-format",
            "json",
            "--max-turns",
            str(max_turns),
            "--dangerously-skip-permissions",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--settings",
            str(arm_ctx["claude_settings"]),
            "--model",
            str(arm_ctx.get("model") or sprint.DEFAULT_CLAUDE_MODEL),
        ]
        if per_milestone_budget is not None and per_milestone_budget > 0:
            cmd.extend(["--max-budget-usd", f"{per_milestone_budget:.2f}"])
        if active_sid:
            cmd.extend(["--resume", active_sid])

        print(
            f"[claude:{arm}] milestone {idx + 1}/{len(milestones)} {ms.milestone_id} start",
            flush=True,
        )
        t_i0 = time.monotonic()
        stdout_txt, _, timed_out = sprint._run_logged_subprocess(
            cmd,
            cwd=repos_root,
            env=env,
            timeout=milestone_timeout,
            logs_dir=logs_dir,
            idx=idx,
            task_id=ms.milestone_id,
        )
        elapsed = round(time.monotonic() - t_i0, 3)
        if timed_out:
            timeouts += 1
        per_milestone_wall_s.append(elapsed)
        print(
            f"[claude:{arm}] milestone {idx + 1}/{len(milestones)} {ms.milestone_id} "
            f"done in {elapsed:.1f}s{' TIMEOUT' if timed_out else ''}",
            flush=True,
        )

        sprint._snapshot_out_files(out_root, compacted_files_seen)
        parsed = sprint.parse_claude_json_output(stdout_txt)
        sid = str(parsed["session_id"] or "")
        if sid and sid not in seen_session_ids:
            seen_session_ids.append(sid)
        if not active_sid and sid:
            active_sid = sid
            last_repo = ms.repo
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
    turn_series, native_compactions = extract_claude_turn_series(
        repos_root,
        seen_session_ids,
        total_cost_usd=total_cost,
    )
    jsonl_api_est_usd = round(sum(float(t.get("raw_api_est_usd") or 0.0) for t in turn_series), 6)
    jsonl_prompt_tokens = sum(int(t["prompt_tokens"]) for t in turn_series)
    comp_count, _ = sprint._count_files_and_bytes(out_root)
    compacted_count = max(len(compacted_files_seen), comp_count)
    ratio = (total_cr / total_inp) if total_inp > 0 else 0.0
    telemetry = {
        "bootstrap_s": 0.0,
        "per_milestone_wall_s": per_milestone_wall_s,
        "solve_wall_s": round(sum(per_milestone_wall_s), 3),
        "total_wall_s": round(sum(per_milestone_wall_s), 3),
        "timeouts": timeouts,
        "cost_usd": round(total_cost, 6),
        "jsonl_api_est_usd": jsonl_api_est_usd,
        "jsonl_prompt_tokens": jsonl_prompt_tokens,
        "prompt_tokens": total_inp,
        "cache_read_tokens": total_cr,
        "fresh_input_tokens": total_fresh,
        "output_tokens": total_out,
        "weighted_tokens": round(total_weighted, 2),
        "cache_read_ratio": round(ratio, 4),
        "turns": len(turn_series) if turn_series else total_turns,
        "native_compactions": native_compactions,
        "compacted_count": compacted_count,
        "dedup_tokens": 0,
    }
    return telemetry, turn_series


def _synthetic_dry_run_turns(agent: str, arm: str, n_turns: int = 160) -> list[dict[str, Any]]:
    """Build deterministic synthetic per-turn curve for DRY RUN pipeline checks."""
    turns: list[dict[str, Any]] = []
    cum_cost = 0.0
    cum_pt = 0
    per_turn_base = 0.012 if agent == "claude" else 0.0014
    for i in range(1, n_turns + 1):
        native_compaction = arm == "baseline" and i in (75, 135)
        if arm == "baseline":
            pt = min(140_000, 12_000 + i * 950)
            cr = int(pt * (0.25 if native_compaction else 0.91))
            cost = per_turn_base * (2.6 if native_compaction else (1.0 + i / 130.0))
            dedup = 0
        else:
            pt = min(72_000, 11_000 + i * 380)
            cr = int(pt * 0.96)
            cost = per_turn_base * (1.12 if i < 25 else (0.76 + 0.12 * (i / n_turns)))
            dedup = 1800 if (agent == "hermes" and i > 15) else 0
        cum_cost = round(cum_cost + cost, 6)
        cum_pt += pt
        turns.append(
            {
                "turn": i,
                "prompt_tokens": pt,
                "output_tokens": 420,
                "cache_read_tokens": cr,
                "cache_write_tokens": max(0, pt - cr),
                "cost_usd": round(cost, 6),
                "cum_cost_usd": cum_cost,
                "cum_prompt_tokens": cum_pt,
                "dedup_tokens": dedup,
                "cache_bust_tokens": 0,
                "native_compaction": native_compaction,
            }
        )
    return turns


def _write_turns_jsonl(
    out_dir: Path, agent: str, arm: str, turns: Sequence[Mapping[str, Any]]
) -> Path:
    p = out_dir / f"turns_{agent}_{arm}.jsonl"
    p.write_text(
        "\n".join(json.dumps(t) for t in turns) + ("\n" if turns else ""), encoding="utf-8"
    )
    return p


def _write_commit0_outputs(
    out_dir: Path,
    records: Sequence[Mapping[str, Any]],
    turns_by_key: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    selected_agents: Sequence[str],
    repos: Sequence[str],
    *,
    dry_run: bool,
    session_mode: str,
    cumulative_cost: float,
    halted_reason: str | None = None,
) -> tuple[Path, Path, list[Path]]:
    jsonl_path = out_dir / "results.jsonl"
    jsonl_path.write_text(
        "\n".join(json.dumps(r) for r in records) + ("\n" if records else ""),
        encoding="utf-8",
    )

    banner = (
        "DRY RUN — SYNTHETIC TELEMETRY (gold-graded workspaces), NOT BILLED RESULTS"
        if dry_run
        else "LIVE COMMIT0 CROSSOVER RESULTS"
    )
    md_lines = [
        f"# Commit0 Long-Horizon Crossover Benchmark ({'+'.join(repos)})",
        "",
        f"- **Timestamp (UTC):** {dt.datetime.now(dt.timezone.utc).isoformat()}",
        f"- **Status:** `{banner}`",
        f"- **Session mode:** `{session_mode}`",
        f"- **Cumulative billed cost:** `${cumulative_cost:.4f}`",
    ]
    if halted_reason:
        md_lines.append(f"- **Halted early:** `{halted_reason}`")
    md_lines.append("")

    svg_paths: list[Path] = []
    for agent in selected_agents:
        ag_rows = [r for r in records if r["agent"] == agent]
        if not ag_rows:
            continue
        md_lines.extend(
            [
                f"## Agent: `{agent}`",
                "",
                "| Arm | Total Pass | "
                + " | ".join(f"{rp} Pass" for rp in repos)
                + " | Cost ($) | Prompt Tok | Cache Read % | Turns | Native Compactions | Compacted | Dedup Tok | Wall (s) |",
                "|---|---:|"
                + "|".join("---:" for _ in repos)
                + "|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for r in ag_rows:
            by_repo = {g["repo"]: g for g in r["grades"]}
            repo_cells = [
                f"{by_repo[rp]['passed']}/{by_repo[rp]['expected_total']} ({by_repo[rp]['pass_pct']:.1f}%)"
                if rp in by_repo
                else "n/a"
                for rp in repos
            ]
            md_lines.append(
                f"| `{r['arm']}` | {r['total_passed']}/{r['total_expected']} ({r['total_pass_pct']:.1f}%) | "
                + " | ".join(repo_cells)
                + f" | ${float(r['cost_usd']):.4f} | {int(r['prompt_tokens']):,} | "
                + f"{100.0 * float(r['cache_read_ratio']):.1f}% | {int(r['turns'])} | "
                + f"{int(r['native_compactions'])} | {int(r['compacted_count'])} | "
                + f"{int(r['dedup_tokens']):,} | {float(r['solve_wall_s']):.1f}s |"
            )
        md_lines.append("")

        b_turns = turns_by_key.get((agent, "baseline"), ())
        tr_turns = turns_by_key.get((agent, "toolrecall"), ())
        if b_turns and tr_turns:
            xover = compute_crossover_summary(b_turns, tr_turns)
            svg_p = out_dir / f"crossover_{agent}.svg"
            svg_p.write_text(
                render_crossover_svg(agent, b_turns, tr_turns, xover, dry_run=dry_run),
                encoding="utf-8",
            )
            svg_paths.append(svg_p)

            xover_turn = xover["crossover_turn"]
            md_lines.append(
                f"- **Sustained cost crossover (`toolrecall < baseline`):** "
                f"{f'Turn {xover_turn}' if xover_turn else 'None observed'}"
            )
            md_lines.append(f"- **Chart:** `crossover_{agent}.svg`")
            md_lines.extend(
                [
                    "",
                    "| Turn Bucket | Baseline Cum $ | ToolRecall Cum $ | Delta ($) | Cost Δ % | Base Cache % | TR Cache % | TR Dedup Tok |",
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
                    _ascii_curve(b_turns, tr_turns),
                    "```",
                    "",
                ]
            )

    md_path = out_dir / "summary.md"
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    return jsonl_path, md_path, svg_paths


def run_commit0_crossover(
    *,
    agents: Sequence[str] = AGENTS,
    arms: Sequence[str] = ARMS,
    repos: Sequence[str] = DEFAULT_REPOS,
    session_mode: str = "combined",
    dry_run: bool = True,
    confirm_spend: bool = False,
    max_spend_usd: float = 5.0,
    out_dir: Path | str = "/tmp/tr-commit0-crossover",
    commit0_dir: Path | str = DEFAULT_COMMIT0_DIR,
    models: Mapping[str, str] | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    milestone_timeout: int = DEFAULT_MILESTONE_TIMEOUT,
    working_set_only: bool = False,
    stop_after_milestone: int | None = None,
    save_checkpoint: Path | str | None = None,
    resume_checkpoint: Path | str | None = None,
    start_from_milestone: int | None = None,
    hermes_provider: str | None = None,
    hermes_context_length: int | None = None,
    ws_trigger_tokens: int | None = None,
    ws_target_tokens: int | None = None,
    ws_min_batch_tokens: int | None = None,
) -> dict[str, Any]:
    """Run the 2-arm Commit0 continuous-session crossover benchmark."""
    selected_agents = tuple(agents)
    selected_arms = tuple(arms)
    selected_repos = tuple(repos)
    if session_mode not in SESSION_MODES:
        raise ValueError(f"Unknown session_mode: {session_mode!r}")
    for ag in selected_agents:
        if ag not in AGENTS:
            raise ValueError(f"Unknown agent: {ag!r}")
    for arm in selected_arms:
        if arm not in ARMS:
            raise ValueError(f"Unknown arm: {arm!r}")
    for rp in selected_repos:
        if rp not in REPO_EXPECTED_TESTS:
            raise ValueError(f"Unsupported repo: {rp!r}")

    if not dry_run:
        if not confirm_spend:
            raise ValueError("Refusing --live run without explicit --confirm-spend flag")
        if max_spend_usd < 0 or max_spend_usd > MAX_SPEND_USD:
            raise ValueError(
                f"Refusing --live run with --max-spend-usd={max_spend_usd} outside [0, {MAX_SPEND_USD}]"
            )
        for ag in selected_agents:
            if ag == "hermes" and not base_ab._find_hermes_bin():
                raise RuntimeError("hermes CLI not found")
            if ag == "claude" and not sprint._find_claude_bin():
                raise RuntimeError("claude CLI not found")

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    work_root = out_path / "runs"

    records: list[dict[str, Any]] = []
    turns_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    cumulative_cost = 0.0
    halted_reason: str | None = None
    model_map = dict(models or {})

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

            effective_start = start_from_milestone
            ckpt_repos_root: str | None = None
            if resume_checkpoint:
                state_dest = arm_dir / "hermes_home" / "state.db" if agent == "hermes" else None
                repos_root, workspace_map, ckpt_meta = restore_commit0_checkpoint(
                    resume_checkpoint,
                    arm_dir=arm_dir,
                    selected_repos=selected_repos,
                    state_db_dest=state_dest,
                )
                ckpt_repos_root = ckpt_meta.get("checkpoint_repos_root")
                if effective_start is None:
                    effective_start = int(ckpt_meta.get("stop_after_milestone") or 0) + 1
            else:
                repos_root, workspace_map = prepare_commit0_workspaces(
                    arm_dir, selected_repos, commit0_dir=commit0_dir
                )
            milestones = build_commit0_milestones(repos_root, selected_repos)
            start_idx = max(0, (int(effective_start) - 1) if effective_start is not None else 0)
            end_idx = (
                min(len(milestones), int(stop_after_milestone))
                if stop_after_milestone is not None
                else len(milestones)
            )
            if start_idx >= end_idx:
                raise ValueError(
                    f"Empty milestone slice start_idx={start_idx} >= end_idx={end_idx} "
                    f"(total={len(milestones)})"
                )
            milestone_indices = list(range(start_idx, end_idx))

            if dry_run:
                arm_ctx = prepare_commit0_arm_env(
                    agent,
                    arm,
                    arm_dir,
                    repos_root,
                    model=model_map.get(agent),
                    max_turns=max_turns,
                    working_set_only=working_set_only,
                    hermes_provider=hermes_provider,
                    hermes_context_length=hermes_context_length,
                    ws_trigger_tokens=ws_trigger_tokens,
                    ws_target_tokens=ws_target_tokens,
                    ws_min_batch_tokens=ws_min_batch_tokens,
                )
                for rp, ws in workspace_map.items():
                    apply_commit0_gold(rp, ws, commit0_dir=commit0_dir)
                turn_series = _synthetic_dry_run_turns(agent, arm)
                total_cost = round(float(turn_series[-1]["cum_cost_usd"]), 6)
                tot_pt = sum(int(t["prompt_tokens"]) for t in turn_series)
                tot_cr = sum(int(t["cache_read_tokens"]) for t in turn_series)
                tot_out = sum(int(t["output_tokens"]) for t in turn_series)
                tot_dedup = sum(int(t["dedup_tokens"]) for t in turn_series)
                telemetry: dict[str, Any] = {
                    "bootstrap_s": 1.0 if agent == "hermes" else 0.0,
                    "per_milestone_wall_s": [12.0] * len(milestone_indices),
                    "solve_wall_s": round(12.0 * len(milestone_indices), 3),
                    "total_wall_s": round(12.0 * len(milestone_indices), 3),
                    "timeouts": 0,
                    "cost_usd": total_cost,
                    "prompt_tokens": tot_pt,
                    "cache_read_tokens": tot_cr,
                    "fresh_input_tokens": max(0, tot_pt - tot_cr),
                    "output_tokens": tot_out,
                    "weighted_tokens": round(
                        max(0, tot_pt - tot_cr) + 0.1 * tot_cr + 4.0 * tot_out, 2
                    ),
                    "cache_read_ratio": round(tot_cr / tot_pt, 4) if tot_pt else 0.0,
                    "turns": len(turn_series),
                    "native_compactions": sum(1 for t in turn_series if t["native_compaction"]),
                    "compacted_count": 4 if (arm == "toolrecall" and not working_set_only) else 0,
                    "dedup_tokens": tot_dedup,
                    "ws_eviction_waves": 1 if (arm == "toolrecall" and working_set_only) else 0,
                }
            else:
                if agent == "hermes":
                    with tempfile.TemporaryDirectory(prefix="tr_c0_") as sock_dir:
                        sock_path = Path(sock_dir) / "tr.sock"
                        arm_ctx = prepare_commit0_arm_env(
                            agent,
                            arm,
                            arm_dir,
                            repos_root,
                            proxy_port=base_ab.pick_free_port(),
                            socket_path=sock_path,
                            model=model_map.get(agent),
                            max_turns=max_turns,
                            working_set_only=working_set_only,
                            hermes_provider=hermes_provider,
                            hermes_context_length=hermes_context_length,
                            ws_trigger_tokens=ws_trigger_tokens,
                            ws_target_tokens=ws_target_tokens,
                            ws_min_batch_tokens=ws_min_batch_tokens,
                        )
                        telemetry, turn_series = _run_hermes_commit0_live(
                            arm_ctx,
                            milestones,
                            repos_root,
                            arm,
                            session_mode=session_mode,
                            max_turns=max_turns,
                            milestone_timeout=milestone_timeout,
                            milestone_indices=milestone_indices,
                            checkpoint_repos_root=ckpt_repos_root,
                        )
                else:
                    arm_ctx = prepare_commit0_arm_env(
                        agent,
                        arm,
                        arm_dir,
                        repos_root,
                        model=model_map.get(agent),
                        max_turns=max_turns,
                        working_set_only=working_set_only,
                    )
                    per_ms_budget: float | None = None
                    if max_spend_usd > 0:
                        rem = max(0.25, max_spend_usd - cumulative_cost)
                        per_ms_budget = max(0.10, rem / max(1, len(milestones)))
                    telemetry, turn_series = _run_claude_commit0_live(
                        arm_ctx,
                        milestones[start_idx:end_idx],
                        repos_root,
                        arm,
                        session_mode=session_mode,
                        max_turns=max_turns,
                        per_milestone_budget=per_ms_budget,
                        milestone_timeout=milestone_timeout,
                    )

            if save_checkpoint and stop_after_milestone is not None:
                ckpt_target = (
                    Path(save_checkpoint)
                    if (len(selected_agents) == 1 and len(selected_arms) == 1)
                    else Path(save_checkpoint) / f"{agent}_{arm}"
                )
                save_commit0_checkpoint(
                    ckpt_target,
                    repos_root=repos_root,
                    arm_ctx=arm_ctx,
                    stop_after_milestone=end_idx,
                    repos=selected_repos,
                )

            grades = [
                grade_commit0_repo(rp, workspace_map[rp], commit0_dir=commit0_dir)
                for rp in selected_repos
            ]
            total_passed = sum(int(g["passed"]) for g in grades)
            total_expected = sum(int(g["expected_total"]) for g in grades)
            total_pass_pct = round(100.0 * total_passed / max(1, total_expected), 2)

            turns_file = _write_turns_jsonl(out_path, agent, arm, turn_series)
            turns_by_key[(agent, arm)] = turn_series
            cumulative_cost += float(telemetry["cost_usd"])

            records.append(
                {
                    "dry_run": dry_run,
                    "agent": agent,
                    "arm": arm,
                    "session_mode": session_mode,
                    "repos": list(selected_repos),
                    "total_passed": total_passed,
                    "total_expected": total_expected,
                    "total_pass_pct": total_pass_pct,
                    "grades": grades,
                    "turns_jsonl": str(turns_file),
                    **telemetry,
                }
            )
            jsonl_path, md_path, svg_paths = _write_commit0_outputs(
                out_path,
                records,
                turns_by_key,
                selected_agents,
                selected_repos,
                dry_run=dry_run,
                session_mode=session_mode,
                cumulative_cost=cumulative_cost,
                halted_reason=halted_reason,
            )
            print(
                f"[{agent}:{arm}] graded {total_passed}/{total_expected} ({total_pass_pct:.1f}%) "
                f"cost=${float(telemetry['cost_usd']):.4f} turns={int(telemetry['turns'])} "
                f"cache={100.0 * float(telemetry['cache_read_ratio']):.1f}% "
                f"dedup_tok={int(telemetry['dedup_tokens']):,} "
                f"native_comp={int(telemetry['native_compactions'])}",
                flush=True,
            )

    jsonl_path, md_path, svg_paths = _write_commit0_outputs(
        out_path,
        records,
        turns_by_key,
        selected_agents,
        selected_repos,
        dry_run=dry_run,
        session_mode=session_mode,
        cumulative_cost=cumulative_cost,
        halted_reason=halted_reason,
    )
    return {
        "dry_run": dry_run,
        "records": records,
        "total_cost_usd": round(cumulative_cost, 6),
        "halted_reason": halted_reason,
        "jsonl_path": str(jsonl_path),
        "summary_path": str(md_path),
        "svg_paths": [str(p) for p in svg_paths],
    }


def recompute_hermes_summary(out_dir: Path | str) -> dict[str, Any]:
    """Recompute Hermes turn series, results.jsonl, summary.md, and SVG from saved proxy CSVs."""
    out_path = Path(out_dir)
    jsonl_path = out_path / "results.jsonl"
    records = [
        json.loads(ln) for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    turns_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    selected_agents: list[str] = []
    repos: list[str] = list(DEFAULT_REPOS)
    dry_run = False
    session_mode = "combined"
    cumulative_cost = 0.0

    for rec in records:
        ag = str(rec["agent"])
        arm = str(rec["arm"])
        if ag not in selected_agents:
            selected_agents.append(ag)
        repos = list(rec.get("repos") or repos)
        dry_run = bool(rec.get("dry_run", dry_run))
        session_mode = str(rec.get("session_mode") or session_mode)
        if ag == "hermes":
            csv_path = (
                out_path / "runs" / "hermes" / arm / "tr_home" / ".toolrecall" / "proxy_usage.csv"
            )
            if csv_path.is_file():
                series = extract_hermes_turn_series(csv_path)
                _write_turns_jsonl(out_path, ag, arm, series)
                turns_by_key[(ag, arm)] = series
                rec["turns"] = len(series)
                rec["dedup_tokens"] = sum(int(t.get("dedup_tokens") or 0) for t in series)
                rec["cost_usd"] = (
                    round(float(series[-1]["cum_cost_usd"]), 6) if series else rec["cost_usd"]
                )
        cumulative_cost += float(rec.get("cost_usd") or 0.0)
        if (ag, arm) not in turns_by_key and rec.get("turns_jsonl"):
            tp = Path(rec["turns_jsonl"])
            if tp.is_file():
                turns_by_key[(ag, arm)] = [
                    json.loads(ln)
                    for ln in tp.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]

    new_jsonl, md_path, svg_paths = _write_commit0_outputs(
        out_path,
        records,
        turns_by_key,
        selected_agents,
        repos,
        dry_run=dry_run,
        session_mode=session_mode,
        cumulative_cost=cumulative_cost,
    )
    return {
        "records": records,
        "jsonl_path": str(new_jsonl),
        "summary_path": str(md_path),
        "svg_paths": [str(p) for p in svg_paths],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run 2-arm Commit0 long-horizon continuous-session crossover benchmark."
    )
    parser.add_argument("--agents", default=",".join(AGENTS))
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--repos", default=",".join(DEFAULT_REPOS))
    parser.add_argument("--session-mode", choices=SESSION_MODES, default="combined")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--recompute-hermes", action="store_true")
    parser.add_argument("--confirm-spend", action="store_true")
    parser.add_argument("--max-spend-usd", type=float, default=5.0)
    parser.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    parser.add_argument("--milestone-timeout", type=int, default=DEFAULT_MILESTONE_TIMEOUT)
    parser.add_argument("--out-dir", default="/tmp/tr-commit0-crossover")
    parser.add_argument("--commit0-dir", default=str(DEFAULT_COMMIT0_DIR))
    parser.add_argument("--hermes-model", default=None)
    parser.add_argument("--hermes-provider", default=None)
    parser.add_argument("--hermes-context-length", type=int, default=None)
    parser.add_argument("--ws-trigger", type=int, default=None)
    parser.add_argument("--ws-target", type=int, default=None)
    parser.add_argument("--ws-min-batch", type=int, default=None)
    parser.add_argument("--claude-model", default=None)
    parser.add_argument("--working-set-only", action="store_true")
    parser.add_argument("--stop-after-milestone", type=int, default=None)
    parser.add_argument("--save-checkpoint", default=None)
    parser.add_argument("--resume-checkpoint", default=None)
    parser.add_argument("--start-from-milestone", type=int, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.recompute_hermes:
        res = recompute_hermes_summary(args.out_dir)
        print(f"Recomputed {res['jsonl_path']}, {res['summary_path']}, SVGs={res['svg_paths']}")
        return 0

    agents = tuple(a.strip() for a in str(args.agents).split(",") if a.strip())
    arms = tuple(a.strip() for a in str(args.arms).split(",") if a.strip())
    repos = tuple(r.strip() for r in str(args.repos).split(",") if r.strip())
    models = {
        k: v for k, v in {"hermes": args.hermes_model, "claude": args.claude_model}.items() if v
    }

    try:
        res = run_commit0_crossover(
            agents=agents,
            arms=arms,
            repos=repos,
            session_mode=args.session_mode,
            dry_run=not args.live,
            confirm_spend=args.confirm_spend,
            max_spend_usd=args.max_spend_usd,
            out_dir=args.out_dir,
            commit0_dir=args.commit0_dir,
            models=models,
            max_turns=max(1, int(args.max_turns)),
            milestone_timeout=max(10, int(args.milestone_timeout)),
            working_set_only=bool(args.working_set_only),
            stop_after_milestone=args.stop_after_milestone,
            save_checkpoint=args.save_checkpoint,
            resume_checkpoint=args.resume_checkpoint,
            start_from_milestone=args.start_from_milestone,
            hermes_provider=args.hermes_provider,
            hermes_context_length=args.hermes_context_length,
            ws_trigger_tokens=args.ws_trigger,
            ws_target_tokens=args.ws_target,
            ws_min_batch_tokens=args.ws_min_batch,
        )
    except (ValueError, RuntimeError, FileNotFoundError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    if res["dry_run"]:
        print("DRY RUN — SYNTHETIC TELEMETRY, NOT BILLED RESULTS")
    print(f"Wrote {res['jsonl_path']}, {res['summary_path']}, SVGs={res['svg_paths']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
