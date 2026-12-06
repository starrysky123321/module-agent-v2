import time
from typing import Any, Protocol
from pydantic import BaseModel, Field


class ToolResult(BaseModel):
    tool_name: str
    success: bool
    output: str
    error: str | None = None
    latency_ms: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentTool(Protocol):
    name: str
    description: str
    input_schema: dict[str, Any]
    async def execute(self, args: dict[str, Any]) -> ToolResult: ...


class ToolRegistry:
    def __init__(self, tools: list[AgentTool] | None = None):
        self._tools: dict[str, AgentTool] = {}
        for tool in tools or []:
            self.register(tool)

    def register(self, tool: AgentTool) -> None:
        if tool.name in self._tools:
            raise ValueError(f'Duplicate tool: {tool.name}')
        self._tools[tool.name] = tool

    def schemas(self) -> list[dict[str, Any]]:
        return [{'name': t.name, 'description': t.description, 'input_schema': t.input_schema} for t in self._tools.values()]

    async def dispatch(self, name: str, args: dict[str, Any]) -> ToolResult:
        started = time.perf_counter()
        try:
            if name not in self._tools:
                raise ValueError(f'Unknown tool: {name}')
            result = await self._tools[name].execute(args)
            result = ToolResult.model_validate(result)
        except Exception as exc:
            result = ToolResult(tool_name=name, success=False, output='', error=str(exc) or type(exc).__name__)
        result.latency_ms = int((time.perf_counter() - started) * 1000)
        return result
