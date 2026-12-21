"""Parity gate for the provenance refactor (commit 1).

The three path-provenance lists used to live in three places. They now live in
``toolrecall/provenance.py``; this test pins that moving them changed nothing:

* every consumer still answers exactly as it did before the move, and
* the producer and pricing consumers import the *same* objects (one owner, no
  copy that can silently diverge).

The expectations below were produced by running the pre-refactor code (git
``3ecedf1``) over 4,022 real paths from ``access_log`` plus these marker paths;
the differential was identical on all of them. Commit 2 is allowed to change
them — this file is the diff that proves it did.
"""

from __future__ import annotations

from toolrecall import provenance, shim
from toolrecall.telemetry import lane_savings

# (path, looks_like_library_path, is_non_context_path, is_infra_stub)
CASES = [
    # system roots: the producer refuses them; the pricing list only has /etc/
    ("/etc/ssl/certs/ca-certificates.crt", False, True, True),
    ("/usr/lib/python3.14/os.py", False, True, False),
    ("/usr/share/doc/x/README", False, True, False),
    ("/opt/app/main.py", False, True, False),
    # PATH / package-manager dirs
    ("/home/user/.local/bin/toolrecall", False, True, True),
    ("/home/u/.cargo/bin/rustc", False, True, False),
    ("/home/u/.npm/_logs/x.log", False, True, False),
    ("/home/u/__pypackages__/3.14/lib/x.py", False, True, False),
    # harness state dirs: library + infra, and non_context (not model input)
    ("/home/user/.hermes/config.yaml", True, False, True),
    ("/home/user/.toolrecall/toolrecall.toml", False, False, True),
    ("/home/h/.gemini/settings.json", False, True, True),
    ("/home/u/.claude/settings.json", False, True, True),
    ("/home/u/.codex/config.toml", False, True, True),
    ("/home/u/.cursor/rules.mdc", False, True, True),
    ("/home/u/tr-arms/a/x.py", False, True, True),
    ("/p/plugin.yaml", False, False, True),
    # dependency trees
    ("/home/u/proj/site-packages/x.py", True, False, True),
    ("/home/u/proj/.venv/lib/x.py", True, False, True),
    ("/home/u/proj/__pycache__/m.pyc", True, False, True),
    ("/home/u/proj/node_modules/a.js", True, False, True),
    ("/home/u/proj/.git/config", True, False, False),
    ("/home/u/proj/vendor/lib.c", True, False, False),
    # the divergence that matters: a project's OWN etc/ is priced as infra but
    # is not "non-context" — the two lists answer different questions
    ("/home/u/proj/etc/settings.py", False, False, True),
    ("/home/u/proj/opt/conf.py", False, False, False),
    # the package's own config is context unless the load-window gate fires
    ("/home/user/toolrecall/toolrecall/config.toml", False, False, False),
    # ordinary agent work
    ("/home/u/proj/app.py", False, False, False),
]


def test_answers_are_unchanged_by_the_move():
    for path, lib, nonctx, infra in CASES:
        assert provenance.looks_like_library_path(path) is lib, path
        assert provenance.is_non_context_path(path) is nonctx, path
        assert provenance.is_infra_stub(path) is infra, path
        # the shim's own call sites agree
        assert shim._looks_like_library_path(path) is lib, path
        assert shim._is_non_context_path(path) is nonctx, path


def test_one_owner_no_copies():
    assert shim._LIBRARY_DIR_MARKERS is provenance.LIBRARY_DIR_MARKERS
    assert shim._NON_CONTEXT_ROOT_PREFIXES is provenance.NON_CONTEXT_ROOT_PREFIXES
    assert shim._NON_CONTEXT_DIR_MARKERS is provenance.NON_CONTEXT_DIR_MARKERS
    assert lane_savings.INFRA_STUB_MARKERS is provenance.INFRA_STUB_MARKERS
    assert lane_savings.INFRA_STUB_MARKERS == provenance.INFRA_STUB_MARKERS


def test_classify_answers_three_ways():
    assert provenance.classify("/home/u/proj/site-packages/x.py") == provenance.DEPENDENCY
    assert provenance.classify("/home/u/proj/__pycache__/m.pyc") == provenance.DEPENDENCY
    assert provenance.classify("/etc/ssl/certs/ca-certificates.crt") == provenance.NON_CONTEXT
    assert provenance.classify("/home/user/.hermes/sessions/s.db") == provenance.DEPENDENCY
    assert provenance.classify("/home/u/proj/app.py") == provenance.CONTEXT


def test_library_check_is_stable_across_relative_and_absolute():
    # a relative path from the repo root must not be mistaken for a dependency
    assert provenance.looks_like_library_path("toolrecall/shim.py") is False
    assert provenance.classify("toolrecall/shim.py") == provenance.CONTEXT
