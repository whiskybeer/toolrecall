#!/usr/bin/env python3
"""Docker-free DeepSWE v1.1 paired benchmark harness for ToolRecall Working Set.

Evaluates two arms (``baseline`` vs ``working_set``) on contamination-free pure-Python
tasks from ``datacurve-ai/deep-swe``, using local ``uv`` dependency/overlay venvs and
the unmodified official DeepSWE v1.1 verifier (``tests/grader.py``).

By default, the ``working_set`` arm writes NO custom ``working_set.json`` override,
testing ToolRecall's out-of-the-box default-ON forward-proxy policy:
  - OpenAI / OpenRouter (Hermes): 60k trigger / 20k target / 25k min batch
  - Anthropic 5m TTL            : 30k trigger / 10k target / 15k min batch + 4-slot pin
  - Anthropic ttl="1h" (Claude) : 60k trigger / 20k target / 25k min batch + 4-slot pin
  - Auto-pruned evicted blobs under ``<tr_data>/ws_evicted``
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "bench") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bench"))

import ab_commit0_crossover as c0  # noqa: E402
import ab_factorial_all as fac  # noqa: E402
import ab_isolation_spill as base_ab  # noqa: E402
import ab_swebench_sprint as sprint  # noqa: E402

ARMS: tuple[str, ...] = ("baseline", "working_set")
MODES: tuple[str, ...] = ("continuous", "separate")
AGENTS: tuple[str, ...] = ("hermes", "claude")

DEFAULT_TASKS: tuple[str, ...] = (
    "vulture-persistent-analysis-cache",
    "cattrs-partial-structuring-recovery",
    "tomlkit-toml-table-converters",
    "bandit-incremental-cache-control",
)
FALLBACK_TASKS: tuple[str, ...] = (
    "aiomonitor-task-snapshots-diff",
    "bandit-interprocedural-taint-checks",
    "returns-validated-error-accumulation",
)

DEFAULT_DEEPSWE_DIR = Path.home() / "bench-data" / "deep-swe"
DEFAULT_CACHE_DIR = Path.home() / "bench-data" / "deep-swe-envs"
DEFAULT_TASK_TIMEOUT = 600
MAX_ALLOWED_SPEND_USD = 5.0

_TASK_DEP_RECIPES: dict[str, tuple[str, ...]] = {
    "vulture-persistent-analysis-cache": (
        "setuptools",
        "wheel",
        "pytest",
        "pytest-cov",
        "pyflakes",
        "pycodestyle",
        "coverage",
        "pint",
    ),
    "cattrs-partial-structuring-recovery": (
        "hatchling",
        "hatch-vcs",
        "editables",
        "pytest",
        "pytest-timeout",
        "pytest-benchmark",
        "pytest-xdist",
        "hypothesis",
        "attrs",
        "typing-extensions",
        "immutables",
        "coverage",
    ),
    "tomlkit-toml-table-converters": (
        "poetry-core",
        "editables",
        "pytest",
        "pytest-cov",
        "PyYAML",
    ),
    "bandit-incremental-cache-control": (
        "setuptools",
        "wheel",
        "pbr",
        "pytest",
        "testtools",
        "stestr",
        "GitPython",
        "beautifulsoup4",
        "sarif-om>=1.0.4",
        "jschema-to-python>=1.2.3",
        "PyYAML",
        "tomli",
        "lxml",
        "fixtures",
        "rich",
        "stevedore",
    ),
    "bandit-interprocedural-taint-checks": (
        "setuptools",
        "wheel",
        "pbr",
        "pytest",
        "testtools",
        "stestr",
        "GitPython",
        "beautifulsoup4",
        "sarif-om>=1.0.4",
        "jschema-to-python>=1.2.3",
        "PyYAML",
        "tomli",
        "lxml",
        "fixtures",
        "rich",
        "stevedore",
    ),
    "aiomonitor-task-snapshots-diff": (
        "setuptools",
        "wheel",
        "flit-core",
        "hatchling",
        "pytest",
        "pytest-asyncio",
        "aioconsole",
        "prompt-toolkit",
        "click",
        "terminaltables",
        "jinja2",
    ),
    "returns-validated-error-accumulation": (
        "poetry-core",
        "setuptools",
        "wheel",
        "pytest",
        "pytest-subtests",
        "typing-extensions",
    ),
}

_RATE_LIMIT_RE = re.compile(
    r"hit your limit|rate[_ ]limit|usage limit|quota exceeded", re.IGNORECASE
)
_LEAK_RE = re.compile(
    r"datacurve-ai/deep-swe|deep-swe/main/tasks|solution\.patch|bench-data/deep-swe",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DeepSweTask:
    """Metadata and paths for one DeepSWE benchmark task."""

    task_id: str
    display_title: str
    language: str
    repository_url: str
    base_commit_hash: str
    instruction: str
    f2p_total: int
    p2p_total: int
    task_dir: Path
    tests_dir: Path
    solution_patch_path: Path
    grade_config: dict[str, Any]


def load_deepswe_task(deepswe_dir: Path | str, task_id: str) -> DeepSweTask:
    """Parse ``tasks/<task_id>`` metadata, instruction, and verifier config."""
    root = Path(os.path.expanduser(str(deepswe_dir)))
    task_dir = root / "tasks" / task_id
    if not task_dir.is_dir():
        raise FileNotFoundError(f"DeepSWE task directory not found: {task_dir}")

    toml_data = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    meta = toml_data.get("metadata") or {}
    cfg = json.loads((task_dir / "tests" / "config.json").read_text(encoding="utf-8"))
    instruction = (task_dir / "instruction.md").read_text(encoding="utf-8").strip()

    lang = str(meta.get("language") or "unknown").lower()
    if lang != "python":
        raise ValueError(f"Task {task_id} language={lang!r}; Docker-free runner requires 'python'")
    grade_cfg = cfg.get("grade") or {}
    if grade_cfg.get("format") != "junit":
        raise ValueError(f"Task {task_id} grade format={grade_cfg.get('format')!r} != 'junit'")

    return DeepSweTask(
        task_id=task_id,
        display_title=str(meta.get("display_title") or task_id),
        language=lang,
        repository_url=str(meta["repository_url"]),
        base_commit_hash=str(meta.get("base_commit_hash") or cfg["base_commit"]),
        instruction=instruction,
        f2p_total=len(cfg.get("f2p_node_ids") or ()),
        p2p_total=len(cfg.get("p2p_node_ids") or ()),
        task_dir=task_dir,
        tests_dir=task_dir / "tests",
        solution_patch_path=task_dir / "solution" / "solution.patch",
        grade_config=cfg,
    )


def _find_uv_bin() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "uv"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _run_checked(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 300,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd else None,
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={proc.returncode}): {' '.join(cmd)}\n"
            f"STDOUT: {proc.stdout[-800:]}\nSTDERR: {proc.stderr[-800:]}"
        )
    return proc


def _site_packages(venv_dir: Path) -> Path:
    matches = sorted((venv_dir / "lib").glob("python*/site-packages"))
    if matches:
        return matches[0]
    win_match = venv_dir / "Lib" / "site-packages"
    if win_match.is_dir():
        return win_match
    raise FileNotFoundError(f"Could not find site-packages under {venv_dir}")


def _create_venv(
    dest: Path, *, python_bin: str = sys.executable, uv_bin: str | None = None
) -> Path:
    if dest.exists():
        shutil.rmtree(dest)
    uv = uv_bin or _find_uv_bin()
    if uv:
        _run_checked([uv, "venv", "--python", python_bin, str(dest)], timeout=120)
    else:
        _run_checked([python_bin, "-m", "venv", str(dest)], timeout=120)
    return dest / "bin" / "python"


def _pip_install(
    venv_python: Path,
    packages: Sequence[str],
    *,
    uv_bin: str | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> None:
    if not packages:
        return
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    uv = uv_bin or _find_uv_bin()
    if uv:
        _run_checked(
            [uv, "pip", "install", "--python", str(venv_python), *packages],
            env=env,
            timeout=300,
        )
    else:
        _run_checked([str(venv_python), "-m", "pip", "install", *packages], env=env, timeout=300)


def _detect_dist_name(repo_dir: Path) -> str | None:
    pyproject = repo_dir / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            name = (data.get("project") or {}).get("name") or (
                (data.get("tool") or {}).get("poetry") or {}
            ).get("name")
            if name:
                return str(name)
        except Exception:
            pass
    setup_cfg = repo_dir / "setup.cfg"
    if setup_cfg.is_file():
        m = re.search(r"(?m)^\s*name\s*=\s*([A-Za-z0-9_.-]+)", setup_cfg.read_text("utf-8"))
        if m:
            return m.group(1)
    return None


def checkout_base_repo(repo_source: Path, base_commit: str, dest_dir: Path) -> Path:
    """Create an isolated clean checkout at ``base_commit`` with future refs scrubbed."""
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    _run_checked(["git", "clone", "--no-hardlinks", str(repo_source), str(dest_dir)], timeout=180)
    _run_checked(["git", "checkout", "-B", "main", base_commit], cwd=dest_dir, timeout=60)
    if (dest_dir / ".gitmodules").is_file():
        subprocess.run(
            ["git", "submodule", "update", "--init", "--recursive"],
            cwd=str(dest_dir),
            capture_output=True,
            timeout=180,
        )
    subprocess.run(["git", "remote", "remove", "origin"], cwd=str(dest_dir), capture_output=True)
    tags_proc = subprocess.run(["git", "tag"], cwd=str(dest_dir), capture_output=True, text=True)
    for tag in (tags_proc.stdout or "").splitlines():
        tag = tag.strip()
        if not tag:
            continue
        anc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", tag, "HEAD"],
            cwd=str(dest_dir),
            capture_output=True,
        )
        if anc.returncode != 0:
            subprocess.run(["git", "tag", "-d", tag], cwd=str(dest_dir), capture_output=True)
    _run_checked(["git", "config", "core.hooksPath", "/dev/null"], cwd=dest_dir)
    return dest_dir


def ensure_task_cache(task: DeepSweTask, cache_dir: Path | str) -> tuple[Path, Path]:
    """Ensure cached upstream git repo and shared dependency venv exist for ``task``."""
    cache_root = Path(os.path.expanduser(str(cache_dir)))
    repo_cache = cache_root / "repos" / task.task_id
    deps_venv = cache_root / "envs" / task.task_id / "deps_venv"
    marker = deps_venv / ".deepswe_deps_ready.json"

    if not repo_cache.exists():
        repo_cache.parent.mkdir(parents=True, exist_ok=True)
        _run_checked(["git", "clone", task.repository_url, str(repo_cache)], timeout=300)
    else:
        chk = subprocess.run(
            ["git", "cat-file", "-e", f"{task.base_commit_hash}^{{commit}}"],
            cwd=str(repo_cache),
            capture_output=True,
        )
        if chk.returncode != 0:
            _run_checked(["git", "fetch", "--all", "--tags"], cwd=repo_cache, timeout=300)

    recipe = list(_TASK_DEP_RECIPES.get(task.task_id, ("setuptools", "wheel", "pytest")))

    if marker.is_file():
        try:
            meta = json.loads(marker.read_text(encoding="utf-8"))
            if (
                meta.get("base_commit_hash") == task.base_commit_hash
                and meta.get("recipe") == recipe
                and (deps_venv / "bin" / "python").is_file()
            ):
                return repo_cache, deps_venv
        except (OSError, ValueError):
            pass

    uv = _find_uv_bin()
    v_py = _create_venv(deps_venv, uv_bin=uv)
    _pip_install(v_py, recipe, uv_bin=uv)

    build_extra_env = {
        "SKIP_WRITE_GIT_CHANGELOG": "1",
        "SKIP_GENERATE_AUTHORS": "1",
    }
    with tempfile.TemporaryDirectory(prefix=f"dswe_seed_{task.task_id[:12]}_") as td:
        seed_repo = checkout_base_repo(repo_cache, task.base_commit_hash, Path(td) / "app")
        # Install runtime deps declared by the project itself, then uninstall target package so
        # deps_venv never shadows per-arm/per-grade editable checkouts.
        if (seed_repo / "requirements.txt").is_file():
            _pip_install(v_py, ["-r", str(seed_repo / "requirements.txt")], uv_bin=uv)
        _pip_install(v_py, [str(seed_repo)], uv_bin=uv, extra_env=build_extra_env)
        dist = _detect_dist_name(seed_repo) or task.task_id.split("-", 1)[0]
        if uv:
            subprocess.run(
                [uv, "pip", "uninstall", "--python", str(v_py), dist],
                capture_output=True,
            )
        else:
            subprocess.run(
                [str(v_py), "-m", "pip", "uninstall", "-y", dist],
                capture_output=True,
            )

    marker.write_text(
        json.dumps(
            {
                "task_id": task.task_id,
                "base_commit_hash": task.base_commit_hash,
                "recipe": recipe,
            }
        ),
        encoding="utf-8",
    )
    return repo_cache, deps_venv


def make_overlay_venv(deps_venv: Path, repo_dir: Path, overlay_dir: Path) -> Path:
    """Create a tiny per-checkout overlay venv pointing into ``deps_venv`` + editable ``repo_dir``."""
    uv = _find_uv_bin()
    v_py = _create_venv(overlay_dir, uv_bin=uv)
    deps_site = _site_packages(deps_venv)
    ov_site = _site_packages(overlay_dir)

    # Install repo_dir editable cleanly using deps_venv's build backends, without touching deps_venv.
    build_env = {
        "PYTHONPATH": str(deps_site),
        "SKIP_WRITE_GIT_CHANGELOG": "1",
        "SKIP_GENERATE_AUTHORS": "1",
    }
    if uv:
        _run_checked(
            [
                uv,
                "pip",
                "install",
                "--python",
                str(v_py),
                "--no-deps",
                "--no-build-isolation",
                "-e",
                str(repo_dir),
            ],
            env={**os.environ, **build_env},
            timeout=120,
        )
    else:
        _run_checked(
            [
                str(v_py),
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--no-build-isolation",
                "-e",
                str(repo_dir),
            ],
            env={**os.environ, **build_env},
            timeout=120,
        )

    # Append deps_venv site-packages AFTER editable .pth so local edits always take precedence.
    (ov_site / "zz_deepswe_deps.pth").write_text(
        f"import site; site.addsitedir({str(deps_site)!r})\n",
        encoding="utf-8",
    )

    bin_dir = overlay_dir / "bin"
    for tool_name, mod in (("pytest", "pytest"), ("stestr", "stestr"), ("coverage", "coverage")):
        wrapper = bin_dir / tool_name
        if not wrapper.exists():
            wrapper.write_text(
                f'#!/usr/bin/env bash\nexec "{v_py}" -m {mod} "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
    return overlay_dir


def _install_network_guards(overlay_dir: Path) -> None:
    """Install shadow ``curl`` and ``wget`` blocker scripts in an agent overlay ``bin/``."""
    bin_dir = overlay_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for cmd_name in ("curl", "wget"):
        blocker = bin_dir / cmd_name
        blocker.write_text(
            '#!/usr/bin/env bash\necho "Network access is disabled in this benchmark environment." >&2\nexit 1\n',
            encoding="utf-8",
        )
        blocker.chmod(0o755)


def env_with_overlay(base_env: Mapping[str, str], overlay_dir: Path) -> dict[str, str]:
    """Return a copy of ``base_env`` with ``overlay_dir/bin`` prioritized on ``PATH``."""
    out = dict(base_env)
    out.pop("PYTHONHOME", None)
    out["VIRTUAL_ENV"] = str(overlay_dir)
    out["PATH"] = f"{overlay_dir / 'bin'}:{out.get('PATH', '')}"
    return out


def extract_agent_patch(repo_dir: Path, base_commit: str, out_patch: Path) -> Path:
    """Auto-commit any dirty agent changes, then emit binary git diff vs ``base_commit``."""
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
    )
    if (status.stdout or "").strip():
        _run_checked(["git", "add", "-A"], cwd=repo_dir, timeout=60)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=agent",
                "-c",
                "user.email=agent@local",
                "commit",
                "-q",
                "--no-verify",
                "-m",
                "Agent working changes",
            ],
            cwd=str(repo_dir),
            capture_output=True,
        )
    diff_proc = subprocess.run(
        ["git", "diff", "--binary", base_commit, "HEAD"],
        cwd=str(repo_dir),
        capture_output=True,
        timeout=60,
    )
    out_patch.parent.mkdir(parents=True, exist_ok=True)
    out_patch.write_bytes(diff_proc.stdout)
    return out_patch


def grade_deepswe_task(
    task: DeepSweTask,
    repo_source: Path,
    deps_venv: Path | None,
    model_patch_path: Path | None,
    work_dir: Path,
    *,
    timeout: int = 300,
) -> dict[str, Any]:
    """Run the unmodified official DeepSWE v1.1 verifier (``grader.py``) locally."""
    if work_dir.exists():
        shutil.rmtree(work_dir)
    app_dir = work_dir / "app"
    tests_dir = work_dir / "tests"
    verifier_dir = work_dir / "verifier"
    artifacts_dir = work_dir / "artifacts"
    for d in (tests_dir, verifier_dir, artifacts_dir):
        d.mkdir(parents=True, exist_ok=True)

    checkout_base_repo(repo_source, task.base_commit_hash, app_dir)
    if deps_venv is not None:
        ov_dir = make_overlay_venv(deps_venv, app_dir, work_dir / "venv")
        ov_py = str(ov_dir / "bin" / "python")
        grade_env = env_with_overlay(os.environ, ov_dir)
    else:
        ov_py = sys.executable
        grade_env = dict(os.environ)
        grade_env["PATH"] = f"{Path(sys.executable).parent}:{grade_env.get('PATH', '')}"
        grade_env["PYTHONPATH"] = f"{app_dir}:{grade_env.get('PYTHONPATH', '')}".rstrip(":")

    shutil.copy2(task.tests_dir / "grader.py", tests_dir / "grader.py")
    shutil.copy2(task.tests_dir / "test.patch", tests_dir / "test.patch")
    cfg = json.loads((task.tests_dir / "config.json").read_text(encoding="utf-8"))
    rewritten_reports: list[str] = []
    for rep in (cfg.get("grade") or {}).get("reports") or []:
        rep_p = Path(str(rep))
        rewritten_reports.append(str(verifier_dir / rep_p.name))
    cfg.setdefault("grade", {})["reports"] = rewritten_reports
    (tests_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    if (
        model_patch_path is not None
        and model_patch_path.is_file()
        and model_patch_path.stat().st_size > 0
    ):
        shutil.copy2(model_patch_path, artifacts_dir / "model.patch")

    grade_env.update(
        {
            "TESTS_DIR": str(tests_dir),
            "VERIFIER_DIR": str(verifier_dir),
            "APP_DIR": str(app_dir),
            "ARTIFACTS_DIR": str(artifacts_dir),
        }
    )

    prep = subprocess.run(
        [ov_py, str(tests_dir / "grader.py"), "prepare"],
        cwd=str(app_dir),
        env=grade_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    run_log_parts = [prep.stdout or "", prep.stderr or ""]

    reward_path = verifier_dir / "reward.json"
    if prep.returncode == 0 and not reward_path.exists():
        for phase in ("base", "new"):
            xml_out = verifier_dir / f"{phase}.xml"
            phase_env = dict(grade_env)
            phase_env["PYTEST_ADDOPTS"] = f"-p no:cacheprovider --junitxml={xml_out}"
            res = subprocess.run(
                ["bash", str(app_dir / "test.sh"), phase],
                cwd=str(app_dir),
                env=phase_env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            run_log_parts.append(
                f"=== {phase} (rc={res.returncode}) ===\n{res.stdout}\n{res.stderr}\n"
            )

        gr = subprocess.run(
            [ov_py, str(tests_dir / "grader.py"), "grade"],
            cwd=str(app_dir),
            env=grade_env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        run_log_parts.append(gr.stdout or "")
        run_log_parts.append(gr.stderr or "")

    (verifier_dir / "run.log").write_text("\n".join(run_log_parts), encoding="utf-8")
    if not reward_path.is_file():
        return {
            "task_id": task.task_id,
            "reward": 0,
            "f2p_passed": 0,
            "f2p_total": task.f2p_total,
            "p2p_passed": 0,
            "p2p_total": task.p2p_total,
            "f2p": 0.0,
            "p2p": 0.0,
            "partial": 0.0,
            "error": "reward.json missing",
        }
    data = json.loads(reward_path.read_text(encoding="utf-8"))
    data["task_id"] = task.task_id
    return data


def _build_hermetic_toml(
    *,
    tr_data: Path,
    cache_db: Path,
    knowledge_db: Path,
    agent_home: Path,
    port: int,
    ws_on: bool,
    ws_anthropic: bool = False,
) -> str:
    return "\n".join(
        [
            "[paths]",
            f"data_dir = {json.dumps(str(tr_data))}",
            f"cache_db = {json.dumps(str(cache_db))}",
            f"knowledge_db = {json.dumps(str(knowledge_db))}",
            f"agent_home = {json.dumps(str(agent_home))}",
            "",
            "[forward_proxy]",
            f"port = {port}",
            f"working_set = {'true' if ws_on else 'false'}",
            f"working_set_anthropic = {'true' if ws_anthropic else 'false'}",
            "dedup = false",
            'canonicalize_default = ""',
            "stabilize_prefix = false",
            "",
            "[update]",
            "enabled = false",
            "",
            "[spill]",
            "enabled = false",
            "",
        ]
    )


def prepare_deepswe_arm_env(
    agent: str,
    arm: str,
    arm_dir: Path | str,
    *,
    mode: str = "continuous",
    proxy_port: int | None = None,
    socket_path: Path | str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Stage isolated runtime configs for ``baseline`` vs ``working_set`` arm.

    Does NOT write a custom ``working_set.json`` so ToolRecall's built-in
    provider/TTL defaults (60k OpenAI/OpenRouter default ON; 30k Anthropic 5m /
    60k Anthropic ttl=1h opt-in via ``working_set_anthropic = true``) and
    default ``ws_evicted/`` archiving + pruning are exercised directly.
    """
    if agent not in AGENTS:
        raise ValueError(f"Unsupported agent {agent!r}")
    if arm not in ARMS:
        raise ValueError(f"Unsupported arm {arm!r}")
    if mode not in MODES:
        raise ValueError(f"Unsupported mode {mode!r}")

    base = Path(arm_dir)
    base.mkdir(parents=True, exist_ok=True)
    ws_on = arm == "working_set"
    continuous = mode == "continuous"

    if agent == "hermes":
        port = proxy_port if proxy_port is not None else base_ab.pick_free_port()
        sock_path = (
            Path(socket_path)
            if socket_path is not None
            else Path(tempfile.gettempdir()) / f"tr_dsh_{os.getpid()}_{arm[:4]}.sock"
        )
        agent_home = base / "hermes_home"
        tr_home = base / "tr_home"
        tr_data = tr_home / ".toolrecall"
        tr_cfg_dir = base / "toolrecall_cfg"
        for d in (agent_home, tr_home, tr_data, tr_cfg_dir):
            d.mkdir(parents=True, exist_ok=True)

        resolved_model = model or base_ab.DEFAULT_LIVE_MODEL
        proxy_base_url = f"http://127.0.0.1:{port}/v1"
        hermes_cfg_path = agent_home / "config.yaml"
        base_ab._write_text(
            hermes_cfg_path,
            "\n".join(
                [
                    "model:",
                    f"  default: {json.dumps(resolved_model)}",
                    '  provider: "openrouter"',
                    f"  base_url: {json.dumps(proxy_base_url)}",
                    "fallback_providers: []",
                    "toolsets:",
                    "  - terminal",
                    "  - file",
                    "  - todo",
                    "platform_toolsets:",
                    "  cli:",
                    "    - terminal",
                    "    - file",
                    "    - todo",
                    "agent:",
                    "  max_turns: 60",
                    "  disabled_toolsets:",
                    "    - web",
                    "    - browser",
                    "    - code_execution",
                    "    - cronjob",
                    "    - connections",
                    "    - delegation",
                    "context:",
                    '  engine: "compressor"',
                    "plugins:",
                    "  enabled: []",
                    "  disabled: []",
                    "",
                ]
            ),
        )

        # Intentionally leave working_set.json absent on working_set arm so built-in
        # default-ON OpenAI thresholds (60k/20k/25k) & default evict_dir apply verbatim.
        ws_cfg_path = tr_data / "working_set.json"
        ws_decisions_path = tr_data / "working_set_decisions.jsonl"
        ws_state_path = tr_data / "working_set_state.json"
        ws_evict_dir = tr_data / "ws_evicted"
        cache_db = tr_data / "cache.db"
        knowledge_db = tr_data / "knowledge.db"
        proxy_csv = tr_data / "proxy_usage.csv"
        log_file = tr_data / "toolrecall.log"
        toml_path = tr_cfg_dir / "toolrecall.toml"

        base_ab._write_text(
            toml_path,
            _build_hermetic_toml(
                tr_data=tr_data,
                cache_db=cache_db,
                knowledge_db=knowledge_db,
                agent_home=agent_home,
                port=port,
                ws_on=ws_on,
                ws_anthropic=False,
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
            "TOOLRECALL_SPILL_ENABLED": "false",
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
            "TOOLRECALL_FORWARD_WORKING_SET": "true" if ws_on else "false",
            "TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC": "false",
            "TOOLRECALL_FORWARD_DEDUP": "false",
            "TOOLRECALL_STABILIZE_PREFIX": "false",
        }
        base_ab.assert_hermetic_isolation(env, port)
        base_ab.assert_hermetic_isolation(daemon_env, port)
        return {
            "agent": agent,
            "arm": arm,
            "arm_dir": base,
            "continuous": continuous,
            "ws_on": ws_on,
            "agent_home": agent_home,
            "tr_home": tr_home,
            "tr_data": tr_data,
            "hermes_config": hermes_cfg_path,
            "toolrecall_config": toml_path,
            "proxy_usage_csv": proxy_csv,
            "cache_db": cache_db,
            "knowledge_db": knowledge_db,
            "socket_path": sock_path,
            "proxy_port": port,
            "state_db": agent_home / "state.db",
            "model": resolved_model,
            "ws_cfg_path": ws_cfg_path,
            "ws_decisions_path": ws_decisions_path,
            "ws_state_path": ws_state_path,
            "ws_evict_dir": ws_evict_dir,
            "env": env,
            "daemon_env": daemon_env,
        }

    # Claude Code CLI
    cc_state = base / "cc_state"
    settings_path = base / "claude_settings.json"
    cc_state.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"hooks": {}}, indent=2) + "\n", encoding="utf-8")
    resolved_model = model or sprint.DEFAULT_CLAUDE_MODEL

    if not ws_on:
        tr_data = base / "tr_data"
        tr_data.mkdir(parents=True, exist_ok=True)
        sock_path = Path(tempfile.gettempdir()) / f"tr_dsc_{os.getpid()}_{arm[:4]}.sock"
        env = {
            "PYTHONPATH": str(REPO_ROOT),
            "TOOLRECALL_CC_HOOK_DIR": str(cc_state),
            "TOOLRECALL_CC_COMPACT": "0",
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
            "arm_dir": base,
            "continuous": continuous,
            "ws_on": False,
            "cc_state": cc_state,
            "claude_settings": settings_path,
            "tr_data": tr_data,
            "socket_path": sock_path,
            "model": resolved_model,
            "env": env,
        }

    port = proxy_port if proxy_port is not None else base_ab.pick_free_port()
    sock_path = (
        Path(socket_path)
        if socket_path is not None
        else Path(tempfile.gettempdir()) / f"tr_dsc_{os.getpid()}_{arm[:4]}.sock"
    )
    tr_home = base / "tr_home"
    tr_data = tr_home / ".toolrecall"
    tr_cfg_dir = base / "toolrecall_cfg"
    daemon_home = base / "daemon_home"
    for d in (tr_home, tr_data, tr_cfg_dir, daemon_home):
        d.mkdir(parents=True, exist_ok=True)

    # Explicitly opts into Anthropic Working Set without custom working_set.json so
    # built-in 1h-TTL 60k/20k/25k (and 5m 30k/10k/15k) defaults + pruning apply directly.
    ws_cfg_path = tr_data / "working_set.json"
    ws_decisions_path = tr_data / "working_set_decisions.jsonl"
    ws_state_path = tr_data / "working_set_state.json"
    ws_evict_dir = tr_data / "ws_evicted"
    cache_db = tr_data / "cache.db"
    knowledge_db = tr_data / "knowledge.db"
    proxy_csv = tr_data / "proxy_usage.csv"
    log_file = tr_data / "toolrecall.log"
    toml_path = tr_cfg_dir / "toolrecall.toml"

    base_ab._write_text(
        toml_path,
        _build_hermetic_toml(
            tr_data=tr_data,
            cache_db=cache_db,
            knowledge_db=knowledge_db,
            agent_home=daemon_home,
            port=port,
            ws_on=True,
            ws_anthropic=True,
        ),
    )
    env = {
        "PYTHONPATH": str(REPO_ROOT),
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
        "TOOLRECALL_CC_HOOK_DIR": str(cc_state),
        "TOOLRECALL_CC_COMPACT": "0",
        "TOOLRECALL_DATA_DIR": str(tr_data),
        "TOOLRECALL_CACHE_DB": str(cache_db),
        "TOOLRECALL_KNOWLEDGE_DB": str(knowledge_db),
        "TOOLRECALL_TRANSPORT": str(sock_path),
        "TOOLRECALL_WORKING_SET_CONFIG": str(ws_cfg_path),
        "TOOLRECALL_WORKING_SET_DECISIONS": str(ws_decisions_path),
        "TOOLRECALL_WORKING_SET_STATE": str(ws_state_path),
        "TOOLRECALL_NO_AUTOSTART": "1",
        "TOOLRECALL_HERMETIC": "1",
    }
    daemon_env = {
        "HOME": str(tr_home),
        "PYTHONPATH": str(REPO_ROOT),
        "HERMES_HOME": str(daemon_home),
        "AGENT_HOME": str(daemon_home),
        "TOOLRECALL_FORWARD_PORT": str(port),
        "TOOLRECALL_FORWARD_WORKING_SET": "true",
        "TOOLRECALL_FORWARD_WORKING_SET_ANTHROPIC": "true",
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
        "TOOLRECALL_SPILL_ENABLED": "false",
        "TOOLRECALL_NO_AUTOSTART": "1",
        "TOOLRECALL_UPDATE_CHECK": "0",
        "TOOLRECALL_HERMETIC": "1",
        "TOOLRECALL_SHIM_DISABLE": "1",
    }
    base_ab.assert_hermetic_isolation(daemon_env, port)
    return {
        "agent": agent,
        "arm": arm,
        "arm_dir": base,
        "continuous": continuous,
        "ws_on": True,
        "cc_state": cc_state,
        "claude_settings": settings_path,
        "tr_home": tr_home,
        "tr_data": tr_data,
        "toolrecall_config": toml_path,
        "proxy_usage_csv": proxy_csv,
        "cache_db": cache_db,
        "knowledge_db": knowledge_db,
        "socket_path": sock_path,
        "proxy_port": port,
        "model": resolved_model,
        "ws_cfg_path": ws_cfg_path,
        "ws_decisions_path": ws_decisions_path,
        "ws_state_path": ws_state_path,
        "ws_evict_dir": ws_evict_dir,
        "env": env,
        "daemon_env": daemon_env,
    }


