from unittest.mock import AsyncMock

import pytest

from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactOrigin,
    CodeArtifactStatus,
    RepairAttemptRecord,
    RepositoryAbstentionReason,
    ReproductionPlan,
)
from module_agent.code.domain.repository import RepositoryEvidence, RepositoryEvidenceType
from module_agent.code.domain.request import CodePaperInput
from module_agent.shared.exceptions import WorkflowResultNotReadyError
from module_agent.validation.domain.report import (
    ValidationCheck,
    ValidationCheckKind,
    ValidationCheckStatus,
    ValidationReport,
    ValidationStatus,
)
from module_agent.validation.domain.request import ValidationMode
from module_agent.workflow.domain import WorkflowStatus
from module_agent.workflow.report import render_verification_report_markdown
from module_agent.workflow.result import ModuleBuildResult
from module_agent.workflow.service import ModuleWorkflowService
from tests.workflow.test_workflow_api import final_failure_result, send_get


@pytest.fixture
def verified_paper() -> tuple[CodePaperInput, CodeArtifact, ValidationReport]:
    paper = CodePaperInput(
        paper_id=1,
        source="openalex",
        source_id="W1",
        title="Graph Verification",
        authors=["Alice Chen"],
        doi="10.1000/verify",
        landing_page_url="https://example.org/paper",
        pdf_url="https://example.org/paper.pdf",
        supplementary_urls=["https://example.org/supplement"],
    )
    artifact = CodeArtifact.model_validate(
        {
            "paper_id": 1,
            "origin": CodeArtifactOrigin.OFFICIAL,
            "status": CodeArtifactStatus.REPOSITORY_READY,
            "repository_url": "https://github.com/alice/verify",
            "commit_sha": "a" * 40,
            "local_path": "/tmp/host-only/repo",
            "confidence": 0.95,
            "evidence": [
                RepositoryEvidence.model_validate(
                    {
                        "evidence_type": RepositoryEvidenceType.IMPLEMENTATION_URL,
                        "description": "The paper declares this implementation",
                        "weight": 0.95,
                        "source_url": paper.landing_page_url,
                    }
                )
            ],
        }
    )
    report = ValidationReport(
        literature_run_id=7,
        paper_id=1,
        artifact_origin=artifact.origin,
        artifact_status=artifact.status,
        mode=ValidationMode.SANDBOX,
        status=ValidationStatus.FAILED,
        code_executed=True,
        checks=[
            ValidationCheck(
                kind=ValidationCheckKind.GIT_COMMIT,
                status=ValidationCheckStatus.PASSED,
                summary="Checked the pinned commit",
            ),
            ValidationCheck(
                kind=ValidationCheckKind.SMOKE_TEST,
                status=ValidationCheckStatus.FAILED,
                summary="Import raised an error",
                command="python -m pytest",
                exit_code=1,
            ),
            ValidationCheck(
                kind=ValidationCheckKind.PROJECT_TESTS,
                status=ValidationCheckStatus.SKIPPED,
                summary="Project test execution was disabled",
            ),
        ],
    )
    return paper, artifact, report


def test_markdown_report_includes_provenance_checks_and_gaps(verified_paper) -> None:
    markdown = render_verification_report_markdown(*verified_paper)

    assert "Graph Verification" in markdown
    assert "Alice Chen" in markdown
    assert "10.1000/verify" in markdown
    for url in ("paper", "paper.pdf", "supplement"):
        assert f"<https://example.org/{url}>" in markdown
    assert "<https://github.com/alice/verify>" in markdown
    assert "- **Pinned commit SHA** · " + "a" * 40 in markdown
    assert "implementation_url** (weight 0.95)" in markdown
    assert "The paper declares this implementation" in markdown
    assert "git_commit — passed" in markdown
    assert "python -m pytest" in markdown
    assert "Exit code · 1" in markdown
    unverified = markdown.split("## Unverified items", 1)[1]
    assert "smoke_test — failed" in unverified
    assert "project_tests — skipped" in unverified
    assert "Full reproduction" in unverified
    assert "git_commit" not in unverified
    assert "/tmp/host-only" not in markdown


