"""Resume the workflow when the literature worker commits its result."""

from module_agent.literature.domain.events import (
    LiteratureCompletedEvent,
    LiteratureCompletionConsumer,
)
from module_agent.shared.exceptions import (
    LiteratureRunNotFoundError,
    WorkflowLifecycleNotFoundError,
)
from module_agent.workflow.coordinator import ModuleWorkflowCoordinator


class LiteratureCompletionWorker:
    def __init__(
        self,
        consumer: LiteratureCompletionConsumer,
        coordinator: ModuleWorkflowCoordinator,
    ) -> None:
        self.consumer = consumer
        self.coordinator = coordinator

    async def run(self) -> None:
        await self.consumer.run(self._handle)

    async def _handle(self, event: LiteratureCompletedEvent) -> None:
        try:
            if event.failed:
                await self.coordinator.fail_after_literature_exhaustion(
                    event.run_id,
                    job_message_id=event.job_message_id,
                    error=event.error or "Literature job exceeded retry limit",
                    failure_category=event.failure_category,
                )
                return
            await self.coordinator.resume_after_literature_completion(
                event.run_id,
                job_message_id=event.job_message_id,
            )
        except (LiteratureRunNotFoundError, WorkflowLifecycleNotFoundError):
            # A completion can already be in RabbitMQ when its task is deleted.
            return
