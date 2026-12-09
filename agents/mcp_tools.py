"""MCP client helpers for AWS Strands agents."""
from mcp import StdioServerParameters, stdio_client
from strands.tools.mcp import MCPClient

from agents.config import PATHS


def create_filesystem_mcp_client(root_dir: str | None = None) -> MCPClient:
    """Create a Strands MCPClient rooted at the runtime tests directory."""
    target_root = root_dir or str(PATHS.tests_root.parent)
    return MCPClient(
        lambda: stdio_client(
            StdioServerParameters(
                command="npx",
                args=["-y", "@modelcontextprotocol/server-filesystem", target_root],
            )
        )
    )
