"""Assistant tool framework and the read-only tool catalog."""

from app.domain.assistant.tools import (
    read_tools,  # noqa: F401  (registers the read tools)
    staff_tools,  # noqa: F401  (registers the staff tools)
    write_tools,  # noqa: F401  (registers the write tools)
)
from app.domain.assistant.tools.registry import (
    ToolContext,
    ToolEnvelope,
    ToolError,
    ToolErrorCode,
    ToolFailure,
    ToolSuccess,
    execute_tool,
    get_tool,
    registry,
)

__all__ = [
    "ToolContext",
    "ToolEnvelope",
    "ToolError",
    "ToolErrorCode",
    "ToolFailure",
    "ToolSuccess",
    "execute_tool",
    "get_tool",
    "registry",
]
