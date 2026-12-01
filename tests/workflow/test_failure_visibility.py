import asyncio
from contextlib import asynccontextmanager
from typing import cast
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactOrigin,
    CodeArtifactStatus,
)
from module_agent.code.domain.request import CodePaperInput
from module_agent.literature.domain.events import LiteratureCompletedEvent
from module_agent.literature.domain.jobs import LiteratureJob
from module_agent.literature.workers.completion import LiteratureCompletionWorker
from module_agent.literature.workers.dead_letter import LiteratureDeadWorker
from module_agent.supervision.domain import (
    WorkflowFailure,
    WorkflowFailureCategory,
)
from module_agent.validation.domain.report import (
    ValidationCheck,
    ValidationCheckKind,
    ValidationCheckStatus,
    ValidationReport,
    ValidationStatus,
)
from module_agent.validation.domain.request import (
    SandboxValidationOptions,
    ValidationMode,
    ValidationPolicy,
)
from module_agent.workflow.coordinator import ModuleWorkflowCoordinator
from module_agent.workflow.domain import (
    ModuleWorkflowStartRequest,
    PaperSelectionRequest,
    SupervisorStep,
    WorkflowStatus,
)
from module_agent.workflow.graph import ModuleBuildWorkflow
from module_agent.workflow.result import ModuleBuildResult, WorkflowDeliveryOutcome
from module_agent.workflow.service import ModuleWorkflowService
from module_agent.workflow.state_store import InMemoryWorkflowStateStore


def _make_paper(paper_id: int = 1) -> CodePaperInput:
    return CodePaperInput(
        paper_id=paper_id,
        source="openalex",
        source_id=f"W{paper_id}",
        title=f"Paper {paper_id}",
    )


def _make_artifact(paper_id: int = 1) -> CodeArtifact:
    return CodeArtifact(
        paper_id=paper_id,
        status=CodeArtifactStatus.REPOSITORY_READY,
        origin=CodeArtifactOrigin.OFFICIAL,
        repository_url="https://github.com/org/repo",
        commit_sha="a" * 40,
        local_path=f"/tmp/workspace/paper-{paper_id}",
        confidence=0.95,
    )


def _make_report(paper_id: int, status: ValidationStatus) -> ValidationReport:
    check_status = {
        ValidationStatus.PASSED: ValidationCheckStatus.PASSED,
        ValidationStatus.PARTIAL: ValidationCheckStatus.SKIPPED,
        ValidationStatus.FAILED: ValidationCheckStatus.FAILED,
    }[status]
    return ValidationReport(
        literature_run_id=10,
        paper_id=paper_id,
        artifact_origin=CodeArtifactOrigin.OFFICIAL,
        artifact_status=CodeArtifactStatus.REPOSITORY_READY,
        status=status,
        mode=ValidationMode.STATIC,
        checks=[
            ValidationCheck(
                kind=ValidationCheckKind.WORKSPACE,
                status=check_status,
                summary="test check",
            )
        ],
    )


def _make_workflow_service() -> tuple[ModuleWorkflowService, AsyncMock]:
    dispatcher = AsyncMock()
    dispatcher.dispatch = AsyncMock(return_value="lit-msg-1")
    engine = ModuleBuildWorkflow(
        literature_dispatcher=dispatcher,
        code_agent=AsyncMock(),
        validation_agent=AsyncMock(),
        code_input_loader=AsyncMock(),
        state_store=InMemoryWorkflowStateStore(),
    )
    return ModuleWorkflowService(engine), dispatcher


def test_dead_letter_worker_notifies_workflow_on_exhaustion() -> None:
    async def run() -> None:
        run_service = AsyncMock()
        run_service.fail_exhausted_run = AsyncMock()
        publisher = AsyncMock()
        publisher.publish = AsyncMock(return_value="comp-msg-1")

        @asynccontextmanager
        async def fake_session():
            session = AsyncMock()

            @asynccontextmanager
            async def fake_begin():
                yield

            session.begin = fake_begin
            yield session

        worker = LiteratureDeadWorker(
            consumer=AsyncMock(),
            session_factory=cast(async_sessionmaker[AsyncSession], fake_session),
            run_service_factory=lambda _session: run_service,
            completion_publisher=publisher,
        )

        job = LiteratureJob(run_id=42, resume_workflow=True, message_id="lit-msg-1")
        await worker._handle(job)

        run_service.fail_exhausted_run.assert_awaited_once_with(
            42, "Literature job exceeded retry limit"
        )
        publisher.publish.assert_awaited_once_with(
            42,
            job_message_id="lit-msg-1",
            failed=True,
            error="Literature job exceeded retry limit",
            failure_category=WorkflowFailureCategory.TRANSIENT_EXTERNAL.value,
        )

    asyncio.run(run())


