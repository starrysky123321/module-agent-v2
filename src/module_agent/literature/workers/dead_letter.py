from typing import Callable
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from module_agent.literature.application.run import LiteratureRunService
from module_agent.literature.domain.events import LiteratureCompletionPublisher
from module_agent.literature.domain.jobs import LiteratureJob, LiteratureJobConsumer
from module_agent.supervision.domain import WorkflowFailureCategory


class LiteratureDeadWorker:
    """处理后台任务。"""

    def __init__(
        self,
        consumer: LiteratureJobConsumer,
        session_factory: async_sessionmaker[AsyncSession],
        run_service_factory: Callable[[AsyncSession], LiteratureRunService],
        completion_publisher: LiteratureCompletionPublisher | None = None,
    ) -> None:
        """初始化当前对象。"""
        self.consumer = consumer
        self.session_factory = session_factory
        self.run_service_factory = run_service_factory
        self.completion_publisher = completion_publisher

    async def run(self) -> None:
        """执行当前任务。"""
        await self.consumer.run(self._handle)

    async def _handle(self, job: LiteratureJob) -> None:
        error_message = "Literature job exceeded retry limit"
        async with self.session_factory() as session:
            async with session.begin():
                run_service = self.run_service_factory(session)
                await run_service.fail_exhausted_run(
                    job.run_id,
                    error_message,
                )

        if job.resume_workflow and self.completion_publisher is not None:
            await self.completion_publisher.publish(
                job.run_id,
                job_message_id=job.message_id,
                failed=True,
                error=error_message,
                failure_category=WorkflowFailureCategory.TRANSIENT_EXTERNAL.value,
            )
