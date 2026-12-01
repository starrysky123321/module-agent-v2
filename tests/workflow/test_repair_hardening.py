import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactOrigin,
    CodeArtifactStatus,
    RepairedImplementation,
    ReproductionPlan,
    ReproductionScaffold,
)
from module_agent.code.domain.request import CodePaperInput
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
from module_agent.workflow.repair import (
    ValidationRepairLoop,
    is_environment_failure,
    is_repair_succeeded,
)


def _make_paper() -> CodePaperInput:
    return CodePaperInput(
        paper_id=1,
        source="openalex",
        source_id="W1",
        title="Test Algorithm",
    )


def _make_artifact(tmp_path: Path) -> CodeArtifact:
    src_dir = tmp_path / "src" / "paper_reproduction"
    tests_dir = tmp_path / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir(parents=True)
    (src_dir / "algorithm.py").write_text("def run(): return 0\n", encoding="utf-8")
    (tests_dir / "test_algorithm.py").write_text(
        "def test_run(): assert True\n", encoding="utf-8"
    )
    return CodeArtifact(
        paper_id=1,
        status=CodeArtifactStatus.REPRODUCTION_PLANNED,
        origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
        implementation_generated=True,
        local_path=str(tmp_path),
        reproduction_plan=ReproductionPlan(
            research_problem="Test problem",
            summary="Test plan",
            core_algorithm="Test algorithm",
            implementation_steps=["Step 1"],
            expected_inputs=["x"],
            expected_outputs=["y"],
        ),
    )


def _make_report(
    status: ValidationStatus,
    checks: list[ValidationCheck],
    *,
    error: str | None = None,
) -> ValidationReport:
    return ValidationReport(
        literature_run_id=10,
        paper_id=1,
        artifact_origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
        artifact_status=CodeArtifactStatus.REPRODUCTION_PLANNED,
        mode=ValidationMode.SANDBOX,
        status=status,
        checks=checks,
        error=error,
    )


def test_environment_failure_skips_llm_repair(tmp_path: Path) -> None:
    async def run() -> None:
        artifact = _make_artifact(tmp_path)
        env_report = _make_report(
            ValidationStatus.FAILED,
            [
                ValidationCheck(
                    kind=ValidationCheckKind.SMOKE_TEST,
                    status=ValidationCheckStatus.FAILED,
                    summary="Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
                )
            ],
        )
        assert is_environment_failure(env_report) is True

        repairer = AsyncMock()
        updater = AsyncMock()
        loop = ValidationRepairLoop(
            validation_agent=AsyncMock(),
            repairer=repairer,
            updater=updater,
        )
        request = ValidationRequest(
            literature_run_id=10,
            artifacts=[artifact],
            policy=ValidationPolicy(mode=ValidationMode.SANDBOX, max_repair_rounds=2),
        )
        artifacts, reports = await loop.run(
            request=request,
            papers_by_id={1: _make_paper()},
            initial_reports=[env_report],
        )

        repairer.repair.assert_not_awaited()
        updater.update_implementation.assert_not_awaited()
        assert artifacts[0].repair_history[0].stopped_reason == "environment_failure"
        assert reports[0].status is ValidationStatus.FAILED

    asyncio.run(run())


def test_skipped_check_does_not_count_as_repair_success() -> None:
    skipped_report = _make_report(
        ValidationStatus.PARTIAL,
        [
            ValidationCheck(
                kind=ValidationCheckKind.SMOKE_TEST,
                status=ValidationCheckStatus.SKIPPED,
                summary="Smoke test skipped",
            )
        ],
    )
    assert (
        is_repair_succeeded(
            skipped_report,
            required_check_kinds=frozenset({ValidationCheckKind.SMOKE_TEST}),
        )
        is False
    )

    passed_report = _make_report(
        ValidationStatus.PARTIAL,
        [
            ValidationCheck(
                kind=ValidationCheckKind.SMOKE_TEST,
                status=ValidationCheckStatus.PASSED,
                summary="Smoke test passed",
            )
        ],
    )
    assert (
        is_repair_succeeded(
            passed_report,
            required_check_kinds=frozenset({ValidationCheckKind.SMOKE_TEST}),
        )
        is True
    )


