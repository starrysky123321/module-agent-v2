"""PostgreSQL state snapshots with process-safe, per-run serialization."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import BigInteger, bindparam, delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from module_agent.workflow.adapters.database.state_model import WorkflowStateModel
from module_agent.workflow.state_store import (
    WorkflowNode,
    WorkflowSnapshot,
    WorkflowStateWriter,
)


class PostgresWorkflowStateStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        # A writer holds a session lock across node I/O. Give it a dedicated
        # connection so it cannot exhaust the pool used by the node repositories.
        self._writer_engine = create_async_engine(engine.url, poolclass=NullPool)

    async def load(self, run_id: int) -> WorkflowSnapshot | None:
        async with self._engine.connect() as connection:
            return await _load(connection, run_id)

    @asynccontextmanager
    async def lock(self, run_id: int) -> AsyncIterator[WorkflowStateWriter]:
        # Literature IDs are positive. Reserve the negative advisory-lock keys
        # for workflow writers. Closing the physical connection releases the lock.
        async with self._writer_engine.connect() as connection:
            async with connection.begin():
                await connection.execute(
                    text("SELECT pg_advisory_lock(:key)").bindparams(
                        bindparam("key", value=-run_id, type_=BigInteger),
                    )
                )
            yield _PostgresWriter(connection, run_id)

    async def delete(self, run_id: int) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                delete(WorkflowStateModel).where(
                    WorkflowStateModel.literature_run_id == run_id
                )
            )

    async def check_health(self) -> None:
        async with self._engine.connect() as connection:
            await connection.execute(
                select(
                    WorkflowStateModel.node,
                    WorkflowStateModel.state,
                    WorkflowStateModel.accepted_code_run_id,
                ).limit(0)
            )


async def _load(connection: AsyncConnection, run_id: int) -> WorkflowSnapshot | None:
    result = await connection.execute(
        select(
            WorkflowStateModel.state,
            WorkflowStateModel.node,
            WorkflowStateModel.accepted_code_run_id,
        ).where(WorkflowStateModel.literature_run_id == run_id)
    )
    row = result.one_or_none()
    return (
        WorkflowSnapshot(row.state, WorkflowNode(row.node), row.accepted_code_run_id)
        if row
        else None
    )


@dataclass
class _PostgresWriter:
    connection: AsyncConnection
    run_id: int

    async def load(self) -> WorkflowSnapshot | None:
        async with self.connection.begin():
            return await _load(self.connection, self.run_id)

    async def save(self, snapshot: WorkflowSnapshot) -> None:
        values = {
            "node": snapshot.node.value,
            "state": snapshot.state,
            "accepted_code_run_id": snapshot.accepted_code_run_id,
        }
        async with self.connection.begin():
            await self.connection.execute(
                insert(WorkflowStateModel)
                .values(literature_run_id=self.run_id, **values)
                .on_conflict_do_update(
                    index_elements=[WorkflowStateModel.literature_run_id],
                    set_=values,
                )
            )
