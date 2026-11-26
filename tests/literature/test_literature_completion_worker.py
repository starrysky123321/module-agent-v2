import asyncio
from unittest.mock import AsyncMock

from module_agent.literature.domain.events import (
    LiteratureCompletedEvent,
    LiteratureCompletionConsumer,
)
from module_agent.literature.workers.completion import LiteratureCompletionWorker
from module_agent.shared.exceptions import LiteratureRunNotFoundError
from module_agent.workflow.coordinator import ModuleWorkflowCoordinator


def _worker():
    consumer = AsyncMock(spec=LiteratureCompletionConsumer)
    coordinator = AsyncMock(spec=ModuleWorkflowCoordinator)
    return LiteratureCompletionWorker(consumer, coordinator), consumer, coordinator


def test_completion_worker_registers_handler() -> None:
    worker, consumer, _ = _worker()
    asyncio.run(worker.run())
    consumer.run.assert_awaited_once_with(worker._handle)


def test_completion_worker_resumes_workflow_with_job_identity() -> None:
    worker, _, coordinator = _worker()
    asyncio.run(worker._handle(LiteratureCompletedEvent(run_id=8, job_message_id="dispatched-job")))
    coordinator.resume_after_literature_completion.assert_awaited_once_with(8, job_message_id="dispatched-job")


def test_completion_worker_acknowledges_a_delivery_for_a_deleted_task() -> None:
    worker, _, coordinator = _worker()
    coordinator.resume_after_literature_completion.side_effect = LiteratureRunNotFoundError(8)
    asyncio.run(worker._handle(LiteratureCompletedEvent(run_id=8)))