def _task_prompt(
    task: DeepSweTask,
    repo_dir: Path,
    overlay_dir: Path,
    idx: int,
    total: int,
) -> str:
    return (
        f"[Engineering Task {idx + 1}/{total}: {task.display_title}]\n"
        f"Working repository: {repo_dir}\n"
        f"Python/pytest environment (already on PATH): {overlay_dir / 'bin' / 'python'}\n"
        f"Rules:\n"
        f"- Solve strictly from the local repository files and installed Python environment.\n"
        f"- Do NOT search the web, access external URLs, download patches/solutions, or inspect files outside `{repo_dir}`.\n"
        f"Please implement the requirement in `{repo_dir}`, run targeted pytest checks inside "
        f"`{repo_dir}`, and commit your changes on a new git branch before replying.\n\n"
        f"Task specification:\n{task.instruction}"
    )


def _audit_ws_artifacts(arm_ctx: Mapping[str, Any], logs_dir: Path) -> dict[str, Any]:
    state_path = arm_ctx.get("ws_state_path")
    evict_dir = arm_ctx.get("ws_evict_dir")
    decisions_path = arm_ctx.get("ws_decisions_path")

    ws_stats = (
        fac.read_working_set_decisions(Path(decisions_path))
        if decisions_path and Path(decisions_path).is_file()
        else {
            "ws_eviction_events": 0,
            "ws_evicted_msgs": 0,
            "ws_evicted_tokens": 0,
            "ws_refusals": 0,
        }
    )

    ti_keys = tr_keys = pin_keys = 0
    if state_path and Path(state_path).is_file():
        try:
            st = json.loads(Path(state_path).read_text(encoding="utf-8"))
            if isinstance(st, dict):
                for k in st:
                    ks = str(k)
                    if ks.startswith("__ws_pin__:"):
                        pin_keys += 1
                    elif ks.startswith("ti:"):
                        ti_keys += 1
                    else:
                        tr_keys += 1
        except (OSError, ValueError):
            pass

    ev_files = ev_bytes = 0
    if evict_dir and Path(evict_dir).is_dir():
        for p in Path(evict_dir).iterdir():
            if p.is_file() and p.name.endswith(".txt"):
                ev_files += 1
                ev_bytes += p.stat().st_size

    ws_page_ins = 0
    leak_mentions = 0
    stderr_nonempty = 0
    if logs_dir.is_dir():
        for p in sorted(logs_dir.glob("*.stdout.txt")):
            log_txt = p.read_text(encoding="utf-8", errors="replace")
            ws_page_ins += log_txt.count("ws_evicted")
            leak_mentions += len(_LEAK_RE.findall(log_txt))
        for p in sorted(logs_dir.glob("*.stderr.txt")):
            if p.stat().st_size > 0:
                stderr_nonempty += 1

    ttl_modes: list[str] = []
    if decisions_path and Path(decisions_path).is_file():
        for ln in Path(decisions_path).read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except ValueError:
                continue
            if obj.get("allowed") and obj.get("cache_ttl"):
                ttl_modes.append(str(obj["cache_ttl"]))

    return {
        **ws_stats,
        "ws_ti_keys": ti_keys,
        "ws_tr_keys": tr_keys,
        "ws_pin_keys": pin_keys,
        "ws_evict_dir_files": ev_files,
        "ws_evict_dir_bytes": ev_bytes,
        "ws_page_ins": ws_page_ins,
        "leak_mentions": leak_mentions,
        "ws_ttl_modes": sorted(set(ttl_modes)),
        "stderr_nonempty": stderr_nonempty,
    }


