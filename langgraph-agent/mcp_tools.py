"""Read-only tools served by a local MCP subprocess."""

import asyncio
import sys
from datetime import date
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP
from mcp.types import TextContent


server = FastMCP("agent-stdio utilities")


@server.tool()
def date_difference(start_date: str, end_date: str) -> str:
    """Find the number of calendar days between two ISO dates (YYYY-MM-DD)."""
    try:
        days = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days
    except ValueError:
        raise ValueError("Dates must use the ISO format YYYY-MM-DD.") from None
    order = "after" if days > 0 else "before" if days < 0 else "the same day as"
    return f"{abs(days)} calendar days; {end_date} is {order} {start_date}."


async def call_date_difference(start_date: str, end_date: str) -> str:
    # Pass only the SDK's default environment to the fixed, bundled tool process.
    parameters = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).resolve())])
    async with asyncio.timeout(10), stdio_client(parameters) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        catalog = await session.list_tools()
        if not any(tool.name == "date_difference" for tool in catalog.tools):
            raise ValueError("The MCP server did not advertise the date tool.")
        result = await session.call_tool("date_difference", {"start_date": start_date, "end_date": end_date})
        if result.isError or len(result.content) != 1 or not isinstance(result.content[0], TextContent):
            raise ValueError("Invalid dates or MCP tool response.")
        return result.content[0].text


if __name__ == "__main__":
    server.run(transport="stdio")
