import asyncio
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from module_agent.bootstrap.factories.code_agent import build_code_agent
from module_agent.code.adapters.workspace import LocalCodeWorkspace
from module_agent.code.application.agent import CodeAgent
from module_agent.code.application.harness import BoundedRepositoryEvidenceHarness
from module_agent.code.application.scoring import RepositoryScoringService
from module_agent.code.domain.artifact import (
    CodeArtifact,
    CodeArtifactOrigin,
    CodeArtifactStatus,
    RepositoryAbstentionReason,
    RepositoryCheckout,
    ReproductionPlan,
)
from module_agent.code.domain.errors import RepositoryEvidenceLookupError
from module_agent.code.domain.ports import (
    RepositoryFetcher,
    RepositorySearcher,
    ReproductionPlanner,
)
from module_agent.code.domain.repository import (
    RepositoryCandidate,
    RepositoryEvidence,
    RepositoryEvidenceType,
    RepositoryOrigin,
)
from module_agent.code.domain.request import CodeAgentRequest, CodePaperInput
from module_agent.literature.domain.method import PaperMethodProfile
from module_agent.shared.llm.qwen_client import QwenClientManager
from module_agent.validation.domain.report import (
    ValidationCheck,
    ValidationCheckKind,
    ValidationCheckStatus,
    ValidationReport,
    ValidationStatus,
)
from module_agent.validation.domain.request import ValidationMode
from module_agent.workflow.report import render_verification_report_markdown


@pytest.fixture
def paper() -> CodePaperInput:
    return CodePaperInput(
        paper_id=1,
        source="openalex",
        source_id="W1",
        title="Reliable Graph Learning",
        authors=["Alice Zhang"],
        doi="https://doi.org/10.1000/graph.1",
        method_profile=PaperMethodProfile(
            source="openalex", source_id="W1", core_method="GraphFlow", confidence=0.9
        ),
    )


def _candidate(
    full_name: str, *, readme: str | None = None, url: str | None = None
) -> RepositoryCandidate:
    return RepositoryCandidate.model_validate(
        {
            "full_name": full_name,
            "owner_login": full_name.split("/")[0],
            "repository_url": url or f"https://github.com/{full_name}",
            "readme_text": readme,
        }
    )


class _EvidenceTool:
    def __init__(self, *batches: Sequence[RepositoryCandidate]) -> None:
        self.batches = iter(batches)
        self.calls: list[tuple[str, int]] = []

    async def search_by_query(self, query: str, *, limit: int) -> Sequence[RepositoryCandidate]:
        self.calls.append((query, limit))
        return next(self.batches)


def test_first_step_stops_at_the_confidence_threshold(paper: CodePaperInput) -> None:
    author_repo = _candidate("alicezhang/graph", readme="DOI: 10.1000/graph.1")
    tool = _EvidenceTool([author_repo])

    scored, trace = asyncio.run(
        BoundedRepositoryEvidenceHarness(tool).run(
            paper, [], RepositoryScoringService(), 0.7, search_limit=4
        )
    )

    assert tool.calls == [('"Zhang" "RGL"', 4)]
    assert scored[0].origin is RepositoryOrigin.AUTHOR
    assert scored[0].confidence == 0.7
    assert [step.model_dump() for step in trace] == [
        {
            "step": 1,
            "action": "author_acronym",
            "query": '"Zhang" "RGL"',
            "new_candidates": 1,
            "best_confidence": 0.7,
            "stopped_reason": "confidence_threshold",
        }
    ]


def test_initial_candidate_at_threshold_skips_lookup(paper: CodePaperInput) -> None:
    scorer = RepositoryScoringService()
    scored = scorer.score_many(
        paper, [_candidate("alicezhang/graph", readme="DOI: 10.1000/graph.1")]
    )
    tool = _EvidenceTool()

    result = asyncio.run(BoundedRepositoryEvidenceHarness(tool).run(paper, scored, scorer, 0.7))

    assert result == (scored, [])
    assert tool.calls == []


def test_two_consecutive_steps_without_new_repositories_stop_search(paper: CodePaperInput) -> None:
    original = _candidate("example/unrelated")
    duplicate = _candidate(
        "Example/Unrelated", url="https://www.github.com/Example/Unrelated.git/tree/main"
    )
    scorer = RepositoryScoringService()
    initial = scorer.score_many(paper, [original])
    tool = _EvidenceTool([duplicate], [])

    scored, trace = asyncio.run(
        BoundedRepositoryEvidenceHarness(tool).run(paper, initial, scorer, 0.7)
    )

    assert scored == initial
    assert len(tool.calls) == 2
    assert [step.new_candidates for step in trace] == [0, 0]
    assert [step.stopped_reason for step in trace] == [None, "diminishing_returns"]


