"""Backwards-compatible alias for ``toolrecall.extras.mcp_seqthink``."""

import sys
from typing import TYPE_CHECKING

from toolrecall.extras import mcp_seqthink as _impl

if TYPE_CHECKING:
    from toolrecall.extras.mcp_seqthink import (  # noqa: F401
        TOOLS as TOOLS,
        _check_contradictions as _check_contradictions,
        _detect_keywords as _detect_keywords,
        _handle as _handle,
        main as main,
    )

# Populate module globals for callers using importlib.util.spec.loader.exec_module()
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})

if __name__ == "__main__":
    _impl.main()
elif __name__ in sys.modules:
    sys.modules[__name__] = _impl
