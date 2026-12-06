import asyncio
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from module_agent.memory.adapters.database.repository import SqlAlchemyMemoryRepository
from module_agent.memory.application.service import MemoryService
from module_agent.memory.domain.working_memory import WorkingMemory
from module_agent.react.adapters.database.repository import SqlAlchemyReactTraceRepository
from module_agent.react.adapters.llm_planner import build_llm_react_planner
from module_agent.react.adapters.sandbox_runner import DockerSandboxRunner, LocalSubprocessSandboxRunner
from module_agent.react.adapters.tools import ListDirTool, ReadFileTool, SearchCodeTool, EditFileTool, WriteFileTool, RunInSandboxTool, RecallMemoryTool, PinFactTool
from module_agent.react.adapters.workspace import cleanup_managed_workspaces, prepare_reproduction_workspace, validate_github_url
from module_agent.react.application.engine import ReactAgentEngine
from module_agent.react.domain.tools import ToolRegistry
from module_agent.react.domain.trace import ReactPlanner, ReactRunTrace
from module_agent.shared.config import app_settings
from module_agent.shared.database.session import async_session_factory

react_router = APIRouter(prefix='/react', tags=['react'])
_background_tasks: set[asyncio.Task] = set()
_active_tasks: dict[str, asyncio.Task[Any]] = {}


async def get_react_session():
    async with async_session_factory() as session:
        yield session


@react_router.get('/tools')
async def list_tools():
    return [{'name': t.name, 'description': t.description, 'input_schema': t.input_schema} for t in (ListDirTool, ReadFileTool, SearchCodeTool, EditFileTool, WriteFileTool, RunInSandboxTool, RecallMemoryTool, PinFactTool)]


@react_router.get('/traces', response_model=list[ReactRunTrace])
async def list_traces(session: Annotated[AsyncSession, Depends(get_react_session)], limit: int = Query(20, ge=1, le=100)):
    return await SqlAlchemyReactTraceRepository(session).list_recent(limit)


@react_router.get('/traces/{trace_id}', response_model=ReactRunTrace)
async def get_trace(trace_id: str, session: Annotated[AsyncSession, Depends(get_react_session)]):
    trace = await SqlAlchemyReactTraceRepository(session).get(trace_id)
    if trace is None: raise HTTPException(status_code=404, detail='Trace not found')
    return trace


@react_router.post('/traces/{trace_id}/cancel', response_model=ReactRunTrace)
async def cancel_trace(trace_id: str, session: Annotated[AsyncSession, Depends(get_react_session)]):
    repository = SqlAlchemyReactTraceRepository(session)
    trace = await repository.get(trace_id)
    if trace is None:
        raise HTTPException(status_code=404, detail='Trace not found')
    task = _active_tasks.get(trace_id)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await session.rollback()
        trace = await repository.get(trace_id) or trace
    if trace.status == 'RUNNING':
        trace = await repository.save(trace.model_copy(update={'status': 'CANCELLED', 'final_summary': 'Cancelled by user', 'finished_at': datetime.now(timezone.utc)}))
    return trace


class CleanupRequest(BaseModel):
    trace_id: str | None = None


@react_router.post('/workspaces/cleanup')
async def cleanup_workspaces(session: Annotated[AsyncSession, Depends(get_react_session)], request: CleanupRequest | None = None):
    active = await SqlAlchemyReactTraceRepository(session).running_ids()
    active.update(_active_tasks)
    return cleanup_managed_workspaces(Path('workspaces/reproduction'), active_trace_ids=active, trace_id=request.trace_id if request else None)


class ReproduceRequest(BaseModel):
    paper_title: str
    repo_url: str | None = None
    pdf_url: str | None = None
    workspace_path: str | None = None
    objective: str | None = None
    max_steps: int = Field(default=10, ge=1, le=25)
    sandbox_mode: Literal['auto', 'docker', 'local'] = 'auto'
    network_mode: Literal['none', 'bridge'] = 'none'
    cpu_limit: float = Field(default=1.0, ge=0.25, le=8.0)
    memory_limit_mb: int = Field(default=1024, ge=256, le=16384)
    command_timeout_seconds: int = Field(default=60, ge=10, le=600)
    async_mode: bool = False