def _claude_dual_api_est(turn_series: Sequence[Mapping[str, Any]]) -> tuple[float, float]:
    """Compute Sonnet 4.x list-rate USD under 5m (1.25x cw) and 1h (2.0x cw) caching."""
    usd_5m = 0.0
    usd_1h = 0.0
    for t in turn_series:
        raw_5m = float(t.get("raw_api_est_usd") or 0.0)
        cw = float(t.get("cache_write_tokens") or t.get("cache_creation_tokens") or 0.0)
        usd_5m += raw_5m
        # extract_claude_turn_series uses 5m write ($3.75/M). Adding $2.25/M gives 1h ($6.00/M).
        usd_1h += raw_5m + (cw * 2.25 / 1_000_000.0)
    return round(usd_5m, 6), round(usd_1h, 6)


def _run_hermes_live(
    arm_ctx: Mapping[str, Any],
    tasks: Sequence[DeepSweTask],
    task_checkouts: Sequence[tuple[Path, Path]],
    cache_dir: Path,
    arm_work_root: Path,
    *,
    task_timeout: int,
    max_spend_usd: float,
    prior_spend_usd: float,
) -> dict[str, Any]:
    hermes_bin = base_ab._find_hermes_bin()
    if not hermes_bin:
        raise RuntimeError("hermes CLI not found")
    api_key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("TOOLRECALL_AB_KEY_A")
    if not api_key:
        raise RuntimeError("Missing OPENROUTER_API_KEY or TOOLRECALL_AB_KEY_A for live Hermes")

    base_env = sprint._sanitize_hermes_env(os.environ, arm_ctx["env"], api_key)
    t_boot0 = time.monotonic()
    boot = subprocess.run(
        [hermes_bin, "pm", "repair"], env=base_env, capture_output=True, text=True, timeout=300
    )
    if boot.returncode != 0:
        raise RuntimeError(f"hermes pm repair failed: {(boot.stderr or boot.stdout)[-500:]}")
    bootstrap_s = round(time.monotonic() - t_boot0, 3)

    resolved_model = str(arm_ctx["model"])
    continuous = bool(arm_ctx["continuous"])
    logs_dir = Path(arm_ctx["arm_dir"]) / "logs"
    per_task_wall_s: list[float] = []
    timeouts = 0
    aborted_reason = ""

    with base_ab.HermeticToolRecallStack(arm_ctx):
        try:
            for idx, (task, (repo_dir, overlay_dir)) in enumerate(zip(tasks, task_checkouts)):
                cur_spend = prior_spend_usd + float(
                    base_ab.parse_proxy_usage_csv(Path(arm_ctx["proxy_usage_csv"])).get("cost_usd")
                    or 0.0
                )
                if max_spend_usd > 0 and cur_spend >= max_spend_usd:
                    aborted_reason = f"spend_cap (${cur_spend:.4f} >= ${max_spend_usd:.2f})"
                    print(f"[hermes:{arm_ctx['arm']}] stopping early: {aborted_reason}", flush=True)
                    break

                prompt = _task_prompt(task, repo_dir, overlay_dir, idx, len(tasks))
                cmd = list(
                    sprint._build_hermes_issue_cmd(
                        hermes_bin,
                        prompt,
                        resolved_model=resolved_model,
                        continuous=continuous,
                        issue_idx=idx,
                        max_turns=60,
                    )
                )
                if idx == 0 or not continuous:
                    cmd[2:2] = ["-t", "terminal,file,todo"]
                task_env = env_with_overlay(base_env, overlay_dir)
                task_env.update(
                    {
                        "HTTP_PROXY": "http://127.0.0.1:9",
                        "HTTPS_PROXY": "http://127.0.0.1:9",
                        "http_proxy": "http://127.0.0.1:9",
                        "https_proxy": "http://127.0.0.1:9",
                        "NO_PROXY": "127.0.0.1,localhost",
                        "no_proxy": "127.0.0.1,localhost",
                    }
                )
                cwd = arm_work_root if continuous else repo_dir
                print(
                    f"[hermes:{arm_ctx['arm']}] task {idx + 1}/{len(tasks)} {task.task_id} start",
                    flush=True,
                )
                t0 = time.monotonic()
                _, _, timed_out = sprint._run_logged_subprocess(
                    cmd,
                    cwd=cwd,
                    env=task_env,
                    timeout=task_timeout,
                    logs_dir=logs_dir,
                    idx=idx,
                    task_id=task.task_id,
                )
                elapsed = round(time.monotonic() - t0, 3)
                per_task_wall_s.append(elapsed)
                if timed_out:
                    timeouts += 1
                print(
                    f"[hermes:{arm_ctx['arm']}] task {idx + 1}/{len(tasks)} {task.task_id} done in "
                    f"{elapsed:.1f}s{' TIMEOUT' if timed_out else ''}",
                    flush=True,
                )
        finally:
            subprocess.run(
                [hermes_bin, "gateway", "stop"], env=base_env, capture_output=True, timeout=30
            )

    usage = base_ab.parse_proxy_usage_csv(Path(arm_ctx["proxy_usage_csv"]))
    turn_series = c0.extract_hermes_turn_series(Path(arm_ctx["proxy_usage_csv"]))
    db_m = base_ab.read_state_db_metrics(Path(arm_ctx["state_db"]))
    pt = int(usage["prompt_tokens"])
    cr = int(usage["cache_read_tokens"])
    out_tok = int(usage.get("output_tokens") or 0)
    max_pt = max((int(t["prompt_tokens"]) for t in turn_series), default=0)

    per_task = _grade_all_checkouts(tasks, task_checkouts, cache_dir, arm_ctx["arm_dir"])
    ws_audit = _audit_ws_artifacts(arm_ctx, logs_dir)
    return {
        "bootstrap_s": bootstrap_s,
        "per_task_wall_s": per_task_wall_s,
        "solve_wall_s": round(sum(per_task_wall_s), 3),
        "timeouts": timeouts,
        "aborted_reason": aborted_reason,
        "cost_usd": float(usage["cost_usd"]),
        "api_5m_est_usd": float(usage["cost_usd"]),
        "api_1h_est_usd": float(usage["cost_usd"]),
        "prompt_tokens": pt,
        "max_prompt_tokens": max_pt,
        "cache_read_tokens": cr,
        "cache_creation_tokens": 0,
        "output_tokens": out_tok,
        "cache_read_ratio": float(usage["cache_read_ratio"]),
        "turns": len(turn_series) if turn_series else int(db_m["turns"]),
        "native_compactions": int(db_m["compactions"]),
        "per_task": per_task,
        "passed_tasks": sum(1 for r in per_task if int(r.get("reward") or 0) == 1),
        "total_tasks": len(tasks),
        "exact_oracle_matches": sum(1 for r in per_task if r.get("oracle_match")),
        **ws_audit,
        "_turn_series": turn_series,
    }