def test_repair_stops_before_writing_patch_when_cancelled_mid_round(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        artifact = _make_artifact(tmp_path)
        failed_report = _make_report(
            ValidationStatus.FAILED,
            [
                ValidationCheck(
                    kind=ValidationCheckKind.SMOKE_TEST,
                    status=ValidationCheckStatus.FAILED,
                    summary="AssertionError: expected 1 got 0",
                    exit_code=1,
                )
            ],
        )

        stop_calls = 0

        async def should_stop() -> bool:
            nonlocal stop_calls
            stop_calls += 1
            # Active before LLM call, cancelled by the time LLM returns.
            return stop_calls >= 2

        repairer = AsyncMock()
        repairer.repair = AsyncMock(
            return_value=RepairedImplementation(
                algorithm_py="def run(): return 1\n",
            )
        )
        updater = AsyncMock()
        validate_fn = AsyncMock()

        loop = ValidationRepairLoop(
            validation_agent=AsyncMock(),
            repairer=repairer,
            updater=updater,
        )
        request = ValidationRequest(
            literature_run_id=10,
            artifacts=[artifact],
            policy=ValidationPolicy(mode=ValidationMode.SANDBOX, max_repair_rounds=2),
        )
        artifacts, _ = await loop.run(
            request=request,
            papers_by_id={1: _make_paper()},
            initial_reports=[failed_report],
            should_stop=should_stop,
            validate_fn=validate_fn,
        )

        repairer.repair.assert_awaited_once()
        updater.update_implementation.assert_not_awaited()
        validate_fn.assert_not_awaited()
        assert artifacts[0].repair_history[-1].stopped_reason == "control_stopped"

    asyncio.run(run())


def test_repair_invokes_per_round_callback_on_success(tmp_path: Path) -> None:
    async def run() -> None:
        artifact = _make_artifact(tmp_path)
        failed_report = _make_report(
            ValidationStatus.FAILED,
            [
                ValidationCheck(
                    kind=ValidationCheckKind.SMOKE_TEST,
                    status=ValidationCheckStatus.FAILED,
                    summary="AssertionError: expected 1 got 0",
                    exit_code=1,
                )
            ],
        )
        passed_report = _make_report(
            ValidationStatus.PARTIAL,
            [
                ValidationCheck(
                    kind=ValidationCheckKind.SMOKE_TEST,
                    status=ValidationCheckStatus.PASSED,
                    summary="All tests passed",
                    exit_code=0,
                )
            ],
        )
        repairer = AsyncMock()
        repairer.repair = AsyncMock(
            return_value=RepairedImplementation(
                algorithm_py="def run(): return 1\n",
            )
        )
        updater = AsyncMock()
        updater.update_implementation = AsyncMock(
            return_value=ReproductionScaffold(
                local_path=str(tmp_path),
                files=["src/paper_reproduction/algorithm.py"],
            )
        )
        rounds_seen: list[int] = []

        async def on_round_complete(
            art: CodeArtifact, rep: ValidationReport, round_num: int
        ) -> None:
            rounds_seen.append(round_num)
            assert len(art.repair_history) == round_num
            assert rep.status is ValidationStatus.PARTIAL

        loop = ValidationRepairLoop(
            validation_agent=AsyncMock(),
            repairer=repairer,
            updater=updater,
        )
        request = ValidationRequest(
            literature_run_id=10,
            artifacts=[artifact],
            policy=ValidationPolicy(mode=ValidationMode.SANDBOX, max_repair_rounds=2),
        )
        artifacts, _ = await loop.run(
            request=request,
            papers_by_id={1: _make_paper()},
            initial_reports=[failed_report],
            validate_fn=AsyncMock(return_value=[passed_report]),
            on_round_complete=on_round_complete,
        )
        assert rounds_seen == [1]
        assert artifacts[0].repair_history[0].succeeded is True

    asyncio.run(run())