def test_duplicate_readme_can_supply_missing_evidence(paper: CodePaperInput) -> None:
    scorer = RepositoryScoringService()
    original = _candidate("alicezhang/graph")
    duplicate = _candidate("AliceZhang/Graph", readme="DOI: 10.1000/graph.1")
    initial = scorer.score_many(paper, [original])
    tool = _EvidenceTool([duplicate])

    scored, trace = asyncio.run(
        BoundedRepositoryEvidenceHarness(tool).run(paper, initial, scorer, 0.7)
    )

    assert len(scored) == 1
    assert scored[0].repository_url == original.repository_url
    assert scored[0].confidence == 0.7
    assert trace[0].new_candidates == 0
    assert trace[0].stopped_reason == "confidence_threshold"


@pytest.mark.parametrize("max_steps", [0, 6])
def test_step_budget_must_be_in_range(max_steps: int) -> None:
    with pytest.raises(ValueError, match="max_steps must be between 1 and 5"):
        BoundedRepositoryEvidenceHarness(_EvidenceTool(), max_steps=max_steps)


@pytest.mark.parametrize("max_steps", [1, 3, 5])
def test_scorer_gate_and_step_budget(paper: CodePaperInput, max_steps: int) -> None:
    unscored = [
        _candidate(f"example/unrelated-{index}").model_copy(
            update={
                "confidence": 1.0,
                "origin": RepositoryOrigin.OFFICIAL,
                "evidence": [
                    RepositoryEvidence(
                        evidence_type=RepositoryEvidenceType.DOI,
                        description="Provider-supplied score without supporting text",
                        weight=1.0,
                    )
                ],
            }
        )
        for index in range(max_steps)
    ]
    tool = _EvidenceTool(*([candidate] for candidate in unscored))

    scored, trace = asyncio.run(
        BoundedRepositoryEvidenceHarness(tool, max_steps=max_steps).run(
            paper, [], RepositoryScoringService(), 0.7
        )
    )

    assert len(tool.calls) == len(scored) == len(trace) == max_steps
    assert all(candidate.confidence == 0 for candidate in scored)
    assert all(candidate.origin is RepositoryOrigin.UNKNOWN for candidate in scored)
    assert all(candidate.evidence == [] for candidate in scored)
    assert all(step.new_candidates == 1 and step.best_confidence == 0 for step in trace)
    assert trace[-1].stopped_reason == "max_steps"


def test_factory_agent_persists_trace_and_renders_markdown(
    paper: CodePaperInput, tmp_path: Path
) -> None:
    def github(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == "/search/repositories":
            if request.url.params["q"] == '"Reliable Graph Learning" in:name,description,readme':
                return httpx.Response(200, json={"items": []})
            assert request.url.params["q"] == '"Zhang" "RGL" in:name,description,readme'
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "full_name": "alicezhang/graph",
                            "html_url": "https://github.com/alicezhang/graph",
                            "owner": {"login": "alicezhang"},
                        }
                    ]
                },
            )
        assert request.url.path == "/repos/alicezhang/graph/readme"
        return httpx.Response(200, text="DOI: 10.1000/graph.1")

    checkout = RepositoryCheckout.model_validate(
        {
            "repository_url": "https://github.com/alicezhang/graph",
            "commit_sha": "a" * 40,
            "local_path": str(tmp_path),
        }
    )
    fetcher = AsyncMock(spec=RepositoryFetcher)
    fetcher.fetch.return_value = checkout

    async def run() -> CodeArtifact:
        async with httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(github)
        ) as github_client:
            agent = build_code_agent(
                github_client=github_client,
                qwen_client_manager=MagicMock(spec=QwenClientManager),
                qwen_model="fixture",
                workspace_root=tmp_path,
            )
            agent.fetcher = fetcher
            (artifact,) = await agent.run(CodeAgentRequest(literature_run_id=7, papers=[paper]))
            return CodeArtifact.model_validate_json(artifact.model_dump_json())

    artifact = asyncio.run(run())

    fetcher.fetch.assert_awaited_once()
    assert artifact.status is CodeArtifactStatus.REPOSITORY_READY
    assert artifact.origin is CodeArtifactOrigin.AUTHOR
    assert artifact.confidence == 0.7
    assert len(artifact.evidence_harness_trace) == 1
    report = ValidationReport(
        literature_run_id=7,
        paper_id=paper.paper_id,
        artifact_origin=artifact.origin,
        artifact_status=artifact.status,
        mode=ValidationMode.STATIC,
        status=ValidationStatus.PASSED,
        checks=[
            ValidationCheck(
                kind=ValidationCheckKind.GIT_COMMIT,
                status=ValidationCheckStatus.PASSED,
                summary="Checked the pinned commit",
            )
        ],
    )
    markdown = render_verification_report_markdown(paper, artifact, report)

    assert "## Evidence-gap search" in markdown
    assert r"**Step 1** · author\_acronym" in markdown
    assert 'Query · "Zhang" "RGL"' in markdown
    assert "New candidates · 1" in markdown
    assert "Best confidence · 0.7" in markdown
    assert r"Stop reason · confidence\_threshold" in markdown

    legacy = CodeArtifact.model_validate(artifact.model_dump(exclude={"evidence_harness_trace"}))
    assert legacy.evidence_harness_trace == []
    assert "## Evidence-gap search" not in render_verification_report_markdown(paper, legacy, report)


