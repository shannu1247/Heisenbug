"""A tiny stdio MCP server for the reconnect test: `crash_once` kills the process the FIRST time.

Usage: python mcp_crashy_server.py <marker-file>
"""

import os
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer

marker = Path(sys.argv[1])
server = MCPServer("crashy")


@server.tool()
def crash_once() -> str:
    """Dies the first time it is called (simulates a server crash), works afterwards."""
    if not marker.exists():
        marker.write_text("crashed")
        os._exit(1)
    return "survived"


@server.tool()
def ping() -> str:
    """Always answers."""
    return "pong"


if __name__ == "__main__":
    server.run("stdio")
