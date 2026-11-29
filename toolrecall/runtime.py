"""ToolRecall RuntimeContext — explicit dependency container for daemon services.

Bundles the active ``Config``, ``SecurityGate``, ``MCPMultiplexer``, and
``ContextTracker`` into one injectable object so ``DaemonServer`` (and tests or
embedders) compose subsystems explicitly rather than constructing them inline.
"""

from dataclasses import dataclass

from toolrecall.config import (
    Config,
    McpMultiplexConfigView,
    SecurityConfigView,
    TrackerConfigView,
    load_config,
)
from toolrecall.context_tracker import ContextTracker
from toolrecall.mcp import MCPMultiplexer
from toolrecall.security import SecurityGate


@dataclass
class RuntimeContext:
    """Explicit container of core runtime services wired into ``DaemonServer``."""

    cfg: Config
    security: SecurityGate
    multiplexer: MCPMultiplexer
    context: ContextTracker

    @classmethod
    def build(
        cls,
        cfg: Config | None = None,
        *,
        security: SecurityGate | None = None,
        multiplexer: MCPMultiplexer | None = None,
        context: ContextTracker | None = None,
    ) -> "RuntimeContext":
        """Construct a ``RuntimeContext`` with defaults for any omitted service."""
        active_cfg = cfg if cfg is not None else load_config()
        security_view = SecurityConfigView.from_config(active_cfg)
        mcp_view = McpMultiplexConfigView.from_config(active_cfg)
        tracker_view = TrackerConfigView.from_config(active_cfg)
        return cls(
            cfg=active_cfg,
            security=security if security is not None else SecurityGate(security_view),
            multiplexer=multiplexer if multiplexer is not None else MCPMultiplexer(mcp_view),
            context=(
                context
                if context is not None
                else ContextTracker(ignore_prefixes=tracker_view.tracker_ignore_read_prefixes)
            ),
        )
