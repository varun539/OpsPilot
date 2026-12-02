"""MCP-specific error types.

These are thin, client-safe error wrappers. They intentionally do not expose
internal details, credentials, or stack traces.

``MCPToolError`` is an anticipated tool failure: the message is a fixed,
application-owned category that the MCP SDK returns to the client with
``is_error=True``. Unexpected exceptions are never converted into this type, so
their text stays on the server.
"""

from mcp.server.mcpserver.exceptions import ToolError


class MCPToolError(ToolError, ValueError):
    """Raised when an MCP tool must fail with a fixed, client-safe message."""
