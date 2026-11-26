"""Lightweight zero-middleware MCP server for Module Agent research tools."""

from module_agent.mcp.server import ModuleAgentMcpServer
from module_agent.mcp.tools import ResearchToolkit, build_default_research_toolkit

__all__ = [
    "ModuleAgentMcpServer",
    "ResearchToolkit",
    "build_default_research_toolkit",
]
