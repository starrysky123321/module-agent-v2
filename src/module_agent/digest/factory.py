from sqlalchemy.ext.asyncio import AsyncSession

from module_agent.bootstrap.factories.integrity import build_paper_integrity_service
from module_agent.bootstrap.factories.query_planner import build_literature_query_planner
from module_agent.bootstrap.factories.relevance_scorer import build_paper_relevance_scorer
from module_agent.digest.adapters.arxiv import ArxivFeedFetcher
from module_agent.digest.adapters.database.repository import SqlAlchemyDigestRepository
from module_agent.digest.adapters.openalex import OpenAlexFeedFetcher, OpenAlexResearchSignals
from module_agent.digest.adapters.reasons import QwenDigestReasons
from module_agent.digest.adapters.recall import SharedDigestFeed
from module_agent.digest.application.service import ResearchDigestService
from module_agent.memory.adapters.database.repository import SqlAlchemyMemoryRepository
from module_agent.memory.application.service import MemoryService
from module_agent.shared.config import app_settings
from module_agent.shared.llm.qwen_client import qwen_client_manager
from module_agent.venue_catalog.adapters.database.repository import SqlAlchemyVenueRepository
from module_agent.venue_catalog.application.quality import VenueQualityService


def build_digest_feed() -> SharedDigestFeed:
    return SharedDigestFeed(ArxivFeedFetcher(), OpenAlexFeedFetcher())


def build_digest_service(session: AsyncSession, feed: SharedDigestFeed) -> ResearchDigestService:
    has_qwen = bool(app_settings.qwen_api_key.strip() and app_settings.qwen_base_url.strip())
    model = app_settings.qwen_model
    timeout = min(12, app_settings.qwen_call_timeout_seconds)
    return ResearchDigestService(
        MemoryService(SqlAlchemyMemoryRepository(session)), feed, SqlAlchemyDigestRepository(session),
        planner=build_literature_query_planner(
            "qwen" if has_qwen else "rule", model, qwen_client_manager, timeout,
        ),
        relevance=build_paper_relevance_scorer("qwen", model, qwen_client_manager, timeout) if has_qwen else None,
        integrity=build_paper_integrity_service(),
        reasons=QwenDigestReasons(qwen_client_manager.get_client(), model, timeout) if has_qwen else None,
        research_signals=OpenAlexResearchSignals(),
        venue_quality=VenueQualityService(SqlAlchemyVenueRepository(session)),
    )
