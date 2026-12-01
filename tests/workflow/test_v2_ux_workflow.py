import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from module_agent.code.adapters.workspace import LocalCodeWorkspace
from module_agent.code.application.agent import CodeAgent
from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactOrigin,
    CodeArtifactStatus,
    GeneratedImplementation,
    ReproductionPlan,
    ReproductionScaffold,
)
from module_agent.code.domain.request import CodeAgentRequest, CodePaperInput
from module_agent.shared.exceptions import WorkflowControlError
from module_agent.validation.domain.report import (
    ValidationCheck,
    ValidationCheckKind,
    ValidationCheckStatus,
    ValidationReport,
    ValidationStatus,
)
from module_agent.validation.domain.request import (
    ValidationMode,
    ValidationPolicy,
    ValidationRequest,
)
from module_agent.workflow.domain import (
    PaperSelectionRequest,
    WorkflowOnDemandValidationRequest,
    WorkflowStatus,
)
from module_agent.workflow.graph import ModuleBuildWorkflow
from module_agent.workflow.result import WorkflowDeliveryOutcome
from module_agent.workflow.service import ModuleWorkflowService
from module_agent.workflow.state_store import InMemoryWorkflowStateStore


def _paper(paper_id: int) -> CodePaperInput:
    return CodePaperInput(
        paper_id=paper_id,
        source="openalex",
        source_id=f"W{paper_id}",
        title=f"Paper {paper_id}",
    )


def _artifact(paper_id: int, workspace_root: Path) -> CodeArtifact:
    repo_dir = workspace_root / f"run-10/paper-{paper_id}/repository"
    repo_dir.mkdir(parents=True, exist_ok=True)
    return CodeArtifact(
        paper_id=paper_id,
        status=CodeArtifactStatus.REPOSITORY_READY,
        origin=CodeArtifactOrigin.OFFICIAL,
        repository_url=f"https://github.com/org/repo-{paper_id}",
        commit_sha=f"{paper_id}" * 40 if paper_id < 10 else "a" * 40,
        local_path=str(repo_dir),
        confidence=0.95,
    )


def _report(
    paper_id: int,
    status: ValidationStatus,
    mode: ValidationMode = ValidationMode.STATIC,
) -> ValidationReport:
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
        mode=mode,
        status=status,
        checks=[
            ValidationCheck(
                kind=ValidationCheckKind.WORKSPACE,
                status=check_status,
                summary=f"{mode.value} check",
            )
        ],
    )


def test_layered_generate_reproduction_code_defaults(tmp_path: Path) -> None:
    async def run() -> None:
        assert PaperSelectionRequest(selected_paper_ids=[1]).generate_reproduction_code is False
        assert CodeAgentRequest(literature_run_id=10, papers=[_paper(1)]).generate_reproduction_code is True

        searcher = AsyncMock()
        searcher.search = AsyncMock(return_value=[])
        planner = AsyncMock()
        planner.plan = AsyncMock(
            return_value=ReproductionPlan(
                research_problem="Problem",
                summary="Plan summary",
                core_algorithm="Core algo",
                implementation_steps=["Step 1"],
                expected_inputs=["x"],
                expected_outputs=["y"],
            )
        )
        generator = AsyncMock()
        generator.generate = AsyncMock(
            return_value=GeneratedImplementation(
                algorithm_py="def run(): return 1\n",
                test_algorithm_py="def test_run(): assert True\n",
            )
        )
        builder = AsyncMock()
        builder.build = AsyncMock(
            return_value=ReproductionScaffold(
                local_path=str(tmp_path / "run-10/paper-1/reproduction"),
                files=["src/paper_reproduction/algorithm.py"],
            )
        )

        agent = CodeAgent(
            searcher=searcher,
            fetcher=AsyncMock(),
            planner=planner,
            workspace=LocalCodeWorkspace(tmp_path),
            reproduction_builder=builder,
            reproduction_code_generator=generator,
        )

        # Opt-out (default from PaperSelectionRequest): plan only, no LLM code gen or scaffold.
        plan_only = await agent.run(
            CodeAgentRequest(
                literature_run_id=10,
                papers=[_paper(1)],
                generate_reproduction_code=False,
            )
        )
        assert plan_only[0].status is CodeArtifactStatus.REPRODUCTION_PLANNED
        assert plan_only[0].reproduction_plan is not None
        assert plan_only[0].implementation_generated is False
        assert plan_only[0].local_path is None
        generator.generate.assert_not_awaited()
        builder.build.assert_not_awaited()

        # Opt-in: generates implementation + scaffold.
        with_code = await agent.run(
            CodeAgentRequest(
                literature_run_id=10,
                papers=[_paper(1)],
                generate_reproduction_code=True,
            )
        )
        assert with_code[0].implementation_generated is True
        assert with_code[0].local_path is not None
        generator.generate.assert_awaited_once()
        builder.build.assert_awaited_once()

    asyncio.run(run())


