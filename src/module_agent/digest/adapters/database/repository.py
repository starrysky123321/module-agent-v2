from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from module_agent.digest.adapters.database.models import AgentResearchDigestModel
from module_agent.digest.application.ranking import paper_keys
from module_agent.digest.domain.models import ResearchDigestReport


class SqlAlchemyDigestRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def save(self, report: ResearchDigestReport) -> ResearchDigestReport:
        values = report.model_dump(mode="json")
        values["created_at"] = report.created_at
        row = await self.session.get(AgentResearchDigestModel, report.digest_id, with_for_update=True)
        if row is None:
            statement = insert(AgentResearchDigestModel).values(**values).on_conflict_do_nothing(
                index_elements=[AgentResearchDigestModel.digest_id],
            )
            await self.session.execute(statement)
            row = await self.session.get(AgentResearchDigestModel, report.digest_id)
            if row is None:
                raise RuntimeError("Daily digest could not be persisted")
            return ResearchDigestReport.model_validate(row, from_attributes=True)
        existing = ResearchDigestReport.model_validate(row, from_attributes=True)
        _preserve_selected(report, existing)
        values["items"] = report.model_dump(mode="json")["items"]
        for key, value in values.items():
            setattr(row, key, value)
        await self.session.flush()
        return ResearchDigestReport.model_validate(row, from_attributes=True)

    async def get(self, digest_id: str, *, for_update: bool = False) -> ResearchDigestReport | None:
        row = await self.session.get(
            AgentResearchDigestModel, digest_id, with_for_update=for_update, populate_existing=for_update,
        )
        return ResearchDigestReport.model_validate(row, from_attributes=True) if row else None

    async def get_for_day(self, user_id: str, digest_date: str) -> ResearchDigestReport | None:
        row = await self.session.scalar(
            select(AgentResearchDigestModel)
            .where(AgentResearchDigestModel.user_id == user_id, AgentResearchDigestModel.digest_date == digest_date)
            .order_by(AgentResearchDigestModel.created_at.desc(), AgentResearchDigestModel.digest_id.desc()).limit(1)
        )
        return ResearchDigestReport.model_validate(row, from_attributes=True) if row else None

    async def list_by_user(self, user_id: str, limit: int = 10) -> list[ResearchDigestReport]:
        if limit <= 0:
            return []
        rows = (await self.session.scalars(
            select(AgentResearchDigestModel).where(AgentResearchDigestModel.user_id == user_id)
            .order_by(AgentResearchDigestModel.created_at.desc(), AgentResearchDigestModel.digest_id.desc()).limit(limit)
        )).all()
        return [ResearchDigestReport.model_validate(row, from_attributes=True) for row in rows]


class InMemoryDigestRepository:
    def __init__(self):
        self.reports: dict[str, ResearchDigestReport] = {}

    async def save(self, report: ResearchDigestReport) -> ResearchDigestReport:
        existing = self.reports.get(report.digest_id)
        if existing:
            _preserve_selected(report, existing)
        self.reports[report.digest_id] = report.model_copy(deep=True)
        return report.model_copy(deep=True)

    async def get(self, digest_id: str, *, for_update: bool = False) -> ResearchDigestReport | None:
        report = self.reports.get(digest_id)
        return report.model_copy(deep=True) if report else None

    async def get_for_day(self, user_id: str, digest_date: str) -> ResearchDigestReport | None:
        return next((report for report in await self.list_by_user(user_id, len(self.reports))
                     if report.digest_date == digest_date), None)

    async def list_by_user(self, user_id: str, limit: int = 10) -> list[ResearchDigestReport]:
        reports = sorted((r for r in self.reports.values() if r.user_id == user_id),
                         key=lambda r: (r.created_at, r.digest_id), reverse=True)
        return [r.model_copy(deep=True) for r in reports[:max(0, limit)]]


def _preserve_selected(report: ResearchDigestReport, existing: ResearchDigestReport) -> None:
    selected = set().union(*(paper_keys(item) for item in existing.items if item.selected_for_repro))
    for item in report.items:
        item.selected_for_repro |= bool(paper_keys(item) & selected)
