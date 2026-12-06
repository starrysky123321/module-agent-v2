import asyncio
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import httpx

from module_agent.digest.domain.models import DigestPaperCandidate
from module_agent.literature.domain.normalization import normalize_arxiv_id, normalize_doi

ARXIV = "{http://arxiv.org/schemas/atom}"
ATOM = '{http://www.w3.org/2005/Atom}'
GITHUB = re.compile(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', re.IGNORECASE)


def parse_arxiv_atom(xml_text: str) -> list[DigestPaperCandidate]:
    root = ET.fromstring(xml_text)
    papers = []
    def content(entry: ET.Element, name: str) -> str:
        return ' '.join(entry.findtext(f'{ATOM}{name}', default='').split())

    for entry in root.findall(f'{ATOM}entry'):
        landing = content(entry, 'id')
        arxiv_id = normalize_arxiv_id(landing) or urlparse(landing).path.removeprefix('/abs/')
        if not arxiv_id:
            continue
        links = entry.findall(f'{ATOM}link')
        pdf = next((link.get('href') for link in links if link.get('title') == 'pdf' or link.get('type') == 'application/pdf'), None)
        text = ' '.join(entry.itertext())
        github_urls = list(dict.fromkeys(url.rstrip('.,;:') for url in GITHUB.findall(text)))
        papers.append(DigestPaperCandidate(
            arxiv_id=arxiv_id, title=content(entry, 'title'), abstract=content(entry, 'summary'),
            authors=[name.text.strip() for author in entry.findall(f'{ATOM}author') if (name := author.find(f'{ATOM}name')) is not None and name.text],
            categories=[term for category in entry.findall(f'{ATOM}category') if (term := category.get('term'))],
            published_at=datetime.fromisoformat(content(entry, 'published').replace('Z', '+00:00')),
            pdf_url=pdf, landing_page_url=landing or None, github_urls=github_urls,
            doi=normalize_doi(entry.findtext(f"{ARXIV}doi")),
            institutions=list(dict.fromkeys(
                affiliate.text.strip()
                for affiliate in entry.findall(f"{ATOM}author/{ARXIV}affiliation")
                if affiliate.text and affiliate.text.strip()
            )),
            withdrawn=bool(re.search(
                r"\b(?:this (?:paper|submission) (?:has been|was|is) withdrawn|withdrawn by the authors)\b",
                content(entry, "summary") + " " + (entry.findtext(f"{ARXIV}comment") or ""), re.I,
            )),
        ))
    return papers


class ArxivFeedFetcher:
    def __init__(self, client: httpx.AsyncClient | None = None):
        self.client = client
        self._request_lock = asyncio.Lock()
        self._next_request = 0.0

    async def fetch_recent(self, queries: list[str], max_results: int = 25) -> list[DigestPaperCandidate]:
        if not queries or max_results <= 0:
            return []
        terms = []
        for query in queries:
            phrases = [part.replace('"', "").replace("\\", " ").strip() for part in query.split(" AND ", 1)]
            match = " AND ".join(f'(ti:"{phrase}" OR abs:"{phrase}")' for phrase in phrases if phrase)
            if match:
                terms.append(f"({match})")
        if not terms:
            return []
        today = datetime.now(UTC)
        start = (today - timedelta(days=8)).strftime("%Y%m%d%H%M")
        end = today.strftime("%Y%m%d%H%M")
        query = f"({' OR '.join(terms)}) AND submittedDate:[{start} TO {end}]"
        params = {'search_query': query, 'start': 0, 'max_results': max_results,
                  'sortBy': 'submittedDate', 'sortOrder': 'descending'}
        async with self._request_lock:
            loop = asyncio.get_running_loop()
            await asyncio.sleep(max(0, self._next_request - loop.time()))
            try:
                if self.client is not None:
                    response = await self.client.get("https://export.arxiv.org/api/query", params=params)
                else:
                    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
                        response = await client.get("https://export.arxiv.org/api/query", params=params)
            finally:
                self._next_request = loop.time() + 3
        response.raise_for_status()
        unique = {}
        for paper in parse_arxiv_atom(response.text):
            unique.setdefault(paper.arxiv_id, paper)
        return list(unique.values())