def test_literature_exhaustion_event_fails_waiting_workflow_and_ignores_stale_message() -> None:
    async def run() -> None:
        service, _ = _make_workflow_service()
        coordinator = ModuleWorkflowCoordinator(
            workflow_service=service,
            run_service=AsyncMock(),
            selection_service=AsyncMock(),
        )
        completion_worker = LiteratureCompletionWorker(
            consumer=AsyncMock(),
            coordinator=coordinator,
        )

        await service.start_literature_workflow(42)

        # Stale message ID should be ignored and keep workflow waiting.
        await completion_worker._handle(
            LiteratureCompletedEvent(
                run_id=42,
                job_message_id="stale-msg",
                failed=True,
                error="stale failure",
                failure_category=WorkflowFailureCategory.TRANSIENT_EXTERNAL.value,
            )
        )
        snapshot = await service.state_store.load(42)
        assert snapshot is not None
        assert snapshot.state.get("status") == WorkflowStatus.SEARCHING_LITERATURE.value

        # Matching message ID should transition workflow cleanly to terminal FAILED.
        await completion_worker._handle(
            LiteratureCompletedEvent(
                run_id=42,
                job_message_id="lit-msg-1",
                failed=True,
                error="Literature job exceeded retry limit",
                failure_category=WorkflowFailureCategory.TRANSIENT_EXTERNAL.value,
            )
        )
        result = await service.get_result(42)
        assert result.status is WorkflowStatus.FAILED
        assert result.delivery_outcome is WorkflowDeliveryOutcome.FAILED
        assert result.failure is not None
        assert result.failure.step is SupervisorStep.LITERATURE
        assert result.failure.retryable is False
        assert result.failure.attempt == 1
        assert result.failure.category is WorkflowFailureCategory.TRANSIENT_EXTERNAL

    asyncio.run(run())


@pytest.mark.parametrize(
    ("report_statuses", "expected_outcome"),
    [
        ([ValidationStatus.PASSED], WorkflowDeliveryOutcome.PASSED),
        (
            [ValidationStatus.PASSED, ValidationStatus.FAILED],
            WorkflowDeliveryOutcome.PARTIAL,
        ),
        ([ValidationStatus.PARTIAL], WorkflowDeliveryOutcome.PARTIAL),
        (
            [ValidationStatus.FAILED, ValidationStatus.FAILED],
            WorkflowDeliveryOutcome.ALL_FAILED,
        ),
    ],
)
def test_module_build_result_computes_delivery_outcome(
    report_statuses: list[ValidationStatus],
    expected_outcome: WorkflowDeliveryOutcome,
) -> None:
    paper_ids = list(range(1, len(report_statuses) + 1))
    result = ModuleBuildResult(
        literature_run_id=10,
        status=WorkflowStatus.COMPLETED,
        selected_paper_ids=paper_ids,
        selected_papers=[_make_paper(pid) for pid in paper_ids],
        code_artifacts=[_make_artifact(pid) for pid in paper_ids],
        validation_reports=[
            _make_report(pid, st)
            for pid, st in zip(paper_ids, report_statuses, strict=True)
        ],
    )
    assert result.delivery_outcome is expected_outcome


def test_module_build_result_failed_and_cancelled_delivery_outcomes() -> None:
    failed = ModuleBuildResult(
        literature_run_id=10,
        status=WorkflowStatus.FAILED,
        attempts={SupervisorStep.LITERATURE: 1},
        failure=WorkflowFailure(
            step=SupervisorStep.LITERATURE,
            category=WorkflowFailureCategory.TRANSIENT_EXTERNAL,
            message="exhausted",
            retryable=False,
            attempt=1,
        ),
    )
    assert failed.delivery_outcome is WorkflowDeliveryOutcome.FAILED

    cancelled = ModuleBuildResult(
        literature_run_id=10,
        status=WorkflowStatus.CANCELLED,
    )
    assert cancelled.delivery_outcome is WorkflowDeliveryOutcome.CANCELLED


def test_entry_validation_rejects_oversized_selection_and_invalid_sandbox_combo() -> None:
    with pytest.raises(ValidationError, match="cannot exceed 20"):
        PaperSelectionRequest(selected_paper_ids=list(range(1, 22)))

    with pytest.raises(
        ValidationError, match="Dependency installation requires sandbox network access"
    ):
        ModuleWorkflowStartRequest(
            validation_policy=ValidationPolicy(
                mode=ValidationMode.SANDBOX,
                allow_network=False,
            ),
            sandbox_options=SandboxValidationOptions(install_dependencies=True),
        )
