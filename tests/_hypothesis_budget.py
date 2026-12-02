"""Hypothesis example budget — authored counts by default, scaled in the gate.

The release gate (``make test-unit`` / ``make validate``) exports
``TOOLRECALL_HYPOTHESIS_SCALE=0.25``.  Reason: the property tests are the
single largest CPU block in the suite (three files, ~136 s of the ~23 min gate
on a contended 2-vCPU machine), and a quarter of the examples still catches
regressions in the invariants they pin.  Local runs and the full pass
(``make test-unit-full``) keep the authored counts.

Why a helper and not a Hypothesis settings profile: a profile only changes
*defaults*, and an explicit ``@settings(max_examples=...)`` on a test always
wins over the profile.  Shrinking from outside therefore needs a multiplier
inside the decorator.
"""

import os

_SCALE = float(os.environ.get("TOOLRECALL_HYPOTHESIS_SCALE") or 1)


def examples(n: int) -> int:
    """Authored example count scaled by the gate budget, never below 10."""
    return max(10, int(n * _SCALE))
