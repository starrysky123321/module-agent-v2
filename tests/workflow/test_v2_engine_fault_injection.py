"""Exercise duplicate delivery and process exits at the workflow boundaries."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from module_agent.code.adapters.messaging.completion import (
    RabbitMQCodeCompletionConsumer,
)
from module_agent.code.application.run import CodeRunService
from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactOrigin,
    CodeArtifactStatus,
    ReproductionPlan,
)
from module_agent.code.domain.events import CodeCompletedEvent
from module_agent.code.domain.request import CodePaperInput
from module_agent.code.domain.run import CodeRun, CodeRunStatus
from module_agent.code.workers.completion import CodeCompletionWorker
from module_agent.literature.application.selection import PaperSelectionService
from module_agent.literature.domain.run import LiteratureRunStatus
from module_agent.literature.domain.selection import PaperSelection
from module_agent.validation.application.run import ValidationRunService
from module_agent.validation.domain import ValidationRunRepository, ValidationRunStatus
from module_agent.bootstrap.factories.validation_agent import build_validation_agent
from module_agent.workflow.coordinator import ModuleWorkflowCoordinator
from module_agent.workflow.domain import PaperSelectionRequest
from module_agent.workflow.graph import ModuleBuildWorkflow
from module_agent.workflow.lifecycle import ModuleWorkflowRunStatus
from module_agent.workflow.lifecycle_service import ModuleWorkflowLifecycleService
from module_agent.workflow.service import ModuleWorkflowService
from module_agent.workflow.state_store import (
    InMemoryWorkflowStateStore,
    WorkflowNode,
    WorkflowSnapshot,
)


RUN_ID = 7
SELECTION = PaperSelectionRequest(
    selected_paper_ids=[51], code_requirements="Use PyTorch"
)
PAPER = CodePaperInput(
    paper_id=51, source="openalex", source_id="W51", title="Paper 51"
)
ARTIFACT = CodeArtifact(
    paper_id=51,
    origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
    status=CodeArtifactStatus.REPRODUCTION_PLANNED,
    reproduction_plan=ReproductionPlan(
        research_problem="Problem 51",
        implementation_steps=["Implement method"],
    ),
)


class ProcessExit(BaseException):
    pass


@pytest.fixture
def harness(tmp_path):
    store = InMemoryWorkflowStateStore()
    lifecycles = {}
    lifecycle_repository = AsyncMock()
    lifecycle_repository.get.side_effect = lifecycles.get

    async def save_lifecycle(run):
        lifecycles[run.literature_run_id] = run
        return run

    lifecycle_repository.save.side_effect = save_lifecycle
    lifecycle = ModuleWorkflowLifecycleService(
        lifecycle_repository, default_timeout_seconds=60
    )
    dispatcher = AsyncMock()
    dispatcher.dispatch.return_value = "literature-job-7"
    code_queue = AsyncMock()
    code_queue.enqueue.return_value = "code-job-7"
    code_agent = AsyncMock()
    code_runs = {}
    code_service = AsyncMock(spec=CodeRunService)
    code_service.get_run.side_effect = code_runs.__getitem__
    validation_runs = {}
    validation_repository = AsyncMock(spec=ValidationRunRepository)
    validation_repository.get_by_execution.side_effect = lambda _, attempt: (
        validation_runs.get(attempt)
    )

    async def save_validation(run):
        saved = run.model_copy(update={"id": run.attempt})
        validation_runs[run.attempt] = saved
        return saved

    validation_repository.save.side_effect = save_validation
    validation_agent = build_validation_agent(workspace_root=tmp_path)

    def restart():
        engine = ModuleBuildWorkflow(
            literature_dispatcher=dispatcher,
            code_agent=code_agent,
            code_input_loader=AsyncMock(load=AsyncMock(return_value=[PAPER])),
            validation_agent=validation_agent,
            code_run_service=code_service,
            code_job_queue=code_queue,
            validation_run_service=ValidationRunService(
                validation_agent, validation_repository
            ),
            lifecycle_service=lifecycle,
            state_store=store,
        )
        return ModuleWorkflowService(engine)

    def complete_code(code_run_id, attempt):
        call = next(
            call
            for call in code_queue.enqueue.await_args_list
            if call.kwargs["attempt"] == attempt
        )
        trace_id = call.kwargs["trace_id"]
        now = datetime.now(timezone.utc)
        code_runs[code_run_id] = CodeRun(
            id=code_run_id,
            literature_run_id=RUN_ID,
            attempt=attempt,
            trace_id=trace_id,
            request=call.args[0],
            artifacts=[ARTIFACT],
            status=CodeRunStatus.COMPLETED,
            started_at=now,
            finished_at=now,
        )
        return CodeCompletedEvent(
            literature_run_id=RUN_ID, code_run_id=code_run_id, trace_id=trace_id
        )

    return SimpleNamespace(
        store=store,
        restart=restart,
        lifecycles=lifecycles,
        code_queue=code_queue,
        code_service=code_service,
        complete_code=complete_code,
        validation_runs=validation_runs,
    )


def test_persisted_selection_resumes_after_process_exits_before_advancing(
    harness, monkeypatch
):
    literature = AsyncMock()
    literature.get_by_id.return_value = SimpleNamespace(
        status=LiteratureRunStatus.COMPLETED
    )
    literature.get_run_papers.return_value = [
        SimpleNamespace(paper_id=51, integrity=None)
    ]
    saved = {}
    selection_repository = AsyncMock()
    selection_repository.get_by_run_id.side_effect = saved.get

    async def persist(selection: PaperSelection):
        saved[selection.run_id] = selection
        return selection

    selection_repository.create.side_effect = persist
    selection_service = PaperSelectionService(literature, selection_repository)

    async def verify():
        first = harness.restart()
        await first.start_paper_selection(RUN_ID)
        monkeypatch.setattr(
            first, "resume_paper_selection", AsyncMock(side_effect=ProcessExit)
        )
        with pytest.raises(ProcessExit):
            await ModuleWorkflowCoordinator(
                first, AsyncMock(), selection_service
            ).confirm_paper_selection(
                RUN_ID,
                SELECTION,
            )
        assert RUN_ID in saved
        assert (await harness.store.load(RUN_ID)).node is WorkflowNode.PAPER_SELECTION
        harness.code_queue.enqueue.assert_not_awaited()

        restarted = harness.restart()
        coordinator = ModuleWorkflowCoordinator(
            restarted, AsyncMock(), selection_service
        )
        assert (
            await coordinator.confirm_paper_selection(RUN_ID, SELECTION)
            == saved[RUN_ID]
        )
        assert (
            await coordinator.confirm_paper_selection(RUN_ID, SELECTION)
            == saved[RUN_ID]
        )
        selection_repository.create.assert_awaited_once()
        harness.code_queue.enqueue.assert_awaited_once()
        assert (await harness.store.load(RUN_ID)).node is WorkflowNode.CODE_WAIT

    asyncio.run(verify())


def test_completion_redelivered_after_pre_ack_process_exit_is_a_noop(harness):
    async def verify():
        service = harness.restart()
        await service.start_paper_selection(RUN_ID)
        await service.resume_paper_selection(RUN_ID, SELECTION)
        event = harness.complete_code(101, attempt=1)
        consumer = RabbitMQCodeCompletionConsumer(AsyncMock())
        worker = CodeCompletionWorker(consumer=consumer, workflow_service=service)
        first_delivery = AsyncMock(body=event.model_dump_json())
        first_delivery.ack.side_effect = ProcessExit
        with pytest.raises(ProcessExit):
            await consumer._process_message(first_delivery, worker._handle)

        completed = await harness.store.load(RUN_ID)
        assert completed.node is WorkflowNode.FINISH
        assert (
            await service.get_lifecycle(RUN_ID)
        ).status is ModuleWorkflowRunStatus.COMPLETED
        assert len(harness.validation_runs) == 1

        redelivery = AsyncMock(body=event.model_dump_json())
        worker = CodeCompletionWorker(
            consumer=consumer, workflow_service=harness.restart()
        )
        await consumer._process_message(redelivery, worker._handle)
        redelivery.ack.assert_awaited_once()
        redelivery.reject.assert_not_awaited()
        assert await harness.store.load(RUN_ID) == completed
        harness.code_service.get_run.assert_awaited_once_with(101)
        harness.code_queue.enqueue.assert_awaited_once()
        assert list(harness.validation_runs) == [1]
        assert harness.validation_runs[1].status is ValidationRunStatus.COMPLETED

    asyncio.run(verify())


@pytest.mark.parametrize(
    "terminal", [ModuleWorkflowRunStatus.CANCELLED, ModuleWorkflowRunStatus.TIMED_OUT]
)
def test_late_callbacks_preserve_terminal_state(harness, terminal):
    async def verify():
        service = harness.restart()
        await service.start_paper_selection(RUN_ID)
        await service.resume_paper_selection(RUN_ID, SELECTION)
        event = harness.complete_code(101, attempt=1)
        if terminal is ModuleWorkflowRunStatus.CANCELLED:
            await service.cancel(RUN_ID)
        else:
            run = harness.lifecycles[RUN_ID]
            harness.lifecycles[RUN_ID] = run.model_copy(
                update={
                    "deadline_at": datetime.now(timezone.utc) - timedelta(seconds=1),
                }
            )
        stopped = await service.get_lifecycle(RUN_ID)
        snapshot = await harness.store.load(RUN_ID)

        restarted = harness.restart()
        await restarted.resume_code_workflow(
            RUN_ID, event.code_run_id, trace_id=event.trace_id
        )
        await restarted.resume_literature_workflow(
            RUN_ID, job_message_id="literature-job-7"
        )
        await restarted.resume_paper_selection(RUN_ID, SELECTION)
        assert stopped.status is terminal
        assert await restarted.get_lifecycle(RUN_ID) == stopped
        assert await harness.store.load(RUN_ID) == snapshot
        harness.code_service.get_run.assert_not_awaited()
        assert not harness.validation_runs

        if terminal is ModuleWorkflowRunStatus.TIMED_OUT:
            assert (
                await restarted.resume_timed_out(RUN_ID)
            ).status is ModuleWorkflowRunStatus.WAITING_FOR_CODE
            state = await restarted.resume_code_workflow(
                RUN_ID, event.code_run_id, trace_id=event.trace_id
            )
            assert state["status"] == "completed"

    asyncio.run(verify())


def test_stale_code_attempt_callback_is_ignored_while_newer_attempt_waits(harness):
    async def verify():
        service = harness.restart()
        await service.start_paper_selection(RUN_ID)
        await service.resume_paper_selection(RUN_ID, SELECTION)
        old = harness.complete_code(101, attempt=1)
        async with harness.store.lock(RUN_ID) as writer:
            # Seed the supervisor's decision to run attempt two.
            waiting = await writer.load()
            state = {**waiting.state, "status": "preparing_code", "next_step": "code"}
            retry = WorkflowSnapshot(state, WorkflowNode.CODE)
            await writer.save(retry)
            await service.engine.drive(writer, retry)
        current = harness.complete_code(102, attempt=2)
        snapshot = await harness.store.load(RUN_ID)
        assert snapshot.state["attempts"]["code"] == 2

        restarted = harness.restart()
        returned = await restarted.resume_code_workflow(
            RUN_ID, old.code_run_id, trace_id=old.trace_id
        )
        assert returned["status"] == "waiting_for_code"
        assert await harness.store.load(RUN_ID) == snapshot
        assert not harness.validation_runs
        completed = await restarted.resume_code_workflow(
            RUN_ID, current.code_run_id, trace_id=current.trace_id
        )
        assert completed["status"] == "completed"
        assert completed["code_run_id"] == current.code_run_id

    asyncio.run(verify())


def test_stale_literature_job_callback_leaves_current_wait_intact(harness):
    async def verify():
        service = harness.restart()
        await service.start_literature_workflow(RUN_ID)
        snapshot = await harness.store.load(RUN_ID)
        check_completion = AsyncMock()
        await service.resume_literature_workflow(
            RUN_ID,
            job_message_id="old-job",
            require_completed=check_completion,
        )
        check_completion.assert_not_awaited()
        assert await harness.store.load(RUN_ID) == snapshot

        await service.resume_literature_workflow(
            RUN_ID,
            job_message_id="literature-job-7",
            require_completed=check_completion,
        )
        check_completion.assert_awaited_once()
        assert (await harness.store.load(RUN_ID)).node is WorkflowNode.PAPER_SELECTION

    asyncio.run(verify())


def test_cancellation_during_callback_read_preserves_the_wait_snapshot(harness):
    async def verify():
        service = harness.restart()
        await service.start_paper_selection(RUN_ID)
        await service.resume_paper_selection(RUN_ID, SELECTION)
        event = harness.complete_code(101, attempt=1)
        snapshot = await harness.store.load(RUN_ID)
        loading = asyncio.Event()
        release = asyncio.Event()
        lookup = harness.code_service.get_run.side_effect

        async def delayed_lookup(code_run_id):
            loading.set()
            await release.wait()
            return lookup(code_run_id)

        harness.code_service.get_run.side_effect = delayed_lookup
        callback = asyncio.create_task(
            service.resume_code_workflow(
                RUN_ID, event.code_run_id, trace_id=event.trace_id
            )
        )
        await loading.wait()
        await harness.restart().cancel(RUN_ID)
        release.set()
        assert (await callback)["status"] == "cancelled"
        assert await harness.store.load(RUN_ID) == snapshot
        assert not harness.validation_runs

    asyncio.run(verify())
