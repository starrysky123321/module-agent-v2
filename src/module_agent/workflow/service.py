from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from uuid import UUID, uuid4

from module_agent.code.domain.artifact import CodeArtifact
from module_agent.code.domain.jobs import ComputeTarget
from module_agent.shared.context import observability_context
from module_agent.shared.exceptions import (
    WorkflowAlreadyProgressedError,
    WorkflowControlError,
    WorkflowNotWaitingForLiteratureError,
    WorkflowNotWaitingForSelectionError,
    WorkflowResultNotReadyError,
)
from module_agent.shared.logging import logger
from module_agent.validation.domain.report import ValidationReport
from module_agent.validation.domain.request import (
    SandboxValidationOptions,
    ValidationPolicy,
)
from module_agent.workflow.domain import (
    CodeCompletionSignal,
    LiteratureCompletionSignal,
    LiteratureWaitInterrupt,
    ModuleGraphState,
    PaperSelectionInterrupt,
    PaperSelectionRequest,
    SupervisorStep,
    WorkflowStatus,
)
from module_agent.workflow.graph import ModuleBuildWorkflow
from module_agent.workflow.lifecycle import ModuleWorkflowRun, ModuleWorkflowRunStatus
from module_agent.workflow.lifecycle_service import ModuleWorkflowLifecycleService
from module_agent.workflow.result import ModuleBuildResult
from module_agent.workflow.state import (
    apply_timeout_failure,
    build_initial_state,
    failure_message,
    lifecycle_status_for_graph,
    resumable_wait_status,
    validate_run_id,
)
from module_agent.workflow.state_store import (
    WAIT_NODES,
    WorkflowNode,
    WorkflowSnapshot,
    WorkflowStateWriter,
)


