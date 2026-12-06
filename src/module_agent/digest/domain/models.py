from datetime import datetime
from typing import Literal, Protocol

from pydantic import BaseModel, Field


class DigestPaperCandidate(BaseModel):
    # Historical field name. Papers without an arXiv ID use their namespaced source ID.
    arxiv_id: str
    title: str
    abstract: str
    authors: list[str]
    categories: list[str]
    published_at: datetime
    pdf_url: str | None = None
    landing_page_url: str | None = None
    github_urls: list[str] = Field(default_factory=list)
    source: str = "arxiv"
    doi: str | None = None
    venue: str | None = None
    formally_published: bool = False
    withdrawn: bool = False
    institutions: list[str] = Field(default_factory=list)
    author_ids: list[str] = Field(default_factory=list)
    institution_ids: list[str] = Field(default_factory=list)


class DigestItem(BaseModel):
    arxiv_id: str
    title: str
    authors: list[str]
    published_at: datetime
    pdf_url: str | None = None
    landing_page_url: str | None = None
    github_urls: list[str] = Field(default_factory=list)
    has_code: bool
    relevance_score: float
    matched_terms: list[str]
    feature_tags: list[str] = Field(default_factory=list)
    why_recommended: str
    paper_summary: str | None = None
    summary_source: Literal["abstract", "llm"] | None = None
    selected_for_repro: bool = False
    topic: str = ""
    related_topics: list[str] = Field(default_factory=list)
    source: str = "arxiv"
    doi: str | None = None
    venue: str | None = None
    formally_published: bool = False
    institutions: list[str] = Field(default_factory=list)
    paper_keys: list[str] = Field(default_factory=list)
    reason_source: Literal["rules", "llm"] = "rules"
    reason_evidence: str | None = None


class PaperExplanation(BaseModel):
    paper_id: str
    summary: str = Field(min_length=12, max_length=240)
    reason: str | None = Field(max_length=200)
    evidence_excerpt: str = Field(min_length=12, max_length=400)


class ResearchDigestReport(BaseModel):
    digest_id: str
    user_id: str
    digest_date: str
    topics_queried: list[str]
    total_fetched: int
    items: list[DigestItem]
    markdown_summary: str
    created_at: datetime


class PaperFeedFetcher(Protocol):
    async def fetch_recent(self, queries: list[str], max_results: int = 25) -> list[DigestPaperCandidate]: ...


class DigestRepository(Protocol):
    async def save(self, report: ResearchDigestReport) -> ResearchDigestReport: ...
    async def get(self, digest_id: str, *, for_update: bool = False) -> ResearchDigestReport | None: ...
    async def list_by_user(self, user_id: str, limit: int = 10) -> list[ResearchDigestReport]: ...
    async def get_for_day(self, user_id: str, digest_date: str) -> ResearchDigestReport | None: ...
