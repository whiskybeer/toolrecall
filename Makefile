# ToolRecall — Developer Makefile
#
# This Makefile is for **contributors and maintainers only**.
# End-users install via `pip install toolrecall` or `pipx install toolrecall`.
#
# Key design choices:
#   - All commands use `uv run` for speed (uv replaces pip install in editable mode)
#   - If uv isn't installed, a comment flag triggers automatic pip fallback
#   - Test, lint, format, and type-check commands match CI gate expectations
#   - Dev-server target orchestrates daemon + MCP bridge + proxy locally
#
.ONESHELL:            # each recipe = ONE shell; exit status = LAST command's.
                      # Any recipe where an early command must abort the recipe
                      # (gates!) starts with `set -e`. See `check` below.
SHELL := /bin/bash

# ─── Detect uv availability ───────────────────────────────────
HAVE_UV := $(shell command -v uv >/dev/null 2>&1 && echo yes || echo no)
ifeq ($(HAVE_UV),yes)
    PY_RUN   := uv run
    PYTHON   := uv run python
    PIP_INST := uv pip install
    PIP_SYNC := uv sync --extra dev --extra libsql
    VENV_ACT := . .venv/bin/activate
else
    $(warning uv not found — falling back to pip. Install uv: curl -LsSf https://astral.sh/uv/install.sh | sh)
    # Prefer the project venv when it exists: bare python3 would silently run the
    # gate against whatever the system happens to have installed.
    ifneq ($(wildcard .venv/bin/python),)
        PY_RUN := .venv/bin/python
        PYTHON := .venv/bin/python
    else
        PY_RUN := python3
        PYTHON := python3
    endif
    PIP_INST := pip install
    PIP_SYNC := pip install -e ".[dev,libsql]"
    VENV_ACT := :
endif

# ─── Default target ────────────────────────────────────────────
.PHONY: help
help:
	@echo "ToolRecall Developer Commands"
	@echo ""
	@echo "Bootstrap"
	@echo "  make setup          Install dev deps in editable mode"
	@echo "  make sync           Sync venv with lock file (uv only)"
	@echo ""
	@echo "Testing"
	@echo "  make test           Run full test suite"
	@echo "  make test-unit      Release-gate selection (excl. e2e/ADK)"
	@echo "  make test-unit-fast Fast unit tests (skip e2e, adk, slow)"
	@echo "  make test-fast      Run unit tests only (skip e2e)"
	@echo "  make test-e2e       Run end-to-end daemon tests"
	@echo "  make test-file      Run a single test file (FILE=tests/test_*.py)"
	@echo "  make test-kw        Run tests matching keyword (KW=registry)"
	@echo ""
	@echo "Lint & Format"
	@echo "  make lint           Run ruff check"
	@echo "  make format         Run ruff format"
	@echo "  make check          Lint + format check (CI gate)"
	@echo ""
	@echo "Type Checking"
	@echo "  make type           Run mypy (if installed)"
	@echo ""
	@echo "Pre-push Gate"
	@echo "  make validate       check + type + zero-deps + sec + test-unit"
	@echo ""
	@echo "Security"
	@echo "  make sec            SAST (semgrep) + secrets (gitleaks)"
	@echo "  make sec-scan       semgrep over product code (configs/semgrep.yml)"
	@echo "  make sec-secrets    gitleaks full-history secrets scan"
	@echo ""
	@echo "Benchmarks"
	@echo "  make bench-env      Create/install /tmp/bench-env harness venv"
	@echo "  make bench-run      Single arm (ARM= WORKLOAD= SEED= TURNS=)"
	@echo "  make bench-interleave  Interleaved paired run (WORKLOAD= SEEDS= TURNS=)"
	@echo "  make bench-dry      Dry run, no API calls (ARM= WORKLOAD=)"
	@echo "  make bench-analyze  Charts + report from benchmark DB"
	@echo ""
	@echo "Docker"
	@echo "  make docker-build   docker compose build"
	@echo "  make docker-up      Build + start stack"
	@echo "  make docker-down    docker compose down"
	@echo "  make docker-test    Build + run Dockerfile.test image"
	@echo ""
	@echo "Clean"
	@echo "  make clean          Remove cache, temp files, __pycache__"
	@echo "  make clean-all      Also remove .venv and build artifacts"
	@echo ""
	@echo "Dev Server (local MCP + Daemon + Proxy)"
	@echo "  make dev-server     Start full dev stack: daemon + proxy + MCP bridge"
	@echo "  make dev-daemon     Start daemon only (foreground)"
	@echo "  make dev-mcp        Start MCP bridge only (needs running daemon)"
	@echo "  make dev-proxy      Start forward proxy only (needs running daemon)"
	@echo "  make dev-stop       Stop all dev processes"
	@echo ""
	@echo "Package"
	@echo "  make build          Build wheel + sdist"
	@echo "  make publish-prep   Check build, tag, dry-run"
	@echo ""
	@echo "Deploy"
	@echo "  make reinstall      Reinstall from local tree (pipx --force)"
	@echo "  make daemon-restart Restart systemd daemon"

# ─── Bootstrap ────────────────────────────────────────────────

.PHONY: setup
setup:
	$(VENV_ACT)
	$(PIP_SYNC)
	$(PY_RUN) -c "import toolrecall; print(f'✓ toolrecall v{toolrecall.__version__}')"

.PHONY: sync
sync:
	uv sync --frozen --extra dev --extra libsql

# ─── Testing ──────────────────────────────────────────────────

# Gate isolation. Every knob below is measured, not guessed — the numbers and
# the experiments are in docs/TESTING.md, "Making the gate faster".
#   lock:      pytest is single-threaded, so two gate runs in two checkouts do
#              not go twice as fast; they share 2 vCPUs and each stretches
#              (same 264-test slice: 106 s at load ~7 vs 34-41 s at load ~5).
#              tests/conftest.py takes a machine-wide flock for every pytest
#              run, so hand-runs and other checkouts queue too — a queued gate
#              prints the holder's pid, checkout and age on stderr.
#   tmpfs:     per-test DBs, sockets and file trees land on the network-backed
#              cloud disk otherwise (~20% slower, and the flaky end of it:
#              disk 36-55 s vs tmpfs 34-39 s on the same slice).
#   basetemp:  short path — deep /tmp/pytest-of-*/popen-gw0 dirs exceed the
#              108-byte AF_UNIX limit as soon as -n is used.
#   examples:  Hypothesis authored counts by default, a quarter in the gate.
GATE_LOCK_FILE        ?= $(if $(TOOLRECALL_GATE_LOCK),$(TOOLRECALL_GATE_LOCK),/tmp/toolrecall-gate.lock)
TEST_TMPDIR           ?= $(shell scripts/test-scratch-dir.sh)
TEST_BASETEMP         ?= $(TEST_TMPDIR)/trpt
HYPOTHESIS_SCALE      ?= 1
GATE_HYPOTHESIS_SCALE ?= 0.25

TEST_ENV     = env TMPDIR=$(TEST_TMPDIR) TOOLRECALL_HYPOTHESIS_SCALE=$(HYPOTHESIS_SCALE)
GATE_ENV     = env TMPDIR=$(TEST_TMPDIR) TOOLRECALL_HYPOTHESIS_SCALE=$(GATE_HYPOTHESIS_SCALE)
GATE_SCRATCH = --basetemp=$(TEST_BASETEMP)
# Ad-hoc runs are not gates: they must not queue behind a 20-minute one.
ADHOC_ENV    = env TOOLRECALL_NO_GATE_LOCK=1 TMPDIR=$(TEST_TMPDIR) TOOLRECALL_HYPOTHESIS_SCALE=$(HYPOTHESIS_SCALE)

.PHONY: test
test: test-dedup
	$(TEST_ENV) $(PY_RUN) -m pytest tests/ -v --tb=short --no-header $(GATE_SCRATCH)

# Selection mirrors the release gate (scripts/release.sh stage 6). Single
# source of truth for what ships — used by both `make validate` and the release.
# faulthandler_timeout: a hung test dumps ALL thread stacks after 120s and
# fails, instead of freezing the gate silently (2026-09-18 full-suite
# self-deadlock froze 3 validate runs at #969 before faulthandler caught it —
# see commit 48d0ea1). Zero-deps: CPython stdlib faulthandler, no pytest-timeout.
XDIST_FLAGS ?=

.PHONY: gate-status
gate-status:
	@$(PY_RUN) scripts/gate-status.py

.PHONY: test-unit
test-unit:
	@echo "gate: scratch=$(TEST_TMPDIR) hypothesis x$(GATE_HYPOTHESIS_SCALE) lock=$(GATE_LOCK_FILE)"
	$(GATE_ENV) $(PY_RUN) -m pytest tests/ -q --tb=short --capture=sys -o faulthandler_timeout=120 $(XDIST_FLAGS) $(GATE_SCRATCH) -k "not e2e and not adk"

# Same selection, full Hypothesis budgets: the nightly / pre-release run.
.PHONY: test-unit-full
test-unit-full:
	$(TEST_ENV) $(PY_RUN) -m pytest tests/ -q --tb=short --capture=sys -o faulthandler_timeout=120 $(XDIST_FLAGS) $(GATE_SCRATCH) -k "not e2e and not adk"

.PHONY: test-unit-fast
test-unit-fast:
	@echo "gate: scratch=$(TEST_TMPDIR) hypothesis x$(GATE_HYPOTHESIS_SCALE) lock=$(GATE_LOCK_FILE)"
	$(GATE_ENV) $(PY_RUN) -m pytest tests/ -q --tb=short --capture=sys -o faulthandler_timeout=120 $(XDIST_FLAGS) $(GATE_SCRATCH) -k "not e2e and not adk and not slow"

.PHONY: test-fast
test-fast: test-dedup
	$(GATE_ENV) $(PY_RUN) -m pytest tests/ -v --tb=short --no-header $(GATE_SCRATCH) -k "not e2e"

.PHONY: test-e2e
test-e2e:
	$(TEST_ENV) $(PY_RUN) -m pytest tests/ -v --tb=short --no-header $(GATE_SCRATCH) -k "e2e"

# Ad-hoc targets stay unlocked and keep pytest's own basetemp: a single file
# must never block behind a 20-minute gate, and must never share (and get
# wiped by) the gate's basetemp.
.PHONY: test-file
test-file:
	$(ADHOC_ENV) $(PY_RUN) -m pytest $(FILE) -v --tb=short

.PHONY: test-dedup
test-dedup:
	$(PY_RUN) bench/litellm_dedup/property_test_quality.py

.PHONY: test-kw
test-kw:
	$(ADHOC_ENV) $(PY_RUN) -m pytest tests/ -v --tb=short -k "$(KW)"

# ─── Lint & Format ────────────────────────────────────────────

.PHONY: lint
lint:
	$(PYTHON) -m ruff check toolrecall/ tests/ bench/ scripts/

.PHONY: format
format:
	$(PYTHON) -m ruff format toolrecall/ tests/ bench/ scripts/

# CI gate. Note: bench/ deliberately excluded from `check` — scratch scripts
# whose embedded patch strings / long literals ruff reformatting would corrupt;
# lint/format still cover them for dev hygiene.
.PHONY: check
check:
	set -e   # .ONESHELL: without this, ruff check failures are eaten by format --check
	$(PYTHON) -m ruff check toolrecall/ tests/
	$(PYTHON) -m ruff format --check toolrecall/ tests/

# ─── Type Checking ────────────────────────────────────────────

.PHONY: type
type:
	@if $(PYTHON) -c "import mypy" 2>/dev/null; then
		$(PYTHON) -m mypy toolrecall/ --ignore-missing-imports --strict-optional --check-untyped-defs
	else
		@echo "⚠️  mypy not installed. Run: $(PIP_INST) mypy"
	fi

# ─── Zero-deps identity gate ──────────────────────────────────
# ToolRecall's hard identity is dependencies = [] (pure stdlib). Assert it
# here so a stray `pip install x` in pyproject.toml fails the gate, not the
# users who discover dependency conflicts after installing.
.PHONY: check-zero-deps
check-zero-deps:
	@python3 -c "import tomllib, sys; deps = tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']; sys.exit(f'dependencies must be [], got {deps}' if deps else 0)" \
		&& echo "✓ zero-deps identity intact (dependencies = [])"

# ─── Security gates ─────────────────────────────────────────────
# SAST (semgrep) + secrets (gitleaks). Wired into `validate` (the pre-push
# gate); standalone via make sec. Scope: product code only — tests/ is
# excluded on purpose (.semgrepignore): attack fixtures must keep matching
# the security test-suite, not trip scanners. Baseline policy: ZERO findings
# on toolrecall/ — justified suppressions carry an inline reason.
# Rulesets live here (semgrep config FILES can't reference registries):
# p/python + p/security-audit.
SEMGREP  := $(shell command -v semgrep 2>/dev/null || echo "$(HOME)/.local/bin/semgrep")
GITLEAKS := $(shell command -v gitleaks 2>/dev/null || echo "$(HOME)/.local/bin/gitleaks")

.PHONY: sec-scan
sec-scan:
	set -e
	@if [ ! -x "$(SEMGREP)" ]; then echo "✗ semgrep not found — pipx install semgrep"; exit 1; fi
	$(SEMGREP) scan --config p/python --config p/security-audit toolrecall/

.PHONY: sec-secrets
sec-secrets:
	set -e
	@if [ ! -x "$(GITLEAKS)" ]; then echo "✗ gitleaks not found — install from github.com/gitleaks/gitleaks/releases"; exit 1; fi
	$(GITLEAKS) detect --source . --no-git -v --redact

.PHONY: sec
sec: sec-scan sec-secrets
	@echo "✓ security gates passed (sast + secrets)"

# ─── Pre-push gate ─────────────────────────────────────────────
# One command combining lint + format-check + type-check + security + the
# release test selection. This is what CI / a pre-push hook should run.
.PHONY: validate
validate: check type check-zero-deps sec test-unit
	@echo "✓ validate passed (lint + format + type + zero-deps + security + unit tests)"

# ─── Benchmarks ─────────────────────────────────────────────────
# Three-arm benchmark (naive / prefix / toolrecall), see bench/README.md.
# bench deps (tiktoken, numpy, pandas, matplotlib, scipy) are NOT in the
# project's dev extras, so the harness uses its own venv at /tmp/bench-env.
# The toolrecall arm imports `toolrecall.client`, so the repo root is put on
# PYTHONPATH (mirrors the README's `PYTHONPATH=~/toolrecall`).
BENCH_ENV := /tmp/bench-env
BENCH_BIN := $(BENCH_ENV)/bin
BENCH_PY  := $(BENCH_BIN)/python3
BENCH_REQ := tiktoken numpy pandas matplotlib scipy
# Exported so the sub-process can `import toolrecall` from the repo root.
export PYTHONPATH := $(CURDIR)

.PHONY: bench-env
bench-env:
	@if [ ! -x $(BENCH_PY) ]; then \
		python3 -m venv $(BENCH_ENV); \
	fi
	@$(BENCH_BIN)/pip install -q $(BENCH_REQ)
	@echo "✓ bench env ready at $(BENCH_ENV)"

# Single arm:  make bench-run ARM=toolrecall WORKLOAD=review SEED=42 TURNS=30
.PHONY: bench-run
bench-run: bench-env
	$(BENCH_PY) bench/run_arm.py $(ARM) $(WORKLOAD) --seed $(or $(SEED),42) --max-turns $(or $(TURNS),30)

# Interleaved paired run: make bench-interleave WORKLOAD=review SEEDS=3 TURNS=200
.PHONY: bench-interleave
bench-interleave: bench-env
	$(BENCH_PY) bench/interleave.py $(WORKLOAD) --seeds $(or $(SEEDS),3) --max-turns $(or $(TURNS),200)

# Dry run (tests plumbing, no API calls): make bench-dry ARM=toolrecall WORKLOAD=review
.PHONY: bench-dry
bench-dry: bench-env
	$(BENCH_PY) bench/run_arm.py $(ARM) $(WORKLOAD) --seed $(or $(SEED),42) --max-turns $(or $(TURNS),5) --dry-run

# Charts + report from ~/.toolrecall/benchmark.db
.PHONY: bench-analyze
bench-analyze:
	$(BENCH_PY) bench/analyze.py

# ─── A7 cache regression gate ──────────────────────────────────
# Deterministic: isolated daemon, local fixtures, no API keys, ~10 s.
# Same command CI runs (.github/workflows/bench-gate.yml).
.PHONY: bench-gate
bench-gate:
	@PYTHONPATH=$(CURDIR) python3 bench/gate.py --turns 10


# ─── Docker ─────────────────────────────────────────────────────
.PHONY: docker-build
docker-build:
	docker compose build

.PHONY: docker-up
docker-up: docker-build
	docker compose up -d
	docker compose ps

.PHONY: docker-down
docker-down:
	docker compose down

# Build + run the self-contained test image (Dockerfile.test)
.PHONY: docker-test
docker-test:
	docker build -f Dockerfile.test -t toolrecall-test .
	docker run --rm toolrecall-test

# ─── Clean ────────────────────────────────────────────────────

.PHONY: clean
clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name '*.pyc' -delete
	find . -type d -name '*.egg-info' -exec rm -rf {} + 2>/dev/null || true
	rm -rf .pytest_cache .ruff_cache .mypy_cache
	@echo "✓ Cleaned"

.PHONY: clean-all
clean-all: clean
	rm -rf .venv dist build
	@echo "✓ Cleaned all (venv, build artifacts)"

# ─── Dev Server (local orchestration) ─────────────────────────

# Start daemon in background, wait for socket readiness
.PHONY: dev-daemon
dev-daemon:
	$(PY_RUN) -m toolrecall.cli daemon --foreground &
	@echo "Waiting for daemon socket..."
	@for i in $$(seq 1 10); do
		if [ -S ~/.toolrecall/tc.sock ] || [ -S /tmp/toolrecall.sock ]; then
			echo "✓ Daemon ready (socket found)"
			break
		fi
		sleep 0.5
	done

# Start forward proxy on :8569 (needs daemon)
.PHONY: dev-proxy
dev-proxy:
	$(PY_RUN) -m toolrecall.cli serve &
	@echo "✓ Forward proxy starting on :8569"

# Start MCP bridge (stdio → daemon, needs daemon)
.PHONY: dev-mcp
dev-mcp:
	@echo "Starting MCP Bridge (stdio → daemon)..."
	$(PY_RUN) -m toolrecall.cli mcp

# Full stack: daemon + proxy + MCP bridge
.PHONY: dev-server
dev-server:
	@echo "═══ Starting ToolRecall Dev Server ═══"
	$(MAKE) dev-daemon
	$(MAKE) dev-proxy
	@echo ""
	@echo "Dev stack running:"
	@echo "  ✓ Daemon    (Unix socket)"
	@echo "  ✓ Proxy     (localhost:8569)"
	@echo ""
	@echo "Run 'toolrecall mcp' in another terminal for the MCP bridge."
	@echo "Or connect your agent's MCP config to 'python -m toolrecall.cli mcp'."
	@echo "Run 'make dev-stop' to stop."

# Stop all toolrecall processes
.PHONY: dev-stop
dev-stop:
	@pkill -f "toolrecall.*daemon" 2>/dev/null && echo "✓ Daemon stopped" || echo "  (daemon not running)"
	@pkill -f "toolrecall.*serve" 2>/dev/null && echo "✓ Proxy stopped" || echo "  (proxy not running)"
	@pkill -f "toolrecall.*mcp" 2>/dev/null && echo "✓ MCP bridge stopped" || echo "  (MCP bridge not running)"
	@echo ""
	@echo "All ToolRecall processes stopped."

# ─── Package ──────────────────────────────────────────────────

.PHONY: build
build:
	set -e
	$(PY_RUN) -m build
	@echo "✓ Built:"
	@ls -lh dist/

.PHONY: publish-prep
publish-prep:
	set -e
	@echo "=== Pre-publish Checklist ==="
	$(PY_RUN) -m build
	@echo ""
	@echo "To publish:"
	@echo "  1. twine check dist/*"
	@echo "  2. twine upload dist/*"
	@echo ""
	@echo "Or with uv:"
	@echo "  uv publish"

# ─── Release ────────────────────────────────────────────────────

.PHONY: release
release:
	./scripts/release.sh $(VERSION)

.PHONY: reinstall
reinstall:
	pipx install --force . 2>&1
	@echo "✓ Reinstalled from local tree"

.PHONY: daemon-restart
daemon-restart:
	systemctl --user restart toolrecall-daemon 2>/dev/null || toolrecall daemon --restart
	@echo "✓ Daemon restarted"
