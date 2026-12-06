from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from module_agent.react.domain.trace import ReactRunTrace
from module_agent.react.adapters.database.models import AgentReactTraceModel


class InMemoryReactTraceRepository:
    def __init__(self): self.traces: dict[str, ReactRunTrace] = {}
    async def save(self, trace: ReactRunTrace) -> ReactRunTrace:
        self.traces[trace.trace_id] = trace.model_copy(deep=True)
        return trace
    async def get(self, trace_id: str) -> ReactRunTrace | None:
        trace = self.traces.get(trace_id)
        return trace.model_copy(deep=True) if trace else None
    async def running_ids(self) -> set[str]:
        return {trace.trace_id for trace in self.traces.values() if trace.status == 'RUNNING'}

    async def list_recent(self, limit: int = 20) -> list[ReactRunTrace]:
        return [t.model_copy(deep=True) for t in sorted(self.traces.values(), key=lambda t: t.created_at, reverse=True)[:limit]]


class SqlAlchemyReactTraceRepository:
    def __init__(self, session: AsyncSession): self.session = session
    async def save(self, trace: ReactRunTrace) -> ReactRunTrace:
        await self.session.merge(AgentReactTraceModel(**trace.model_dump()))
        await self.session.commit()
        return trace
    async def get(self, trace_id: str) -> ReactRunTrace | None:
        row = await self.session.get(AgentReactTraceModel, trace_id)
        return ReactRunTrace.model_validate(row, from_attributes=True) if row else None
    async def running_ids(self) -> set[str]:
        rows = await self.session.execute(select(AgentReactTraceModel.trace_id).where(AgentReactTraceModel.status == 'RUNNING'))
        return set(rows.scalars())

    async def list_recent(self, limit: int = 20) -> list[ReactRunTrace]:
        rows = (await self.session.execute(select(AgentReactTraceModel).order_by(AgentReactTraceModel.created_at.desc()).limit(limit))).scalars()
        return [ReactRunTrace.model_validate(row, from_attributes=True) for row in rows]
