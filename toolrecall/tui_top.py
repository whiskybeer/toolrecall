"""Backwards-compatible alias for ``toolrecall.extras.tui_top``.

The implementation moved to ``toolrecall/extras/`` (optional parts the core
never imports). This module keeps the old import path working:
``toolrecall top`` (``cli/daemon.py``) and several tests still import it under
this name, and ``python -m toolrecall.tui_top`` keeps working.

How: on import it replaces itself in ``sys.modules`` with the real module, so
attribute access and monkeypatching hit the implementation; run as
``__main__`` it calls the implementation's ``main()``. The ``TYPE_CHECKING``
block only re-declares names for type checkers. Add new code to
``toolrecall.extras.tui_top``, never here.
"""

import sys
from typing import TYPE_CHECKING

from toolrecall.extras import tui_top as _impl

if TYPE_CHECKING:
    from toolrecall.extras.tui_top import (  # noqa: F401
        CATEGORIES as CATEGORIES,
        HELP_TEXT as HELP_TEXT,
        VIEW_NAMES as VIEW_NAMES,
        _CONTEXT_WALL as _CONTEXT_WALL,
        _daemon_cmd as _daemon_cmd,
        _open_ro as _open_ro,
        access_rows as access_rows,
        action_refresh_file as action_refresh_file,
        action_set_checkpoint as action_set_checkpoint,
        age_str as age_str,
        anthropic_lane_snapshot as anthropic_lane_snapshot,
        blocked_reads_today as blocked_reads_today,
        context_via_daemon as context_via_daemon,
        health_header as health_header,
        human_tokens as human_tokens,
        main as main,
        money_today as money_today,
        render_plain as render_plain,
        resolve_db as resolve_db,
        run_curses as run_curses,
        session_replay_today as session_replay_today,
        snapshot_factory as snapshot_factory,
        stats_via_daemon as stats_via_daemon,
        stats_via_sqlite as stats_via_sqlite,
        stubbed_today as stubbed_today,
    )

# Populate module globals for callers using importlib.util.spec.loader.exec_module()
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})

if __name__ == "__main__":
    raise SystemExit(_impl.main())
elif __name__ in sys.modules:
    sys.modules[__name__] = _impl
