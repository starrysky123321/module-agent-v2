"""Relay pending Code Agent outbox records to RabbitMQ."""

import asyncio
import logging

from module_agent.code.adapters.database.repositories.job_outbox import (
    SqlAlchemyCodeJobOutbox,
)
from module_agent.code.domain.jobs import CodeJobQueue, ComputeTarget

logger = logging.getLogger(__name__)


class CodeOutboxRelay:
    def __init__(
        self,
        outbox: SqlAlchemyCodeJobOutbox,
        queue: CodeJobQueue,
        *,
        compute_target: ComputeTarget | None = None,
    ) -> None:
        self.outbox = outbox
        self.queue = queue
        self.compute_target = compute_target

    async def publish_next(self) -> bool:
        job = await self.outbox.claim_next(compute_target=self.compute_target)
        if job is None:
            return False
        assert job.message_id is not None
        await asyncio.wait_for(
            self.queue.enqueue(
                job.request,
                attempt=job.attempt,
                trace_id=job.trace_id,
                compute_target=job.compute_target,
                message_id=job.message_id,
            ),
            timeout=10,
        )
        await self.outbox.mark_published(job.message_id)
        return True

    async def run(self) -> None:
        while True:
            try:
                if await self.publish_next():
                    continue
            except Exception:
                logger.exception("Could not relay a code outbox message")
            await asyncio.sleep(1)
