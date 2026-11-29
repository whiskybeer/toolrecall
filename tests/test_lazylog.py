"""The shim loads into every Python process: it must not pay for ``import logging``.

Review 2026-11-18: ``import logging`` is ~35 ms (re, traceback, string, ...),
about twice a bare interpreter's startup, and four shim modules imported it at
module level just to build a logger they almost never use.
"""

import logging
import subprocess
import sys
from pathlib import Path

from toolrecall import lazylog

ROOT = Path(__file__).resolve().parent.parent


def test_importing_the_shim_does_not_import_logging():
    code = (
        "import sys; sys.path.insert(0, %r); "
        "import toolrecall.shim; "
        "sys.exit(1 if 'logging' in sys.modules else 0)" % str(ROOT)
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (
        "toolrecall.shim pulled in `logging` at import time — use toolrecall.lazylog.get_logger. "
        + r.stderr[-500:]
    )


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def test_messages_reach_the_real_logger():
    # Attach to the logger itself, not via caplog's root handler: other tests leave
    # the `toolrecall` logger with propagate=False (logging_setup), so nothing
    # below it reaches the root.
    real = logging.getLogger("toolrecall.test_lazylog")
    sink = _Collect()
    real.addHandler(sink)
    old_level = real.level
    real.setLevel(logging.DEBUG)
    try:
        log = lazylog.get_logger("toolrecall.test_lazylog")
        log.debug("hello %s", "world")
        log.warning("careful", exc_info=False)
    finally:
        real.removeHandler(sink)
        real.setLevel(old_level)
    assert [r.getMessage() for r in sink.records] == ["hello world", "careful"]
    assert {r.name for r in sink.records} == {"toolrecall.test_lazylog"}


def test_attribute_access_matches_a_logger():
    log = lazylog.get_logger("toolrecall.test_lazylog_attrs")
    assert log.name == "toolrecall.test_lazylog_attrs"
    assert callable(log.isEnabledFor)
