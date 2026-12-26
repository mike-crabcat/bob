"""Minimal MCP stdio server for the integration test (run: python -u this).

Exposes echo(text) -> text with a marker prefix, so the test can tell a real
round-trip from a cache artifact, and snapshot() -> a caption plus a picture. Uses the mcp 2.x MCPServer
API (FastMCP's renamed successor).
"""

import io
import sys

from mcp.server.mcpserver import Image, MCPServer
from PIL import Image as PILImage

server = MCPServer("bob-test-echo")


@server.tool()
def echo(text: str) -> str:
    """Echo the text back with a marker prefix."""
    return f"echoed: {text}"


@server.tool()
def snapshot() -> list:
    """Return a caption and a small picture."""
    buf = io.BytesIO()
    PILImage.new("RGB", (16, 9), "blue").save(buf, format="JPEG")
    return ["Driveway now", Image(data=buf.getvalue(), format="jpeg")]


if __name__ == "__main__":
    server.run(transport="stdio")
    sys.exit(0)
