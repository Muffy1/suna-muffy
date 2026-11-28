"""Starter MCP server: add your own free tools to Kortix agents.

Kortix agents connect to MCP servers by URL (streamable HTTP or SSE). This
file uses the official MCP Python SDK, already a backend dependency, so it
costs nothing to run.

    uv run python mcp_servers/example_tools.py          # serves http://127.0.0.1:8765/mcp
    uv run python scripts/doctor.py --mcp-url http://127.0.0.1:8765/mcp

Then add it to an agent in the UI as a custom MCP server (type HTTP) with that
URL. From docker compose, the backend reaches a host server at
http://host.docker.internal:8765/mcp.

Each @mcp.tool() function becomes a tool: its docstring is the description
the model sees, and its type hints become the JSON schema.
"""

import os
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP

mcp = FastMCP(
    "kortix-example-tools",
    host=os.getenv("MCP_HOST", "127.0.0.1"),
    port=int(os.getenv("MCP_PORT", "8765")),
)


@mcp.tool()
def add(a: float, b: float) -> float:
    """Add two numbers."""
    return a + b


@mcp.tool()
def word_count(text: str) -> dict:
    """Count the words, characters and lines in a piece of text."""
    return {"words": len(text.split()), "chars": len(text), "lines": text.count("\n") + 1}


@mcp.tool()
def utc_now() -> str:
    """Return the current UTC time in ISO 8601 format."""
    return datetime.now(timezone.utc).isoformat()


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
