from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from uuid import UUID, uuid4

from module_agent.code.domain.artifact import CodeArtifact
from module_agent.code.domain.jobs import ComputeTarget
from module_agent.code.domain.request import CodePaperInput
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
    ValidationMode,
    ValidationPolicy,
    ValidationRequest,
)
from module_agent.workflow.domain import (
    CodeCompletionSignal,
    LiteratureCompletionSignal,
    LiteratureWaitInterrupt,
    ModuleGraphState,
    PaperSelectionInterrupt,
    PaperSelectionRequest,
    SupervisorStep,
    WorkflowOnDemandValidationRequest,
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

    async def reselect_papers(
        self,
        run_id: int,
        request: PaperSelectionRequest,
    ) -> ModuleGraphState:
        """Replace paper selection on a finished workflow and re-run from CODE."""
        validate_run_id(run_id)
        async with self.state_store.lock(run_id) as writer:
            snapshot = await writer.load()
            if snapshot is None or snapshot.node is not WorkflowNode.FINISH:
                raise WorkflowControlError(
                    run_id,
                    "paper reselection requires a finished workflow",
                )
            current_status = snapshot.state.get("status")
            if current_status not in {
                WorkflowStatus.COMPLETED.value,
                WorkflowStatus.FAILED.value,
            }:
                raise WorkflowControlError(
                    run_id,
                    f"cannot reselect papers in {current_status} state",
                )

            with self._context(run_id, snapshot):
                if self.lifecycle_service is not None:
                    await self.lifecycle_service.reopen_for_reselection(run_id)

                workspace = getattr(self.engine.code_agent, "workspace", None)
                cleanup_run = getattr(workspace, "cleanup_run", None)
                if callable(cleanup_run):
                    cleanup_run(run_id)

                updated_state = snapshot.state.copy()
                attempts = dict(updated_state.get("attempts") or {})
                if self.engine.code_run_service is not None:
                    previous_code_runs = await self.engine.code_run_service.list_runs(
                        run_id
                    )
                    max_saved = max(
                        (run.attempt for run in previous_code_runs), default=0
                    )
                    attempts[SupervisorStep.CODE.value] = max(
                        int(attempts.get(SupervisorStep.CODE.value, 0)),
                        max_saved,
                    )
                updated_state["attempts"] = attempts

                for stale_key in (
                    "selected_papers",
                    "code_artifacts",
                    "validation_reports",
                    "failure",
                    "error",
                    "code_run_id",
                    "code_message_id",
                    "validation_run_id",
                    "supervisor_decision",
                ):
                    updated_state.pop(stale_key, None)

                updated_state["selected_paper_ids"] = list(request.selected_paper_ids)
                if request.code_requirements is not None:
                    updated_state["code_requirements"] = request.code_requirements
                updated_state["generate_reproduction_code"] = (
                    request.generate_reproduction_code
                )
                updated_state["status"] = WorkflowStatus.PREPARING_CODE.value
                updated_state["next_step"] = SupervisorStep.CODE.value

                reopened_snapshot = WorkflowSnapshot(
                    state=updated_state,
                    node=WorkflowNode.CODE,
                    accepted_code_run_id=None,
                )
                await writer.save(reopened_snapshot)
                driven = await self.engine.drive(writer, reopened_snapshot)
                return await self._finish_resume(run_id, driven)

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

    async def validate_completed_papers(
        self,
        run_id: int,
        request: WorkflowOnDemandValidationRequest,
    ) -> ModuleBuildResult:
        """Run on-demand static/sandbox validation (and optional repair) on a completed run."""
        validate_run_id(run_id)
        async with self.state_store.lock(run_id) as writer:
            snapshot = await writer.load()
            if (
                snapshot is None
                or snapshot.node is not WorkflowNode.FINISH
                or snapshot.state.get("status") != WorkflowStatus.COMPLETED.value
            ):
                raise WorkflowControlError(
                    run_id,
                    "on-demand validation requires a completed workflow",
                )

            with self._context(run_id, snapshot):
                state = snapshot.state
                selected_ids = list(state.get("selected_paper_ids") or [])
                selected_set = set(selected_ids)
                target_ids = (
                    list(request.paper_ids)
                    if request.paper_ids is not None
                    else selected_ids
                )
                if not target_ids or not set(target_ids).issubset(selected_set):
                    raise ValueError(
                        "Requested paper_ids must belong to the selected papers"
                    )

                existing_artifacts = [
                    CodeArtifact.model_validate(item)
                    for item in (state.get("code_artifacts") or [])
                ]
                existing_reports = [
                    ValidationReport.model_validate(item)
                    for item in (state.get("validation_reports") or [])
                ]
                artifacts_by_id = {a.paper_id: a for a in existing_artifacts}
                target_artifacts = [artifacts_by_id[pid] for pid in target_ids]

                validation_request = ValidationRequest(
                    literature_run_id=run_id,
                    artifacts=target_artifacts,
                    policy=request.validation_policy,
                    sandbox_options=request.sandbox_options,
                    user_requirements=request.validation_requirements,
                )

                validation_run_id: int | None = state.get("validation_run_id")
                validate_fn = self.engine.validation_agent.run
                run_service = self.engine.validation_run_service
                if run_service is not None:
                    raw_trace = state.get("trace_id")
                    trace_id = UUID(raw_trace) if raw_trace else uuid4()
                    previous_runs = await run_service.list_runs(run_id)
                    next_attempt = 1 + max(
                        (run.attempt for run in previous_runs), default=0
                    )

                    async def _validate_and_persist(
                        val_req: ValidationRequest,
                    ) -> list[ValidationReport]:
                        nonlocal next_attempt, validation_run_id
                        validation_run = await run_service.execute(
                            val_req,
                            attempt=next_attempt,
                            trace_id=trace_id,
                        )
                        next_attempt += 1
                        validation_run_id = validation_run.id
                        return validation_run.reports

                    validate_fn = _validate_and_persist

                new_reports = await validate_fn(validation_request)
                updated_target_artifacts = list(validation_request.artifacts)

                repair_loop = self.engine.repair_loop
                if (
                    repair_loop is not None
                    and validation_request.policy.mode is ValidationMode.SANDBOX
                    and validation_request.policy.max_repair_rounds > 0
                ):
                    papers_by_id = {
                        paper.paper_id: paper
                        for paper in (
                            CodePaperInput.model_validate(item)
                            for item in (state.get("selected_papers") or [])
                        )
                    }
                    updated_target_artifacts, new_reports = await repair_loop.run(
                        request=validation_request,
                        papers_by_id=papers_by_id,
                        initial_reports=new_reports,
                        code_requirements=state.get("code_requirements"),
                        validate_fn=validate_fn,
                    )

                merged_artifacts_by_id = {
                    a.paper_id: a for a in existing_artifacts
                }
                for artifact in updated_target_artifacts:
                    merged_artifacts_by_id[artifact.paper_id] = artifact
                merged_artifacts = [
                    merged_artifacts_by_id[pid] for pid in selected_ids
                ]

                merged_reports_by_id = {
                    r.paper_id: r for r in existing_reports
                }
                for report in new_reports:
                    merged_reports_by_id[report.paper_id] = report
                merged_reports = [
                    merged_reports_by_id[pid] for pid in selected_ids
                ]

                updated_state = state.copy()
                updated_state["code_artifacts"] = [
                    a.model_dump(mode="json") for a in merged_artifacts
                ]
                updated_state["validation_reports"] = [
                    r.model_dump(mode="json") for r in merged_reports
                ]
                updated_state["validation_policy"] = (
                    request.validation_policy.model_dump(mode="json")
                )
                updated_state["sandbox_options"] = (
                    request.sandbox_options.model_dump(mode="json")
                    if request.sandbox_options is not None
                    else None
                )
                updated_state["validation_requirements"] = (
                    request.validation_requirements
                )
                if validation_run_id is not None:
                    updated_state["validation_run_id"] = validation_run_id

                result = ModuleBuildResult.model_validate(
                    {
                        **updated_state,
                        "validation_reports": merged_reports,
                        "warnings": list(
                            dict.fromkeys(
                                warning
                                for report in merged_reports
                                for warning in report.warnings
                            )
                        ),
                    }
                )
                await writer.save(replace(snapshot, state=updated_state))
                return result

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
