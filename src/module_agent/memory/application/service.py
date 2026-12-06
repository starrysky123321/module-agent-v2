import inspect
import math
import re
from typing import Any, Callable
from module_agent.memory.domain.long_term import (MemoryRepository, UserResearchProfile, PaperFeedbackRecord, EpisodicMemoryEntry, FeedbackAction, utcnow)


class MemoryService:
    def __init__(self, repository: MemoryRepository, embedder: Callable | None = None):
        self.repository = repository
        self.embedder = embedder

    async def _embed(self, text: str) -> list[float] | None:
        if self.embedder is None: return None
        result = self.embedder(text)
        return await result if inspect.isawaitable(result) else result

    async def get_or_create_profile(self, user_id: str) -> UserResearchProfile:
        return await self.repository.get_profile(user_id) or await self.repository.save_profile(UserResearchProfile(user_id=user_id))

    async def update_profile(self, user_id: str, **changes: Any) -> UserResearchProfile:
        profile = await self.repository.get_profile(user_id, for_update=True)
        profile = profile or UserResearchProfile(user_id=user_id)
        allowed = set(UserResearchProfile.model_fields) - {"user_id", "updated_at"}
        if set(changes) - allowed:
            raise ValueError("Unknown profile fields")
        data = profile.model_dump() | changes | {"updated_at": utcnow()}
        return await self.repository.save_profile(UserResearchProfile.model_validate(data))

    async def record_feedback(
        self, user_id: str, paper_source_id: str, title: str, action: FeedbackAction,
        keywords: list[str] | None = None, note: str | None = None, event_key: str | None = None,
    ) -> PaperFeedbackRecord:
        tags = list(dict.fromkeys(
            term.strip()[:120] for term in keywords or [] if term.strip()
        ))[:24]
        record = PaperFeedbackRecord(
            user_id=user_id, paper_source_id=paper_source_id, title=title[:500],
            action=action, keywords=tags, note=note, event_key=event_key,
        )
        profile = await self.repository.get_profile(user_id, for_update=True)
        if profile is not None and not profile.personalization_enabled and action != FeedbackAction.DISMISSED:
            return record
        return await self.repository.add_feedback(record)

    async def clear_feedback(self, user_id: str) -> None:
        await self.repository.get_profile(user_id, for_update=True)
        await self.repository.clear_feedback(user_id)

    async def remember_episode(self, **values: Any) -> EpisodicMemoryEntry:
        episode = EpisodicMemoryEntry(**values)
        if episode.embedding is None:
            episode.embedding = await self._embed(' '.join([episode.paper_title, episode.error_signature, episode.error_category, episode.root_cause, episode.fix_strategy, *episode.tags]))
        return await self.repository.add_episode(episode)

    async def recall_episodes(self, query: str, error_category: str | None = None, limit: int = 5) -> list[EpisodicMemoryEntry]:
        if limit <= 0: return []
        embedding = await self._embed(query)
        def tokens(s): return set(re.findall(r'\w+', s.casefold()))
        def trigrams(s):
            s = ' '.join(s.casefold().split())
            return {s[i:i+3] for i in range(max(0, len(s)-2))}
        def similarity(a, b): return len(a & b) / len(a | b) if a and b else 0.0
        def score(e):
            text = ' '.join([e.paper_title, e.error_signature, e.error_category, e.root_cause, e.fix_strategy, *e.tags])
            lexical = similarity(tokens(query), tokens(text)) + similarity(trigrams(query), trigrams(text))
            cosine = 0.0
            if embedding and e.embedding and len(embedding) == len(e.embedding):
                norm = math.sqrt(sum(x*x for x in embedding) * sum(x*x for x in e.embedding))
                if norm: cosine = sum(x*y for x, y in zip(embedding, e.embedding, strict=True)) / norm
            return lexical + cosine + (0.1 if e.verified else 0) + (0.3 if error_category and e.error_category.casefold() == error_category.casefold() else 0)
        episodes = await self.repository.list_episodes()
        return sorted(episodes, key=score, reverse=True)[:limit]
