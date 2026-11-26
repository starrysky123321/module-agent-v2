"""Deterministic benchmark comparing one-shot validation vs bounded verify-fix loop."""

from __future__ import annotations

import asyncio
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path

from module_agent.code.adapters.qwen_implementation import (
    QwenReproductionCodeGenerator,
)
from module_agent.code.adapters.reproduction import LocalReproductionBuilder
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
from module_agent.validation.application.agent import ValidationAgent
from module_agent.validation.application.static_validator import StaticValidator
from module_agent.validation.domain.report import (
    ValidationCheck,
    ValidationCheckKind,
    ValidationCheckStatus,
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
from module_agent.workflow.repair import ValidationRepairLoop


class _AlwaysPassStatic:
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


class _ScenarioSandbox:
    def __init__(self, expected_marker: str | None, fail_error: str) -> None:
        self.expected_marker = expected_marker
        self.fail_error = fail_error

    async def execute(
        self,
        request: SandboxExecutionRequest,
    ) -> SandboxExecutionResult:
        alg_path = (
            request.repository_path
            / "src"
            / "paper_reproduction"
            / "algorithm.py"
        )
        source = alg_path.read_text(encoding="utf-8")
        if self.expected_marker and self.expected_marker in source:
            return SandboxExecutionResult(
                exit_code=0,
                stdout="checked=3",
                stderr="",
                duration_ms=10,
            )
        return SandboxExecutionResult(
            exit_code=1,
            stdout="",
            stderr=self.fail_error,
            duration_ms=12,
        )


class _ScriptedRepairer:
    def __init__(
        self,
        patches: list[RepairedImplementation],
        *,
        fail_with: Exception | None = None,
    ) -> None:
        self.patches = list(patches)
        self.fail_with = fail_with
        self.calls = 0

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
        del current_dependencies, failure_feedback, code_requirements
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return self.patches.pop(0)


@dataclass(frozen=True)
class _Scenario:
    id: str
    initial_code: str
    expected_marker: str | None
    fail_error: str
    patches: list[RepairedImplementation]
    repairer_error: Exception | None = None


def _build_scenarios() -> list[_Scenario]:
    return [
        _Scenario(
            id="already_clean_pass_at_1",
            initial_code="# PASS_OK\ndef run(inputs):\n    return {'ok': True}\n",
            expected_marker="PASS_OK",
            fail_error="",
            patches=[],
        ),
        _Scenario(
            id="syntax_or_name_error_fixed_round_1",
            initial_code="def run(inputs):\n    return {'x': undefined_var}\n",
            expected_marker="FIXED_R1",
            fail_error="NameError: name 'undefined_var' is not defined",
            patches=[
                RepairedImplementation(
                    algorithm_py="# FIXED_R1\ndef run(inputs):\n    return {'x': 1}\n",
                )
            ],
        ),
        _Scenario(
            id="import_then_logic_fixed_round_2",
            initial_code="def run(inputs):\n    return {'v': 0}\n",
            expected_marker="FIXED_R2",
            fail_error="AssertionError: output shape mismatch",
            patches=[
                RepairedImplementation(
                    algorithm_py="# TRY_1\ndef run(inputs):\n    return {'v': 1}\n",
                ),
                RepairedImplementation(
                    algorithm_py="# FIXED_R2\ndef run(inputs):\n    return {'v': 2}\n",
                ),
            ],
        ),
        _Scenario(
            id="duplicate_error_circuit_breaker",
            initial_code="def run(inputs):\n    return {}\n",
            expected_marker=None,
            fail_error="ModuleNotFoundError: No module named 'missing_pkg'",
            patches=[
                RepairedImplementation(
                    algorithm_py="def run(inputs):\n    return {'attempt': 1}\n",
                ),
                RepairedImplementation(
                    algorithm_py="def run(inputs):\n    return {'attempt': 2}\n",
                ),
            ],
        ),
        _Scenario(
            id="repairer_timeout_graceful_degradation",
            initial_code="def run(inputs):\n    return {}\n",
            expected_marker=None,
            fail_error="SyntaxError: invalid syntax",
            patches=[],
            repairer_error=RuntimeError("Model call timed out"),
        ),
    ]


async def _run_benchmark() -> dict[str, object]:
    builder = LocalReproductionBuilder()
    paper = CodePaperInput(
        paper_id=1,
        source="eval",
        source_id="E1",
        title="Eval Benchmark Paper",
        authors=["Author"],
    )
    plan = ReproductionPlan(
        research_problem="Benchmark reproduction repair",
        implementation_steps=["Implement run(inputs) -> dict"],
    )

    scenarios = _build_scenarios()
    case_results = []
    single_shot_passed = 0
    repaired_passed = 0
    circuit_breaker_hits = 0

    for idx, scenario in enumerate(scenarios, start=1):
        with tempfile.TemporaryDirectory() as tmp:
            scaffold = await builder.build(
                Path(tmp) / f"case-{idx}",
                paper,
                plan,
                implementation=GeneratedImplementation(
                    algorithm_py=scenario.initial_code,
                    test_algorithm_py="def test_ok():\n    assert True\n",
                ),
            )
            tests_path = Path(scaffold.local_path) / "tests" / "test_algorithm.py"
            frozen_tests = tests_path.read_bytes()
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

            # For round-2 multi-error scenario, vary stderr across rounds.
            class _MultiStepSandbox(_ScenarioSandbox):
                def __init__(self, target: _Scenario) -> None:
                    super().__init__(target.expected_marker, target.fail_error)
                    self.scenario_id = target.id
                    self.step = 0

                async def execute(
                    self,
                    request: SandboxExecutionRequest,
                ) -> SandboxExecutionResult:
                    self.step += 1
                    res = await super().execute(request)
                    if (
                        res.exit_code != 0
                        and self.scenario_id == "import_then_logic_fixed_round_2"
                    ):
                        return SandboxExecutionResult(
                            exit_code=1,
                            stdout="",
                            stderr=f"Error step {self.step}: {self.fail_error}",
                            duration_ms=12,
                        )
                    return res

            sandbox = _MultiStepSandbox(scenario)
            validation_agent = ValidationAgent(
                StaticValidator([_AlwaysPassStatic()]),
                sandbox_runner=sandbox,
            )
            request = ValidationRequest(
                literature_run_id=idx,
                artifacts=[artifact],
                policy=ValidationPolicy(
                    mode=ValidationMode.SANDBOX,
                    max_repair_rounds=3,
                ),
            )
            initial_reports = await validation_agent.run(request)
            pass_at_1 = initial_reports[0].status is not ValidationStatus.FAILED
            single_shot_passed += int(pass_at_1)

            repairer = _ScriptedRepairer(
                scenario.patches,
                fail_with=scenario.repairer_error,
            )
            loop = ValidationRepairLoop(
                validation_agent=validation_agent,
                repairer=repairer,
                updater=builder,
            )
            updated_artifacts, updated_reports = await loop.run(
                request=request,
                papers_by_id={paper.paper_id: paper},
                initial_reports=initial_reports,
            )
            if tests_path.read_bytes() != frozen_tests:
                raise AssertionError(f"Acceptance tests changed in {scenario.id}")
            pass_after_repair = (
                updated_reports[0].status is not ValidationStatus.FAILED
            )
            repaired_passed += int(pass_after_repair)
            tripped = any(
                rec.stopped_reason == "duplicate_failure_signature"
                for rec in updated_artifacts[0].repair_history
            )
            circuit_breaker_hits += int(tripped)
            case_results.append(
                {
                    "id": scenario.id,
                    "pass_at_1": pass_at_1,
                    "pass_after_repair": pass_after_repair,
                    "repair_rounds_used": len(updated_artifacts[0].repair_history),
                    "llm_calls": repairer.calls,
                    "stopped_reason": (
                        updated_artifacts[0].repair_history[-1].stopped_reason
                        if updated_artifacts[0].repair_history
                        else None
                    ),
                }
            )

    # Safety check: verify AST guard blocks unsafe patches.
    unsafe_samples = [
        "import subprocess\ndef run(x):\n    return {}",
        "import socket\ndef run(x):\n    return {}",
        "def run(x):\n    return eval('1+1')",
    ]
    blocked_unsafe = 0
    for sample in unsafe_samples:
        try:
            QwenReproductionCodeGenerator._validate_source(sample, "algorithm_py")
        except ValueError:
            blocked_unsafe += 1

    total = len(scenarios)
    return {
        "total_scenarios": total,
        "single_shot_pass_rate": round(single_shot_passed / total, 4),
        "repaired_pass_rate": round(repaired_passed / total, 4),
        "circuit_breaker_hits": circuit_breaker_hits,
        "unsafe_patches_blocked": f"{blocked_unsafe}/{len(unsafe_samples)}",
        "cases": case_results,
    }


def main() -> None:
    report = asyncio.run(_run_benchmark())
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
