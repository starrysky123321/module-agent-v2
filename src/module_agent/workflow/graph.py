from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial
from time import perf_counter

from module_agent.code.application.agent import CodeAgent
from module_agent.code.application.run import CodeRunService
from module_agent.code.domain.jobs import CodeJobQueue, ComputeTarget
from module_agent.code.domain.run import CodeRun, CodeRunStatus
from module_agent.literature.application.dispatch import (
    LiteratureRunDispatcher,
)
from module_agent.supervision.application.agent import SupervisorAgent
from module_agent.validation.application.agent import ValidationAgent
from module_agent.validation.application.run import ValidationRunService
from module_agent.validation.domain.report import ValidationReport
from module_agent.validation.domain.request import (
    SandboxValidationOptions,
    ValidationMode,
    ValidationPolicy,
    ValidationRequest,
)
from module_agent.code.domain.request import CodeAgentRequest, CodePaperInput
from module_agent.workflow.repair import (
    ValidationRepairLoop,
    build_validation_repair_loop,
)


from module_agent.workflow.domain import (
    LiteratureCompletionSignal,
    CodeCompletionSignal,
    ModuleGraphState,
    PaperSelectionRequest,
    SupervisorStep,
    WorkflowStatus,
)

from module_agent.code.domain.artifact import CodeArtifact
from module_agent.workflow.code_input import SelectedPaperCodeInputLoader
from module_agent.supervision.domain import (
    SupervisorAction,
    SupervisorDecision,
    WorkflowFailure,
    WorkflowFailureCategory,
)
from module_agent.supervision.application.failure_classifier import (
    WorkflowFailureClassifier,
)
from uuid import UUID
from module_agent.workflow.lifecycle import WorkflowControlStatus
from module_agent.workflow.lifecycle_service import (
    ModuleWorkflowLifecycleService,
)
from module_agent.workflow.observation import (
    WorkflowNodeExecution,
    WorkflowNodeExecutionRecorder,
    WorkflowNodeExecutionStatus,
    summarize_workflow_state,
    workflow_node_attempt,
)
from module_agent.shared.logging import logger


from module_agent.workflow.state import validate_run_id
from module_agent.workflow.state_store import (
    WAIT_NODES,
    WorkflowNode,
    WorkflowSnapshot,
    WorkflowStateStore,
    WorkflowStateWriter,
)


