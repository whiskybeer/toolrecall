"""Backwards-compatible alias for ``toolrecall.extras.mcp_fetch``.

The implementation moved to ``toolrecall/extras/`` (optional parts the core
never imports). This module keeps the old import path working:
``toolrecall.mcp_registry`` launches the bundled ``fetch`` MCP server as
``python -m toolrecall.mcp_fetch``; the daemon locates it under this name to
revalidate fetched pages, and older user configs use the same path.

How: on import it replaces itself in ``sys.modules`` with the real module, so
attribute access and monkeypatching hit the implementation; run as
``__main__`` it calls the implementation's ``main()``. The ``TYPE_CHECKING``
block only re-declares names for type checkers. Add new code to
``toolrecall.extras.mcp_fetch``, never here.
"""

import sys
from typing import TYPE_CHECKING

from toolrecall.extras import mcp_fetch as _impl

if TYPE_CHECKING:
    from toolrecall.extras.mcp_fetch import (  # noqa: F401
        ALLOWED_SCHEMES as ALLOWED_SCHEMES,
        MAX_CONTENT_BYTES as MAX_CONTENT_BYTES,
        TIMEOUT_SECONDS as TIMEOUT_SECONDS,
        TOOLS as TOOLS,
        _CGNAT as _CGNAT,
        _LOG as _LOG,
        _NoRedirects as _NoRedirects,
        _do_fetch as _do_fetch,
        _handle as _handle,
        _no_redirects as _no_redirects,
        _setup as _setup,
        _validate_url as _validate_url,
        main as main,
    )

# Populate module globals for callers using importlib.util.spec.loader.exec_module()
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})

if __name__ == "__main__":
    _impl.main()
elif __name__ in sys.modules:
    sys.modules[__name__] = _impl