def test_on_demand_validation_updates_selected_subset_and_delivery_outcome(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        workspace = LocalCodeWorkspace(tmp_path)
        code_agent = AsyncMock()
        code_agent.workspace = workspace
        code_agent.run = AsyncMock(
            side_effect=lambda req: [_artifact(p.paper_id, tmp_path) for p in req.papers]
        )

        def _validate(req: ValidationRequest) -> list[ValidationReport]:
            if req.policy.mode is ValidationMode.STATIC:
                return [
                    _report(a.paper_id, ValidationStatus.PARTIAL, ValidationMode.STATIC)
                    for a in req.artifacts
                ]
            return [
                _report(a.paper_id, ValidationStatus.PASSED, ValidationMode.SANDBOX)
                for a in req.artifacts
            ]

        validation_agent = AsyncMock()
        validation_agent.run = AsyncMock(side_effect=_validate)
        loader = AsyncMock()
        loader.load = AsyncMock(side_effect=lambda _rid, pids: [_paper(pid) for pid in pids])

        engine = ModuleBuildWorkflow(
            literature_dispatcher=AsyncMock(),
            code_agent=code_agent,
            validation_agent=validation_agent,
            code_input_loader=loader,
            state_store=InMemoryWorkflowStateStore(),
        )
        service = ModuleWorkflowService(engine)

        await service.start_paper_selection(10)
        await service.resume_paper_selection(
            10, PaperSelectionRequest(selected_paper_ids=[1, 2])
        )
        initial = await service.get_result(10)
        assert initial.status is WorkflowStatus.COMPLETED
        assert initial.delivery_outcome is WorkflowDeliveryOutcome.PARTIAL

        # On-demand sandbox validation for paper 2 only.
        updated = await service.validate_completed_papers(
            10,
            WorkflowOnDemandValidationRequest(
                paper_ids=[2],
                validation_policy=ValidationPolicy(mode=ValidationMode.SANDBOX),
            ),
        )
        reports_by_id = {r.paper_id: r for r in updated.validation_reports}
        assert reports_by_id[1].mode is ValidationMode.STATIC
        assert reports_by_id[1].status is ValidationStatus.PARTIAL
        assert reports_by_id[2].mode is ValidationMode.SANDBOX
        assert reports_by_id[2].status is ValidationStatus.PASSED
        assert updated.delivery_outcome is WorkflowDeliveryOutcome.PARTIAL

        # On-demand sandbox validation for paper 1 too -> full PASSED outcome.
        final = await service.validate_completed_papers(
            10,
            WorkflowOnDemandValidationRequest(
                paper_ids=[1],
                validation_policy=ValidationPolicy(mode=ValidationMode.SANDBOX),
            ),
        )
        assert final.delivery_outcome is WorkflowDeliveryOutcome.PASSED

        # Reject paper_id outside selected_paper_ids.
        with pytest.raises(ValueError, match="must belong to the selected papers"):
            await service.validate_completed_papers(
                10,
                WorkflowOnDemandValidationRequest(paper_ids=[99]),
            )

    asyncio.run(run())


def test_reselect_papers_cleans_workspace_and_reruns_from_code(tmp_path: Path) -> None:
    async def run() -> None:
        workspace = LocalCodeWorkspace(tmp_path)
        stale_marker = tmp_path / "run-10" / "paper-1" / "repository" / "stale.txt"
        stale_marker.parent.mkdir(parents=True, exist_ok=True)
        stale_marker.write_text("old", encoding="utf-8")

        seen_requests: list[CodeAgentRequest] = []

        async def _run_code(req: CodeAgentRequest) -> list[CodeArtifact]:
            seen_requests.append(req)
            return [_artifact(p.paper_id, tmp_path) for p in req.papers]

        code_agent = AsyncMock()
        code_agent.workspace = workspace
        code_agent.run = AsyncMock(side_effect=_run_code)

        validation_agent = AsyncMock()
        validation_agent.run = AsyncMock(
            side_effect=lambda req: [
                _report(a.paper_id, ValidationStatus.PASSED, ValidationMode.STATIC)
                for a in req.artifacts
            ]
        )
        loader = AsyncMock()
        loader.load = AsyncMock(side_effect=lambda _rid, pids: [_paper(pid) for pid in pids])

        engine = ModuleBuildWorkflow(
            literature_dispatcher=AsyncMock(),
            code_agent=code_agent,
            validation_agent=validation_agent,
            code_input_loader=loader,
            state_store=InMemoryWorkflowStateStore(),
        )
        service = ModuleWorkflowService(engine)

        # Cannot reselect before workflow finishes.
        await service.start_paper_selection(10)
        with pytest.raises(WorkflowControlError, match="requires a finished workflow"):
            await service.reselect_papers(
                10, PaperSelectionRequest(selected_paper_ids=[1, 2])
            )

        await service.resume_paper_selection(
            10, PaperSelectionRequest(selected_paper_ids=[1])
        )
        first = await service.get_result(10)
        assert first.selected_paper_ids == [1]
        assert seen_requests[-1].generate_reproduction_code is False

        # Reselect with paper [1, 2] and opt-in reproduction code generation.
        await service.reselect_papers(
            10,
            PaperSelectionRequest(
                selected_paper_ids=[1, 2],
                generate_reproduction_code=True,
            ),
        )
        assert not stale_marker.exists()
        second = await service.get_result(10)
        assert second.status is WorkflowStatus.COMPLETED
        assert second.selected_paper_ids == [1, 2]
        assert [a.paper_id for a in second.code_artifacts] == [1, 2]
        assert [r.paper_id for r in second.validation_reports] == [1, 2]
        assert seen_requests[-1].generate_reproduction_code is True

    asyncio.run(run())