def test_failed_lookup_preserves_abstention_and_records_the_attempt(
    paper: CodePaperInput, tmp_path: Path
) -> None:
    searcher = AsyncMock(spec=RepositorySearcher)
    searcher.search.return_value = [_candidate("alicezhang/unrelated")]
    tool = _EvidenceTool()
    tool.search_by_query = AsyncMock(side_effect=RepositoryEvidenceLookupError("rate limited"))
    fetcher = AsyncMock(spec=RepositoryFetcher)
    planner = AsyncMock(spec=ReproductionPlanner)
    planner.plan.return_value = ReproductionPlan(
        research_problem="Graph learning", implementation_steps=["Implement the method"]
    )
    agent = CodeAgent(
        searcher=searcher,
        fetcher=fetcher,
        planner=planner,
        workspace=LocalCodeWorkspace(root=tmp_path),
        evidence_harness=BoundedRepositoryEvidenceHarness(tool),
    )

    (artifact,) = asyncio.run(agent.run(CodeAgentRequest(literature_run_id=7, papers=[paper])))

    fetcher.fetch.assert_not_awaited()
    assert artifact.status is CodeArtifactStatus.REPRODUCTION_PLANNED
    assert artifact.abstention_reason is RepositoryAbstentionReason.INSUFFICIENT_EVIDENCE
    assert artifact.confidence == 0.15
    assert len(artifact.evidence_harness_trace) == 1
    assert artifact.evidence_harness_trace[0].stopped_reason == "lookup_failed"


def test_bibtex_citation_only_readme_is_capped_below_threshold() -> None:
    paper = CodePaperInput(
        paper_id=99,
        source="arxiv",
        source_id="1810.04805",
        title="BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding",
        authors=["Jacob Devlin", "Ming-Wei Chang"],
        doi="10.48550/arXiv.1810.04805",
    )
    citing_repo = RepositoryCandidate.model_validate(
        {
            "full_name": "someone/emotion-dataset",
            "repository_url": "https://github.com/someone/emotion-dataset",
            "owner_login": "someone",
            "description": "Indonesian emotion classification dataset",
            "readme_text": (
                "## References\n"
                "BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding. "
                "DOI: 10.48550/arXiv.1810.04805"
            ),
        }
    )

    scored = RepositoryScoringService().score(paper, citing_repo)

    assert scored.origin is RepositoryOrigin.UNKNOWN
    assert scored.confidence == 0.6


def test_bibtex_cap_remains_consistent_on_rescoring_and_rejects_negated_claim() -> None:
    paper = CodePaperInput(
        paper_id=100,
        source="arxiv",
        source_id="1810.04805",
        title="BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding",
        authors=["Jacob Devlin", "Ming-Wei Chang"],
        doi="10.48550/arXiv.1810.04805",
    )
    citing_repo = RepositoryCandidate.model_validate(
        {
            "full_name": "someone/not-official-bert",
            "repository_url": "https://github.com/someone/not-official-bert",
            "owner_login": "someone",
            "description": "Downstream sentiment benchmark",
            "readme_text": (
                "This is not the official implementation of "
                "BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding. "
                "DOI: 10.48550/arXiv.1810.04805"
            ),
        }
    )
    scorer = RepositoryScoringService()
    first = scorer.score(paper, citing_repo)
    second = scorer.score(paper, first)

    assert first.confidence == 0.6
    assert second.confidence == 0.6
    assert second.origin is RepositoryOrigin.UNKNOWN


def test_pdf_period_newline_footnote_is_not_glued_into_repo_name() -> None:
    from module_agent.code.domain.github_links import declared_implementation_links

    pdf_excerpt = (
        "Our code and pre-trained models are publicly available at "
        "https://github.com/liuzhuang13/DenseNet.\n1 In addition, "
        "the code is available at https://github.com/google-research/bert.\n2"
    )
    links = declared_implementation_links(pdf_excerpt)

    assert "https://github.com/liuzhuang13/DenseNet" in links
    assert "https://github.com/google-research/bert" in links
