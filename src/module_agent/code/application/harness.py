"""Bounded, deterministic follow-up search for weak repository evidence."""

import re
from collections.abc import Sequence

from module_agent.code.application.scoring import STOP_WORDS, RepositoryScoringService
from module_agent.code.domain.artifact import HarnessStepRecord
from module_agent.code.domain.errors import RepositoryEvidenceLookupError
from module_agent.code.domain.github_links import repository_key
from module_agent.code.domain.ports import RepositoryEvidenceToolPort
from module_agent.code.domain.repository import RepositoryCandidate
from module_agent.code.domain.request import CodePaperInput
from module_agent.shared.redaction import redact_sensitive_text


class BoundedRepositoryEvidenceHarness:
    """Find additional observations for the existing repository scorer."""

    def __init__(self, tool: RepositoryEvidenceToolPort, *, max_steps: int = 3) -> None:
        if not 1 <= max_steps <= 5:
            raise ValueError("max_steps must be between 1 and 5")
        self._tool = tool
        self._max_steps = max_steps

    async def run(
        self,
        paper: CodePaperInput,
        scored_candidates: Sequence[RepositoryCandidate],
        scorer: RepositoryScoringService,
        confidence_threshold: float,
        *,
        search_limit: int = 10,
    ) -> tuple[list[RepositoryCandidate], list[HarnessStepRecord]]:
        """Return the updated ranking and one audit record per attempted query."""
        if any(candidate.confidence >= confidence_threshold for candidate in scored_candidates):
            return list(scored_candidates), []

        queries = _targeted_queries(paper)[: self._max_steps]
        if not queries:
            return list(scored_candidates), []

        merged: dict[str, RepositoryCandidate] = {}
        for candidate in scored_candidates:
            _merge_candidate(merged, candidate)

        scored = list(scored_candidates)
        trace: list[HarnessStepRecord] = []
        empty_steps = 0
        for step, (action, query) in enumerate(queries, start=1):
            previous_count = len(merged)
            lookup_failed = False
            try:
                additions = await self._tool.search_by_query(query, limit=search_limit)
            except RepositoryEvidenceLookupError:
                additions = ()
                lookup_failed = True
            for candidate in additions[:search_limit]:
                # The scorer derives evidence from repository metadata and README content.
                _merge_candidate(merged, candidate.model_copy(update={"evidence": []}))

            new_candidates = len(merged) - previous_count
            empty_steps = 0 if new_candidates else empty_steps + 1
            scored = scorer.score_many(paper, list(merged.values()))
            best_confidence = scored[0].confidence if scored else 0.0
            record = HarnessStepRecord(
                step=step,
                action=action,
                query=redact_sensitive_text(query),
                new_candidates=new_candidates,
                best_confidence=best_confidence,
            )
            if scored and best_confidence >= confidence_threshold:
                record.stopped_reason = "confidence_threshold"
            elif lookup_failed:
                record.stopped_reason = "lookup_failed"
            elif empty_steps == 2:
                record.stopped_reason = "diminishing_returns"
            elif step == self._max_steps:
                record.stopped_reason = "max_steps"
            elif step == len(queries):
                record.stopped_reason = "queries_exhausted"
            trace.append(record)
            if record.stopped_reason:
                break

        return scored, trace


def _merge_candidate(
    merged: dict[str, RepositoryCandidate], candidate: RepositoryCandidate
) -> None:
    url = str(candidate.repository_url)
    key = repository_key(url) or url
    existing = merged.get(key)
    if existing is None:
        merged[key] = candidate
        return
    merged[key] = existing.model_copy(
        update={
            "readme_text": existing.readme_text or candidate.readme_text,
            "description": existing.description or candidate.description,
            "topics": list(dict.fromkeys([*existing.topics, *candidate.topics])),
            "default_branch": existing.default_branch or candidate.default_branch,
            "license_spdx": existing.license_spdx or candidate.license_spdx,
            "evidence": [*existing.evidence, *candidate.evidence],
        }
    )


def _targeted_queries(paper: CodePaperInput) -> list[tuple[str, str]]:
    title_words = re.findall(r"[^\W_]+", paper.title)
    title_terms = [word for word in title_words if word.casefold() not in STOP_WORDS]
    acronym = "".join(word[0] for word in title_terms[:8]).upper()
    doi = re.sub(
        r"^https?://(?:dx\.)?doi\.org/", "", (paper.doi or "").strip(), flags=re.I
    )
    method = paper.method_profile.core_method if paper.method_profile else None
    author = paper.authors[0].split()[-1] if paper.authors else ""
    title_fragment = " ".join(title_terms[:3])

    def phrase(value: str) -> str:
        text = " ".join(value.replace('"', " ").split())[:100].rstrip()
        return f'"{text}"' if text else ""

    options = (
        (
            "author_acronym",
            f"{phrase(author)} {phrase(acronym)}" if author and len(acronym) > 1 else "",
        ),
        ("doi", phrase(doi)),
        ("method_name", phrase(method or "")),
        (
            "title_terms",
            " ".join(phrase(term) for term in title_terms[:3])
            if len(title_terms) > 1
            else f'{phrase(paper.title)} "implementation"',
        ),
        (
            "author_title",
            f"{phrase(author)} {phrase(title_fragment)}" if author and title_fragment else "",
        ),
    )
    seen = {phrase(paper.title).casefold()}
    queries: list[tuple[str, str]] = []
    for action, query in options:
        if query and query.casefold() not in seen:
            queries.append((action, query))
            seen.add(query.casefold())
    return queries
