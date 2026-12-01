"""Bounded sandbox verify-fix loop for generated reproduction artifacts."""

from __future__ import annotations

import hashlib
import tomllib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path

from typing import cast

from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactStatus,
    RepairAttemptRecord,
)
from module_agent.code.domain.ports import (
    ReproductionCodeRepairer,
    ReproductionImplementationUpdater,
)
from module_agent.code.domain.request import CodePaperInput
from module_agent.shared.llm.call import capture_model_calls
from module_agent.shared.redaction import redact_sensitive_text
from module_agent.validation.application.agent import ValidationAgent
from module_agent.validation.domain.report import (
    ValidationCheckKind,
    ValidationCheckStatus,
    ValidationReport,
    ValidationStatus,
)
from module_agent.validation.domain.request import (
    ValidationMode,
    ValidationRequest,
)


CODE_REPAIRABLE_CHECK_KINDS: frozenset[ValidationCheckKind] = frozenset(
    {
        ValidationCheckKind.SYNTAX,
        ValidationCheckKind.IMPORT,
        ValidationCheckKind.SMOKE_TEST,
        ValidationCheckKind.PROJECT_TESTS,
        ValidationCheckKind.DEPENDENCY_INSTALL,
    }
)

_ENVIRONMENT_ERROR_MARKERS: tuple[str, ...] = (
    "sandbox runner is not configured",
    "docker daemon",
    "cannot connect to the docker",
    "docker executable",
    "no such image",
    "pull access denied",
    "container runtime",
    "sandbox unavailable",
    "permission denied while trying to connect to the docker",
)


def is_environment_failure(report: ValidationReport) -> bool:
    """Return True when the failure stems from sandbox/environment setup, not code."""
    failed_checks = [
        check
        for check in report.checks
        if check.status is ValidationCheckStatus.FAILED
    ]
    if not failed_checks:
        text = (report.error or "").casefold()
        return any(marker in text for marker in _ENVIRONMENT_ERROR_MARKERS)

    if any(check.kind not in CODE_REPAIRABLE_CHECK_KINDS for check in failed_checks):
        return True

    for check in failed_checks:
        parts = [check.summary]
        for key in ("stderr", "stdout", "error"):
            val = check.details.get(key)
            if isinstance(val, str):
                parts.append(val)
        combined = " ".join(parts).casefold()
        if any(marker in combined for marker in _ENVIRONMENT_ERROR_MARKERS):
            return True
    return False


def is_repair_succeeded(
    report: ValidationReport,
    *,
    required_check_kinds: frozenset[ValidationCheckKind],
) -> bool:
    """Require non-failed report AND every previously failed code check to pass."""
    if report.status is ValidationStatus.FAILED:
        return False
    if not required_check_kinds:
        return report.status is ValidationStatus.PASSED
    passed_kinds = {
        check.kind
        for check in report.checks
        if check.status is ValidationCheckStatus.PASSED
    }
    return required_check_kinds.issubset(passed_kinds)


def build_validation_repair_loop(
    *,
    code_agent: object,
    validation_agent: ValidationAgent,
) -> ValidationRepairLoop | None:
    """Explicitly assemble ValidationRepairLoop when repairer & updater are present."""
    repairer = getattr(code_agent, "reproduction_code_generator", None)
    updater = getattr(code_agent, "reproduction_builder", None)
    if (
        repairer is not None
        and updater is not None
        and callable(getattr(repairer, "repair", None))
        and callable(getattr(updater, "update_implementation", None))
    ):
        return ValidationRepairLoop(
            validation_agent=validation_agent,
            repairer=cast(ReproductionCodeRepairer, repairer),
            updater=cast(ReproductionImplementationUpdater, updater),
        )
    return None


