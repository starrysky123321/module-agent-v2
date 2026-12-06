import asyncio
from datetime import UTC, datetime, timedelta
from math import log10
from typing import Any
from urllib.parse import urlparse

from module_agent.digest.adapters.arxiv import GITHUB
from module_agent.digest.domain.models import DigestPaperCandidate
from module_agent.literature.adapters.sources.http_client import literature_http_client_manager
from module_agent.literature.adapters.sources.openalex import parse_work, search_openalex_works
from module_agent.literature.domain.normalization import normalize_arxiv_id
from module_agent.literature.domain.search import SearchRequest
from module_agent.shared.config import app_settings


def parse_openalex_candidate(work: dict[str, Any]) -> DigestPaperCandidate | None:
    paper = parse_work(work)
    if paper.publication_date is None or paper.title == "Untitled":
        return None
    locations = [work.get("primary_location") or {}, work.get("best_oa_location") or {}, *(work.get("locations") or [])]
    formal = next((
        location for location in locations
        if (location.get("source") or {}).get("type") in {"journal", "conference"}
        and (location.get("is_published") or location.get("version") == "publishedVersion")
    ), None)
    authorships = work.get("authorships") or []
    institutions = [institution for authorship in authorships for institution in authorship.get("institutions", [])]
    arxiv_id = next((
        identifier for value in (
            paper.doi, paper.landing_page_url, paper.pdf_url,
            *(location.get("landing_page_url") for location in locations),
        )
        if (identifier := normalize_arxiv_id(value))
    ), None)
    return DigestPaperCandidate(
        arxiv_id=arxiv_id or f"openalex:{paper.source_id.rsplit('/', 1)[-1]}",
        source="openalex", title=paper.title, abstract=paper.abstract or "", authors=paper.authors,
        categories=[], published_at=datetime.combine(paper.publication_date, datetime.min.time(), UTC),
        pdf_url=paper.pdf_url,
        landing_page_url=(formal or {}).get("landing_page_url") or paper.landing_page_url or paper.source_id,
        doi=paper.doi,
        venue=(formal.get("source") or {}).get("display_name") if formal else None,
        formally_published=formal is not None,
        withdrawn=bool(paper.integrity and paper.integrity.blocked),
        institutions=list(dict.fromkeys(item["display_name"] for item in institutions if item.get("display_name"))),
        author_ids=list(dict.fromkeys(item["author"]["id"] for item in authorships if (item.get("author") or {}).get("id"))),
        institution_ids=list(dict.fromkeys(item["id"] for item in institutions if item.get("id"))),
        github_urls=list(dict.fromkeys(url.rstrip(".,;:") for url in GITHUB.findall(paper.abstract or ""))),
    )


class OpenAlexFeedFetcher:
    def __init__(self) -> None:
        self._requests = asyncio.Semaphore(4)

    async def _search(self, query: str, max_results: int, *, formal: bool = False) -> list[dict[str, Any]]:
        today = datetime.now(UTC).date()
        async with self._requests:
            request = SearchRequest(
                topic=query, description=query, start_date=today - timedelta(days=7),
                end_date=today, keywords=[], max_results=min(100, max_results),
            )
            filters = ("primary_location.source.type:journal|conference",) if formal else ()
            return await search_openalex_works(request, extra_filters=filters, extra_fields=("locations",))

    async def fetch_recent(self, queries: list[str], max_results: int = 25) -> list[DigestPaperCandidate]:
        if not queries:
            return []
        search = [self._search(query, max_results) for query in queries]
        search.append(self._search(queries[-1], min(15, max_results), formal=True))
        results = await asyncio.gather(*search, return_exceptions=True)
        works: dict[str, DigestPaperCandidate] = {}
        if results and all(isinstance(result, BaseException) for result in results):
            error = results[0]
            if isinstance(error, BaseException):
                raise error
        for result in results:
            if isinstance(result, BaseException):
                continue
            for work in result:
                if candidate := parse_openalex_candidate(work):
                    works[candidate.arxiv_id] = candidate
        return list(works.values())


class OpenAlexResearchSignals:
    """Small, capped bibliometric signals for papers already on the shortlist."""

    async def scores(self, papers: list[DigestPaperCandidate]) -> dict[str, float]:
        authors = [identifier for paper in papers for identifier in paper.author_ids[:3]]
        institutions = [identifier for paper in papers for identifier in paper.institution_ids[:3]]
        author_stats, institution_stats = await asyncio.gather(
            self._lookup("authors", authors, "id,summary_stats"),
            self._lookup("institutions", institutions, "id,cited_by_count,works_count"),
        )
        return {
            paper.arxiv_id: min(0.12, max((
                float((author_stats.get(identifier, {}).get("summary_stats") or {}).get("h_index") or 0) / 500
                for identifier in paper.author_ids[:3]
            ), default=0.0)) + min(0.08, max((
                log10(1 + (institution_stats.get(identifier, {}).get("cited_by_count", 0) or 0)
                      / max(1, institution_stats.get(identifier, {}).get("works_count", 0) or 0)) / 40
                for identifier in paper.institution_ids[:3]
            ), default=0.0))
            for paper in papers
        }

    async def _lookup(self, kind: str, identifiers: list[str], fields: str) -> dict[str, dict[str, Any]]:
        ids = list(dict.fromkeys(urlparse(identifier).path.lstrip("/") for identifier in identifiers))[:50]
        if not ids:
            return {}
        params = {"filter": f"openalex:{'|'.join(ids)}", "select": fields, "per_page": str(len(ids))}
        if app_settings.openalex_api_key:
            params["api_key"] = app_settings.openalex_api_key
        try:
            async with asyncio.timeout(8):
                response = await literature_http_client_manager.get_client().get(
                    f"https://api.openalex.org/{kind}", params=params,
                )
                response.raise_for_status()
                return {entry["id"]: entry for entry in response.json().get("results", [])}
        except Exception:
            return {}
