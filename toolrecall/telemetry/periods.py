"""Reporting windows for ``toolrecall status`` / ``top``: day, week, month, total.

Pure data + parsing, no I/O, so the CLI, the dashboard and the summary renderer
agree on what "week" means.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Period:
    key: str
    days: float
    label: str  # heading text: "last 7 days"
    max_bytes: int  # how much of the usage log's tail may be parsed for this window


MIB = 1 << 20

# "total" is every record still in the usage log (it is append-only, so that is
# the whole history), not a fixed length: 36500 days is just "older than any row".
PERIODS: dict[str, Period] = {
    "day": Period("day", 1.0, "last 24h", 16 * MIB),
    "week": Period("week", 7.0, "last 7 days", 64 * MIB),
    "month": Period("month", 30.0, "last 30 days", 128 * MIB),
    "total": Period("total", 36500.0, "all recorded history", 512 * MIB),
}
ORDER = tuple(PERIODS)
DEFAULT = "day"

_ALIASES = {
    "day": "day",
    "daily": "day",
    "24h": "day",
    "today": "day",
    "week": "week",
    "weekly": "week",
    "7d": "week",
    "month": "month",
    "monthly": "month",
    "30d": "month",
    "total": "total",
    "all": "total",
    "lifetime": "total",
}
# `--week` style shortcuts (canonical names only, to keep --help short)
SHORTCUT_FLAGS = {"--" + k: k for k in ORDER}


def resolve(name: str | None) -> Period | None:
    """Period for a user-supplied name/alias (case-insensitive), or ``None``.

    ``None`` input means the default; an empty or unknown string is ``None``.
    """
    if name is None:
        name = DEFAULT
    return PERIODS.get(_ALIASES.get(name.strip().lower(), ""))


def next_period(key: str) -> str:
    """The period after ``key`` in day -> week -> month -> total -> day order."""
    return ORDER[(ORDER.index(key) + 1) % len(ORDER)] if key in ORDER else DEFAULT


def parse_args(args: list[str]) -> tuple[Period, str | None]:
    """Pick the period from ``--period X`` / ``--period=X`` / ``--week`` style flags.

    Returns ``(period, error)``; on a bad value ``error`` is a ready-to-print
    message and ``period`` is the default. The last flag given wins.
    """
    chosen: str | None = None
    i = 0
    while i < len(args):
        a = args[i]
        if a in SHORTCUT_FLAGS:
            chosen = SHORTCUT_FLAGS[a]
        elif a == "--period" or a.startswith("--period="):
            if a == "--period":
                i += 1
                value = args[i] if i < len(args) else ""
            else:
                value = a.split("=", 1)[1]
            p = resolve(value)
            if p is None:
                return PERIODS[DEFAULT], "unknown period %r (use: %s)" % (value, ", ".join(ORDER))
            chosen = p.key
        i += 1
    return PERIODS[chosen or DEFAULT], None
