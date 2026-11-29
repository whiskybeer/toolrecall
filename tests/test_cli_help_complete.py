"""``toolrecall --help`` must list every dispatchable command.

Review 2026-11-18: ``tool-usage``, ``index-remote``, ``docs-rejects`` and
``dedup-stats`` were wired into the dispatch table but absent from --help, so
the only way to find them was to read the source.
"""

import re
import sys
from pathlib import Path
from unittest import mock

CLI_SRC = (
    Path(__file__).resolve().parent.parent / "toolrecall" / "cli" / "__init__.py"
).read_text()


def _dispatch_names() -> set[str]:
    block = CLI_SRC[CLI_SRC.index("    commands = {") :]
    block = block[: block.index("    }")]
    names = set(re.findall(r'^\s+"([a-z][a-z-]*)":\s+cmd_', block, re.M))
    names |= {"replay", "turso"}  # dispatched by name below the table
    return names


def test_every_dispatchable_command_is_in_help(capsys):
    import toolrecall.cli as cli

    with mock.patch.object(sys, "argv", ["toolrecall", "--help"]):
        cli.main()
    helped = set(re.findall(r"^  ([a-z][a-z-]*)\s+\S", capsys.readouterr().out, re.M))
    missing = _dispatch_names() - helped
    assert not missing, f"commands with no --help line: {sorted(missing)}"