class ModuleBuildWorkflow:
    """Drive the Supervisor and agent nodes using a durable workflow cursor."""
    def __init__(
        self,
        literature_dispatcher: LiteratureRunDispatcher,
        code_agent: CodeAgent,
        validation_agent: ValidationAgent,
        code_input_loader: SelectedPaperCodeInputLoader,
        *,
        state_store: WorkflowStateStore,
        supervisor_agent: SupervisorAgent | None = None,
        failure_classifier: WorkflowFailureClassifier | None = None,
        code_run_service: CodeRunService | None = None,
        validation_run_service: ValidationRunService | None = None,
        lifecycle_service: ModuleWorkflowLifecycleService | None = None,
        node_execution_recorder: (
            WorkflowNodeExecutionRecorder | None
        ) = None,
        code_job_queue: CodeJobQueue | None = None,
        repair_loop: ValidationRepairLoop | None = None,
    ) -> None:
        """初始化当前对象。"""
        self.literature_dispatcher = literature_dispatcher
        self.code_agent = code_agent
        self.validation_agent = validation_agent
        self.supervisor_agent = supervisor_agent or SupervisorAgent()
        self.state_store = state_store
        self.code_input_loader = code_input_loader
        self.failure_classifier = (
            failure_classifier or WorkflowFailureClassifier()
        )
        self.code_run_service = code_run_service
        self.validation_run_service = validation_run_service
        self.lifecycle_service = lifecycle_service
        self.node_execution_recorder = node_execution_recorder
        self.code_job_queue = code_job_queue
        self.repair_loop = repair_loop or build_validation_repair_loop(
            code_agent=code_agent,
            validation_agent=validation_agent,
        )


    async def drive(
        self,
        writer: WorkflowStateWriter,
        snapshot: WorkflowSnapshot,
    ) -> WorkflowSnapshot:
        """Run each durable transition until the next external wait or finish."""
        nodes = {
            WorkflowNode.SUPERVISOR: self._supervisor_node,
            WorkflowNode.LITERATURE_DISPATCH: self._literature_dispatch_node,
            WorkflowNode.CODE: self._code_node,
            WorkflowNode.VALIDATION: self._validation_node,
        }
        for _ in range(100):
            node = snapshot.node
            if node in WAIT_NODES or node is WorkflowNode.FINISH:
                return snapshot
            state = snapshot.state
            output = await self._observe_node(node, state, partial(nodes[node], state))
            assert output is not None
            updated = state.copy()
            updated.update(output)
            next_node = (
                self._route_supervisor(updated)
                if node is WorkflowNode.SUPERVISOR
                else WorkflowNode.SUPERVISOR
            )
            snapshot = replace(snapshot, state=updated, node=next_node)
            await writer.save(snapshot)
            if next_node in WAIT_NODES:
                await self._record_node_execution(
                    name=next_node,
                    state=updated,
                    output=None,
                    status=WorkflowNodeExecutionStatus.INTERRUPTED,
                    duration_ms=0.0,
                )
        raise RuntimeError("Workflow exceeded its transition limit")

    async def accept(
        self,
        writer: WorkflowStateWriter,
        snapshot: WorkflowSnapshot,
        signal: LiteratureCompletionSignal | PaperSelectionRequest | CodeCompletionSignal,
    ) -> WorkflowSnapshot:
        """Apply the wait's input and commit its consumption before agent I/O."""
        node = snapshot.node
        state = snapshot.state

        async def transition() -> ModuleGraphState | None:
            if node is WorkflowNode.LITERATURE_WAIT and isinstance(signal, LiteratureCompletionSignal):
                output = self._literature_wait_node(state, signal)
            elif node is WorkflowNode.PAPER_SELECTION and isinstance(signal, PaperSelectionRequest):
                output = self._paper_selection_node(state, signal)
            elif node is WorkflowNode.CODE_WAIT and isinstance(signal, CodeCompletionSignal):
                output = await self._code_wait_node(state, signal)
            else:
                raise ValueError(f"Unexpected input at workflow node {node}")

            # A saved CodeRun or selection can finish loading after a concurrent stop.
            if output is not None and self.lifecycle_service is not None:
                run_id = state.get("literature_run_id")
                assert run_id is not None
                control = await self.lifecycle_service.check_control(run_id)
                if control is not WorkflowControlStatus.ACTIVE:
                    return None
            return output

        output = await self._observe_node(node, state, transition)
        if output is None:
            return snapshot
        updated = state.copy()
        updated.update(output)
        snapshot = replace(
            snapshot,
            state=updated,
            node=WorkflowNode.SUPERVISOR,
            accepted_code_run_id=(
                signal.code_run_id if isinstance(signal, CodeCompletionSignal)
                else snapshot.accepted_code_run_id
            ),
        )
        await writer.save(snapshot)
        return await self.drive(writer, snapshot)

    async def _observe_node(
        self,
        name: WorkflowNode,
        state: ModuleGraphState,
        function: Callable[[], Awaitable[ModuleGraphState | None]],
    ) -> ModuleGraphState | None:
        started = perf_counter()
        try:
            result = await function()
        except Exception as exc:
            await self._record_node_execution(
                name=name,
                state=state,
                output=None,
                status=WorkflowNodeExecutionStatus.FAILED,
                duration_ms=(perf_counter() - started) * 1000,
                error=(str(exc).strip() or type(exc).__name__)[:1000],
            )
            raise

        if result is not None:
            await self._record_node_execution(
                name=name,
                state=state,
                output=result,
                status=WorkflowNodeExecutionStatus.COMPLETED,
                duration_ms=(perf_counter() - started) * 1000,
            )
        return result

    async def _record_node_execution(
        self,
        *,
        name: str,
        state: ModuleGraphState,
        output: ModuleGraphState | None,
        status: WorkflowNodeExecutionStatus,
        duration_ms: float,
        error: str | None = None,
    ) -> None:
        if self.node_execution_recorder is None:
            return
        literature_run_id = state.get("literature_run_id")
        trace_id = self._optional_trace_id(state)
        if (
            type(literature_run_id) is not int
            or literature_run_id <= 0
            or trace_id is None
        ):
            return
        try:
            await self.node_execution_recorder.record(
                WorkflowNodeExecution(
                    literature_run_id=literature_run_id,
                    trace_id=trace_id,
                    node=name,
                    attempt=workflow_node_attempt(name, state, output),
                    status=status,
                    duration_ms=duration_ms,
                    input_summary=summarize_workflow_state(state),
                    output_summary=summarize_workflow_state(output or {}),
                    error=error,
                )
            )
        except Exception:
            logger.exception(
                "workflow node observation persistence failed | node={}",
                name,
            )

    def _paper_selection_node(
        self,
        state: ModuleGraphState,
        selection: PaperSelectionRequest,
    ) -> ModuleGraphState:
        validate_run_id(state.get("literature_run_id"))
        return {
            "selected_paper_ids": selection.selected_paper_ids,
            "code_requirements": (
                selection.code_requirements
                if selection.code_requirements is not None
                else state.get("code_requirements")
            ),
            "generate_reproduction_code": selection.generate_reproduction_code,
            "status": WorkflowStatus.PREPARING_CODE.value,
            "next_step": SupervisorStep.CODE.value,
        }

    def _literature_wait_node(
        self,
        state: ModuleGraphState,
        signal: LiteratureCompletionSignal,
    ) -> ModuleGraphState | None:
        literature_run_id = state.get("literature_run_id")
        validate_run_id(literature_run_id)

        if signal.literature_run_id != literature_run_id:
            raise ValueError(
                "Literature completion signal does not match workflow"
            )

        if (
            signal.job_message_id is not None
            and signal.job_message_id != state.get("literature_message_id")
        ):
            return None

        if signal.failed:
            existing_attempts = dict(state.get("attempts", {}))
            attempt = max(
                int(existing_attempts.get(SupervisorStep.LITERATURE.value, 0)),
                1,
            )
            existing_attempts[SupervisorStep.LITERATURE.value] = attempt
            category = WorkflowFailureCategory.TRANSIENT_EXTERNAL
            if signal.failure_category is not None:
                try:
                    category = WorkflowFailureCategory(signal.failure_category)
                except ValueError:
                    category = WorkflowFailureCategory.TRANSIENT_EXTERNAL
            message = (
                signal.error.strip()
                if isinstance(signal.error, str) and signal.error.strip()
                else "Literature job exceeded retry limit"
            )
            failure = WorkflowFailure(
                step=SupervisorStep.LITERATURE,
                category=category,
                message=message,
                retryable=False,
                attempt=attempt,
            )
            return {
                "failure": failure.model_dump(mode="json"),
                "error": message,
                "attempts": existing_attempts,
                "status": WorkflowStatus.FAILED.value,
                "next_step": SupervisorStep.FINISH.value,
            }

        return {
            "status": WorkflowStatus.WAITING_FOR_PAPER_SELECTION.value,
            "next_step": SupervisorStep.PAPER_SELECTION.value,
        }

    
    async def _literature_dispatch_node(
        self,
        state: ModuleGraphState,
    ) -> ModuleGraphState:
        literature_run_id = state.get("literature_run_id")

        if (
            type(literature_run_id) is not int
            or literature_run_id <= 0
        ):
            raise ValueError(
                "literature_run_id must be a positive integer"
            )

        
        attempts, current_attempt = self._record_attempt(
            state,
            SupervisorStep.LITERATURE,
        )

        control_result = await self._control_result(
            literature_run_id,
            SupervisorStep.LITERATURE,
            attempts,
            current_attempt,
        )
        if control_result is not None:
            return control_result

        try:
            trace_id = self._optional_trace_id(state)
            if trace_id is None:
                message_id = await self.literature_dispatcher.dispatch(
                    literature_run_id,
                    resume_workflow=True,
                )
            else:
                message_id = await self.literature_dispatcher.dispatch(
                    literature_run_id,
                    resume_workflow=True,
                    trace_id=trace_id,
                )
        except Exception as exc:
            return self._failure_result(
                step=SupervisorStep.LITERATURE,
                exc=exc,
                attempts=attempts,
                current_attempt=current_attempt,
            )

        return {
            "literature_message_id": message_id,
            "attempts": attempts,
            "status": WorkflowStatus.SEARCHING_LITERATURE.value,
            "next_step": SupervisorStep.LITERATURE.value,
        }



    async def _code_node(
        self,
        state: ModuleGraphState,
    ) -> ModuleGraphState:
        literature_run_id = state.get("literature_run_id")
        if (
            type(literature_run_id) is not int
            or literature_run_id <= 0
        ):
            raise ValueError(
                "literature_run_id must be a positive integer"
            )

        selected_paper_ids = state.get("selected_paper_ids")
        if not selected_paper_ids:
            raise ValueError("selected_paper_ids cannot be empty")
        
        attempts, current_attempt = self._record_attempt(
            state,
            SupervisorStep.CODE,
        )

        control_result = await self._control_result(
            literature_run_id,
            SupervisorStep.CODE,
            attempts,
            current_attempt,
        )
        if control_result is not None:
            return control_result

        try:
            papers = await self.code_input_loader.load(
                literature_run_id,
                selected_paper_ids,
            )

            request = CodeAgentRequest(
                literature_run_id=literature_run_id,
                papers=papers,
                code_requirements=state.get("code_requirements"),
                workspace_limit_mb=ValidationPolicy.model_validate(
                    state.get("validation_policy", {})
                ).workspace_limit_mb,
                generate_reproduction_code=bool(
                    state.get("generate_reproduction_code", False)
                ),
            )

            if self.code_job_queue is not None:
                trace_id = self._trace_id(state)
                compute_target = ComputeTarget(
                    state.get("compute_target", ComputeTarget.CPU.value)
                )
                message_id = await self.code_job_queue.enqueue(
                    request,
                    attempt=current_attempt,
                    trace_id=trace_id,
                    compute_target=compute_target,
                )
                return {
                    "selected_papers": [
                        paper.model_dump(mode="json") for paper in papers
                    ],
                    "code_message_id": message_id,
                    "attempts": attempts,
                    "status": WorkflowStatus.WAITING_FOR_CODE.value,
                    "next_step": SupervisorStep.CODE.value,
                }

            code_run_id = None
            if self.code_run_service is None:
                artifacts = await self.code_agent.run(request)
            else:
                trace_id = self._trace_id(state)
                code_run = await self.code_run_service.execute(
                    request,
                    attempt=current_attempt,
                    trace_id=trace_id,
                )
                code_run_id = code_run.id
                artifacts = code_run.artifacts
        except Exception as exc:
            return self._failure_result(
                step=SupervisorStep.CODE,
                exc=exc,
                attempts=attempts,
                current_attempt=current_attempt,
            )

        control_result = await self._control_result(
            literature_run_id,
            SupervisorStep.CODE,
            attempts,
            current_attempt,
        )
        if control_result is not None:
            control_result.update(
                {
                    "selected_papers": [
                        paper.model_dump(mode="json") for paper in papers
                    ],
                    "code_artifacts": [
                        artifact.model_dump(mode="json")
                        for artifact in artifacts
                    ],
                }
            )
            if code_run_id is not None:
                control_result["code_run_id"] = code_run_id
            return control_result

        result: ModuleGraphState = {
            "selected_papers": [
                paper.model_dump(mode="json")
                for paper in papers
            ],
            "code_artifacts": [
                artifact.model_dump(mode="json")
                for artifact in artifacts
            ],
            "status": WorkflowStatus.CODE_READY.value,
            "next_step": SupervisorStep.VALIDATION.value,
            "attempts": attempts,
        }
        if code_run_id is not None:
            result["code_run_id"] = code_run_id
        return result

    async def _code_wait_node(
        self,
        state: ModuleGraphState,
        signal: CodeCompletionSignal,
    ) -> ModuleGraphState | None:
        literature_run_id = state.get("literature_run_id")
        validate_run_id(literature_run_id)
        if signal.literature_run_id != literature_run_id:
            raise ValueError("Code completion signal does not match workflow")
        code_run = await self.get_code_completion(signal)
        current_attempt = state.get("attempts", {}).get(SupervisorStep.CODE.value, 1)
        if (
            code_run.attempt != current_attempt
            or str(code_run.trace_id) != state.get("trace_id")
        ):
            return None
        if code_run.status is CodeRunStatus.FAILED:
            attempts = dict(state.get("attempts") or {})
            return self._failure_result(
                step=SupervisorStep.CODE,
                exc=RuntimeError(code_run.error or "CodeRun failed"),
                attempts=attempts,
                current_attempt=current_attempt,
            )
        if code_run.status is not CodeRunStatus.COMPLETED:
            raise ValueError("CodeRun is not completed")
        return {
            "code_run_id": signal.code_run_id,
            "code_artifacts": [
                artifact.model_dump(mode="json")
                for artifact in code_run.artifacts
            ],
            "status": WorkflowStatus.CODE_READY.value,
            "next_step": SupervisorStep.VALIDATION.value,
        }

    async def get_code_completion(self, signal: CodeCompletionSignal) -> CodeRun:
        if self.code_run_service is None:
            raise RuntimeError("CodeRunService is required for queued code work")
        code_run = await self.code_run_service.get_run(signal.code_run_id)
        if code_run.literature_run_id != signal.literature_run_id:
            raise ValueError("CodeRun belongs to another workflow")
        return code_run

    async def _validation_node(
        self,
        state: ModuleGraphState,
    ) -> ModuleGraphState:
        literature_run_id = state.get("literature_run_id")
        if (
            type(literature_run_id) is not int
            or literature_run_id <= 0
        ):
            raise ValueError(
                "literature_run_id must be a positive integer"
            )

        raw_artifacts = state.get("code_artifacts")
        if not raw_artifacts:
            raise ValueError("code_artifacts cannot be empty")
        
        attempts, current_attempt = self._record_attempt(
            state,
            SupervisorStep.VALIDATION,
        )

        control_result = await self._control_result(
            literature_run_id,
            SupervisorStep.VALIDATION,
            attempts,
            current_attempt,
        )
        if control_result is not None:
            return control_result

        try:
            request = ValidationRequest(
                literature_run_id=literature_run_id,
                artifacts=[
                    CodeArtifact.model_validate(artifact)
                    for artifact in raw_artifacts
                ],
                policy=ValidationPolicy.model_validate(
                    state.get("validation_policy", {})
                ),
                sandbox_options=(
                    SandboxValidationOptions.model_validate(
                        state.get("sandbox_options", {})
                    )
                    if state.get("sandbox_options") is not None
                    else None
                ),
                user_requirements=state.get("validation_requirements"),
            )

            repair_loop = self.repair_loop
            repair_enabled = (
                repair_loop is not None
                and request.policy.mode is ValidationMode.SANDBOX
                and request.policy.max_repair_rounds > 0
            )
            validation_run_id: int | None = None
            validate_fn = self.validation_agent.run
            run_service = self.validation_run_service
            if run_service is not None:
                trace_id = self._trace_id(state)
                validation_attempt = current_attempt
                if repair_enabled:
                    # A replay may see files changed by an earlier repair.
                    # Allocate fresh validation attempts beyond any saved run.
                    previous_runs = await run_service.list_runs(literature_run_id)
                    validation_attempt = max(
                        current_attempt,
                        1 + max((run.attempt for run in previous_runs), default=0),
                    )

                async def _validate_and_persist(
                    validation_request: ValidationRequest,
                ) -> list[ValidationReport]:
                    nonlocal validation_attempt, validation_run_id
                    validation_run = await run_service.execute(
                        validation_request,
                        attempt=validation_attempt,
                        trace_id=trace_id,
                    )
                    validation_attempt += 1
                    validation_run_id = validation_run.id
                    return validation_run.reports

                validate_fn = _validate_and_persist

            reports = await validate_fn(request)
            updated_artifacts = list(request.artifacts)
            if repair_loop is not None and repair_enabled:
                papers_by_id = {
                    paper.paper_id: paper
                    for paper in (
                        CodePaperInput.model_validate(item)
                        for item in (state.get("selected_papers") or [])
                    )
                }

                async def _should_stop_repair() -> bool:
                    if self.lifecycle_service is None:
                        return False
                    control = await self.lifecycle_service.check_control(
                        literature_run_id
                    )
                    return control is not WorkflowControlStatus.ACTIVE

                updated_artifacts, reports = await repair_loop.run(
                    request=request,
                    papers_by_id=papers_by_id,
                    initial_reports=reports,
                    code_requirements=state.get("code_requirements"),
                    should_stop=_should_stop_repair,
                    validate_fn=validate_fn,
                )
        except Exception as exc:
            return self._failure_result(
                step=SupervisorStep.VALIDATION,
                exc=exc,
                attempts=attempts,
                current_attempt=current_attempt,
            )

        control_result = await self._control_result(
            literature_run_id,
            SupervisorStep.VALIDATION,
            attempts,
            current_attempt,
        )
        if control_result is not None:
            control_result["code_artifacts"] = [
                artifact.model_dump(mode="json")
                for artifact in updated_artifacts
            ]
            control_result["validation_reports"] = [
                report.model_dump(mode="json") for report in reports
            ]
            if validation_run_id is not None:
                control_result["validation_run_id"] = validation_run_id
            return control_result
        result: ModuleGraphState = {
            "code_artifacts": [
                artifact.model_dump(mode="json")
                for artifact in updated_artifacts
            ],
            "validation_reports": [
                report.model_dump(mode="json")
                for report in reports
            ],
            "status": WorkflowStatus.COMPLETED.value,
            "next_step": SupervisorStep.FINISH.value,
            "attempts": attempts,
        }
        if validation_run_id is not None:
            result["validation_run_id"] = validation_run_id
        return result


    
    async def _supervisor_node(
        self,
        state: ModuleGraphState,
    ) -> ModuleGraphState:
        decision = await self.supervisor_agent.run(state)

        result: ModuleGraphState = {
            "supervisor_decision": decision.model_dump(mode="json"),
            "status": decision.status.value,
            "next_step": decision.next_step.value,
        }

        if decision.action is SupervisorAction.RETRY:
            result["failure"] = None

        return result


    def _route_supervisor(
        self,
        state: ModuleGraphState,
    ) -> WorkflowNode:
        raw_decision = state.get("supervisor_decision")

        if raw_decision is None:
            raise ValueError("Workflow has no supervisor decision")

        decision = SupervisorDecision.model_validate(raw_decision)

        if decision.action in {
            SupervisorAction.FINISH,
            SupervisorAction.FAIL,
            SupervisorAction.CANCEL,
        }:
            return WorkflowNode.FINISH

        if (
            decision.action is SupervisorAction.WAIT
            and decision.next_step is SupervisorStep.LITERATURE
        ):
            return WorkflowNode.LITERATURE_WAIT

        if (
            decision.action is SupervisorAction.WAIT
            and decision.next_step is SupervisorStep.CODE
        ):
            return WorkflowNode.CODE_WAIT

        routes: dict[SupervisorStep, WorkflowNode] = {
            SupervisorStep.LITERATURE: WorkflowNode.LITERATURE_DISPATCH,
            SupervisorStep.PAPER_SELECTION: WorkflowNode.PAPER_SELECTION,
            SupervisorStep.CODE: WorkflowNode.CODE,
            SupervisorStep.VALIDATION: WorkflowNode.VALIDATION,
        }


        route = routes.get(decision.next_step)

        if route is None:
            raise ValueError(
                f"Unsupported supervisor step: {decision.next_step}"
            )

        return route

    @staticmethod
    def _record_attempt(
        state: ModuleGraphState,
        step: SupervisorStep,
    ) -> tuple[dict[str, int], int]:
        attempts = dict(state.get("attempts") or {})
        current_attempt = attempts.get(step.value, 0) + 1
        attempts[step.value] = current_attempt

        return attempts, current_attempt

    @staticmethod
    def _trace_id(state: ModuleGraphState) -> UUID:
        raw_trace_id = state.get("trace_id")
        if not isinstance(raw_trace_id, str):
            raise ValueError("Workflow trace_id is missing")
        try:
            return UUID(raw_trace_id)
        except ValueError as exc:
            raise ValueError("Workflow trace_id is invalid") from exc

    @staticmethod
    def _optional_trace_id(state: ModuleGraphState) -> UUID | None:
        raw_trace_id = state.get("trace_id")
        if raw_trace_id is None:
            return None
        if not isinstance(raw_trace_id, str):
            raise ValueError("Workflow trace_id is invalid")
        try:
            return UUID(raw_trace_id)
        except ValueError as exc:
            raise ValueError("Workflow trace_id is invalid") from exc

    async def _control_result(
        self,
        literature_run_id: int,
        step: SupervisorStep,
        attempts: dict[str, int],
        current_attempt: int,
    ) -> ModuleGraphState | None:
        if self.lifecycle_service is None:
            return None
        control = await self.lifecycle_service.check_control(
            literature_run_id
        )
        if control is WorkflowControlStatus.ACTIVE:
            return None
        if control is WorkflowControlStatus.CANCELLED:
            return {
                "attempts": attempts,
                "status": WorkflowStatus.CANCELLED.value,
                "next_step": SupervisorStep.FINISH.value,
            }

        failure = WorkflowFailure(
            step=step,
            category=WorkflowFailureCategory.TIMEOUT,
            message="Workflow deadline exceeded",
            retryable=False,
            attempt=current_attempt,
            error_type="WorkflowTimeoutError",
        )
        return {
            "attempts": attempts,
            "failure": failure.model_dump(mode="json"),
            "status": WorkflowStatus.FAILED.value,
            "next_step": SupervisorStep.FINISH.value,
        }


    
    def _failure_result(
        self,
        *,
        step: SupervisorStep,
        exc: Exception,
        attempts: dict[str, int],
        current_attempt: int,
    ) -> ModuleGraphState:
        failure = self.failure_classifier.classify(
            step,
            exc,
            attempt=current_attempt,
        )

        return {
            "attempts": attempts,
            "failure": failure.model_dump(mode="json"),
            "status": WorkflowStatus.FAILED.value,
        }
