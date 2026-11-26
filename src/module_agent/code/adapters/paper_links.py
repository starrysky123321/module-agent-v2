from typing import Any

import httpx
from bs4 import BeautifulSoup

from module_agent.code.adapters.pdf_repository import (
    download_text,
    extract_github_links,
    get_github_repository,
    parse_github_repo_url,
)
from module_agent.code.domain.github_links import (
    declared_implementation_links,
    repository_key,
)
from module_agent.code.domain.request import CodePaperInput


class PaperLinkRepositorySearcher:
    """从论文落地页和补充材料页面发现 GitHub 仓库。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        headers: dict[str, str] | None = None,
        max_bytes: int = 2 * 1024 * 1024,
        timeout_seconds: float = 15.0,
    ) -> None:
        if max_bytes <= 0 or timeout_seconds <= 0:
            raise ValueError("Paper link download limits must be positive")
        self.client = client
        self.headers = headers
        self.max_bytes = max_bytes
        self.timeout_seconds = timeout_seconds

    async def search_github_links(
        self,
        paper: CodePaperInput,
        *,
        limit: int = 10,
    ) -> list[tuple[dict[str, Any], str]]:
        """返回仓库元数据及提供该链接的论文页面。"""
        if not 1 <= limit <= 100:
            raise ValueError("Paper link search limit must be between 1 and 100")

        source_urls = list(
            dict.fromkeys(
                url
                for url in (
                    paper.landing_page_url,
                    *paper.supplementary_urls,
                )
                if url
            )
        )
        discovered: list[tuple[str, str]] = []
        for source_url in source_urls:
            if len(discovered) >= limit:
                break
            if parse_github_repo_url(source_url) is not None:
                discovered.append((source_url, source_url))
                continue
            text = await download_text(
                source_url,
                max_bytes=self.max_bytes,
                timeout_seconds=self.timeout_seconds,
            )
            discovered.extend(
                (repository_url, source_url)
                for repository_url in extract_article_github_links(text)[
                    : limit - len(discovered)
                ]
            )

        result: list[tuple[dict[str, Any], str]] = []
        seen: set[str] = set()
        for repository_url, source_url in discovered:
            key = repository_url.casefold()
            if key in seen:
                continue
            seen.add(key)
            try:
                repository = await get_github_repository(
                    self.client,
                    repository_url,
                    headers=self.headers,
                )
            except httpx.HTTPError:
                continue
            if repository is not None:
                result.append((repository, source_url))
            if len(result) >= limit:
                break
        return result

    async def search_github_links_with_declarations(
        self,
        paper: CodePaperInput,
        *,
        limit: int = 10,
    ) -> list[tuple[dict[str, Any], str, bool]]:
        """返回仓库元数据、来源页面以及是否在页面正文中明确声明为自身实现。"""
        if not 1 <= limit <= 100:
            raise ValueError("Paper link search limit must be between 1 and 100")

        source_urls = list(
            dict.fromkeys(
                url
                for url in (
                    paper.landing_page_url,
                    *paper.supplementary_urls,
                )
                if url
            )
        )
        discovered: list[tuple[str, str, bool]] = []
        for source_url in source_urls:
            if len(discovered) >= limit:
                break
            if parse_github_repo_url(source_url) is not None:
                discovered.append((source_url, source_url, True))
                continue
            text = await download_text(
                source_url,
                max_bytes=self.max_bytes,
                timeout_seconds=self.timeout_seconds,
            )
            article_text = _extract_article_text(text)
            declared_links = declared_implementation_links(article_text)
            declared_keys = {
                key
                for link in declared_links
                if (key := repository_key(link)) is not None
            }
            all_links = extract_article_github_links(text)
            ordered: list[str] = []
            seen_local: set[str] = set()
            for link in (*declared_links, *all_links):
                key = repository_key(link) or link.casefold()
                if key in seen_local:
                    continue
                seen_local.add(key)
                ordered.append(link)
            for repository_url in ordered[: limit - len(discovered)]:
                key = repository_key(repository_url)
                discovered.append(
                    (
                        repository_url,
                        source_url,
                        key is not None and key in declared_keys,
                    )
                )

        result: list[tuple[dict[str, Any], str, bool]] = []
        seen: set[str] = set()
        for repository_url, source_url, is_declared in discovered:
            key = (repository_key(repository_url) or repository_url).casefold()
            if key in seen:
                continue
            seen.add(key)
            try:
                repository = await get_github_repository(
                    self.client,
                    repository_url,
                    headers=self.headers,
                )
            except httpx.HTTPError:
                continue
            if repository is not None:
                result.append((repository, source_url, is_declared))
            if len(result) >= limit:
                break
        return result


def _extract_article_text(html_text: str) -> str:
    """提取去除导航/页脚后的纯文本，用于识别论文页中的实现声明。"""
    soup = BeautifulSoup(html_text, "html.parser")
    for element in soup.select(
        'nav, footer, aside, script, style, template, [role="navigation"], [role="contentinfo"]'
    ):
        element.decompose()
    return soup.get_text(" ", strip=True)


def extract_article_github_links(text: str) -> list[str]:
    """排除网站导航、页脚和脚本中的通用链接，仅保留文章候选。"""
    soup = BeautifulSoup(text, "html.parser")
    for element in soup.select(
        'nav, footer, aside, script, style, template, [role="navigation"], [role="contentinfo"]'
    ):
        element.decompose()
    return extract_github_links(str(soup))
