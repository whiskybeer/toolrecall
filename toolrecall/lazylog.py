"""Deferred ``logging.getLogger`` for modules that load into every Python process.

``import logging`` costs ~35 ms (it drags in ``re``, ``traceback``, ``string``
and more) — about twice a bare interpreter's whole startup. The OS-level shim
is loaded by a ``.pth`` file into EVERY Python process on the machine, most of
which never log anything, so the shim modules must not pay it up front.

``get_logger(name)`` returns an object that looks like a logger but imports
``logging`` only when a message is actually emitted.
"""

from __future__ import annotations


class LazyLogger:
    """Attribute-forwarding stand-in for ``logging.getLogger(name)``."""

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str):
        import logging

        return getattr(logging.getLogger(self._name), attr)


def get_logger(name: str) -> LazyLogger:
    return LazyLogger(name)