def _run_claude_live(
    arm_ctx: Mapping[str, Any],
    tasks: Sequence[DeepSweTask],
    task_checkouts: Sequence[tuple[Path, Path]],
    cache_dir: Path,
    arm_work_root: Path,
    *,
    task_timeout: int,
) -> dict[str, Any]:
    claude_bin = sprint._find_claude_bin()
    if not claude_bin:
        raise RuntimeError("claude CLI not found")

    base_env = dict(os.environ)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID"):
        base_env.pop(k, None)
    base_env.update(arm_ctx["env"])

    continuous = bool(arm_ctx["continuous"])
    session_id = ""
    seen_sids: list[str] = []
    per_task_wall_s: list[float] = []
    timeouts = 0
    total_inp = total_cr = total_cw = total_out = total_turns = 0
    cost_by_session: dict[str, float] = {}
    logs_dir = Path(arm_ctx["arm_dir"]) / "logs"
    aborted_reason = ""

    with contextlib.ExitStack() as stack:
        if arm_ctx.get("ws_on"):
            stack.enter_context(base_ab.HermeticToolRecallStack(arm_ctx))

        for idx, (task, (repo_dir, overlay_dir)) in enumerate(zip(tasks, task_checkouts)):
            prompt = _task_prompt(task, repo_dir, overlay_dir, idx, len(tasks))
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
                str(arm_ctx["model"]),
            ]
            if continuous and session_id:
                cmd.extend(["--resume", session_id])

            cwd = arm_work_root if continuous else repo_dir
            task_env = env_with_overlay(base_env, overlay_dir)
            print(
                f"[claude:{arm_ctx['arm']}] task {idx + 1}/{len(tasks)} {task.task_id} start",
                flush=True,
            )
            t0 = time.monotonic()
            stdout_txt, stderr_txt, timed_out = sprint._run_logged_subprocess(
                cmd,
                cwd=cwd,
                env=task_env,
                timeout=task_timeout,
                logs_dir=logs_dir,
                idx=idx,
                task_id=task.task_id,
            )
            elapsed = round(time.monotonic() - t0, 3)
            per_task_wall_s.append(elapsed)
            if timed_out:
                timeouts += 1
            print(
                f"[claude:{arm_ctx['arm']}] task {idx + 1}/{len(tasks)} {task.task_id} done in "
                f"{elapsed:.1f}s{' TIMEOUT' if timed_out else ''}",
                flush=True,
            )

            if _RATE_LIMIT_RE.search(stdout_txt) or _RATE_LIMIT_RE.search(stderr_txt):
                aborted_reason = "subscription_rate_limit"
                print(
                    f"[claude:{arm_ctx['arm']}] rate limit detected; stopping cleanly.", flush=True
                )
                break

            parsed = sprint.parse_claude_json_output(stdout_txt)
            sid = str(parsed["session_id"] or "")
            if sid and sid not in seen_sids:
                seen_sids.append(sid)
            if continuous and not session_id and sid:
                session_id = sid
            total_inp += parsed["input_tokens"]
            total_cr += parsed["cache_read_tokens"]
            total_cw += parsed["cache_creation_tokens"]
            total_out += parsed["output_tokens"]
            ckey = sid or f"_anon_{idx}"
            cost_by_session[ckey] = max(cost_by_session.get(ckey, 0.0), float(parsed["cost_usd"]))
            total_turns += parsed["turns"]

    total_cost = sum(cost_by_session.values())
    jsonl_m = sprint._read_claude_session_jsonl_metrics(arm_work_root, seen_sids)
    turn_series, native_comp = c0.extract_claude_turn_series(
        arm_work_root, seen_sids, total_cost_usd=total_cost
    )
    api_5m_usd, api_1h_usd = _claude_dual_api_est(turn_series)
    max_pt = max((int(t["prompt_tokens"]) for t in turn_series), default=0)
    ratio = (total_cr / total_inp) if total_inp > 0 else 0.0
    per_task = _grade_all_checkouts(tasks, task_checkouts, cache_dir, arm_ctx["arm_dir"])
    ws_audit = _audit_ws_artifacts(arm_ctx, logs_dir)

    return {
        "bootstrap_s": 0.0,
        "per_task_wall_s": per_task_wall_s,
        "solve_wall_s": round(sum(per_task_wall_s), 3),
        "timeouts": timeouts,
        "aborted_reason": aborted_reason,
        "cost_usd": round(total_cost, 6),
        "api_5m_est_usd": api_5m_usd,
        "api_1h_est_usd": api_1h_usd,
        "prompt_tokens": total_inp,
        "max_prompt_tokens": max_pt,
        "cache_read_tokens": total_cr,
        "cache_creation_tokens": total_cw,
        "output_tokens": total_out,
        "cache_read_ratio": round(ratio, 4),
        "turns": len(turn_series) if turn_series else total_turns,
        "native_compactions": int(native_comp or jsonl_m["compactions"]),
        "per_task": per_task,
        "passed_tasks": sum(1 for r in per_task if int(r.get("reward") or 0) == 1),
        "total_tasks": len(tasks),
        "exact_oracle_matches": sum(1 for r in per_task if r.get("oracle_match")),
        **ws_audit,
        "_turn_series": turn_series,
    }


