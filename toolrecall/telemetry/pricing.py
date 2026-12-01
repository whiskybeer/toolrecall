"""List prices used to express token savings in dollars — estimates, not billing.

Nothing here is invoiced: a subscription lane bills quota, and a proxied API lane
reports its real ``usage.cost``. These rates exist so a dashboard can say "what
these tokens would be worth at list prices" without inventing a number, and they
are deliberately kept in one place with a date so they cannot drift silently.

Source: platform.claude.com/docs/en/about-claude/pricing, read 2026-12-01.
Update the table and the date together.
"""

from __future__ import annotations

PRICES_READ_AT = "2026-12-01"

# USD per million tokens.
LIST_PRICES: dict[str, dict[str, float]] = {
    "claude-opus-5-5": {
        "input": 4.0,
        "write_5m": 5.0,
        "write_1h": 8.0,
        "read": 0.20,
        "output": 20.0,
    },
    "claude-sonnet-5-5": {
        "input": 2.0,
        "write_5m": 2.5,
        "write_1h": 4.0,
        "read": 0.10,
        "output": 10.0,
    },
}


def rates_for(model: str) -> dict[str, float] | None:
    """List prices for a model id, matched by family; ``None`` when unknown."""
    name = (model or "").lower()
    for key, rates in LIST_PRICES.items():
        family = key.split("-", 1)[1]  # "opus-5-5" / "sonnet-5-5"
        if family in name:
            return rates
    return None
