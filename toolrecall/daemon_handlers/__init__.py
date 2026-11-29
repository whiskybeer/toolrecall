"""ToolRecall Daemon RPC Handler Mixins — domain-grouped command handlers."""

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
