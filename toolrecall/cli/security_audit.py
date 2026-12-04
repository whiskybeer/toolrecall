"""``toolrecall security-audit`` — thin CLI shim.

The checks live in :mod:`toolrecall.security_audit` so that tests, the docs
gate, and any future ``doctor`` integration can import them without going
through argv.
"""

from __future__ import annotations

import sys


def cmd_security_audit() -> None:
    """Print the security posture and exit non-zero on findings.

    Flags:
      --json            Machine-readable output (same verdicts, same evidence)
      --strict          Also exit 2 when any check is WARN (CI-friendly)
      --db <path>       Audit a specific cache database instead of the live one
    """
    from toolrecall.security_audit import run

    raise SystemExit(run(sys.argv[2:]))
