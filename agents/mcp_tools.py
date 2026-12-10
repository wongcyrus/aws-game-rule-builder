"""MCP client helpers for AWS Strands agents (Filesystem + AWS Knowledge MCP)."""
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import logging
from typing import Any

from mcp import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from strands.tools.mcp import MCPClient

from agents.config import PATHS

logger = logging.getLogger(__name__)

AWS_KNOWLEDGE_MCP_URL = "https://knowledge-mcp.global.api.aws"
AWS_KNOWLEDGE_ALLOWED_TOOLS: tuple[str, ...] = (
    "aws___search_documentation",
    "aws___read_documentation",
)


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


def create_aws_knowledge_mcp_client(
    url: str | None = None,
    allowed_tools: tuple[str, ...] = AWS_KNOWLEDGE_ALLOWED_TOOLS,
) -> MCPClient:
    """Create a Strands Streamable HTTP MCPClient connected to AWS Knowledge MCP."""
    target_url = url or AWS_KNOWLEDGE_MCP_URL
    return MCPClient(
        lambda: streamable_http_client(target_url),
        tool_filters={"allowed": list(allowed_tools)},
    )


@contextmanager
def optional_aws_knowledge_tools(
    *,
    enabled: bool = True,
    url: str | None = None,
) -> Iterator[list[Any]]:
    """Yield official AWS Knowledge MCP documentation tools, or [] if disabled/unreachable."""
    if not enabled:
        yield []
        return

    client = create_aws_knowledge_mcp_client(url=url)
    stack = ExitStack()
    tools: list[Any] = []
    try:
        stack.enter_context(client)
        tools = list(client.list_tools_sync())
        logger.info(
            "Loaded %d AWS Knowledge MCP tool(s): %s",
            len(tools),
            [getattr(t, "tool_name", str(t)) for t in tools],
        )
    except Exception as exc:
        stack.close()
        logger.warning(
            "AWS Knowledge MCP (%s) unavailable (%s); continuing without live AWS docs tools.",
            url or AWS_KNOWLEDGE_MCP_URL,
            exc,
        )
        tools = []

    with stack:
        yield tools