class ModuleWorkflowService:
    def __init__(
        self,
        engine: ModuleBuildWorkflow,
        lifecycle_service: ModuleWorkflowLifecycleService | None = None,
    ) -> None:
        self.engine = engine
        self.state_store = engine.state_store
        self.lifecycle_service = lifecycle_service or engine.lifecycle_service

    async def start_paper_selection(
        self,
        run_id: int,
        code_requirements: str | None = None,
        *,
        validation_policy: ValidationPolicy | None = None,
        sandbox_options: SandboxValidationOptions | None = None,
        validation_requirements: str | None = None,
        workflow_timeout_seconds: int | None = None,
        compute_target: ComputeTarget = ComputeTarget.CPU,
    ) -> PaperSelectionInterrupt:
        await self._start(
            run_id,
            code_requirements,
            validation_policy,
            sandbox_options,
            validation_requirements,
            workflow_timeout_seconds,
            compute_target,
            wait=WorkflowNode.PAPER_SELECTION,
            status=WorkflowStatus.WAITING_FOR_PAPER_SELECTION,
            step=SupervisorStep.PAPER_SELECTION,
        )
        return PaperSelectionInterrupt(literature_run_id=run_id)

    async def start_literature_workflow(
        self,
        run_id: int,
        code_requirements: str | None = None,
        *,
        validation_policy: ValidationPolicy | None = None,
        sandbox_options: SandboxValidationOptions | None = None,
        validation_requirements: str | None = None,
        workflow_timeout_seconds: int | None = None,
        compute_target: ComputeTarget = ComputeTarget.CPU,
    ) -> LiteratureWaitInterrupt:
        await self._start(
            run_id,
            code_requirements,
            validation_policy,
            sandbox_options,
            validation_requirements,
            workflow_timeout_seconds,
            compute_target,
            wait=WorkflowNode.LITERATURE_WAIT,
            status=WorkflowStatus.SEARCHING_LITERATURE,
            step=SupervisorStep.LITERATURE,
        )
        return LiteratureWaitInterrupt(literature_run_id=run_id)

    async def _start(
        self,
        run_id: int,
        code_requirements: str | None,
        validation_policy: ValidationPolicy | None,
        sandbox_options: SandboxValidationOptions | None,
        validation_requirements: str | None,
        timeout_seconds: int | None,
        compute_target: ComputeTarget,
        *,
        wait: WorkflowNode,
        status: WorkflowStatus,
        step: SupervisorStep,
    ) -> None:
        validate_run_id(run_id)
        async with self.state_store.lock(run_id) as writer:
            snapshot = await writer.load()
            if snapshot is None:
                trace_id = await self._start_lifecycle(run_id, timeout_seconds)
                snapshot = WorkflowSnapshot(
                    build_initial_state(
                        run_id=run_id,
                        trace_id=trace_id,
                        code_requirements=code_requirements,
                        validation_policy=validation_policy,
                        sandbox_options=sandbox_options,
                        validation_requirements=validation_requirements,
                        compute_target=compute_target,
                        status=status,
                        next_step=step,
                    )
                )
                await writer.save(snapshot)
            elif snapshot.node is WorkflowNode.FINISH or (
                snapshot.state.get("status") != status.value
                and not (
                    step is SupervisorStep.LITERATURE
                    and (snapshot.state.get("failure") or {}).get("step") == step.value
                )
            ):
                raise WorkflowAlreadyProgressedError(run_id)

            with self._context(run_id, snapshot):
                if await self._terminal_state(run_id, snapshot) is None:
                    snapshot = await self.engine.drive(writer, snapshot)
                    await self._sync_lifecycle(run_id, snapshot)
                if snapshot.node is not wait:
                    raise RuntimeError(f"Workflow did not pause at {wait.value}")

    async def resume_paper_selection(
        self,
        run_id: int,
        request: PaperSelectionRequest,
    ) -> ModuleGraphState:
        validate_run_id(run_id)
        async with self.state_store.lock(run_id) as writer:
            snapshot = await writer.load()
            if snapshot is None:
                raise WorkflowNotWaitingForSelectionError(run_id)
            with self._context(run_id, snapshot):
                terminal = await self._terminal_state(run_id, snapshot)
                if terminal is not None:
                    return terminal
                if snapshot.node is WorkflowNode.PAPER_SELECTION:
                    # Restart the execution clock before any downstream node runs.
                    if self.lifecycle_service is not None:
                        await self.lifecycle_service.set_status(
                            run_id,
                            ModuleWorkflowRunStatus.RUNNING,
                        )
                        terminal = await self._terminal_state(run_id, snapshot)
                        if terminal is not None:
                            return terminal
                    snapshot = await self.engine.accept(writer, snapshot, request)
                elif snapshot.state.get("selected_paper_ids"):
                    snapshot = await self.engine.drive(writer, snapshot)
                else:
                    raise WorkflowNotWaitingForSelectionError(run_id)
                return await self._finish_resume(run_id, snapshot)

    async def resume_literature_workflow(
        self,
        run_id: int,
        *,
        job_message_id: str | None = None,
        require_completed: Callable[[], Awaitable[None]] | None = None,
    ) -> PaperSelectionInterrupt:
        validate_run_id(run_id)
        paused = PaperSelectionInterrupt(literature_run_id=run_id)
        async with self.state_store.lock(run_id) as writer:
            snapshot = await writer.load()
            if snapshot is None:
                if require_completed is not None:
                    await require_completed()
                raise WorkflowNotWaitingForLiteratureError(run_id)
            with self._context(run_id, snapshot):
                if await self._terminal_state(run_id, snapshot) is not None:
                    return paused
                if (
                    snapshot.node
                    in {WorkflowNode.SUPERVISOR, WorkflowNode.LITERATURE_DISPATCH}
                    and snapshot.state.get("next_step")
                    == SupervisorStep.LITERATURE.value
                ):
                    snapshot = await self.engine.drive(writer, snapshot)
                    await self._sync_lifecycle(run_id, snapshot)
                if snapshot.node is WorkflowNode.LITERATURE_WAIT:
                    if (
                        job_message_id is not None
                        and job_message_id
                        != snapshot.state.get("literature_message_id")
                    ):
                        return paused
                    if require_completed is not None:
                        await require_completed()
                    snapshot = await self.engine.accept(
                        writer,
                        snapshot,
                        LiteratureCompletionSignal(
                            literature_run_id=run_id,
                            job_message_id=job_message_id,
                        ),
                    )
                elif (
                    snapshot.state.get("status")
                    == WorkflowStatus.WAITING_FOR_PAPER_SELECTION.value
                ):
                    snapshot = await self.engine.drive(writer, snapshot)
                await self._sync_lifecycle(run_id, snapshot)
                return paused

    async def fail_literature_workflow(
        self,
        run_id: int,
        *,
        job_message_id: str | None = None,
        error: str = "Literature job exceeded retry limit",
        failure_category: str | None = None,
    ) -> ModuleGraphState:
        """Propagate permanent literature dead-letter exhaustion into the workflow."""
        validate_run_id(run_id)
        async with self.state_store.lock(run_id) as writer:
            snapshot = await writer.load()
            if snapshot is None:
                return {}
            with self._context(run_id, snapshot):
                terminal = await self._terminal_state(run_id, snapshot)
                if terminal is not None:
                    return terminal
                if (
                    snapshot.node
                    in {WorkflowNode.SUPERVISOR, WorkflowNode.LITERATURE_DISPATCH}
                    and snapshot.state.get("next_step")
                    == SupervisorStep.LITERATURE.value
                ):
                    snapshot = await self.engine.drive(writer, snapshot)
                    await self._sync_lifecycle(run_id, snapshot)
                if snapshot.node is WorkflowNode.LITERATURE_WAIT:
                    if (
                        job_message_id is not None
                        and job_message_id
                        != snapshot.state.get("literature_message_id")
                    ):
                        return snapshot.state
                    snapshot = await self.engine.accept(
                        writer,
                        snapshot,
                        LiteratureCompletionSignal(
                            literature_run_id=run_id,
                            job_message_id=job_message_id,
                            failed=True,
                            error=error,
                            failure_category=failure_category,
                        ),
                    )
                return await self._finish_resume(run_id, snapshot)

    async def resume_code_workflow(
        self,
        run_id: int,
        code_run_id: int,
        *,
        trace_id: UUID | None = None,
    ) -> ModuleGraphState:
        validate_run_id(run_id)
        if type(code_run_id) is not int or code_run_id <= 0:
            raise ValueError("code_run_id must be a positive integer")
        async with self.state_store.lock(run_id) as writer:
            snapshot = await writer.load()
            if snapshot is None:
                if trace_id is not None:
                    return {}  # A delayed worker delivery can outlive the task.
                raise WorkflowControlError(
                    run_id, "workflow is not waiting for code completion"
                )
            with self._context(run_id, snapshot):
                terminal = await self._terminal_state(run_id, snapshot)
                if terminal is not None:
                    return terminal
                if trace_id is not None and str(trace_id) != snapshot.state.get(
                    "trace_id"
                ):
                    return snapshot.state
                signal = CodeCompletionSignal(
                    literature_run_id=run_id, code_run_id=code_run_id
                )
                snapshot = await self._accept_code(writer, snapshot, signal)
                return await self._finish_resume(run_id, snapshot)

    async def _accept_code(
        self,
        writer: WorkflowStateWriter,
        snapshot: WorkflowSnapshot,
        signal: CodeCompletionSignal,
    ) -> WorkflowSnapshot:
        if snapshot.accepted_code_run_id == signal.code_run_id:
            return await self.engine.drive(writer, snapshot)

        state = snapshot.state
        if snapshot.node is WorkflowNode.CODE or (
            snapshot.node is WorkflowNode.SUPERVISOR
            and state.get("status") == WorkflowStatus.WAITING_FOR_CODE.value
        ):
            # A worker can finish after publication but before the wait is saved.
            attempt = state.get("attempts", {}).get(SupervisorStep.CODE.value, 0)
            if snapshot.node is WorkflowNode.CODE:
                attempt += 1
            code_run = await self.engine.get_code_completion(signal)
            if code_run.attempt == attempt and str(code_run.trace_id) == state.get(
                "trace_id"
            ):
                snapshot = await self.engine.drive(writer, snapshot)
        if snapshot.node is WorkflowNode.CODE_WAIT:
            return await self.engine.accept(writer, snapshot, signal)
        return snapshot

    async def _finish_resume(
        self,
        run_id: int,
        snapshot: WorkflowSnapshot,
    ) -> ModuleGraphState:
        if snapshot.node is not WorkflowNode.FINISH:
            await self._sync_lifecycle(run_id, snapshot)
        return await self._terminal_state(run_id, snapshot) or snapshot.state

    async def _terminal_state(
        self,
        run_id: int,
        snapshot: WorkflowSnapshot,
    ) -> ModuleGraphState | None:
        if snapshot.node is WorkflowNode.FINISH:
            # Recover the lifecycle projection if the process exited after the final save.
            await self._sync_lifecycle(run_id, snapshot)
        if self.lifecycle_service is not None:
            await self.lifecycle_service.check_control(run_id)
            lifecycle = await self.lifecycle_service.get(run_id)
            if lifecycle.status is ModuleWorkflowRunStatus.CANCELLED:
                return {
                    **snapshot.state,
                    "status": WorkflowStatus.CANCELLED.value,
                    "next_step": SupervisorStep.FINISH.value,
                    "failure": None,
                }
            if lifecycle.status is ModuleWorkflowRunStatus.TIMED_OUT:
                state = snapshot.state.copy()
                apply_timeout_failure(state)
                return state
            if lifecycle.status in {
                ModuleWorkflowRunStatus.COMPLETED,
                ModuleWorkflowRunStatus.FAILED,
            }:
                return snapshot.state
        if snapshot.node is WorkflowNode.FINISH:
            return snapshot.state
        return None

    async def _read_state(self, run_id: int) -> ModuleGraphState:
        snapshot = await self.state_store.load(run_id)
        return snapshot.state if snapshot is not None else {}

    async def get_code_artifacts(self, run_id: int) -> list[CodeArtifact]:
        validate_run_id(run_id)
        state = await self._read_state(run_id)
        return [
            CodeArtifact.model_validate(artifact)
            for artifact in state.get("code_artifacts", [])
        ]

    async def get_validation_reports(self, run_id: int) -> list[ValidationReport]:
        validate_run_id(run_id)
        state = await self._read_state(run_id)
        return [
            ValidationReport.model_validate(report)
            for report in state.get("validation_reports", [])
        ]

    async def get_resource_policy(self, run_id: int) -> ValidationPolicy | None:
        validate_run_id(run_id)
        if self.lifecycle_service is not None:
            await self.lifecycle_service.get(run_id)
        raw = (await self._read_state(run_id)).get("validation_policy")
        return ValidationPolicy.model_validate(raw) if raw is not None else None

    async def get_result(self, run_id: int) -> ModuleBuildResult:
        validate_run_id(run_id)
        snapshot = await self.state_store.load(run_id)
        state = snapshot.state if snapshot is not None else {}
        if snapshot is None:
            if self.lifecycle_service is not None:
                await self.lifecycle_service.get(run_id)
            raise WorkflowResultNotReadyError(run_id, None)
        terminal = await self._terminal_state(run_id, snapshot)
        if terminal is None:
            raise WorkflowResultNotReadyError(run_id, state.get("status"))
        reports = [
            ValidationReport.model_validate(report)
            for report in terminal.get("validation_reports", [])
        ]
        return ModuleBuildResult.model_validate(
            {
                **terminal,
                "validation_reports": reports,
                "warnings": list(
                    dict.fromkeys(
                        warning for report in reports for warning in report.warnings
                    )
                ),
            }
        )

    async def cancel(self, run_id: int) -> ModuleWorkflowRun:
        validate_run_id(run_id)
        if self.lifecycle_service is None:
            raise RuntimeError("Workflow lifecycle service is not configured")
        await self._sync_finished(run_id)
        run = await self.lifecycle_service.cancel(run_id)
        with observability_context(trace_id=run.trace_id, workflow_id=run_id):
            logger.info("workflow cancelled")
        return run

    async def get_lifecycle(self, run_id: int) -> ModuleWorkflowRun:
        validate_run_id(run_id)
        if self.lifecycle_service is None:
            raise RuntimeError("Workflow lifecycle service is not configured")
        await self._sync_finished(run_id)
        await self.lifecycle_service.check_control(run_id)
        return await self.lifecycle_service.get(run_id)

    async def _sync_finished(self, run_id: int) -> None:
        snapshot = await self.state_store.load(run_id)
        if snapshot is not None and snapshot.node is WorkflowNode.FINISH:
            await self._sync_lifecycle(run_id, snapshot)

    async def resume_timed_out(
        self,
        run_id: int,
        *,
        timeout_seconds: int | None = None,
    ) -> ModuleWorkflowRun:
        validate_run_id(run_id)
        if self.lifecycle_service is None:
            raise RuntimeError("Workflow lifecycle service is not configured")
        async with self.state_store.lock(run_id) as writer:
            lifecycle = await self.lifecycle_service.get(run_id)
            if lifecycle.status is not ModuleWorkflowRunStatus.TIMED_OUT:
                raise WorkflowControlError(
                    run_id, "only a timed-out workflow can be resumed"
                )
            snapshot = await writer.load()
            target = (
                resumable_wait_status(snapshot.state.get("status"))
                if snapshot is not None and snapshot.node in WAIT_NODES
                else None
            )
            if target is None:
                raise WorkflowControlError(
                    run_id,
                    "timed-out workflow is not paused at a resumable wait point",
                )
            resumed = await self.lifecycle_service.resume_timed_out(
                run_id,
                status=target,
                timeout_seconds=timeout_seconds,
            )
            with observability_context(trace_id=resumed.trace_id, workflow_id=run_id):
                logger.info(
                    "timed-out workflow resumed | wait_status={} deadline={}",
                    target.value,
                    resumed.deadline_at.isoformat(),
                )
            return resumed

    async def _start_lifecycle(self, run_id: int, timeout_seconds: int | None) -> UUID:
        if self.lifecycle_service is None:
            return uuid4()
        run = await self.lifecycle_service.start(
            run_id, timeout_seconds=timeout_seconds
        )
        return run.trace_id

    @staticmethod
    def _context(
        run_id: int, snapshot: WorkflowSnapshot
    ) -> AbstractContextManager[None]:
        trace_id = snapshot.state.get("trace_id")
        return observability_context(
            trace_id=UUID(trace_id) if trace_id else None,
            workflow_id=run_id,
        )

    async def _sync_lifecycle(self, run_id: int, snapshot: WorkflowSnapshot) -> None:
        if self.lifecycle_service is None:
            return
        status = snapshot.state.get("status")
        if snapshot.node in WAIT_NODES:
            target = resumable_wait_status(status)
        elif snapshot.node is WorkflowNode.FINISH:
            target = lifecycle_status_for_graph(status)
        else:
            return
        if target is not None:
            await self.lifecycle_service.set_status(
                run_id,
                target,
                error=failure_message(snapshot.state),
            )
