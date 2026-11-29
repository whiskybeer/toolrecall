"""Backwards-compatible alias for ``toolrecall.extras.mcp_time``."""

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
