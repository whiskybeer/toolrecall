"""Daemon RPC handlers, grouped by domain and mixed into ``DaemonServer``.

``cache`` (file/terminal/browser/API/work-ledger commands), ``mcp``
(multiplexer and MCP cache), ``context`` (Context Tracker), ``admin``
(lifecycle, knowledge DB, recall/spill, failure ledger, egress events,
update hint). ``DaemonServer._route`` maps each command name to its
``_handle_<cmd>`` method; the modules must not import each other.
"""

from toolrecall.daemon_handlers.admin import AdminHandlersMixin
from toolrecall.daemon_handlers.cache import CacheHandlersMixin
from toolrecall.daemon_handlers.context import ContextHandlersMixin
from toolrecall.daemon_handlers.mcp import McpHandlersMixin

__all__ = [
    "AdminHandlersMixin",
    "CacheHandlersMixin",
    "ContextHandlersMixin",
    "McpHandlersMixin",
]
