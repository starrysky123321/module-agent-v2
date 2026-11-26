import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from module_agent.workflow.state_store import InMemoryWorkflowStateStore, WorkflowSnapshot
from pydantic import ValidationError

from module_agent.code.adapters.reproduction import LocalReproductionBuilder
from module_agent.code.application.agent import CodeAgent
from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactOrigin,
    CodeArtifactStatus,
    CodeAvailabilityStatus,
    GeneratedImplementation,
    RepairedImplementation,
    ReproductionPlan,
)
from module_agent.code.domain.request import CodePaperInput
from module_agent.literature.application.dispatch import LiteratureRunDispatcher
from module_agent.validation.application.agent import ValidationAgent
from module_agent.validation.application.run import ValidationRunService
from module_agent.validation.application.static_validator import StaticValidator
from module_agent.validation.domain import ValidationRun, ValidationRunRepository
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
from module_agent.validation.domain.sandbox import (
    SandboxExecutionRequest,
    SandboxExecutionResult,
)
from module_agent.workflow.code_input import SelectedPaperCodeInputLoader
from module_agent.workflow.graph import ModuleBuildWorkflow
from module_agent.workflow.repair import (
    ValidationRepairLoop,
    extract_failure_feedback,
)


def _sample_paper() -> CodePaperInput:
    return CodePaperInput(
        paper_id=7,
        source="openalex",
        source_id="W123",
        title="Sample Graph Method",
        authors=["Alice"],
    )


def _sample_plan() -> ReproductionPlan:
    return ReproductionPlan(
        research_problem="Node classification",
        implementation_steps=["Aggregate neighbor features"],
        inputs=["features"],
        outputs=["logits"],
    )


class _FakeSandboxRunner:
    """Fails until algorithm.py contains the fixed marker."""

    def __init__(self, *, always_fail_with: str | None = None) -> None:
        self.calls = 0
        self.always_fail_with = always_fail_with

    async def execute(
        self,
        request: SandboxExecutionRequest,
    ) -> SandboxExecutionResult:
        self.calls += 1
        algorithm_path = (
            request.repository_path
            / "src"
            / "paper_reproduction"
            / "algorithm.py"
        )
        source = algorithm_path.read_text(encoding="utf-8")
        if self.always_fail_with is not None:
            return SandboxExecutionResult(
                exit_code=1,
                stdout="",
                stderr=self.always_fail_with,
                duration_ms=10,
            )
        if "FIXED_MARKER" in source:
            return SandboxExecutionResult(
                exit_code=0,
                stdout="checked=3",
                stderr="",
                duration_ms=12,
            )
        return SandboxExecutionResult(
            exit_code=1,
            stdout="",
            stderr=(
                "AssertionError: output shape mismatch"
                if "FIRST_PATCH" in source
                else "NameError: name 'missing_var' is not defined"
            ),
            duration_ms=15,
        )


class _FakeRepairer:
    def __init__(
        self,
        responses: list[RepairedImplementation] | None = None,
        *,
        fail_with: Exception | None = None,
    ) -> None:
        self.responses = list(responses or [])
        self.fail_with = fail_with
        self.received_feedback: list[str] = []

    async def repair(
        self,
        paper: CodePaperInput,
        plan: ReproductionPlan,
        *,
        current_algorithm_py: str,
        current_test_algorithm_py: str,
        current_dependencies: list[str],
        failure_feedback: str,
        code_requirements: str | None = None,
    ) -> RepairedImplementation:
        del paper, plan, current_algorithm_py, current_test_algorithm_py
        del current_dependencies, code_requirements
        self.received_feedback.append(failure_feedback)
        if self.fail_with is not None:
            raise self.fail_with
        return self.responses.pop(0)


class _AlwaysPassStaticCheck:
    kind = ValidationCheckKind.WORKSPACE

    def supports(self, artifact: CodeArtifact) -> bool:
        del artifact
        return True

    async def run(self, artifact: CodeArtifact) -> ValidationCheck:
        del artifact
        return ValidationCheck(
            kind=ValidationCheckKind.WORKSPACE,
            status=ValidationCheckStatus.PASSED,
            summary="Workspace ok",
        )


def test_validation_policy_rejects_repair_rounds_in_static_mode() -> None:
    with pytest.raises(ValidationError, match="sandbox repair rounds"):
        ValidationPolicy(mode=ValidationMode.STATIC, max_repair_rounds=2)


