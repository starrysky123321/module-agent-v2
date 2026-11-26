import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker

from module_agent.bootstrap import database_models  # noqa: F401
from module_agent.literature.adapters.database.models.run import LiteratureRunModel
from module_agent.shared.database.session import create_database_engine
from module_agent.workflow.adapters.database.state_store import (
    PostgresWorkflowStateStore,
)
from module_agent.workflow.adapters.database.repository import (
    TransactionalModuleWorkflowRunRepository,
)
from module_agent.workflow.lifecycle import ModuleWorkflowRunStatus
from module_agent.workflow.lifecycle_service import ModuleWorkflowLifecycleService
from module_agent.workflow.state_store import WorkflowNode
from module_agent.shared.config import app_settings
from module_agent.workflow.domain import PaperSelectionRequest
from module_agent.workflow.service import ModuleWorkflowService
from module_agent.literature.application.dispatch import LiteratureRunDispatcher
from module_agent.workflow.graph import ModuleBuildWorkflow
from module_agent.code.application.agent import CodeAgent
from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactOrigin,
    CodeArtifactStatus,
    ReproductionPlan,
)
from module_agent.code.domain.request import CodePaperInput
from module_agent.workflow.code_input import SelectedPaperCodeInputLoader
from module_agent.bootstrap.factories.validation_agent import (
    build_validation_agent,
)


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION_TESTS") != "1",
    reason="set RUN_DATABASE_INTEGRATION_TESTS=1 to test PostgreSQL resume",
)


def _workflow_service(
    state_store: PostgresWorkflowStateStore, lifecycle=None
) -> ModuleWorkflowService:
    code_input_loader = AsyncMock(spec=SelectedPaperCodeInputLoader)
    code_input_loader.load.return_value = [
        CodePaperInput(
            paper_id=paper_id,
            source="openalex",
            source_id=f"W{paper_id}",
            title=f"Paper {paper_id}",
        )
        for paper_id in (51, 42)
    ]
    code_agent = AsyncMock(spec=CodeAgent)
    code_agent.run.return_value = [
        CodeArtifact(
            paper_id=paper_id,
            origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
            status=CodeArtifactStatus.REPRODUCTION_PLANNED,
            reproduction_plan=ReproductionPlan(
                research_problem=f"Problem {paper_id}",
                implementation_steps=["Implement method"],
            ),
        )
        for paper_id in (51, 42)
    ]
    graph = ModuleBuildWorkflow(
        literature_dispatcher=AsyncMock(spec=LiteratureRunDispatcher),
        code_agent=code_agent,
        code_input_loader=code_input_loader,
        validation_agent=build_validation_agent(workspace_root=Path.cwd()),
        state_store=state_store,
        lifecycle_service=lifecycle,
    )
    return ModuleWorkflowService(graph)


async def _create_run(engine, run_id: int | None = None) -> int:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory.begin() as session:
        task = LiteratureRunModel(id=run_id, status="completed", request={})
        session.add(task)
        await session.flush()
        return task.id


async def _delete_run(engine, run_id: int) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            delete(LiteratureRunModel).where(LiteratureRunModel.id == run_id)
        )


def test_workflow_resumes_after_postgres_connection_is_reopened() -> None:
    async def verify() -> None:
        first_engine = create_database_engine(app_settings.database_url)
        second_engine = create_database_engine(app_settings.database_url)
        run_id = await _create_run(first_engine, 2**32 + 1)
        try:
            first_store = PostgresWorkflowStateStore(first_engine)
            first = _workflow_service(first_store, _lifecycle(first_engine))
            prompt = await first.start_paper_selection(
                run_id, code_requirements="Use PyTorch"
            )
            assert (
                await first.get_lifecycle(run_id)
            ).status is ModuleWorkflowRunStatus.WAITING_FOR_SELECTION
            await first_engine.dispose()
            second_store = PostgresWorkflowStateStore(second_engine)
            await second_store.check_health()
            service = _workflow_service(second_store, _lifecycle(second_engine))
            assert await service.start_paper_selection(run_id) == prompt
            state = await service.resume_paper_selection(
                run_id,
                PaperSelectionRequest(selected_paper_ids=[51, 42]),
            )
            assert state["selected_paper_ids"] == [51, 42]
            assert state["code_requirements"] == "Use PyTorch"
            assert state["status"] == "completed"
            assert (await second_store.load(run_id)).node is WorkflowNode.FINISH
            assert (
                await service.get_lifecycle(run_id)
            ).status is ModuleWorkflowRunStatus.COMPLETED
        finally:
            await _delete_run(second_engine, run_id)
            await first_engine.dispose()
            await second_engine.dispose()

    asyncio.run(verify())


def test_advisory_lock_serializes_concurrent_selections_from_separate_engines() -> None:
    async def verify() -> None:
        first_engine = create_database_engine(app_settings.database_url)
        second_engine = create_database_engine(app_settings.database_url)
        run_id = await _create_run(first_engine)
        try:
            first = _workflow_service(PostgresWorkflowStateStore(first_engine))
            second = _workflow_service(PostgresWorkflowStateStore(second_engine))
            await first.start_paper_selection(run_id)
            request = PaperSelectionRequest(selected_paper_ids=[51, 42])
            results = await asyncio.gather(
                first.resume_paper_selection(run_id, request),
                second.resume_paper_selection(run_id, request),
            )
            assert results[0] == results[1]
            assert results[0]["status"] == "completed"
            assert (
                first.engine.code_agent.run.await_count
                + second.engine.code_agent.run.await_count
                == 1
            )
        finally:
            await _delete_run(first_engine, run_id)
            await first_engine.dispose()
            await second_engine.dispose()

    asyncio.run(verify())


def _lifecycle(engine) -> ModuleWorkflowLifecycleService:
    repository = TransactionalModuleWorkflowRunRepository(
        async_sessionmaker(engine, expire_on_commit=False)
    )
    return ModuleWorkflowLifecycleService(repository, default_timeout_seconds=3600)


def test_postgres_lifecycle_rejects_a_stale_completion_write() -> None:
    async def verify() -> None:
        engine = create_database_engine(app_settings.database_url)
        run_id = await _create_run(engine)
        try:
            writer = _lifecycle(engine)
            await writer.start(run_id)
            stale = await writer.get(run_id)
            cancelled = await _lifecycle(engine).cancel(run_id)
            result = await writer.repository.save(
                stale.model_copy(
                    update={
                        "status": ModuleWorkflowRunStatus.COMPLETED,
                        "finished_at": cancelled.finished_at,
                    }
                )
            )
            assert result == cancelled
            assert await writer.get(run_id) == cancelled
        finally:
            await _delete_run(engine, run_id)
            await engine.dispose()

    asyncio.run(verify())
