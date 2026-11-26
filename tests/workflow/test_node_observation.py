import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

from module_agent.workflow.state_store import InMemoryWorkflowStateStore, WorkflowSnapshot

from module_agent.bootstrap.factories.validation_agent import (
    build_validation_agent,
)
from module_agent.code.application.agent import CodeAgent
from module_agent.literature.application.dispatch import (
    LiteratureRunDispatcher,
)
from module_agent.workflow.code_input import SelectedPaperCodeInputLoader
from module_agent.workflow.graph import ModuleBuildWorkflow
from module_agent.workflow.observation import (
    WorkflowNodeExecution,
    WorkflowNodeExecutionRecorder,
    WorkflowNodeExecutionStatus,
)


def test_graph_records_completed_and_interrupted_nodes() -> None:
    dispatcher = AsyncMock(spec=LiteratureRunDispatcher)
    dispatcher.dispatch.return_value = "message-7"
    recorder = AsyncMock(spec=WorkflowNodeExecutionRecorder)

    async def return_execution(
        execution: WorkflowNodeExecution,
    ) -> WorkflowNodeExecution:
        return execution

    recorder.record.side_effect = return_execution
    graph = ModuleBuildWorkflow(
        literature_dispatcher=dispatcher,
        code_agent=AsyncMock(spec=CodeAgent),
        code_input_loader=AsyncMock(spec=SelectedPaperCodeInputLoader),
        validation_agent=build_validation_agent(
            workspace_root=Path.cwd()
        ),
        state_store=InMemoryWorkflowStateStore(),
        node_execution_recorder=recorder,
    )
    trace_id = uuid4()

    async def run():
        initial = WorkflowSnapshot({
            "literature_run_id": 7,
            "trace_id": str(trace_id),
            "status": "searching_literature",
            "next_step": "literature",
        })
        async with graph.state_store.lock(7) as writer:
            await graph.drive(writer, initial)

    asyncio.run(run())

    executions = [call.args[0] for call in recorder.record.await_args_list]
    assert [execution.node for execution in executions] == [
        "supervisor",
        "literature_dispatch",
        "supervisor",
        "literature_wait",
    ]
    assert executions[-1].status is WorkflowNodeExecutionStatus.INTERRUPTED
    assert all(execution.trace_id == trace_id for execution in executions)
    assert all(execution.duration_ms >= 0 for execution in executions)
    assert all("code_requirements" not in execution.input_summary for execution in executions)
