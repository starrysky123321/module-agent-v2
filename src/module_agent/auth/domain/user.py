from datetime import UTC, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator


class ResearchProfile(BaseModel):
    occupation: str = Field(default="", max_length=120)
    education: str = Field(default="", max_length=120)
    current_research: str = Field(default="", max_length=600)
    research_topics: list[str] = Field(default_factory=list, max_length=20)
    keywords: list[str] = Field(default_factory=list, max_length=100)
    excluded_keywords: list[str] = Field(default_factory=list, max_length=100)
    preferred_venues: list[str] = Field(default_factory=list, max_length=100)
    preferred_frameworks: list[str] = Field(default_factory=list, max_length=100)
    digest_enabled: bool = True
    digest_top_k: int = Field(default=8, ge=1, le=30)
    digest_per_topic_k: int = Field(default=3, ge=1, le=10)
    digest_require_code: bool = False
    include_preprints: bool = True
    require_code: bool = False
    personalization_enabled: bool = True
    timezone: str = "Asia/Shanghai"

    @field_validator(
        "research_topics", "keywords", "excluded_keywords", "preferred_venues", "preferred_frameworks"
    )
    @classmethod
    def clean_terms(cls, values: list[str]) -> list[str]:
        terms: dict[str, str] = {}
        for value in values:
            term = " ".join(value.split())
            if len(term) > 120:
                raise ValueError("Each term must be at most 120 characters")
            if term:
                terms.setdefault(term.casefold(), term)
        return list(terms.values())

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Use an IANA timezone such as Asia/Shanghai") from exc
        return value


class AgentUser(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    username: str
    email: str
    display_name: str
    password_hash: str
    onboarding_completed: bool = False
    research_profile: ResearchProfile = Field(default_factory=ResearchProfile)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
