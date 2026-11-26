from module_agent.literature.application.catalog import PaperCatalogService
from module_agent.literature.application.deduplication import deduplicate_papers
from module_agent.literature.application.integrity import PaperIntegrityService
from module_agent.literature.application.search import LiteratureSearchService
from module_agent.literature.domain.integrity import merge_integrity, title_integrity
from module_agent.literature.domain.method import PaperMethodExtractor
from module_agent.literature.domain.paper import Paper
from module_agent.literature.domain.query import LiteratureQueryPlanner
from module_agent.literature.domain.ranking import (
    PaperRelevanceAssessment,
    PaperRelevanceScorer,
)
from module_agent.literature.domain.llm_metric import LlmCallMetric
from module_agent.literature.domain.search import (
    LiteratureBundle,
    PaperSearchResult,
    SearchRequest,
    SourceSearchMetric,
)
from module_agent.venue_catalog.application.quality import VenueQualityService


class LiteratureAgent:
    """Plan, search and enrich papers in a single asynchronous pipeline."""

    def __init__(
        self,
        search_service: LiteratureSearchService,
        venue_quality_service: VenueQualityService,
        query_planner: LiteratureQueryPlanner,
        relevance_scorer: PaperRelevanceScorer,
        paper_catalog_service: PaperCatalogService | None = None,
        method_extractor: PaperMethodExtractor | None = None,
        integrity_service: PaperIntegrityService | None = None,
    ) -> None:
        self.search_service = search_service
        self.venue_quality_service = venue_quality_service
        self.query_planner = query_planner
        self.relevance_scorer = relevance_scorer
        self.paper_catalog_service = paper_catalog_service
        self.method_extractor = method_extractor
        self.integrity_service = integrity_service

    async def run(self, request: SearchRequest) -> LiteratureBundle:
        plan = await self.query_planner.plan(request)
        warnings = list(plan.warnings)
        llm_metrics = list(plan.llm_metrics)
        papers, source_metrics = await self._search(
            request, plan.search_queries, warnings
        )
        candidates = deduplicate_papers(papers)
        selected, assessments = await self._select_papers(
            request,
            plan.search_queries,
            candidates,
            warnings,
            llm_metrics,
        )

        profiles = []
        if self.method_extractor is not None:
            extraction = await self.method_extractor.extract_many(request, selected)
            profiles = extraction.profiles
            warnings.extend(extraction.warnings)
            llm_metrics.extend(extraction.llm_metrics)

        persisted = await self._persist_papers(selected)
        return LiteratureBundle(
            request=request,
            search_queries=plan.search_queries,
            candidates=candidates,
            selected_papers=selected,
            relevance_assessments=assessments,
            persisted_papers=persisted,
            warnings=list(dict.fromkeys(warnings)),
            source_metrics=source_metrics,
            method_profiles=profiles,
            llm_metrics=llm_metrics,
        )

    async def _search(
        self,
        request: SearchRequest,
        queries: list[str],
        warnings: list[str],
    ) -> tuple[list[PaperSearchResult], list[SourceSearchMetric]]:
        candidates: list[PaperSearchResult] = []
        metrics: list[SourceSearchMetric] = []
        for query in queries:
            query_request = request.model_copy(
                update={
                    "topic": query,
                    "max_results": min(request.max_results * 5, 200),
                }
            )
            response = await self.search_service.search(query_request)
            candidates.extend(response.results)
            warnings.extend(response.warnings)
            metrics.extend(response.source_metrics)
        return candidates, metrics

    async def _select_papers(
        self,
        request: SearchRequest,
        queries: list[str],
        candidates: list[PaperSearchResult],
        warnings: list[str],
        llm_metrics: list[LlmCallMetric],
    ) -> tuple[list[PaperSearchResult], list[PaperRelevanceAssessment]]:
        filter_venues = any(venue.strip() for venue in request.venues or [])
        exclusion_keywords = [
            keyword.strip().casefold()
            for keyword in request.exclusion_keywords or []
            if keyword and keyword.strip()
        ]

        eligible: list[PaperSearchResult] = []
        for paper in candidates:
            integrity = merge_integrity(
                paper.integrity, title_integrity(paper.title, paper.source)
            )
            if integrity.blocked:
                warnings.append(f"已排除撤稿论文或撤稿声明：{paper.title[:160]}")
                continue
            if filter_venues and (
                paper.venue is None
                or not await self.venue_quality_service.matches_requested_venues(
                    paper.venue, request.venues
                )
            ):
                continue
            paper_text = " ".join(
                text for text in (paper.title, paper.abstract) if text
            ).casefold()
            if any(keyword in paper_text for keyword in exclusion_keywords):
                continue
            if await self.venue_quality_service.matches_requirement(
                paper.venue, request.venue_quality
            ):
                eligible.append(paper)

        assessments: list[PaperRelevanceAssessment] = []
        selected: list[PaperSearchResult] = []
        if eligible:
            relevance = await self.relevance_scorer.score_many(
                request=request,
                search_queries=queries,
                papers=eligible,
            )
            assessments = relevance.assessments
            warnings.extend(relevance.warnings)
            llm_metrics.extend(relevance.llm_metrics)
            scores = {(item.source, item.source_id): item.score for item in assessments}
            # Keep two alternates for papers excluded by integrity checks.
            alternates = 2 if self.integrity_service is not None else 0
            selected = sorted(
                eligible,
                key=lambda paper: (
                    scores.get((paper.source, paper.source_id), 0.0),
                    paper.cited_by_count,
                ),
                reverse=True,
            )[: request.max_results + alternates]

        if self.integrity_service is not None:
            selected, integrity_warnings = await self.integrity_service.check_many(
                selected,
                result_limit=request.max_results,
            )
            warnings.extend(integrity_warnings)
        return selected[: request.max_results], assessments

    async def _persist_papers(self, papers: list[PaperSearchResult]) -> list[Paper]:
        if self.paper_catalog_service is None:
            return []

        persisted: list[Paper] = []
        for result in papers:
            venue = await self.venue_quality_service.resolve_venue(result.venue)
            paper = Paper(
                source=result.source,
                source_id=result.source_id,
                title=result.title,
                authors=result.authors,
                publication_year=result.publication_year,
                publication_date=result.publication_date,
                publication_type=result.publication_type,
                venue_id=venue.id if venue is not None else None,
                venue_name=result.venue,
                doi=result.doi,
                abstract=result.abstract,
                landing_page_url=result.landing_page_url,
                pdf_url=result.pdf_url,
                is_open_access=result.is_open_access,
                open_access_status=result.open_access_status,
                cited_by_count=result.cited_by_count,
            )
            persisted.append(await self.paper_catalog_service.upsert(paper))
        return persisted
