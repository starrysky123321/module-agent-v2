from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from module_agent.auth.adapters.database.models import AgentUserModel
from module_agent.auth.domain.user import AgentUser, ResearchProfile


class DuplicateUserError(ValueError):
    pass


class SqlAlchemyUserRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_id(self, user_id: str) -> AgentUser | None:
        row = await self.session.get(AgentUserModel, user_id)
        return AgentUser.model_validate(row, from_attributes=True) if row else None

    async def get_by_account(self, account: str) -> AgentUser | None:
        row = await self.session.scalar(select(AgentUserModel).where(
            or_(AgentUserModel.username == account, AgentUserModel.email == account)
        ))
        return AgentUser.model_validate(row, from_attributes=True) if row else None

    async def create(self, user: AgentUser) -> AgentUser:
        try:
            async with self.session.begin_nested():
                self.session.add(AgentUserModel(**user.model_dump()))
                await self.session.flush()
        except IntegrityError as exc:
            raise DuplicateUserError('Username or email already exists') from exc
        return user

    async def complete_onboarding(self, user_id: str, changes: dict) -> AgentUser:
        row = await self.session.scalar(
            select(AgentUserModel).where(AgentUserModel.id == user_id)
            .with_for_update().execution_options(populate_existing=True)
        )
        if row is None:
            raise ValueError("User does not exist")
        if changes:
            profile = ResearchProfile.model_validate(row.research_profile | changes)
            row.research_profile = profile.model_dump(mode="json")
        row.onboarding_completed = True
        await self.session.flush()
        return AgentUser.model_validate(row, from_attributes=True)


class InMemoryUserRepository:
    def __init__(self):
        self.users: dict[str, AgentUser] = {}

    async def get_by_id(self, user_id: str) -> AgentUser | None:
        user = self.users.get(user_id)
        return user.model_copy(deep=True) if user else None

    async def get_by_account(self, account: str) -> AgentUser | None:
        return next((u.model_copy(deep=True) for u in self.users.values()
                     if u.username == account or u.email == account), None)

    async def create(self, user: AgentUser) -> AgentUser:
        if any(u.username == user.username or u.email == user.email for u in self.users.values()):
            raise DuplicateUserError('Username or email already exists')
        self.users[user.id] = user.model_copy(deep=True)
        return user.model_copy(deep=True)

    async def complete_onboarding(self, user_id: str, changes: dict) -> AgentUser:
        user = self.users[user_id]
        user.research_profile = ResearchProfile.model_validate(user.research_profile.model_dump() | changes)
        user.onboarding_completed = True
        return user.model_copy(deep=True)
