"""Shared repository discovery, scoring, evidence-gap search, and abstention."""

from dataclasses import dataclass, field

from module_agent.code.application.harness import BoundedRepositoryEvidenceHarness
from module_agent.code.application.scoring import RepositoryScoringService
from module_agent.code.domain.artifact import (
    HarnessStepRecord,
    RepositoryAbstentionReason,
)
from module_agent.code.domain.ports import RepositorySearcher
from module_agent.code.domain.repository import RepositoryCandidate
from module_agent.code.domain.request import CodePaperInput


@dataclass(slots=True)
class RepositoryDiscoveryResult:
    """Unified output shared by CodeAgent and MCP repository verification."""

    scored_candidates: list[RepositoryCandidate]
    trusted_candidates: list[RepositoryCandidate]
    best_candidate: RepositoryCandidate | None
    trusted_found: bool
    abstention_reason: RepositoryAbstentionReason | None = None
    harness_trace: list[HarnessStepRecord] = field(default_factory=list)


async def discover_and_score_repositories(
    paper: CodePaperInput,
    *,
    searcher: RepositorySearcher,
    scorer: RepositoryScoringService,
    confidence_threshold: float,
    search_limit: int = 10,
    evidence_harness: BoundedRepositoryEvidenceHarness | None = None,
) -> RepositoryDiscoveryResult:
    """Run the canonical 4-step pipeline: discover -> score -> harness -> abstain."""
    candidates = await searcher.search(paper, limit=search_limit)
    scored_candidates = scorer.score_many(paper, candidates)
    harness_trace: list[HarnessStepRecord] = []
    if evidence_harness is not None:
        scored_candidates, harness_trace = await evidence_harness.run(
            paper,
            scored_candidates,
            scorer,
            confidence_threshold,
            search_limit=search_limit,
        )

    best = scored_candidates[0] if scored_candidates else None
    trusted = [
        candidate
        for candidate in scored_candidates
        if candidate.confidence >= confidence_threshold
    ]
    trusted_found = bool(trusted)
    abstention_reason = (
        None if trusted_found else RepositoryAbstentionReason.INSUFFICIENT_EVIDENCE
    )
    return RepositoryDiscoveryResult(
        scored_candidates=scored_candidates,
        trusted_candidates=trusted,
        best_candidate=best,
        trusted_found=trusted_found,
        abstention_reason=abstention_reason,
        harness_trace=harness_trace,
    )