def extract_failure_feedback(
    report: ValidationReport,
    *,
    max_chars: int = 4000,
) -> tuple[str, str, list[str]]:
    """Build a deterministic failure signature and bounded feedback text."""
    failed_checks = [
        check
        for check in report.checks
        if check.status is ValidationCheckStatus.FAILED
    ]
    failed_kinds = [check.kind.value for check in failed_checks]

    signature_parts: list[str] = []
    sections: list[str] = []
    for check in failed_checks:
        summary = redact_sensitive_text(check.summary).strip()
        lines = [f"[{check.kind.value}] {summary}"]
        if check.command:
            lines.append(f"command: {redact_sensitive_text(check.command)}")
        if check.exit_code is not None:
            lines.append(f"exit_code: {check.exit_code}")

        stderr = check.details.get("stderr")
        stdout = check.details.get("stdout")
        error_excerpt = ""
        if isinstance(stderr, str) and stderr.strip():
            clean_stderr = redact_sensitive_text(stderr).strip()
            lines.append(f"stderr:\n{clean_stderr}")
            error_excerpt = clean_stderr.splitlines()[-1].strip()
        if isinstance(stdout, str) and stdout.strip():
            clean_stdout = redact_sensitive_text(stdout).strip()
            lines.append(f"stdout:\n{clean_stdout}")
            if not error_excerpt:
                error_excerpt = clean_stdout.splitlines()[-1].strip()

        signature_parts.append(
            f"{check.kind.value}|{check.exit_code}|{summary}|{error_excerpt}"
        )
        sections.append("\n".join(lines))

    if not sections and report.error:
        clean_error = redact_sensitive_text(report.error).strip()
        sections.append(f"[report_error] {clean_error}")
        signature_parts.append(f"report_error|{clean_error}")

    raw_signature = "\n".join(signature_parts) or "unknown_validation_failure"
    signature = hashlib.sha256(raw_signature.encode("utf-8")).hexdigest()[:16]

    feedback = "\n\n---\n\n".join(sections) or "Validation failed without details."
    if len(feedback) > max_chars:
        feedback = feedback[:max_chars] + "\n...[truncated]"
    return signature, feedback, failed_kinds


def _read_current_implementation(
    reproduction_root: Path,
) -> tuple[str, str, list[str]]:
    """Read current candidate algorithm, tests, and dependency list."""
    root = reproduction_root.resolve()
    algorithm_path = root / "src" / "paper_reproduction" / "algorithm.py"
    test_path = root / "tests" / "test_algorithm.py"
    pyproject_path = root / "pyproject.toml"

    algorithm_py = (
        algorithm_path.read_text(encoding="utf-8")
        if algorithm_path.is_file()
        else ""
    )
    test_algorithm_py = (
        test_path.read_text(encoding="utf-8")
        if test_path.is_file()
        else ""
    )
    dependencies: list[str] = []
    if pyproject_path.is_file():
        try:
            parsed = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            project = parsed.get("project")
            if isinstance(project, dict):
                raw_deps = project.get("dependencies")
                if isinstance(raw_deps, list):
                    dependencies = [
                        dep for dep in raw_deps if isinstance(dep, str)
                    ]
        except tomllib.TOMLDecodeError:
            dependencies = []
    return algorithm_py, test_algorithm_py, dependencies


