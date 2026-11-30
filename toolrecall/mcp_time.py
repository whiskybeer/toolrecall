"""Backwards-compatible alias for ``toolrecall.extras.mcp_time``.

The implementation moved to ``toolrecall/extras/`` (optional parts the core
never imports). This module keeps the old import path working:
``toolrecall.mcp_registry`` launches the bundled ``time`` MCP server as
``python -m toolrecall.mcp_time``, and older user configs use the same path.

How: on import it replaces itself in ``sys.modules`` with the real module, so
attribute access and monkeypatching hit the implementation; run as
``__main__`` it calls the implementation's ``main()``. The ``TYPE_CHECKING``
block only re-declares names for type checkers. Add new code to
``toolrecall.extras.mcp_time``, never here.
"""

import sys
from typing import TYPE_CHECKING

from toolrecall.extras import mcp_time as _impl

if TYPE_CHECKING:
    from toolrecall.extras.mcp_time import (  # noqa: F401
        TOOLS as TOOLS,
        _handle as _handle,
        _utc_offset as _utc_offset,
        main as main,
    )

# Populate module globals for callers using importlib.util.spec.loader.exec_module()
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})

if __name__ == "__main__":
    _impl.main()
elif __name__ in sys.modules:
    sys.modules[__name__] = _impl
