"""Filesystem agent using AWS Strands and MCP filesystem server."""
from typing import Any

from strands import Agent

from agents.config import PATHS, STRANDS_CONFIG
from agents.logging_middleware import LoggingToolHooks


def create_filesystem_agent(
    mcp_tools: list[Any],
    model: Any | None = None,
) -> Agent:
    """Create a Strands filesystem agent backed by MCP filesystem tools."""
    resolved_model = model or STRANDS_CONFIG.create_model()
    return Agent(
        name="FileSystemAgent",
        model=resolved_model,
        system_prompt=(
            "You are a helpful assistant that can read and write files. "
            f"You have access to filesystem tools for the {PATHS.tests_root} directory. "
            "ALWAYS use the available tools to read actual file contents and directory listings."
        ),
        tools=list(mcp_tools),
        hooks=[LoggingToolHooks()],
    )
