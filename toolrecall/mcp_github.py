"""Backwards-compatible alias for ``toolrecall.extras.mcp_github``."""

import sys
from typing import TYPE_CHECKING

from toolrecall.extras import mcp_github as _impl

if TYPE_CHECKING:
    from toolrecall.extras.mcp_github import (  # noqa: F401
        API_BASE as API_BASE,
        _HEADERS as _HEADERS,
        _LOG as _LOG,
        _TOKEN as _TOKEN,
        _api as _api,
        _api_calls as _api_calls,
        _handle as _handle,
        _setup as _setup,
        main as main,
    )

# Populate module globals for callers using importlib.util.spec.loader.exec_module()
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})

if __name__ == "__main__":
    _impl.main()
elif __name__ in sys.modules:
    sys.modules[__name__] = _impl
