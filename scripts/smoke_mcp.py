"""Phase 7 check: start an MCP server over stdio, discover its tools, call one, read a resource."""

import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, stdio_client

SERVER = Path(__file__).with_name("smoke_mcp_server.py")


async def main() -> None:
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)])
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        print("1. handshake ok, server =", init.server_info.name)

        tools = await session.list_tools()
        for tool in tools.tools:
            print("2. discovered tool:", tool.name, "| schema:", tool.input_schema)

        result = await session.call_tool("add", {"a": 2, "b": 3})
        print("3. call add(2, 3) ->", result.content[0].text, "| isError:", result.is_error)

        res = await session.read_resource("smoke://hello")
        print("4. resource smoke://hello ->", res.contents[0].text)


if __name__ == "__main__":
    asyncio.run(main())
