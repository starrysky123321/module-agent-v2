import asyncio
import io
import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import HttpUrl

from module_agent.code.adapters.repository_analysis import LocalRepositoryAnalyzer
from module_agent.code.application.scoring import RepositoryScoringService
from module_agent.code.domain.artifact import ReproductionPlan
from module_agent.code.domain.repository import (
    RepositoryCandidate,
    RepositoryEvidence,
    RepositoryEvidenceType,
)
from module_agent.code.domain.request import CodePaperInput
from module_agent.literature.application.relevance import (
    RuleBasedPaperRelevanceScorer,
)
from module_agent.literature.application.search import LiteratureSearchService
from module_agent.literature.domain.search import (
    PaperSearchResult,
    SearchRequest,
)
from module_agent.mcp.server import ModuleAgentMcpServer
from module_agent.mcp.tools import InspectLocalRepoToolInput, ResearchToolkit


async def _fake_source(request: SearchRequest) -> list[PaperSearchResult]:
    del request
    return [
        PaperSearchResult(
            source="openalex",
            source_id="W1",
            title="DropEdge: Towards Deep Graph Convolutional Networks",
            authors=["Yu Rong"],
            publication_year=2020,
            venue="ICLR",
            doi="10.48550/arXiv.1907.10903",
            abstract="Randomly removes edges to mitigate over-smoothing in GCN.",
            cited_by_count=1200,
        ),
        PaperSearchResult(
            source="semantic_scholar",
            source_id="S1",
            title="DropEdge: Towards Deep Graph Convolutional Networks",
            authors=["Yu Rong"],
            publication_year=2020,
            venue="ICLR",
            doi="10.48550/arXiv.1907.10903",
            abstract="Duplicate record that should be deduplicated.",
            cited_by_count=900,
        ),
        PaperSearchResult(
            source="openalex",
            source_id="W2",
            title="A Comprehensive Survey on Graph Neural Networks",
            authors=["Zonghan Wu"],
            publication_year=2021,
            abstract="A broad survey of graph neural networks.",
            cited_by_count=5000,
        ),
    ]


class _FakeRepositorySearcher:
    async def search(
        self,
        paper: CodePaperInput,
        *,
        limit: int = 10,
    ) -> Sequence[RepositoryCandidate]:
        del paper, limit
        return [
            RepositoryCandidate(
                full_name="DropEdge/DropEdge",
                repository_url=HttpUrl("https://github.com/DropEdge/DropEdge"),
                owner_login="DropEdge",
                description="Official DropEdge implementation",
                readme_text=(
                    "DropEdge: Towards Deep Graph Convolutional Networks. "
                    "DOI: 10.48550/arXiv.1907.10903"
                ),
                license_spdx="MIT",
                evidence=[
                    RepositoryEvidence(
                        evidence_type=RepositoryEvidenceType.IMPLEMENTATION_URL,
                        description="Direct link from arXiv PDF",
                        weight=0.95,
                    )
                ],
            )
        ]


class _FakePlanner:
    async def plan(
        self,
        paper: CodePaperInput,
        *,
        code_requirements: str | None = None,
    ) -> ReproductionPlan:
        return ReproductionPlan(
            research_problem=f"Reproduce {paper.title}",
            implementation_steps=[
                "Implement DropEdge edge sampling layer",
                f"Apply requirements: {code_requirements or 'default'}",
            ],
            inputs=["adjacency_matrix", "features"],
            outputs=["node_logits"],
            suggested_dependencies=["torch"],
        )


def _build_server(
    *, allowed_roots: Sequence[Path] | None = None,
) -> ModuleAgentMcpServer:
    toolkit = ResearchToolkit(
        search_service=LiteratureSearchService([_fake_source]),
        relevance_scorer=RuleBasedPaperRelevanceScorer(),
        repository_searcher=_FakeRepositorySearcher(),
        repository_scorer=RepositoryScoringService(),
        repository_analyzer=LocalRepositoryAnalyzer(),
        reproduction_planner=_FakePlanner(),
        allowed_roots=allowed_roots,
    )
    return ModuleAgentMcpServer(toolkit)


