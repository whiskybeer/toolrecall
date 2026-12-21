"""One owner for the question "what is this path?".

Three code paths used to answer it from three separate lists:

1. ``shim._LIBRARY_DIR_MARKERS`` / ``_NON_CONTEXT_ROOT_PREFIXES`` /
   ``_NON_CONTEXT_DIR_MARKERS`` — the producer gate: should this read be
   tagged ``agent_tool`` at all?
2. ``telemetry.lane_savings.INFRA_STUB_MARKERS`` — the pricing gate: is this
   stub event attributable to agent work, or is it the tool reading its own
   plumbing?
3. a copy of (2) redefined inside ``~/.hermes/scripts/toolrecall-stats-context.py``
   — shadowed the import and could silently diverge.

Drift between them is not theoretical: on 2026-12-02 the tool's own
``config.toml`` loads were priced as avoided prompt tokens (1,696 rows /
~8.0M tokens) because (1) and (2) answered different questions.

Commit 1 (this module): the lists live here, and the consumers delegate with
**byte-identical behaviour**. ``classify()`` answers all three cases for
commit 2, which resolves the known divergences and is the only commit allowed
to move a priced number.

Constraint: stdlib only, and no import that loads config — the shim imports
this in every Python process (``tr_shim.pth``).
"""

from __future__ import annotations

import os

# ── the three answers ────────────────────────────────────────────────────────
CONTEXT = "context"
NON_CONTEXT = "non_context"
DEPENDENCY = "dependency"

# ── vendored/package trees: the process runs these, the model never holds them ─
LIBRARY_DIR_MARKERS = (
    "/site-packages/",
    "/dist-packages/",
    "/node_modules/",
    "/.venv/",
    "/venv/",
    "/virtualenvs/",
    "/__pycache__/",
    "/.tox/",
    "/.nox/",
    "/.mypy_cache/",
    "/.pytest_cache/",
    "/.ruff_cache/",
    "/.git/",
    "/vendor/",
    "/.hermes/",  # agent home data (sessions, cache) — daemon-side reads
)

# Paths whose CONTENT never enters a model context, even when an AGENT
# process reads them. Deliberately separate from LIBRARY_DIR_MARKERS:
# that list answers "is this a dependency?", this one answers "could this
# text ever be a tool result the model sees?". A read failing this list
# must stay source="shim" — tagging it agent_tool books never-sent bytes
# that were never going to be sent.
# System directories are matched as ROOT prefixes only: a project's own
# "etc/" or "opt/" folder (/home/me/app/etc/settings.py) is agent context.
NON_CONTEXT_ROOT_PREFIXES = (
    "/etc/",
    "/usr/lib/",
    "/usr/share/",
    "/usr/local/lib/",
    "/opt/",
)
# Hidden per-user tool dirs and PEP 582 package dirs: distinctive enough to
# match anywhere in the path.
NON_CONTEXT_DIR_MARKERS = (
    "/.local/bin/",
    "/.cargo/bin/",
    "/.npm/",
    "/__pypackages__/",
    "/.claude/",
    "/.codex/",
    "/.cursor/",
    "/.gemini/",
    "/tr-arms/",
)

# The pricing gate's list. Matched by LOCATION, never by file type: a user's YAML
# inside their own project is real work and stays priced.
INFRA_STUB_MARKERS = (
    "/.hermes/",
    "/.toolrecall/",
    "/.claude/",
    "/.codex/",
    "/.cursor/",
    "/plugin.yaml",
    "/site-packages/",
    "/dist-packages/",
    "/node_modules/",
    "/.venv/",
    "/venv/",
    "/virtualenvs/",
    "/__pycache__/",
    "/.local/bin/",
    "/.gemini/",
    "/tr-arms/",
    "/etc/",
)


def looks_like_library_path(path: str) -> bool:
    """True for vendored/package trees — run by the process, not read by the model."""
    norm = path.replace(os.sep, "/")
    # Markers are matched against the path RELATIVE to the tempdir: when
    # TMPDIR nests inside an agent-home tree (Hermes scratch:
    # TMPDIR=~/.hermes/cache/scratch), the tempdir prefix itself satisfies
    # position-independent markers (/.hermes/) and agent-authored ephemeral
    # files classify "shim". Library STRUCTURE inside the tempdir
    # (simulated venvs: <tmp>/site-packages/...) still matches after the
    # strip — only the tempdir's own path stops counting.
    try:
        import tempfile

        tmp = os.path.realpath(tempfile.gettempdir())
        real = os.path.realpath(path)
        if real == tmp or real.startswith(tmp + os.sep):
            rel = os.path.relpath(real, tmp).replace(os.sep, "/")
            norm = rel
    except OSError:
        import logging

        logging.getLogger(__name__).debug(
            "provenance path normalization failed for %r", path, exc_info=True
        )
    return any(marker in norm for marker in LIBRARY_DIR_MARKERS)


def is_non_context_path(path: str) -> bool:
    """True when the path's content can never be a model context."""
    raw = (path or "").replace(os.sep, "/")
    norm = os.path.normpath(raw).replace(os.sep, "/")
    if norm.startswith(NON_CONTEXT_ROOT_PREFIXES):
        return True
    return any(marker in norm for marker in NON_CONTEXT_DIR_MARKERS)


def is_infra_stub(path: str) -> bool:
    """True when a stub at this path belongs to infrastructure, not agent work."""
    return any(marker in (path or "") for marker in INFRA_STUB_MARKERS)


def classify(path: str) -> str:
    """One decision, three answers.

    dependency  -> the tool/system reading code it runs (never model context,
                   never priced)
    non_context -> system or harness bytes a model would never hold
    context     -> a candidate tool result (may be stubbed and priced)

    NOT consumed yet: commit 2 switches the producer and pricing consumers to
    this function. Commit 1 keeps every consumer on its existing list, so this
    call must not be used to price anything until the back-test in commit 2 has
    run and its delta has been reported.
    """
    if looks_like_library_path(path):
        return DEPENDENCY
    if is_non_context_path(path) or is_infra_stub(path):
        return NON_CONTEXT
    return CONTEXT
