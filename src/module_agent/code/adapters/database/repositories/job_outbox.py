"""Transactional PostgreSQL outbox and inbox for Code Agent jobs."""

from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from module_agent.code.adapters.database.models.messaging import (
    CodeJobInboxModel,
    CodeJobOutboxModel,
)
from module_agent.code.domain.jobs import CodeJob, ComputeTarget
from module_agent.code.domain.request import CodeAgentRequest
from module_agent.literature.adapters.database.models.run import LiteratureRunModel
from module_agent.shared.exceptions import LiteratureRunNotFoundError
from module_agent.shared.idempotency import IdempotencyOperation, idempotency_key
from module_agent.shared.logging import logger


class SqlAlchemyCodeJobOutbox:
    """Durable outbox implementing CodeJobQueue for atomic DB-backed dispatch."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def enqueue(
        self,
        request: CodeAgentRequest,
        *,
        attempt: int,
        trace_id: UUID,
        compute_target: ComputeTarget = ComputeTarget.CPU,
        message_id: str | None = None,
    ) -> str:
        run_id = request.literature_run_id
        key = idempotency_key(IdempotencyOperation.CODE_DISPATCH, run_id, attempt)
        async with self.session_factory() as session, session.begin():
            locked_id = await session.scalar(
                select(LiteratureRunModel.id)
                .where(LiteratureRunModel.id == run_id)
                .with_for_update()
            )
            if locked_id is None:
                raise LiteratureRunNotFoundError(run_id)
            existing = await session.scalar(
                select(CodeJobOutboxModel).where(
                    CodeJobOutboxModel.literature_run_id == run_id,
                    CodeJobOutboxModel.attempt == attempt,
                )
            )
            if existing is not None:
                logger.info("reusing code dispatch | idempotency_key={}", key)
                return existing.message_id

            resolved_message_id = message_id or uuid4().hex
            session.add(
                CodeJobOutboxModel(
                    message_id=resolved_message_id,
                    literature_run_id=run_id,
                    attempt=attempt,
                    trace_id=trace_id,
                    compute_target=compute_target.value,
                    request=request.model_dump(mode="json"),
                )
            )
        logger.info("code dispatch recorded | idempotency_key={}", key)
        return resolved_message_id

    async def claim_next(
        self,
        *,
        compute_target: ComputeTarget | None = None,
    ) -> CodeJob | None:
        """Lease one pending code job in a short transaction before publishing."""
        async with self.session_factory() as session, session.begin():
            statement = select(CodeJobOutboxModel).where(
                CodeJobOutboxModel.published_at.is_(None),
                CodeJobOutboxModel.available_at <= func.now(),
            )
            if compute_target is not None:
                statement = statement.where(
                    CodeJobOutboxModel.compute_target == compute_target.value
                )
            row = await session.scalar(
                statement.order_by(
                    CodeJobOutboxModel.available_at,
                    CodeJobOutboxModel.message_id,
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if row is None:
                return None
            await session.execute(
                update(CodeJobOutboxModel)
                .where(CodeJobOutboxModel.message_id == row.message_id)
                .values(available_at=func.now() + timedelta(seconds=30))
                .execution_options(synchronize_session=False)
            )
            return CodeJob(
                request=CodeAgentRequest.model_validate(row.request),
                attempt=row.attempt,
                trace_id=row.trace_id,
                compute_target=ComputeTarget(row.compute_target),
                message_id=row.message_id,
            )

    async def mark_published(self, message_id: str) -> None:
        async with self.session_factory() as session, session.begin():
            await session.execute(
                update(CodeJobOutboxModel)
                .where(
                    CodeJobOutboxModel.message_id == message_id,
                    CodeJobOutboxModel.published_at.is_(None),
                )
                .values(published_at=func.now())
            )


class SqlAlchemyCodeJobInbox:
    """PostgreSQL inbox tracking processed Code Agent deliveries."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def has_processed(self, literature_run_id: int, message_id: str) -> bool:
        async with self.session_factory() as session:
            existing = await session.scalar(
                select(CodeJobInboxModel.message_id).where(
                    CodeJobInboxModel.literature_run_id == literature_run_id,
                    CodeJobInboxModel.message_id == message_id,
                )
            )
            return existing is not None

    async def record_processed(
        self,
        literature_run_id: int,
        message_id: str,
        *,
        attempt: int,
    ) -> bool:
        async with self.session_factory() as session, session.begin():
            statement = (
                insert(CodeJobInboxModel)
                .values(
                    literature_run_id=literature_run_id,
                    message_id=message_id,
                    attempt=attempt,
                )
                .on_conflict_do_nothing(
                    index_elements=["literature_run_id", "message_id"]
                )
                .returning(CodeJobInboxModel.message_id)
            )
            return await session.scalar(statement) is not None