def test_mcp_initialize_and_list_tools() -> None:
    async def _run() -> None:
        server = _build_server()

        init_resp = await server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        assert init_resp is not None
        assert init_resp["result"]["serverInfo"]["name"] == "module-agent"

        notif_resp = await server.handle_message(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        assert notif_resp is None

        list_resp = await server.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        assert list_resp is not None
        tool_names = {tool["name"] for tool in list_resp["result"]["tools"]}
        assert tool_names == {
            "search_papers",
            "verify_paper_repository",
            "inspect_local_repository",
            "plan_reproduction",
        }

    asyncio.run(_run())


def test_mcp_search_papers_deduplicates_and_filters_exclusions() -> None:
    async def _run() -> None:
        server = _build_server()
        resp = await server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "search_papers",
                    "arguments": {
                        "topic": "DropEdge graph convolutional networks",
                        "exclusion_keywords": ["survey"],
                        "max_results": 5,
                    },
                },
            }
        )
        assert resp is not None
        assert resp["result"]["isError"] is False
        payload = json.loads(resp["result"]["content"][0]["text"])
        assert payload["total_candidates"] == 3
        assert payload["deduplicated_count"] == 2
        assert payload["returned_count"] == 1
        assert payload["papers"][0]["title"].startswith("DropEdge")

    asyncio.run(_run())


def test_mcp_verify_repo_inspect_local_and_plan(tmp_path: Path) -> None:
    async def _run() -> None:
        server = _build_server(allowed_roots=[tmp_path])

        verify_resp = await server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "verify_paper_repository",
                    "arguments": {
                        "title": "DropEdge: Towards Deep Graph Convolutional Networks",
                        "authors": ["Yu Rong"],
                        "doi": "10.48550/arXiv.1907.10903",
                        "abstract": "Our code is available at https://github.com/DropEdge/DropEdge.",
                    },
                },
            }
        )
        assert verify_resp is not None
        verify_payload = json.loads(verify_resp["result"]["content"][0]["text"])
        assert verify_payload["trusted_repository_found"] is True
        assert (
            verify_payload["recommended_repository"]["full_name"]
            == "DropEdge/DropEdge"
        )

        repo_dir = tmp_path / "sample_repo"
        repo_dir.mkdir()
        (repo_dir / "README.md").write_text("# Sample\n", encoding="utf-8")
        (repo_dir / "requirements.txt").write_text(
            "torch>=2.0\n", encoding="utf-8"
        )
        (repo_dir / "train.py").write_text("print('hi')\n", encoding="utf-8")

        inspect_resp = await server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "inspect_local_repository",
                    "arguments": {"repository_path": str(repo_dir)},
                },
            }
        )
        assert inspect_resp is not None
        inspect_payload = json.loads(
            inspect_resp["result"]["content"][0]["text"]
        )
        assert inspect_payload["code_executed"] is False
        assert inspect_payload["static_checks"]["has_readme"] is True
        assert inspect_payload["static_checks"]["has_license"] is False
        assert "train.py" in inspect_payload["analysis"]["entrypoints"]

        plan_resp = await server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "plan_reproduction",
                    "arguments": {
                        "title": "DropEdge",
                        "code_requirements": "CPU only",
                    },
                },
            }
        )
        assert plan_resp is not None
        plan_payload = json.loads(plan_resp["result"]["content"][0]["text"])
        assert (
            "DropEdge"
            in plan_payload["reproduction_plan"]["research_problem"]
        )

    asyncio.run(_run())


def test_mcp_rejects_repository_paths_outside_allowed_roots(tmp_path: Path) -> None:
    allowed = tmp_path / "workspace"
    allowed.mkdir()
    outside = tmp_path / "workspace-other"
    outside.mkdir()
    link = allowed / "external-repo"
    link.symlink_to(outside, target_is_directory=True)

    async def _run() -> None:
        server = _build_server(allowed_roots=[allowed])
        for path in (outside, allowed / ".." / outside.name, link):
            params = InspectLocalRepoToolInput(repository_path=str(path))
            with pytest.raises(ValueError, match="outside the allowed roots"):
                await server.toolkit.inspect_local_repository(params)

        resp = await server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "inspect_local_repository",
                    "arguments": {"repository_path": str(link)},
                },
            }
        )
        assert resp is not None
        assert resp["result"]["isError"] is True
        assert "outside the allowed roots" in resp["result"]["content"][0]["text"]

    asyncio.run(_run())


def test_mcp_serve_stdio_round_trip_and_error_handling() -> None:
    async def _run() -> None:
        server = _build_server()
        stdin = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"})
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "search_papers", "arguments": {}},
                }
            )
            + "\n"
        )
        stdout = io.StringIO()
        await server.serve_stdio(stdin=stdin, stdout=stdout)

        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        assert len(lines) == 2
        assert lines[0] == {"jsonrpc": "2.0", "id": 10, "result": {}}
        assert lines[1]["id"] == 11
        assert lines[1]["result"]["isError"] is True

    asyncio.run(_run())
