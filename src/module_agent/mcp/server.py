"""Minimal spec-compliant stdio JSON-RPC 2.0 MCP server for Module Agent."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TextIO

from pydantic import BaseModel, ValidationError

from module_agent.mcp.tools import (
    InspectLocalRepoToolInput,
    PlanReproductionToolInput,
    ResearchToolkit,
    SearchPapersToolInput,
    VerifyRepositoryToolInput,
)
from module_agent.shared.redaction import redact_sensitive_text

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "module-agent"
SERVER_VERSION = "0.1.0"


@dataclass(frozen=True)
class _RegisteredTool:
    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[Any], Awaitable[dict[str, Any]]]


class ModuleAgentMcpServer:
    """Expose Module Agent's core research tools over MCP JSON-RPC 2.0."""

    def __init__(self, toolkit: ResearchToolkit) -> None:
        self.toolkit = toolkit
        self._tools: dict[str, _RegisteredTool] = {
            "search_papers": _RegisteredTool(
                name="search_papers",
                description=(
                    "Search OpenAlex and Semantic Scholar concurrently, "
                    "deduplicate by DOI/title/arXiv, filter exclusions, and "
                    "rank candidate CS papers."
                ),
                input_model=SearchPapersToolInput,
                handler=self.toolkit.search_papers,
            ),
            "verify_paper_repository": _RegisteredTool(
                name="verify_paper_repository",
                description=(
                    "Discover candidate GitHub repositories from GitHub, "
                    "paper PDF, and landing pages, then compute explainable "
                    "evidence-based confidence scores."
                ),
                input_model=VerifyRepositoryToolInput,
                handler=self.toolkit.verify_paper_repository,
            ),
            "inspect_local_repository": _RegisteredTool(
                name="inspect_local_repository",
                description=(
                    "Perform read-only static analysis of a local repository "
                    "to list dependencies, entrypoints, dataset/weight "
                    "references, and README/LICENSE presence."
                ),
                input_model=InspectLocalRepoToolInput,
                handler=self.toolkit.inspect_local_repository,
            ),
            "plan_reproduction": _RegisteredTool(
                name="plan_reproduction",
                description=(
                    "Generate a structured reproduction plan with explicit "
                    "assumptions and open questions when no trusted repository "
                    "is available."
                ),
                input_model=PlanReproductionToolInput,
                handler=self.toolkit.plan_reproduction,
            ),
        }

    def list_tools_payload(self) -> list[dict[str, Any]]:
        """Return MCP-formatted tool descriptors with JSON schemas."""
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_model.model_json_schema(),
            }
            for tool in self._tools.values()
        ]

    async def handle_message(
        self,
        message: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request/notification message."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._error_response(
                None,
                code=-32600,
                message="Invalid JSON-RPC 2.0 request",
            )

        method = message.get("method")
        request_id = message.get("id")
        is_notification = "id" not in message

        if not isinstance(method, str) or not method:
            if is_notification:
                return None
            return self._error_response(
                request_id,
                code=-32600,
                message="Request method must be a non-empty string",
            )

        if method == "notifications/initialized":
            return None

        if method == "ping":
            return self._result_response(request_id, {})

        if method == "initialize":
            return self._result_response(
                request_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                },
            )

        if method == "tools/list":
            return self._result_response(
                request_id,
                {"tools": self.list_tools_payload()},
            )

        if method == "tools/call":
            params = message.get("params")
            if not isinstance(params, dict):
                return self._error_response(
                    request_id,
                    code=-32602,
                    message="tools/call params must be an object",
                )
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(tool_name, str) or tool_name not in self._tools:
                return self._error_response(
                    request_id,
                    code=-32602,
                    message=f"Unknown tool: {tool_name!r}",
                )
            if not isinstance(arguments, dict):
                return self._error_response(
                    request_id,
                    code=-32602,
                    message="Tool arguments must be an object",
                )

            tool = self._tools[tool_name]
            try:
                validated = tool.input_model.model_validate(arguments)
            except ValidationError as exc:
                return self._result_response(
                    request_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": f"Invalid arguments: {exc}",
                            }
                        ],
                        "isError": True,
                    },
                )

            try:
                payload = await tool.handler(validated)
            except Exception as exc:
                safe_error = redact_sensitive_text(
                    str(exc).strip() or type(exc).__name__
                )
                return self._result_response(
                    request_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": f"Tool execution failed: {safe_error}",
                            }
                        ],
                        "isError": True,
                    },
                )

            return self._result_response(
                request_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                payload,
                                ensure_ascii=False,
                                indent=2,
                            ),
                        }
                    ],
                    "isError": False,
                },
            )

        if is_notification:
            return None
        return self._error_response(
            request_id,
            code=-32601,
            message=f"Method not found: {method}",
        )

    async def serve_stdio(
        self,
        *,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> None:
        """Read newline-delimited JSON-RPC messages from stdin and write replies."""
        reader = stdin or sys.stdin
        writer = stdout or sys.stdout

        while True:
            raw_line = await asyncio.to_thread(reader.readline)
            if not raw_line:
                break
            line = raw_line.strip()
            if not line:
                continue

            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                response = self._error_response(
                    None,
                    code=-32700,
                    message=f"Parse error: {exc.msg}",
                )
            else:
                response = await self.handle_message(parsed)

            if response is not None:
                writer.write(json.dumps(response, ensure_ascii=False) + "\n")
                writer.flush()

    @staticmethod
    def _result_response(
        request_id: Any,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": result,
        }

    @staticmethod
    def _error_response(
        request_id: Any,
        *,
        code: int,
        message: str,
    ) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                "code": code,
                "message": message,
            },
        }
