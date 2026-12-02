#!/usr/bin/env python3
"""Print whether a release gate is running right now.

Usage:  scripts/gate-status.py        (or: make gate-status)

Reads the same lock file pytest takes in tests/conftest.py, so it reports gates
started from any checkout on this machine, including agent sessions. Exit status
is always 0 — this is a status query, not a gate.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests"))

import gate_lock  # noqa: E402  (path set up above)

if __name__ == "__main__":
    sys.exit(gate_lock.report())
