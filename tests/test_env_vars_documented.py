"""Every TOOLRECALL_* variable the code reads is documented, and vice versa.

Review 2026-11-18 found 39 variables read by the code but absent from the docs
(including ``TOOLRECALL_NETWORK_TLS_INSECURE``, which switches off TLS
verification) and docs that named variables the code never reads
(``TOOLRECALL_WAF``, ``TOOLRECALL_CANONICALIZE``, ``TOOLRECALL_FETCH_LOG``) —
so setting them did nothing.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_QUOTED = re.compile(r"""["'](TOOLRECALL_[A-Z0-9_]+)["']""")
_TOKEN = re.compile(r"\bTOOLRECALL_[A-Z0-9_]+\b")


def _read(paths):
    return "\n".join(p.read_text(errors="replace") for p in paths if p.is_file())


def _code_vars() -> set[str]:
    src = _read(sorted((ROOT / "toolrecall").rglob("*.py")))
    return set(_QUOTED.findall(src))


def _doc_vars() -> set[str]:
    docs = [ROOT / "README.md", ROOT / "SECURITY.md", *sorted((ROOT / "docs").glob("*.md"))]
    return set(_TOKEN.findall(_read(docs)))


def _non_python_vars() -> set[str]:
    """Names real outside the Python package: Docker entrypoint, scripts, compose, test switches."""
    files = [
        *sorted((ROOT / "docker").glob("*")),
        *sorted((ROOT / "scripts").glob("*")),
        *sorted((ROOT / "bench").glob("*.py")),
        ROOT / "Dockerfile",
        ROOT / "docker-compose.yml",
        ROOT / "tests" / "conftest.py",  # test-suite switches, documented in TESTING.md
        ROOT / "tests" / "gate_lock.py",  # ditto — the gate lock's switches
    ]
    return set(_TOKEN.findall(_read(files)))


def test_every_variable_the_code_reads_is_documented():
    missing = sorted(_code_vars() - _doc_vars())
    assert not missing, (
        "read by toolrecall/ but not mentioned in README/SECURITY/docs — add them to "
        f"docs/CONFIG_REFERENCE.md: {missing}"
    )


# Documented TOOLRECALL_* names that are not settings at all.
_NOT_SETTINGS = {
    "TOOLRECALL_REDACTED",  # egress-guard replacement marker (docs/EGRESS_GUARD.md)
}


def test_documented_variables_actually_exist():
    known = _code_vars() | _non_python_vars() | _NOT_SETTINGS
    phantom = sorted(
        v
        for v in _doc_vars()
        if v not in known and not v.endswith("_")  # trailing _ = a documented prefix
    )
    assert not phantom, f"documented but read nowhere (setting them does nothing): {phantom}"
