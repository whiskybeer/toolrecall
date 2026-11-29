"""The two config defaults must not contradict each other.

Review 2026-11-18: ``toml_serializer.DEFAULT_CONFIG`` said
``mcp.allowed_paths = ["~/projects", "~/.hermes/skills"]`` (and the README
called that the shipped default) while the packaged ``config.toml`` — the base
every user config is layered over — said ``["~"]``; ``toolrecall init`` wrote a
third value. Three answers to the most security-relevant setting. Only keys
that BOTH files define are compared; each file may carry keys the other omits.
"""

import tomllib
from pathlib import Path

from toolrecall.toml_serializer import DEFAULT_CONFIG

PACKAGED = Path(__file__).resolve().parent.parent / "toolrecall" / "config.toml"

# The starter config deliberately omits the 27-pattern terminal allowlist the
# packaged base ships; an empty list there only ever NARROWS what is allowed.
EXEMPT = {"mcp.allowed_terminal_commands"}


def _flat(d: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, dict) and v:
            out.update(_flat(v, f"{prefix}{k}."))
        else:
            out[f"{prefix}{k}"] = v
    return out


def test_shared_keys_agree():
    packaged = _flat(tomllib.loads(PACKAGED.read_text()))
    starter = _flat(DEFAULT_CONFIG)
    conflicts = {
        k: (packaged[k], starter[k])
        for k in packaged.keys() & starter.keys()
        if packaged[k] != starter[k] and k not in EXEMPT
    }
    assert not conflicts, f"packaged config.toml vs DEFAULT_CONFIG disagree: {conflicts}"


def test_the_security_critical_defaults_are_defined_in_both():
    """Guard the guard: the comparison is only meaningful if these are shared keys."""
    packaged = _flat(tomllib.loads(PACKAGED.read_text()))
    starter = _flat(DEFAULT_CONFIG)
    for key in ("mcp.allowed_paths", "mcp.allow_terminal"):
        assert key in packaged and key in starter, key
