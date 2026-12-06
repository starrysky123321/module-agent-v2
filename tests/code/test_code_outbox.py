import asyncio
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from module_agent.code.adapters.database.repositories.job_outbox import (
    SqlAlchemyCodeJobOutbox,
)
from module_agent.code.domain import CodeAgentRequest, CodePaperInput
from module_agent.code.domain.jobs import CodeJob, CodeJobQueue, ComputeTarget
from module_agent.code.workers.outbox import CodeOutboxRelay

TRACE_ID = UUID("00000000-0000-0000-0000-000000000009")


def _job() -> CodeJob:
    return CodeJob(
        request=CodeAgentRequest(
            literature_run_id=7,
            papers=[
                CodePaperInput(
                    paper_id=51,
                    source="openalex",
                    source_id="W51",
                    title="Paper 51",
                )
            ],
        ),
        attempt=2,
        trace_id=TRACE_ID,
        compute_target=ComputeTarget.CPU,
        message_id="outbox-msg-1",
    )


def test_code_outbox_relay_returns_false_when_empty() -> None:
    outbox = AsyncMock(spec=SqlAlchemyCodeJobOutbox)
    outbox.claim_next.return_value = None
    queue = AsyncMock(spec=CodeJobQueue)
    relay = CodeOutboxRelay(outbox, queue, compute_target=ComputeTarget.CPU)

    published = asyncio.run(relay.publish_next())

    assert published is False
    outbox.claim_next.assert_awaited_once_with(compute_target=ComputeTarget.CPU)
    queue.enqueue.assert_not_awaited()
    outbox.mark_published.assert_not_awaited()


def test_code_outbox_relay_publishes_with_outbox_message_id_and_marks_published() -> None:
    job = _job()
    outbox = AsyncMock(spec=SqlAlchemyCodeJobOutbox)
    outbox.claim_next.return_value = job
    queue = AsyncMock(spec=CodeJobQueue)
    queue.enqueue.return_value = job.message_id
    relay = CodeOutboxRelay(outbox, queue, compute_target=ComputeTarget.CPU)

    published = asyncio.run(relay.publish_next())

    assert published is True
    queue.enqueue.assert_awaited_once_with(
        job.request,
        attempt=job.attempt,
        trace_id=job.trace_id,
        compute_target=job.compute_target,
        message_id="outbox-msg-1",
    )
    outbox.mark_published.assert_awaited_once_with("outbox-msg-1")


def test_code_outbox_relay_leaves_message_unpublished_when_broker_fails() -> None:
    job = _job()
    outbox = AsyncMock(spec=SqlAlchemyCodeJobOutbox)
    outbox.claim_next.return_value = job
    queue = AsyncMock(spec=CodeJobQueue)
    queue.enqueue.side_effect = OSError("broker unavailable")
    relay = CodeOutboxRelay(outbox, queue, compute_target=ComputeTarget.CPU)

    with pytest.raises(OSError, match="broker unavailable"):
        asyncio.run(relay.publish_next())

    outbox.mark_published.assert_not_awaited()
