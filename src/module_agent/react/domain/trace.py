from datetime import datetime
from typing import Any, Literal, Protocol
from pydantic import BaseModel, Field


class ReactDecision(BaseModel):
    thought: str
    action: Literal['tool', 'finish', 'abort']
    tool_name: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    final_summary: str | None = None
    root_cause: str | None = None
    fix_strategy: str | None = None


class ReactPlanner(Protocol):
    async def decide(self, prompt_context: str, tool_schemas: list[dict[str, Any]], step: int, max_steps: int) -> ReactDecision: ...


class ReactRunTrace(BaseModel):
    trace_id: str
    paper_title: str
    workspace_path: str
    status: Literal['RUNNING', 'CANCELLED', 'COMPLETED', 'FAILED', 'ABORTED_ENV_FAULT', 'BUDGET_EXHAUSTED']
    steps_taken: int
    max_steps: int
    final_summary: str | None = None
    working_memory_snapshot: dict[str, Any]
    episode_memory_id: int | None = None
    created_at: datetime
    finished_at: datetime | None = None


class ReactTraceRepository(Protocol):
    async def save(self, trace: ReactRunTrace) -> ReactRunTrace: ...
    async def get(self, trace_id: str) -> ReactRunTrace | None: ...
    async def list_recent(self, limit: int = 20) -> list[ReactRunTrace]: ...
