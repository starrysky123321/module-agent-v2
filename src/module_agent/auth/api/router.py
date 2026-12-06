from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from module_agent.auth.adapters.database.repository import DuplicateUserError
from module_agent.auth.api.dependencies import CurrentUser, Repository, unauthorized
from module_agent.auth.domain.user import AgentUser, ResearchProfile
from module_agent.auth.security import create_access_token, hash_password, verify_password


auth_router = APIRouter(prefix="/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    email: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=6, max_length=1024)
    display_name: str | None = Field(default=None, max_length=128)
    research_profile: ResearchProfile | None = None


class LoginRequest(BaseModel):
    account: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=1024)


class OnboardingRequest(ResearchProfile):
    topics: list[str] = Field(default_factory=list, max_length=20)
    skip: bool = False


class UserResponse(BaseModel):
    id: str
    username: str
    email: str
    display_name: str
    onboarding_completed: bool
    research_profile: ResearchProfile
    created_at: datetime


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse


def token_response(user: AgentUser) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token(user.id, user.username),
        user=UserResponse.model_validate(user, from_attributes=True),
    )


@auth_router.post("/register", response_model=TokenResponse)
async def register(request: RegisterRequest, repository: Repository):
    user = AgentUser(
        username=request.username, email=request.email,
        display_name=request.display_name or request.username,
        password_hash=hash_password(request.password),
        research_profile=request.research_profile or ResearchProfile(),
        onboarding_completed=bool(request.research_profile and request.research_profile.research_topics),
    )
    try:
        user = await repository.create(user)
    except DuplicateUserError:
        raise HTTPException(status_code=409, detail="Username or email already exists") from None
    return token_response(user)


@auth_router.post("/login", response_model=TokenResponse)
async def login(request: LoginRequest, repository: Repository):
    user = await repository.get_by_account(request.account)
    if user is None or not verify_password(request.password, user.password_hash):
        raise unauthorized()
    return token_response(user)


@auth_router.get("/me", response_model=UserResponse)
async def me(user: CurrentUser):
    return UserResponse.model_validate(user, from_attributes=True)


@auth_router.post("/onboarding", response_model=UserResponse)
async def onboarding(request: OnboardingRequest, user: CurrentUser, repository: Repository):
    changes = {} if request.skip else request.model_dump(exclude_unset=True, exclude={"skip", "topics"})
    if not request.skip and "topics" in request.model_fields_set and "research_topics" not in changes:
        changes["research_topics"] = request.topics
    try:
        user = await repository.complete_onboarding(user.id, changes)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid research profile") from exc
    return UserResponse.model_validate(user, from_attributes=True)
