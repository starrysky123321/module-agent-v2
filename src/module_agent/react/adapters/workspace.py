"""Prepare local or GitHub reproduction workspaces."""
import asyncio
import os
import re
import shutil
from pathlib import Path


_GITHUB_URL = re.compile(r'https://github\.com/[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9_.-]+(?:\.git)?\Z')


def validate_github_url(repo_url: str) -> str:
    if not _GITHUB_URL.fullmatch(repo_url) or repo_url.split('/')[-1] in {'.', '..', '.git'}:
        raise ValueError('repo_url must be a valid HTTPS GitHub repository URL')
    return repo_url


async def prepare_reproduction_workspace(*, trace_id: str, repo_url: str | None,
                                         workspace_path: str | None, base_dir: Path,
                                         paper_title: str = "", objective: str = "",
                                         pdf_url: str | None = None) -> Path:
    if workspace_path:
        path = Path(workspace_path).expanduser().resolve()
        if not path.is_dir():
            raise ValueError('workspace_path must be an existing directory')
        return path
    if not re.fullmatch(r'[A-Za-z0-9_-]+', trace_id):
        raise ValueError('Invalid trace_id')
    base_dir.mkdir(parents=True, exist_ok=True)
    destination = base_dir / trace_id
    if not repo_url:
        destination.mkdir()
        (destination / 'PAPER_CONTEXT.md').write_text(
            f'# Paper context\n\nTitle: {paper_title}\n\nObjective: {objective}\n\n'
            f'PDF: {pdf_url or "Not provided"}\n\n'
            'No official repository was provided. Create a minimal runnable Python reproduction '
            'using write_file and verify it via run_in_sandbox.\n', encoding='utf-8',
        )
        return destination.resolve()
    validate_github_url(repo_url)
    process = await asyncio.create_subprocess_exec(
        'git', '-c', 'http.followRedirects=false', 'clone', '--depth', '1',
        '--single-branch', repo_url, str(destination),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        env={**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull},
    )
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), 90)
    except (TimeoutError, asyncio.CancelledError):
        process.kill()
        await process.communicate()
        raise
    if process.returncode:
        raise ValueError(f'Git clone failed: {stderr.decode(errors="replace")[:1000]}')
    return destination.resolve()


def cleanup_managed_workspaces(base_dir: Path, *, active_trace_ids: set[str] | None = None,
                               trace_id: str | None = None) -> dict[str, int]:
    root = base_dir.resolve()
    active = active_trace_ids or set()
    removed = freed = 0
    if not root.is_dir():
        return {'removed_count': 0, 'freed_bytes': 0}
    for child in root.iterdir():
        if child.name in active or (trace_id is not None and child.name != trace_id):
            continue
        resolved = child.resolve()
        if child.is_symlink() or not child.is_dir() or resolved == root or not resolved.is_relative_to(root):
            continue
        size = sum(path.stat().st_size for path in child.rglob('*') if path.is_file() and not path.is_symlink())
        shutil.rmtree(child)
        removed += 1
        freed += size
    return {'removed_count': removed, 'freed_bytes': freed}
