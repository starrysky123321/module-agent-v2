"""Replay manually labelled repository candidates using the production scorer."""

import json
from pathlib import Path

from module_agent.code.application.scoring import RepositoryScoringService
from module_agent.code.domain.repository import (
    RepositoryCandidate,
    RepositoryEvidence,
    RepositoryEvidenceType,
    RepositoryOrigin,
)
from module_agent.code.domain.request import CodePaperInput

FIXTURES = Path(__file__).resolve().parents[1] / "eval" / "repository-matches.json"
THRESHOLD = 0.7  # Code Agent's default confidence gate.


def build_candidate(row: dict) -> RepositoryCandidate:
    full_name = row["full_name"]
    evidence = []
    if mention_url := row.get("mention_url"):
        evidence.append(
            RepositoryEvidence(
                evidence_type=RepositoryEvidenceType.PAPER_URL,
                description="Candidate appeared as a link in the paper or its publisher page",
                source_url=mention_url,
                weight=0.95,  # Old link weight, capped by the current scorer.
            )
        )
    return RepositoryCandidate(
        full_name=full_name,
        repository_url=f"https://github.com/{full_name}",
        owner_login=full_name.split("/", 1)[0],
        description=row["description"],
        readme_text=row.get("readme_text"),
        evidence=evidence,
    )


def main() -> None:
    fixtures = json.loads(FIXTURES.read_text(encoding="utf-8"))
    scorer = RepositoryScoringService()
    results = []
    negative_pairs = false_attributions = incorrect_selections = 0
    naive_top_star_incorrect = 0

    for fixture in fixtures:
        paper = CodePaperInput.model_validate(fixture["paper"])
        raw_candidates = fixture["candidates"]
        labels = {row["full_name"]: row["label"] for row in raw_candidates}

        # Baseline: naive highest-star selection (common LLM/web-search failure mode).
        naive_choice = (
            max(raw_candidates, key=lambda r: r.get("stars", 0))["full_name"]
            if raw_candidates
            else None
        )
        expected = fixture["expected_repository"]
        naive_top_star_incorrect += naive_choice != expected

        candidates = scorer.score_many(
            paper, [build_candidate(row) for row in raw_candidates]
        )
        selected = (
            candidates[0].full_name
            if candidates and candidates[0].confidence >= THRESHOLD
            else None
        )
        incorrect_selections += selected != expected
        for candidate in candidates:
            if labels[candidate.full_name] != "official":
                negative_pairs += 1
                false_attributions += candidate.origin in {
                    RepositoryOrigin.AUTHOR,
                    RepositoryOrigin.OFFICIAL,
                }
        results.append(
            {
                "id": fixture["id"],
                "selected": selected,
                "naive_top_star": naive_choice,
                "expected": expected,
                "candidates": [
                    {
                        "repository": candidate.full_name,
                        "confidence": round(candidate.confidence, 4),
                        "origin": candidate.origin,
                        "label": labels[candidate.full_name],
                    }
                    for candidate in candidates
                ],
            }
        )

    total = len(results)
    scorer_accuracy = round((total - incorrect_selections) / total, 4) if total else 0.0
    naive_accuracy = round((total - naive_top_star_incorrect) / total, 4) if total else 0.0

    print(
        json.dumps(
            {
                "confidence_threshold": THRESHOLD,
                "paper_cases": total,
                "module_agent_accuracy": scorer_accuracy,
                "naive_top_star_accuracy": naive_accuracy,
                "incorrect_selections": incorrect_selections,
                "naive_top_star_incorrect": naive_top_star_incorrect,
                "negative_candidate_pairs": negative_pairs,
                "incorrect_official_or_author_attributions": false_attributions,
                "cases": results,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if incorrect_selections or false_attributions:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