def test_repair_loop_fixes_failed_reproduction_and_records_history(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        builder = LocalReproductionBuilder()
        paper = _sample_paper()
        plan = _sample_plan()
        initial_impl = GeneratedImplementation(
            algorithm_py="def run(inputs):\n    return {'x': missing_var}\n",
            test_algorithm_py=(
                "from paper_reproduction import run\n"
                "def test_run():\n"
                "    assert run({})['ok'] is True\n"
            ),
            dependencies=[],
        )
        scaffold = await builder.build(
            tmp_path / "reproduction",
            paper,
            plan,
            implementation=initial_impl,
        )
        tests_path = Path(scaffold.local_path) / "tests" / "test_algorithm.py"
        frozen_tests = tests_path.read_bytes()
        tests_stat = tests_path.stat()
        artifact = CodeArtifact(
            paper_id=paper.paper_id,
            origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
            status=CodeArtifactStatus.REPRODUCTION_PLANNED,
            reproduction_plan=plan,
            implementation_generated=True,
            local_path=scaffold.local_path,
            file_manifest=scaffold.files,
            code_availability=CodeAvailabilityStatus.NOT_FOUND,
        )
        sandbox = _FakeSandboxRunner()
        validation_agent = ValidationAgent(
            StaticValidator([_AlwaysPassStaticCheck()]),
            sandbox_runner=sandbox,
        )
        policy = ValidationPolicy(
            mode=ValidationMode.SANDBOX, max_repair_rounds=3
        )
        request = ValidationRequest(
            literature_run_id=1,
            artifacts=[artifact],
            policy=policy,
        )
        initial_reports = await validation_agent.run(request)
        assert initial_reports[0].status is ValidationStatus.FAILED

        repairer = _FakeRepairer(
            responses=[
                RepairedImplementation(
                    algorithm_py=(
                        "# FIXED_MARKER\n"
                        "def run(inputs):\n"
                        "    return {'ok': True, 'inputs': inputs}\n"
                    ),
                    dependencies=["numpy>=1.26"],
                    warnings=["修复了未定义变量"],
                )
            ]
        )
        loop = ValidationRepairLoop(
            validation_agent=validation_agent,
            repairer=repairer,
            updater=builder,
        )

        artifacts, reports = await loop.run(
            request=request,
            papers_by_id={paper.paper_id: paper},
            initial_reports=initial_reports,
        )

        assert reports[0].status is ValidationStatus.PARTIAL
        assert all(
            check.status is ValidationCheckStatus.PASSED
            for check in reports[0].checks
        )
        assert len(artifacts[0].repair_history) == 1
        assert artifacts[0].repair_history[0].round == 1
        assert artifacts[0].repair_history[0].succeeded is True
        assert "NameError" in repairer.received_feedback[0]
        updated_source = (
            Path(scaffold.local_path)
            / "src"
            / "paper_reproduction"
            / "algorithm.py"
        ).read_text(encoding="utf-8")
        assert "FIXED_MARKER" in updated_source
        assert 'dependencies = ["numpy>=1.26"]' in (
            Path(scaffold.local_path) / "pyproject.toml"
        ).read_text(encoding="utf-8")
        assert tests_path.read_bytes() == frozen_tests
        assert tests_path.stat().st_ino == tests_stat.st_ino
        assert tests_path.stat().st_mtime_ns == tests_stat.st_mtime_ns

    asyncio.run(_run())


def test_repair_loop_breaks_circuit_on_duplicate_failure_signature(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        builder = LocalReproductionBuilder()
        paper = _sample_paper()
        plan = _sample_plan()
        scaffold = await builder.build(
            tmp_path / "reproduction",
            paper,
            plan,
            implementation=GeneratedImplementation(
                algorithm_py="def run(inputs):\n    return {}\n",
                test_algorithm_py="def test_run():\n    assert True\n",
            ),
        )
        artifact = CodeArtifact(
            paper_id=paper.paper_id,
            origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
            status=CodeArtifactStatus.REPRODUCTION_PLANNED,
            reproduction_plan=plan,
            implementation_generated=True,
            local_path=scaffold.local_path,
            file_manifest=scaffold.files,
            code_availability=CodeAvailabilityStatus.NOT_FOUND,
        )
        sandbox = _FakeSandboxRunner(
            always_fail_with="ImportError: no module foo"
        )
        validation_agent = ValidationAgent(
            StaticValidator([_AlwaysPassStaticCheck()]),
            sandbox_runner=sandbox,
        )
        request = ValidationRequest(
            literature_run_id=1,
            artifacts=[artifact],
            policy=ValidationPolicy(
                mode=ValidationMode.SANDBOX, max_repair_rounds=3
            ),
        )
        initial_reports = await validation_agent.run(request)

        repairer = _FakeRepairer(
            responses=[
                RepairedImplementation(
                    algorithm_py="def run(inputs):\n    return {'v': 1}\n",
                ),
                RepairedImplementation(
                    algorithm_py="def run(inputs):\n    return {'v': 2}\n",
                ),
            ]
        )
        loop = ValidationRepairLoop(
            validation_agent=validation_agent,
            repairer=repairer,
            updater=builder,
        )

        artifacts, reports = await loop.run(
            request=request,
            papers_by_id={paper.paper_id: paper},
            initial_reports=initial_reports,
        )

        assert reports[0].status is ValidationStatus.FAILED
        # Round 1 tries repair and gets the same error; Round 2 trips circuit breaker.
        assert len(repairer.received_feedback) == 1
        assert len(artifacts[0].repair_history) == 2
        assert (
            artifacts[0].repair_history[1].stopped_reason
            == "duplicate_failure_signature"
        )

    asyncio.run(_run())


def test_repair_rounds_persist_and_checkpoint_latest_validation_run(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        builder = LocalReproductionBuilder()
        paper = _sample_paper()
        plan = _sample_plan()
        scaffold = await builder.build(
            tmp_path / "reproduction",
            paper,
            plan,
            implementation=GeneratedImplementation(
                algorithm_py="def run(inputs):\n    return missing_var\n",
                test_algorithm_py="def test_run():\n    assert True\n",
            ),
        )
        artifact = CodeArtifact(
            paper_id=paper.paper_id,
            origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
            status=CodeArtifactStatus.REPRODUCTION_PLANNED,
            reproduction_plan=plan,
            implementation_generated=True,
            local_path=scaffold.local_path,
            file_manifest=scaffold.files,
        )
        validation_agent = ValidationAgent(
            StaticValidator([_AlwaysPassStaticCheck()]),
            sandbox_runner=_FakeSandboxRunner(),
        )
        runs: dict[int, ValidationRun] = {}

        async def save(run: ValidationRun) -> ValidationRun:
            saved = run.model_copy(update={"id": run.id or len(runs) + 1})
            runs[run.attempt] = saved
            return saved

        repository = AsyncMock(spec=ValidationRunRepository)
        repository.save.side_effect = save
        repository.get_by_execution.side_effect = lambda _, attempt: runs.get(attempt)
        repository.list_by_literature_run.side_effect = lambda _: list(runs.values())
        repair_loop = ValidationRepairLoop(
            validation_agent=validation_agent,
            repairer=_FakeRepairer(
                responses=[
                    RepairedImplementation(
                        algorithm_py="# FIRST_PATCH\ndef run(inputs):\n    return {}\n"
                    ),
                    RepairedImplementation(
                        algorithm_py="# FIXED_MARKER\ndef run(inputs):\n    return {}\n"
                    ),
                ]
            ),
            updater=builder,
        )
        graph = ModuleBuildWorkflow(
            literature_dispatcher=AsyncMock(spec=LiteratureRunDispatcher),
            code_agent=AsyncMock(spec=CodeAgent),
            code_input_loader=AsyncMock(spec=SelectedPaperCodeInputLoader),
            validation_agent=validation_agent,
            validation_run_service=ValidationRunService(validation_agent, repository),
            state_store=InMemoryWorkflowStateStore(),
            repair_loop=repair_loop,
        )
        trace_id = uuid4()
        state = {
            "literature_run_id": 1,
            "trace_id": str(trace_id),
            "status": "validating",
            "next_step": "validation",
            "selected_paper_ids": [paper.paper_id],
            "code_artifacts": [artifact.model_dump(mode="json")],
            "selected_papers": [paper.model_dump(mode="json")],
            "validation_policy": ValidationPolicy(
                mode=ValidationMode.SANDBOX, max_repair_rounds=2
            ).model_dump(mode="json"),
        }
        async with graph.state_store.lock(1) as writer:
            result = (await graph.drive(writer, WorkflowSnapshot(state))).state
        checkpoint = (await graph.state_store.load(1)).state
        assert list(runs) == [1, 2, 3]
        assert all(run.trace_id == trace_id for run in runs.values())
        assert [run.reports[0].status for run in runs.values()] == [
            ValidationStatus.FAILED,
            ValidationStatus.FAILED,
            ValidationStatus.PARTIAL,
        ]
        assert result["attempts"] == {"validation": 1}
        assert result["validation_run_id"] == runs[3].id
        assert checkpoint["validation_run_id"] == runs[3].id
        assert checkpoint["validation_reports"] == [
            report.model_dump(mode="json") for report in runs[3].reports
        ]

        async with graph.state_store.lock(1) as writer:
            retry = (await graph.drive(
                writer, WorkflowSnapshot({**state, "attempts": {"validation": 1}}),
            )).state
        assert list(runs) == [1, 2, 3, 4]
        assert retry["attempts"] == {"validation": 2}
        assert retry["validation_run_id"] == runs[4].id
        assert runs[4].reports[0].status is ValidationStatus.PARTIAL

    asyncio.run(_run())


def test_extract_failure_feedback_truncates_and_redacts() -> None:
    report = ValidationReport(
        literature_run_id=1,
        paper_id=7,
        artifact_origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
        artifact_status=CodeArtifactStatus.REPRODUCTION_PLANNED,
        mode=ValidationMode.SANDBOX,
        status=ValidationStatus.FAILED,
        checks=[
            ValidationCheck(
                kind=ValidationCheckKind.SYNTAX,
                status=ValidationCheckStatus.FAILED,
                summary="Syntax failed",
                command="python -m py_compile",
                exit_code=1,
                details={"stderr": "Bearer secret-token-12345\n" + ("x" * 600)},
            )
        ],
    )
    signature, feedback, failed = extract_failure_feedback(report, max_chars=250)
    assert len(signature) == 16
    assert failed == ["syntax"]
    assert "secret-token-12345" not in feedback
    assert feedback.endswith("...[truncated]")


def test_repair_loop_handles_repairer_exception_gracefully(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        builder = LocalReproductionBuilder()
        paper = _sample_paper()
        plan = _sample_plan()
        scaffold = await builder.build(
            tmp_path / "reproduction",
            paper,
            plan,
            implementation=GeneratedImplementation(
                algorithm_py="def run(inputs):\n    return {}\n",
                test_algorithm_py="def test_run():\n    assert True\n",
            ),
        )
        artifact = CodeArtifact(
            paper_id=paper.paper_id,
            origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
            status=CodeArtifactStatus.REPRODUCTION_PLANNED,
            reproduction_plan=plan,
            implementation_generated=True,
            local_path=scaffold.local_path,
            file_manifest=scaffold.files,
            code_availability=CodeAvailabilityStatus.NOT_FOUND,
        )
        sandbox = _FakeSandboxRunner(always_fail_with="SyntaxError: bad syntax")
        validation_agent = ValidationAgent(
            StaticValidator([_AlwaysPassStaticCheck()]),
            sandbox_runner=sandbox,
        )
        request = ValidationRequest(
            literature_run_id=1,
            artifacts=[artifact],
            policy=ValidationPolicy(
                mode=ValidationMode.SANDBOX, max_repair_rounds=2
            ),
        )
        initial_reports = await validation_agent.run(request)
        repairer = _FakeRepairer(fail_with=RuntimeError("LLM timeout"))
        loop = ValidationRepairLoop(
            validation_agent=validation_agent,
            repairer=repairer,
            updater=builder,
        )

        artifacts, reports = await loop.run(
            request=request,
            papers_by_id={paper.paper_id: paper},
            initial_reports=initial_reports,
        )
        assert reports[0].status is ValidationStatus.FAILED
        assert artifacts[0].repair_history[0].stopped_reason == "repair_error"
        assert "LLM timeout" in (artifacts[0].repair_history[0].error or "")
        assert any(
            "Sandbox repair round 1 failed" in w
            for w in artifacts[0].warnings
        )

    asyncio.run(_run())
