"""Prove tests/test_rewrite_golden.py actually BITES.

A golden gate that stays green when behaviour changes protects nothing. Each
mutation below deliberately alters one rewrite behaviour, runs the gate, and
restores the file in a ``finally`` block. Expected output: ``3/3 mutations caught``.

Run from anywhere:  python tools/mutation_check_rewrite_gate.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (label, file, anchor-that-must-appear-once, replacement)
MUTATIONS = [
    (
        "dedup block-stub text (dedup.py STUB_TEMPLATE)",
        ROOT / "toolrecall/dedup.py",
        '"The byte-identical content already appears in message {index} of this request."',
        '"The byte identical content already appears in message {index} of this request."',
    ),
    (
        "anthropic text-part stubbing (dedup.py walk_content ptype=='text')",
        ROOT / "toolrecall/dedup.py",
        'if ptype == "text" and isinstance(part.get("text"), str):',
        'if ptype == "text-DISABLED" and isinstance(part.get("text"), str):',
    ),
    (
        "working-set pointer text (working_set.py pointer_for_ephemeral)",
        ROOT / "toolrecall/working_set.py",
        "def pointer_for_ephemeral(",
        "def _pointer_for_ephemeral_mutated(",
    ),
]


def run_gate() -> tuple[int, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_rewrite_golden.py",
         "-q", "--capture=sys", "-p", "no:cacheprovider"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=env,
    )
    tail = (proc.stdout + proc.stderr).strip().splitlines()
    return proc.returncode, (tail[-1] if tail else "")


def main() -> int:
    missed = 0
    for label, path, old, new in MUTATIONS:
        original = path.read_text(encoding="utf-8")
        if original.count(old) != 1:
            print(f"SKIP    {label}: anchor appears {original.count(old)}x (code moved?)")
            missed += 1
            continue
        backup = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, backup)
        try:
            path.write_text(original.replace(old, new), encoding="utf-8")
            code, tail = run_gate()
        finally:
            shutil.copy2(backup, path)
            backup.unlink()
        if code == 0:
            missed += 1
        verdict = "CAUGHT" if code != 0 else "MISSED (gate stayed green!)"
        print(f"{verdict:7} {label}\n        {tail}")
    total = len(MUTATIONS)
    print(f"\n{total - missed}/{total} mutations caught")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