def test_markdown_report_includes_abstention_and_repair_history(verified_paper) -> None:
    paper, _, report = verified_paper
    artifact = CodeArtifact(
        paper_id=paper.paper_id,
        origin=CodeArtifactOrigin.REPRODUCTION_PLAN,
        status=CodeArtifactStatus.REPRODUCTION_PLANNED,
        abstention_reason=RepositoryAbstentionReason.INSUFFICIENT_EVIDENCE,
        reproduction_plan=ReproductionPlan(
            research_problem="Graph verification",
            implementation_steps=["Build the graph"],
            open_questions=["Confirm the original training split."],
        ),
        repair_history=[
            RepairAttemptRecord(
                round=1,
                failure_signature="abc123",
                failed_checks=["smoke_test"],
                stopped_reason="repair_error",
                error="Patch service timed out",
            )
        ],
    )
    report = report.model_copy(
        update={
            "artifact_origin": artifact.origin,
            "artifact_status": artifact.status,
            "code_executed": False,
        }
    )

    markdown = render_verification_report_markdown(paper, artifact, report)

    assert "insufficient_evidence. No candidate met the confidence threshold." in markdown
    assert "**Pinned commit SHA**" not in markdown
    assert "Runtime behavior of the artifact" in markdown
    assert "Confirm the original training split." in markdown
    assert "## Repair history" in markdown
    assert "Round 1 — did not pass" in markdown
    assert "abc123" in markdown
    assert r"repair\_error" in markdown
    assert "Patch service timed out" in markdown


def test_report_endpoint_pairs_artifacts_and_reports_by_paper_id(verified_paper) -> None:
    paper, artifact, report = verified_paper
    second_paper = paper.model_copy(update={"paper_id": 2, "title": "Second paper"})
    second_artifact = CodeArtifact.model_validate(
        {
            "paper_id": 2,
            "origin": CodeArtifactOrigin.UNKNOWN,
            "status": CodeArtifactStatus.FAILED,
            "best_candidate_url": "https://github.com/alice/second",
            "abstention_reason": RepositoryAbstentionReason.FETCH_FAILED,
            "error": "Git checkout time limit exceeded",
        }
    )
    second_report = report.model_copy(
        update={
            "paper_id": 2,
            "artifact_origin": second_artifact.origin,
            "artifact_status": second_artifact.status,
            "code_executed": False,
        }
    )
    service = AsyncMock(spec=ModuleWorkflowService)
    service.get_result.return_value = ModuleBuildResult(
        literature_run_id=7,
        status=WorkflowStatus.COMPLETED,
        selected_paper_ids=[2, 1],
        selected_papers=[paper, second_paper],
        code_artifacts=[artifact, second_artifact],
        validation_reports=[second_report, report],
    )

    response = send_get("/api/workflow/runs/7/report.md", service)

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/markdown; charset=utf-8"
    second, first = response.text.split("\n---\n\n")
    assert "Second paper" in second
    assert "fetch_failed. Git could not fetch any trusted candidate." in second
    assert "**Best candidate URL** · <https://github.com/alice/second>" in second
    assert "Git checkout time limit exceeded" in second
    assert "Graph Verification" in first
    assert "a" * 40 in first
    service.get_result.assert_awaited_once_with(7)


@pytest.mark.parametrize("status", [WorkflowStatus.VALIDATING, WorkflowStatus.FAILED])
def test_report_endpoint_requires_completed_workflow(status: WorkflowStatus) -> None:
    service = AsyncMock(spec=ModuleWorkflowService)
    if status is WorkflowStatus.FAILED:
        service.get_result.return_value = final_failure_result()
    else:
        service.get_result.side_effect = WorkflowResultNotReadyError(7, status.value)

    response = send_get("/api/workflow/runs/7/report.md", service)

    assert response.status_code == 409
    assert response.json()["code"] == "workflow_result_not_ready"
    assert response.json()["details"]["status"] == status.value
