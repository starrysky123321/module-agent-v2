from typing import Annotated

from fastapi import APIRouter, Depends, Path
from fastapi.responses import PlainTextResponse

from module_agent.api.resources import admit_requested_resource_budget
from module_agent.bootstrap.api_dependencies import (
    get_module_workflow_service,
    get_workflow_node_execution_repository,
)
from module_agent.shared.exceptions import WorkflowResultNotReadyError
from module_agent.workflow.domain import (
    WorkflowOnDemandValidationRequest,
    WorkflowStatus,
)
from module_agent.workflow.report import render_verification_report_markdown
from module_agent.workflow.result import ModuleBuildResult
from module_agent.workflow.service import ModuleWorkflowService
from module_agent.workflow.lifecycle import (
    ModuleWorkflowRun,
    WorkflowResumeRequest,
)
from module_agent.validation.domain.request import ValidationPolicy
from module_agent.workflow.observation import (
    WorkflowNodeExecution,
    WorkflowRuntimeMetrics,
)
from module_agent.workflow.adapters.database.node_execution import (
    SqlAlchemyWorkflowNodeExecutionRepository,
)


workflow_router = APIRouter(
    prefix="/workflow",
    tags=["module-workflow"],
)


class MarkdownResponse(PlainTextResponse):
    media_type = "text/markdown"


@workflow_router.get("/runs/{run_id}/resources", response_model=ValidationPolicy | None)
async def get_workflow_resources(
    run_id: Annotated[int, Path(gt=0)],
    workflow_service: Annotated[ModuleWorkflowService, Depends(get_module_workflow_service)],
) -> ValidationPolicy | None:
    """Return the budget persisted in the workflow state store."""
    return await workflow_service.get_resource_policy(run_id)


@workflow_router.get(
    "/metrics",
    response_model=WorkflowRuntimeMetrics,
)
async def get_workflow_runtime_metrics(
    repository: Annotated[
        SqlAlchemyWorkflowNodeExecutionRepository,
        Depends(get_workflow_node_execution_repository),
    ],
) -> WorkflowRuntimeMetrics:
    """获取对应记录。"""
    return await repository.metrics()


@workflow_router.get(
    "/runs/{run_id}/nodes",
    response_model=list[WorkflowNodeExecution],
)
async def list_workflow_node_executions(
    run_id: Annotated[int, Path(gt=0)],
    repository: Annotated[
        SqlAlchemyWorkflowNodeExecutionRepository,
        Depends(get_workflow_node_execution_repository),
    ],
) -> list[WorkflowNodeExecution]:
    """列出符合条件的记录。"""
    return await repository.list_by_workflow(run_id)


@workflow_router.get(
    "/runs/{run_id}/result",
    response_model=ModuleBuildResult,
)
async def get_module_build_result(
    run_id: Annotated[int, Path(gt=0)],
    workflow_service: Annotated[
        ModuleWorkflowService,
        Depends(get_module_workflow_service),
    ],
) -> ModuleBuildResult:
    """获取对应记录。"""
    return await workflow_service.get_result(run_id)


@workflow_router.post(
    "/runs/{run_id}/validate",
    response_model=ModuleBuildResult,
)
async def validate_workflow_papers_on_demand(
    run_id: Annotated[int, Path(gt=0)],
    request: WorkflowOnDemandValidationRequest,
    workflow_service: Annotated[
        ModuleWorkflowService,
        Depends(get_module_workflow_service),
    ],
) -> ModuleBuildResult:
    """在看完仓库与静态体检后，按需对指定论文运行沙箱或静态验证。"""
    await admit_requested_resource_budget(request.validation_policy)
    return await workflow_service.validate_completed_papers(run_id, request)


@workflow_router.get(
    "/runs/{run_id}/report.md",
    response_class=MarkdownResponse,
)
async def get_workflow_verification_report(
    run_id: Annotated[int, Path(gt=0)],
    workflow_service: Annotated[
        ModuleWorkflowService,
        Depends(get_module_workflow_service),
    ],
) -> MarkdownResponse:
    """Export the recorded verification results for a completed run."""
    result = await workflow_service.get_result(run_id)
    if result.status is not WorkflowStatus.COMPLETED:
        raise WorkflowResultNotReadyError(run_id, result.status.value)

    artifacts = {artifact.paper_id: artifact for artifact in result.code_artifacts}
    reports = {report.paper_id: report for report in result.validation_reports}
    papers = {paper.paper_id: paper for paper in result.selected_papers}
    markdown = "\n---\n\n".join(
        render_verification_report_markdown(
            papers[paper_id], artifacts[paper_id], reports[paper_id]
        )
        for paper_id in result.selected_paper_ids
    )
    return MarkdownResponse(markdown)


@workflow_router.get(
    "/runs/{run_id}",
    response_model=ModuleWorkflowRun,
)
async def get_module_workflow_run(
    run_id: Annotated[int, Path(gt=0)],
    workflow_service: Annotated[
        ModuleWorkflowService,
        Depends(get_module_workflow_service),
    ],
) -> ModuleWorkflowRun:
    """获取对应记录。"""
    return await workflow_service.get_lifecycle(run_id)


@workflow_router.post(
    "/runs/{run_id}/cancel",
    response_model=ModuleWorkflowRun,
)
async def cancel_module_workflow(
    run_id: Annotated[int, Path(gt=0)],
    workflow_service: Annotated[
        ModuleWorkflowService,
        Depends(get_module_workflow_service),
    ],
) -> ModuleWorkflowRun:
    """取消当前流程。"""
    return await workflow_service.cancel(run_id)


@workflow_router.post(
    "/runs/{run_id}/resume",
    response_model=ModuleWorkflowRun,
)
async def resume_timed_out_module_workflow(
    run_id: Annotated[int, Path(gt=0)],
    request: WorkflowResumeRequest,
    workflow_service: Annotated[
        ModuleWorkflowService,
        Depends(get_module_workflow_service),
    ],
) -> ModuleWorkflowRun:
    """恢复暂停的流程。"""
    return await workflow_service.resume_timed_out(
        run_id,
        timeout_seconds=request.timeout_seconds,
    )
