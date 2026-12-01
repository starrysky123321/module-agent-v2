import asyncio
from unittest.mock import AsyncMock

from module_agent.code.application.discovery import discover_and_score_repositories
from module_agent.code.application.harness import BoundedRepositoryEvidenceHarness
from module_agent.code.application.scoring import RepositoryScoringService
from module_agent.code.domain.artifact import RepositoryAbstentionReason
from module_agent.code.domain.repository import RepositoryCandidate, RepositoryOrigin
from module_agent.code.domain.request import CodePaperInput
from module_agent.mcp.tools import ResearchToolkit, VerifyRepositoryToolInput


class _StubSearcher:
    def __init__(self, initial: list[RepositoryCandidate], followup: list[RepositoryCandidate]) -> None:
        self._initial = initial
        self._followup = followup
        self.queries: list[str] = []

    async def search(self, paper: CodePaperInput, *, limit: int = 10) -> list[RepositoryCandidate]:
        return list(self._initial[:limit])

    async def search_by_query(self, query: str, *, limit: int = 10) -> list[RepositoryCandidate]:
        self.queries.append(query)
        return list(self._followup[:limit])


def test_mcp_verify_matches_shared_discovery_pipeline_with_harness() -> None:
    async def run() -> None:
        weak_candidate = RepositoryCandidate(
            repository_url="https://github.com/random/mention",
            full_name="random/mention",
            owner_login="random",
            description="Unrelated notes",
            origin=RepositoryOrigin.UNKNOWN,
        )
        strong_candidate = RepositoryCandidate(
            repository_url="https://github.com/google-research/dropedge",
            full_name="google-research/dropedge",
            owner_login="google-research",
            description="Official implementation of DropEdge",
            readme_text=(
                "Official implementation of DropEdge: Towards Deep Graph Convolutional Networks "
                "on Node Classification. DOI: 10.48550/arXiv.1907.10903"
            ),
            origin=RepositoryOrigin.UNKNOWN,
        )

        searcher_a = _StubSearcher([weak_candidate], [strong_candidate])
        searcher_b = _StubSearcher([weak_candidate], [strong_candidate])
        scorer = RepositoryScoringService()

        paper = CodePaperInput(
            paper_id=1,
            source="mcp",
            source_id="10.48550/arXiv.1907.10903",
            title="DropEdge: Towards Deep Graph Convolutional Networks on Node Classification",
            authors=["Yu Rong", "Wenbing Huang"],
            doi="10.48550/arXiv.1907.10903",
        )
        shared = await discover_and_score_repositories(
            paper,
            searcher=searcher_a,
            scorer=scorer,
            confidence_threshold=0.7,
            search_limit=5,
            evidence_harness=BoundedRepositoryEvidenceHarness(searcher_a),
        )

        toolkit = ResearchToolkit(
            search_service=AsyncMock(),
            relevance_scorer=AsyncMock(),
            repository_searcher=searcher_b,
            repository_scorer=scorer,
            repository_analyzer=AsyncMock(),
            reproduction_planner=AsyncMock(),
            evidence_harness=BoundedRepositoryEvidenceHarness(searcher_b),
        )
        mcp_result = await toolkit.verify_paper_repository(
            VerifyRepositoryToolInput(
                title=paper.title,
                authors=paper.authors,
                doi=paper.doi,
                confidence_threshold=0.7,
                search_limit=5,
            )
        )

        assert shared.trusted_found is True
        assert mcp_result["trusted_repository_found"] is True
        assert mcp_result["abstention_reason"] is None
        assert shared.best_candidate is not None
        assert mcp_result["recommended_repository"]["full_name"] == shared.best_candidate.full_name
        assert len(mcp_result["evidence_harness_trace"]) == len(shared.harness_trace) >= 1
        assert mcp_result["evidence_harness_trace"][-1]["stopped_reason"] == "confidence_threshold"

    asyncio.run(run())


def test_mcp_verify_reports_abstention_reason_when_harness_finds_no_trusted_repo() -> None:
    async def run() -> None:
        searcher = _StubSearcher([], [])
        toolkit = ResearchToolkit(
            search_service=AsyncMock(),
            relevance_scorer=AsyncMock(),
            repository_searcher=searcher,
            repository_scorer=RepositoryScoringService(),
            repository_analyzer=AsyncMock(),
            reproduction_planner=AsyncMock(),
            evidence_harness=BoundedRepositoryEvidenceHarness(searcher),
        )
        mcp_result = await toolkit.verify_paper_repository(
            VerifyRepositoryToolInput(
                title="Pure Theoretical Paper Without Code",
                authors=["Ada Lovelace"],
                confidence_threshold=0.7,
            )
        )
        assert mcp_result["trusted_repository_found"] is False
        assert mcp_result["recommended_repository"] is None
        assert mcp_result["abstention_reason"] == RepositoryAbstentionReason.INSUFFICIENT_EVIDENCE.value
        assert len(mcp_result["evidence_harness_trace"]) >= 1

    asyncio.run(run())
