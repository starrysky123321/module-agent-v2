"""Run Module Agent as a zero-middleware stdio MCP server."""

from __future__ import annotations

import asyncio
import sys

import httpx

from module_agent.mcp.server import ModuleAgentMcpServer
from module_agent.mcp.tools import build_default_research_toolkit
from module_agent.shared.logging import logger


async def _run() -> None:
    # Keep stdout clean for MCP JSON-RPC frames; route all logs to stderr.
    logger.remove()
    logger.add(sys.stderr, level="WARNING")

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0),
        follow_redirects=True,
    ) as http_client:
        toolkit = build_default_research_toolkit(http_client=http_client)
        server = ModuleAgentMcpServer(toolkit)
        await server.serve_stdio()


def main() -> None:
    """CLI entrypoint for `python -m module_agent.cli.run_mcp_server`."""
    asyncio.run(_run())


if __name__ == "__main__":
    main()