class ValidationRepairLoop:
    """Iteratively repair failed sandbox reproduction artifacts within bounds."""

    def __init__(
        self,
        *,
        validation_agent: ValidationAgent,
        repairer: ReproductionCodeRepairer,
        updater: ReproductionImplementationUpdater,
        max_feedback_chars: int = 4000,
    ) -> None:
        if max_feedback_chars < 200:
            raise ValueError("max_feedback_chars must be at least 200")
        self.validation_agent = validation_agent
        self.repairer = repairer
        self.updater = updater
        self.max_feedback_chars = max_feedback_chars

    async def run(
        self,
        *,
        request: ValidationRequest,
        papers_by_id: Mapping[int, CodePaperInput],
        initial_reports: Sequence[ValidationReport],
        code_requirements: str | None = None,
        should_stop: Callable[[], Awaitable[bool]] | None = None,
        validate_fn: Callable[
            [ValidationRequest], Awaitable[list[ValidationReport]]
        ] | None = None,
        on_round_complete: Callable[
            [CodeArtifact, ValidationReport, int], Awaitable[None]
        ] | None = None,
    ) -> tuple[list[CodeArtifact], list[ValidationReport]]:
        """Run bounded verify-fix rounds for eligible failed artifacts."""
        if (
            request.policy.mode is not ValidationMode.SANDBOX
            or request.policy.max_repair_rounds <= 0
        ):
            return list(request.artifacts), list(initial_reports)

        reports_by_paper = {
            report.paper_id: report for report in initial_reports
        }
        updated_artifacts: list[CodeArtifact] = []
        updated_reports: list[ValidationReport] = []

        for artifact in request.artifacts:
            report = reports_by_paper[artifact.paper_id]
            paper = papers_by_id.get(artifact.paper_id)
            if not self._is_repairable(artifact, report, paper):
                updated_artifacts.append(artifact)
                updated_reports.append(report)
                continue

            assert paper is not None
            repaired_artifact, repaired_report = await self._repair_single(
                request=request,
                paper=paper,
                artifact=artifact,
                report=report,
                code_requirements=code_requirements,
                should_stop=should_stop,
                validate_fn=validate_fn or self.validation_agent.run,
                on_round_complete=on_round_complete,
            )
            updated_artifacts.append(repaired_artifact)
            updated_reports.append(repaired_report)

        return updated_artifacts, updated_reports

    @staticmethod
    def _is_repairable(
        artifact: CodeArtifact,
        report: ValidationReport,
        paper: CodePaperInput | None,
    ) -> bool:
        return (
            paper is not None
            and report.status is ValidationStatus.FAILED
            and artifact.status is CodeArtifactStatus.REPRODUCTION_PLANNED
            and artifact.implementation_generated
            and artifact.local_path is not None
            and artifact.reproduction_plan is not None
        )

    async def _repair_single(
        self,
        *,
        request: ValidationRequest,
        paper: CodePaperInput,
        artifact: CodeArtifact,
        report: ValidationReport,
        code_requirements: str | None,
        should_stop: Callable[[], Awaitable[bool]] | None,
        validate_fn: Callable[
            [ValidationRequest], Awaitable[list[ValidationReport]]
        ],
        on_round_complete: Callable[
            [CodeArtifact, ValidationReport, int], Awaitable[None]
        ] | None = None,
    ) -> tuple[CodeArtifact, ValidationReport]:
        assert artifact.local_path is not None
        assert artifact.reproduction_plan is not None
        reproduction_root = Path(artifact.local_path)
        plan = artifact.reproduction_plan

        current_artifact = artifact
        current_report = report
        history = list(artifact.repair_history)
        llm_metrics = list(artifact.llm_metrics)
        warnings = list(artifact.warnings)
        previous_signature: str | None = None
        required_check_kinds = frozenset(
            check.kind
            for check in report.checks
            if check.status is ValidationCheckStatus.FAILED
            and check.kind in CODE_REPAIRABLE_CHECK_KINDS
        )

        for round_num in range(1, request.policy.max_repair_rounds + 1):
            if should_stop is not None and await should_stop():
                break

            signature, feedback, failed_checks = extract_failure_feedback(
                current_report,
                max_chars=self.max_feedback_chars,
            )
            if is_environment_failure(current_report):
                history.append(
                    RepairAttemptRecord(
                        round=round_num,
                        failure_signature=signature,
                        failed_checks=failed_checks,
                        succeeded=False,
                        stopped_reason="environment_failure",
                    )
                )
                warnings.append(
                    "Sandbox repair skipped: failure classified as environment/infrastructure error."
                )
                break

            if signature == previous_signature:
                history.append(
                    RepairAttemptRecord(
                        round=round_num,
                        failure_signature=signature,
                        failed_checks=failed_checks,
                        succeeded=False,
                        stopped_reason="duplicate_failure_signature",
                    )
                )
                break

            current_alg, current_test, current_deps = (
                _read_current_implementation(reproduction_root)
            )

            with capture_model_calls() as calls:
                try:
                    patched = await self.repairer.repair(
                        paper,
                        plan,
                        current_algorithm_py=current_alg,
                        current_test_algorithm_py=current_test,
                        current_dependencies=current_deps,
                        failure_feedback=feedback,
                        code_requirements=code_requirements,
                    )
                except Exception as exc:
                    llm_metrics.extend(calls)
                    error_msg = redact_sensitive_text(
                        str(exc).strip() or type(exc).__name__
                    )
                    history.append(
                        RepairAttemptRecord(
                            round=round_num,
                            failure_signature=signature,
                            failed_checks=failed_checks,
                            succeeded=False,
                            stopped_reason="repair_error",
                            error=error_msg,
                        )
                    )
                    warnings.append(
                        f"Sandbox repair round {round_num} failed: {error_msg}"
                    )
                    break

            llm_metrics.extend(calls)
            if should_stop is not None and await should_stop():
                history.append(
                    RepairAttemptRecord(
                        round=round_num,
                        failure_signature=signature,
                        failed_checks=failed_checks,
                        succeeded=False,
                        stopped_reason="control_stopped",
                    )
                )
                break

            try:
                scaffold = await self.updater.update_implementation(
                    reproduction_root,
                    patched,
                )
            except Exception as exc:
                error_msg = redact_sensitive_text(
                    str(exc).strip() or type(exc).__name__
                )
                history.append(
                    RepairAttemptRecord(
                        round=round_num,
                        failure_signature=signature,
                        failed_checks=failed_checks,
                        succeeded=False,
                        stopped_reason="repair_error",
                        error=error_msg,
                    )
                )
                warnings.append(
                    f"Sandbox repair round {round_num} failed: {error_msg}"
                )
                break

            warnings.extend(
                redact_sensitive_text(w) for w in patched.warnings
            )
            current_artifact = current_artifact.model_copy(
                update={
                    "file_manifest": scaffold.files,
                    "warnings": list(dict.fromkeys(warnings)),
                    "llm_metrics": llm_metrics,
                }
            )

            if should_stop is not None and await should_stop():
                history.append(
                    RepairAttemptRecord(
                        round=round_num,
                        failure_signature=signature,
                        failed_checks=failed_checks,
                        succeeded=False,
                        stopped_reason="control_stopped",
                    )
                )
                break

            single_request = ValidationRequest(
                literature_run_id=request.literature_run_id,
                artifacts=[current_artifact],
                policy=request.policy,
                sandbox_options=request.sandbox_options,
                user_requirements=request.user_requirements,
            )
            new_reports = await validate_fn(single_request)
            current_report = new_reports[0]
            succeeded = is_repair_succeeded(
                current_report,
                required_check_kinds=required_check_kinds,
            )
            history.append(
                RepairAttemptRecord(
                    round=round_num,
                    failure_signature=signature,
                    failed_checks=failed_checks,
                    succeeded=succeeded,
                )
            )
            current_artifact = current_artifact.model_copy(
                update={
                    "repair_history": list(history),
                    "warnings": list(dict.fromkeys(warnings)),
                    "llm_metrics": list(llm_metrics),
                }
            )
            if on_round_complete is not None:
                await on_round_complete(current_artifact, current_report, round_num)
            if succeeded:
                break
            previous_signature = signature

        current_artifact = current_artifact.model_copy(
            update={
                "repair_history": history,
                "warnings": list(dict.fromkeys(warnings)),
                "llm_metrics": llm_metrics,
            }
        )
        return current_artifact, current_report
