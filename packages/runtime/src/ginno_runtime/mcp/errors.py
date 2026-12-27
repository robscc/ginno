"""MCP registry exception types (split out of ``mcp/registry.py``).

Kept in a leaf module so the registry's MCP-Apps mixin and the registry itself
can both raise them without a circular import. ``mcp.registry`` re-exports
both names (``graph.py`` / ``graph_tools_node.py`` import them from there).
"""

from __future__ import annotations


class MCPNotConnectedError(RuntimeError):
    """Operation needs a live session for a server that is not connected
    (disabled, disconnected, or still connecting)."""


class MCPToolTimeoutError(TimeoutError):
    """The local deadline expired before the server returned a tool result."""
