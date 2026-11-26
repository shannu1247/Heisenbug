"""A tiny MCP server, only to prove the MCP SDK works on this machine (Phase 7).

Run by scripts/smoke_mcp.py as a child process over stdio.
"""

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

server = MCPServer(name="smoke", version="0.0.1")


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def add(a: int, b: int) -> int:
    """Add two whole numbers."""
    return a + b


@server.resource("smoke://hello")
def hello() -> str:
    """A fixed text resource."""
    return "hello from an MCP resource"


if __name__ == "__main__":
    server.run("stdio")
