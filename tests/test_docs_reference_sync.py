"""The reference docs must cover what the code accepts.

`docs/CONFIG_REFERENCE.md` fell behind the loader: `[tracker]`, `[network]` and
`[spill]` had no section row, and 29 of the `TOOLRECALL_*` variables the code
reads were documented nowhere. `docs/CLI.md` lacked six real commands. These
checks make the code the source of truth — a new config key, env var or CLI
command fails here until it is documented.

`test_env_vars_documented.py` checks that every variable appears in *some*
doc; the env check here is stricter: the reference itself must list it.

They check presence, not prose: a name must appear in the reference, so a
reader who meets it in `--help`, an error message or the loader's
"unknown key" warning can look it up.
"""

from __future__ import annotations

import re
from pathlib import Path

from toolrecall.config import ENV_MAP, Config

_ROOT = Path(__file__).resolve().parent.parent
_CONFIG_REF = (_ROOT / "docs" / "CONFIG_REFERENCE.md").read_text(encoding="utf-8")
_CLI_REF = (_ROOT / "docs" / "CLI.md").read_text(encoding="utf-8")

# Quoted TOOLRECALL_* literals that are not environment variables.
_NOT_ENV_VARS = frozenset(
    {
        "TOOLRECALL_REDACTED",  # egress-guard replacement marker, not a setting
    }
)


def _mentioned(name: str, text: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text) is not None


def test_every_config_section_has_a_reference_entry():
    missing = [s for s in sorted(Config._KNOWN) if f"[{s}]" not in _CONFIG_REF]
    assert not missing, f"config sections missing from docs/CONFIG_REFERENCE.md: {missing}"


def test_every_config_key_is_documented():
    missing = [
        f"{section}.{key}"
        for section, keys in sorted(Config._KNOWN.items())
        for key in sorted(keys)
        if not _mentioned(key, _CONFIG_REF)
    ]
    assert not missing, f"config keys missing from docs/CONFIG_REFERENCE.md: {missing}"


def test_every_env_map_variable_is_documented():
    missing = sorted(v for v in ENV_MAP if not _mentioned(v, _CONFIG_REF))
    assert not missing, f"ENV_MAP variables missing from docs/CONFIG_REFERENCE.md: {missing}"


def test_every_env_variable_read_by_the_code_is_documented():
    pattern = re.compile(r"[\"'](TOOLRECALL_[A-Z0-9_]*[A-Z0-9])[\"']")
    found: dict[str, str] = {}
    for py in sorted((_ROOT / "toolrecall").rglob("*.py")):
        for name in pattern.findall(py.read_text(encoding="utf-8")):
            found.setdefault(name, py.relative_to(_ROOT).as_posix())
    missing = sorted(
        f"{name} ({where})"
        for name, where in found.items()
        if name not in _NOT_ENV_VARS and not _mentioned(name, _CONFIG_REF)
    )
    assert not missing, f"env variables missing from docs/CONFIG_REFERENCE.md: {missing}"


def test_every_cli_command_is_documented():
    src = (_ROOT / "toolrecall" / "cli" / "__init__.py").read_text(encoding="utf-8")
    table = re.search(r"commands = \{(.*?)\n    \}", src, re.S)
    assert table, "could not find the command table in toolrecall/cli/__init__.py"
    commands = re.findall(r'"([a-z][a-z0-9-]*)":\s*cmd_', table.group(1))
    assert len(commands) > 20, commands  # the parse itself must keep working
    missing = [c for c in commands if f"toolrecall {c}`" not in _CLI_REF]
    assert not missing, f"CLI commands without a docs/CLI.md section or row: {missing}"