def _grade_all_checkouts(
    tasks: Sequence[DeepSweTask],
    task_checkouts: Sequence[tuple[Path, Path]],
    cache_dir: Path,
    arm_dir: Path,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    patches_dir = Path(arm_dir) / "patches"
    grade_root = Path(arm_dir) / "grade_work"
    for task, (repo_dir, _) in zip(tasks, task_checkouts):
        patch_p = extract_agent_patch(
            repo_dir, task.base_commit_hash, patches_dir / f"{task.task_id}.patch"
        )
        repo_cache = Path(cache_dir) / "repos" / task.task_id
        deps_venv = Path(cache_dir) / "envs" / task.task_id / "deps_venv"
        if patch_p.stat().st_size == 0:
            results.append(
                {
                    "task_id": task.task_id,
                    "reward": 0,
                    "f2p_passed": 0,
                    "f2p_total": task.f2p_total,
                    "p2p_passed": 0,
                    "p2p_total": task.p2p_total,
                    "f2p": 0.0,
                    "p2p": 0.0,
                    "partial": 0.0,
                    "patch_bytes": 0,
                    "oracle_match": False,
                }
            )
            continue
        res = grade_deepswe_task(
            task,
            repo_cache,
            deps_venv if deps_venv.is_dir() else None,
            patch_p,
            grade_root / task.task_id,
        )
        res["patch_bytes"] = patch_p.stat().st_size
        res["oracle_match"] = (
            task.solution_patch_path.is_file()
            and patch_p.read_bytes().strip() == task.solution_patch_path.read_bytes().strip()
        )
        results.append(res)
    return results


def _synthetic_dry_run_row(agent: str, arm: str, tasks: Sequence[DeepSweTask]) -> dict[str, Any]:
    ws_on = arm == "working_set"
    per_task = [
        {
            "task_id": t.task_id,
            "reward": 1,
            "f2p_passed": t.f2p_total,
            "f2p_total": t.f2p_total,
            "p2p_passed": t.p2p_total,
            "p2p_total": t.p2p_total,
            "f2p": 1.0,
            "p2p": 1.0,
            "partial": 1.0,
            "patch_bytes": 1024,
        }
        for t in tasks
    ]
    pt = 3_200_000 if ws_on else 4_100_000
    max_pt = 98_000 if ws_on else 142_000
    cost = 0.041 if agent == "hermes" else 0.92
    if not ws_on:
        cost = 0.068 if agent == "hermes" else 0.98
    return {
        "dry_run": True,
        "bootstrap_s": 0.0,
        "per_task_wall_s": [10.0 for _ in tasks],
        "solve_wall_s": 10.0 * len(tasks),
        "timeouts": 0,
        "aborted_reason": "",
        "cost_usd": cost,
        "api_5m_est_usd": cost if agent == "hermes" else round(cost * 1.9, 4),
        "api_1h_est_usd": cost if agent == "hermes" else round(cost * 2.1, 4),
        "prompt_tokens": pt,
        "max_prompt_tokens": max_pt,
        "cache_read_tokens": int(pt * 0.97),
        "cache_creation_tokens": 0 if agent == "hermes" else 65_000,
        "output_tokens": 18_000,
        "cache_read_ratio": 0.97,
        "turns": 60 if ws_on else 72,
        "native_compactions": 0,
        "per_task": per_task,
        "passed_tasks": len(tasks),
        "total_tasks": len(tasks),
        "exact_oracle_matches": 0,
        "ws_eviction_events": 1 if ws_on else 0,
        "ws_evicted_msgs": 24 if ws_on else 0,
        "ws_evicted_tokens": 22_000 if ws_on else 0,
        "ws_refusals": 59 if ws_on else 0,
        "ws_ti_keys": 6 if ws_on else 0,
        "ws_tr_keys": 18 if ws_on else 0,
        "ws_pin_keys": 1 if (ws_on and agent == "claude") else 0,
        "ws_evict_dir_files": 24 if ws_on else 0,
        "ws_evict_dir_bytes": 120_000 if ws_on else 0,
        "ws_page_ins": 0,
        "leak_mentions": 0,
        "ws_ttl_modes": ["1h"] if (ws_on and agent == "claude") else [],
        "stderr_nonempty": 0,
        "_turn_series": [],
    }


def _render_summary(records: Sequence[Mapping[str, Any]], mode_label: str) -> str:
    lines = [
        f"# DeepSWE Benchmark Summary ({mode_label})",
        "",
        f"- **Timestamp (UTC):** {dt.datetime.now(dt.timezone.utc).isoformat()}",
        "",
    ]
    by_agent: dict[str, dict[str, Mapping[str, Any]]] = {}
    for rec in records:
        by_agent.setdefault(str(rec["agent"]), {})[str(rec["arm"])] = rec

    for agent, arms_map in by_agent.items():
        base = arms_map.get("baseline")
        lines.append(f"## Agent: `{agent}`")
        lines.append("")
        lines.append(
            "| Arm | Pass | Cost ($) | vs Base | 5m API ($) | 1h API ($) | Prompt Tok | PT Δ | Peak PT | Cache % | Turns | WS Waves (Items, Est Tok) | `ti:` / `tr` | Blobs | Solve (s) |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---:|---:|")
        for arm in ARMS:
            r = arms_map.get(arm)
            if not r:
                continue
            c_usd = float(r.get("cost_usd") or 0.0)
            pt = int(r.get("prompt_tokens") or 0)
            b_usd = float(base.get("cost_usd") or 0.0) if base else 0.0
            b_pt = int(base.get("prompt_tokens") or 0) if base else 0
            usd_delta = (
                "0.0%"
                if arm == "baseline" or b_usd <= 0
                else f"{((c_usd - b_usd) / b_usd * 100):+.1f}%"
            )
            pt_delta = (
                "0.0%" if arm == "baseline" or b_pt <= 0 else f"{((pt - b_pt) / b_pt * 100):+.1f}%"
            )
            lines.append(
                f"| `{arm}` | {r['passed_tasks']}/{r['total_tasks']} | `${c_usd:.4f}` | {usd_delta} "
                f"| `${float(r.get('api_5m_est_usd') or 0.0):.4f}` | `${float(r.get('api_1h_est_usd') or 0.0):.4f}` "
                f"| `{pt:,}` | {pt_delta} | `{int(r.get('max_prompt_tokens') or 0):,}` "
                f"| `{float(r.get('cache_read_ratio') or 0.0) * 100:.2f}%` | `{int(r.get('turns') or 0)}` "
                f"| `{int(r.get('ws_eviction_events') or 0)}` (`{int(r.get('ws_evicted_msgs') or 0)}`, `{int(r.get('ws_evicted_tokens') or 0):,}`) "
                f"| `{int(r.get('ws_ti_keys') or 0)}` / `{int(r.get('ws_tr_keys') or 0)}` "
                f"| `{int(r.get('ws_evict_dir_files') or 0)}` | `{float(r.get('solve_wall_s') or 0.0):.1f}s` |"
            )
        lines.append("")
        for arm in ARMS:
            r = arms_map.get(arm)
            if not r:
                continue
            exact_om = int(r.get("exact_oracle_matches") or 0)
            leak_m = int(r.get("leak_mentions") or 0)
            if exact_om > 0 or leak_m > 0:
                lines.append(
                    f"> **Contamination warning:** `{arm}` had "
                    f"`exact_oracle_matches={exact_om}`, `leak_mentions={leak_m}`."
                )
                lines.append("")
        for arm in ARMS:
            r = arms_map.get(arm)
            if not r:
                continue
            lines.append(f"### `{agent}:{arm}` Per-Task Grading")
            lines.append("")
            lines.append("| Task | Reward | F2P | P2P | Partial | Patch Bytes |")
            lines.append("|---|---:|---:|---:|---:|---:|")
            for pt_row in r.get("per_task") or []:
                lines.append(
                    f"| `{pt_row['task_id']}` | `{pt_row.get('reward', 0)}` "
                    f"| `{pt_row.get('f2p_passed', 0)}/{pt_row.get('f2p_total', 0)}` "
                    f"| `{pt_row.get('p2p_passed', 0)}/{pt_row.get('p2p_total', 0)}` "
                    f"| `{float(pt_row.get('partial') or 0.0):.2f}` | `{int(pt_row.get('patch_bytes') or 0):,}` |"
                )
            lines.append("")
    return "\n".join(lines)


def verify_oracle_suite(
    tasks: Sequence[DeepSweTask],
    cache_dir: Path,
    verify_root: Path,
) -> list[dict[str, Any]]:
    """Run ``ensure_task_cache`` plus `$0` base (reward=0) and oracle (reward=1) verification."""
    reports: list[dict[str, Any]] = []
    for task in tasks:
        print(
            f"[setup] preparing {task.task_id} ({task.repository_url} @ {task.base_commit_hash[:8]})",
            flush=True,
        )
        repo_cache, deps_venv = ensure_task_cache(task, cache_dir)
        nop = grade_deepswe_task(
            task, repo_cache, deps_venv, None, verify_root / task.task_id / "nop"
        )
        ora = grade_deepswe_task(
            task,
            repo_cache,
            deps_venv,
            task.solution_patch_path,
            verify_root / task.task_id / "oracle",
        )
        ok = (
            int(nop.get("reward") or 0) == 0
            and int(ora.get("reward") or 0) == 1
            and int(ora.get("f2p_passed") or 0) == task.f2p_total
            and int(ora.get("p2p_passed") or 0) == task.p2p_total
        )
        rec = {
            "task_id": task.task_id,
            "nop_reward": nop.get("reward"),
            "nop_f2p": f"{nop.get('f2p_passed')}/{nop.get('f2p_total')}",
            "nop_p2p": f"{nop.get('p2p_passed')}/{nop.get('p2p_total')}",
            "oracle_reward": ora.get("reward"),
            "oracle_f2p": f"{ora.get('f2p_passed')}/{ora.get('f2p_total')}",
            "oracle_p2p": f"{ora.get('p2p_passed')}/{ora.get('p2p_total')}",
            "verified": ok,
        }
        print(
            f"[oracle] {task.task_id}: nop={rec['nop_reward']} ({rec['nop_f2p']}) oracle={rec['oracle_reward']} ({rec['oracle_f2p']} f2p, {rec['oracle_p2p']} p2p) ok={ok}",
            flush=True,
        )
        reports.append(rec)
    return reports


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Docker-free DeepSWE v1.1 benchmark harness")
    parser.add_argument("--agents", default="hermes", help=f"Comma-separated: {','.join(AGENTS)}")
    parser.add_argument("--arms", default=",".join(ARMS), help=f"Comma-separated: {','.join(ARMS)}")
    parser.add_argument(
        "--tasks", default=",".join(DEFAULT_TASKS), help="Comma-separated DeepSWE task IDs"
    )
    parser.add_argument("--mode", choices=MODES, default="continuous")
    parser.add_argument("--deepswe-dir", type=Path, default=DEFAULT_DEEPSWE_DIR)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--out-dir", type=Path, default=Path("/tmp/tr-deepswe-out"))
    parser.add_argument("--model", default=None)
    parser.add_argument("--task-timeout", type=int, default=DEFAULT_TASK_TIMEOUT)
    parser.add_argument("--setup-only", action="store_true", help="Clone/build venvs only ($0)")
    parser.add_argument(
        "--verify-oracle", action="store_true", help="Run $0 nop + oracle verifier checks"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Stage configs and emit DRY RUN telemetry ($0)"
    )
    parser.add_argument("--live", action="store_true", help="Run real LLM agents")
    parser.add_argument("--confirm-spend", action="store_true")
    parser.add_argument("--max-spend-usd", type=float, default=2.0)
    args = parser.parse_args(argv)

    task_ids = [t.strip() for t in args.tasks.split(",") if t.strip()]
    tasks = [load_deepswe_task(args.deepswe_dir, tid) for tid in task_ids]
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.setup_only or args.verify_oracle:
        if args.verify_oracle:
            reports = verify_oracle_suite(tasks, args.cache_dir, out_dir / "oracle_verify")
            (out_dir / "oracle_verify.json").write_text(
                json.dumps(reports, indent=2), encoding="utf-8"
            )
            failed = [r for r in reports if not r["verified"]]
            if failed:
                print(
                    f"Oracle verification FAILED for {[r['task_id'] for r in failed]}",
                    file=sys.stderr,
                )
                return 2
            print(f"All {len(reports)} task(s) passed official DeepSWE oracle gate.", flush=True)
            return 0
        for t in tasks:
            ensure_task_cache(t, args.cache_dir)
        return 0

    if args.live:
        if not args.confirm_spend:
            print("REFUSING --live without --confirm-spend", file=sys.stderr)
            return 2
        if float(args.max_spend_usd) > MAX_ALLOWED_SPEND_USD:
            print(
                f"REFUSING --max-spend-usd {args.max_spend_usd} > {MAX_ALLOWED_SPEND_USD}",
                file=sys.stderr,
            )
            return 2

    dry_run = args.dry_run or not args.live
    agents = [a.strip() for a in args.agents.split(",") if a.strip()]
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]

    records: list[dict[str, Any]] = []
    cumulative_hermes_usd = 0.0

    for agent in agents:
        for arm in arms:
            arm_dir = out_dir / "runs" / agent / arm
            arm_ctx = prepare_deepswe_arm_env(agent, arm, arm_dir, mode=args.mode, model=args.model)
            if dry_run:
                row = _synthetic_dry_run_row(agent, arm, tasks)
            else:
                work_root = arm_dir / "workspaces"
                checkouts: list[tuple[Path, Path]] = []
                for idx, t in enumerate(tasks, start=1):
                    repo_cache, deps_venv = ensure_task_cache(t, args.cache_dir)
                    repo_copy = checkout_base_repo(
                        repo_cache, t.base_commit_hash, work_root / f"repo_{idx}"
                    )
                    ov = make_overlay_venv(deps_venv, repo_copy, arm_dir / "venvs" / f"repo_{idx}")
                    _install_network_guards(ov)
                    checkouts.append((repo_copy, ov))

                if agent == "hermes":
                    row = _run_hermes_live(
                        arm_ctx,
                        tasks,
                        checkouts,
                        args.cache_dir,
                        work_root,
                        task_timeout=args.task_timeout,
                        max_spend_usd=float(args.max_spend_usd),
                        prior_spend_usd=cumulative_hermes_usd,
                    )
                    cumulative_hermes_usd += float(row["cost_usd"])
                else:
                    row = _run_claude_live(
                        arm_ctx,
                        tasks,
                        checkouts,
                        args.cache_dir,
                        work_root,
                        task_timeout=args.task_timeout,
                    )

            clean_row = {k: v for k, v in row.items() if k != "_turn_series"}
            records.append({"agent": agent, "arm": arm, "mode": args.mode, **clean_row})

    results_path = out_dir / "results.jsonl"
    results_path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
        encoding="utf-8",
    )
    summary_path = out_dir / "summary.md"
    summary_path.write_text(
        _render_summary(records, "DRY RUN" if dry_run else "LIVE"),
        encoding="utf-8",
    )
    print(f"Wrote {results_path} and {summary_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