async def validate_workspace(request: ReproduceRequest) -> None:
    try:
        if request.repo_url:
            validate_github_url(request.repo_url)
        if request.workspace_path and not Path(request.workspace_path).expanduser().resolve().is_dir():
            raise ValueError('workspace_path must be an existing directory')
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def get_react_planner() -> ReactPlanner:
    if not app_settings.qwen_api_key.strip():
        raise HTTPException(status_code=503, detail='Set QWEN_API_KEY or QWEN_API_KEY_FILE to use ReAct reproduction')
    if not app_settings.qwen_base_url.strip():
        raise HTTPException(status_code=503, detail='Set QWEN_BASE_URL to use ReAct reproduction')
    return build_llm_react_planner()


async def _execute(request: ReproduceRequest, planner: ReactPlanner, session: AsyncSession, trace_id: str) -> ReactRunTrace:
    objective = request.objective or f'Reproduce {request.paper_title}'
    workspace = await prepare_reproduction_workspace(trace_id=trace_id, repo_url=request.repo_url, workspace_path=request.workspace_path, base_dir=Path('workspaces/reproduction'), paper_title=request.paper_title, objective=objective, pdf_url=request.pdf_url)
    memory = MemoryService(SqlAlchemyMemoryRepository(session))
    use_docker = request.sandbox_mode != 'local' and bool(shutil.which('docker'))
    runner = DockerSandboxRunner(workspace, image=app_settings.validation_sandbox_image or 'python:3.11', network_mode=request.network_mode, cpu_limit=request.cpu_limit, memory_limit_mb=request.memory_limit_mb, command_timeout_seconds=request.command_timeout_seconds) if use_docker else LocalSubprocessSandboxRunner(workspace, command_timeout_seconds=request.command_timeout_seconds)
    registry = ToolRegistry([
        ListDirTool(workspace), ReadFileTool(workspace), SearchCodeTool(workspace),
        EditFileTool(workspace), WriteFileTool(workspace), RunInSandboxTool(runner, command_timeout_seconds=request.command_timeout_seconds), RecallMemoryTool(memory),
        PinFactTool(WorkingMemory(objective=objective)),
    ])
    engine = ReactAgentEngine(planner, registry, memory, SqlAlchemyReactTraceRepository(session), max_steps=request.max_steps)
    return await engine.run(paper_title=request.paper_title, workspace_path=str(workspace), objective=objective, repo_url=request.repo_url, trace_id=trace_id)


async def _run_background(request: ReproduceRequest, planner: ReactPlanner, trace: ReactRunTrace) -> None:
    async with async_session_factory() as session:
        try:
            await _execute(request, planner, session, trace.trace_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.getLogger(__name__).exception('Background ReAct reproduction failed')
            await session.rollback()
            repository = SqlAlchemyReactTraceRepository(session)
            latest = await repository.get(trace.trace_id) or trace
            await repository.save(latest.model_copy(update={'status': 'FAILED', 'final_summary': str(exc), 'finished_at': datetime.now(timezone.utc)}))


@react_router.post('/reproduce', response_model=ReactRunTrace)
async def reproduce(
    request: ReproduceRequest,
    _validated: Annotated[None, Depends(validate_workspace)],
    planner: Annotated[ReactPlanner, Depends(get_react_planner)],
    session: Annotated[AsyncSession, Depends(get_react_session)],
):
    trace_id = str(uuid4())
    if request.async_mode:
        objective = request.objective or f'Reproduce {request.paper_title}'
        trace = ReactRunTrace(trace_id=trace_id, paper_title=request.paper_title, workspace_path=str(Path(request.workspace_path).expanduser().resolve()) if request.workspace_path else str((Path('workspaces/reproduction') / trace_id).resolve()), status='RUNNING', steps_taken=0, max_steps=request.max_steps, working_memory_snapshot=WorkingMemory(objective=objective).to_checkpoint_dict(), created_at=datetime.now(timezone.utc))
        await SqlAlchemyReactTraceRepository(session).save(trace)
        async def run_registered():
            try:
                await _run_background(request, planner, trace)
            finally:
                _active_tasks.pop(trace_id, None)

        task = asyncio.create_task(run_registered())
        _active_tasks[trace_id] = task
        task.add_done_callback(lambda _: _active_tasks.pop(trace_id, None))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        return trace
    try:
        return await _execute(request, planner, session, trace_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
