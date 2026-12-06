from datetime import datetime, timezone
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field, PrivateAttr


class ReactStepRecord(BaseModel):
    step: int
    thought: str
    action_name: str | None = None
    action_args: dict[str, Any] = Field(default_factory=dict)
    observation: str
    status: Literal['ok', 'error', 'final']
    token_estimate: int = Field(ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class WorkingMemory(BaseModel):
    objective: str
    pinned_facts: list[str] = Field(default_factory=list)
    compressed_summary: str = ''
    recent_steps: list[ReactStepRecord] = Field(default_factory=list)
    max_token_budget: int = Field(default=6000, gt=0)
    keep_recent_steps: int = Field(default=4, ge=0)
    _summarizer: Callable[[list[ReactStepRecord]], str] | None = PrivateAttr(default=None)

    def __init__(self, *, summarizer: Callable[[list[ReactStepRecord]], str] | None = None, **data: Any):
        super().__init__(**data)
        self._summarizer = summarizer

    def add_step(self, record: ReactStepRecord) -> None:
        self.recent_steps.append(record)
        self.compact_if_needed()

    def _estimate(self) -> int:
        fixed = len(self.objective) + sum(map(len, self.pinned_facts)) + len(self.compressed_summary)
        return (fixed + 3) // 4 + sum(max(s.token_estimate, (len(s.model_dump_json()) + 3) // 4) for s in self.recent_steps)

    def compact_if_needed(self) -> None:
        if self._estimate() <= self.max_token_budget:
            return
        count = max(0, len(self.recent_steps) - self.keep_recent_steps)
        if count:
            old, self.recent_steps = self.recent_steps[:count], self.recent_steps[count:]
            summary = (self._summarizer(old) if self._summarizer else '\n'.join(
                f'Step {s.step} [{s.status}] action={s.action_name or "none"}: {s.observation}' for s in old
            ))
            self.compressed_summary = '\n'.join(filter(None, [self.compressed_summary, summary]))
        # The rendered block is bounded even when pinned facts or recent steps alone exceed the budget.

    def render_prompt_context(self) -> str:
        budget = self.max_token_budget * 4
        prefix = f'Objective: {self.objective}\n\nPinned facts:\n' + '\n'.join(f'- {f}' for f in self.pinned_facts)
        recent = '\n\nRecent steps:\n' + '\n'.join(s.model_dump_json() for s in self.recent_steps)
        summary_label = '\n\nPrevious steps:\n'
        # Reserve space for the recent window before including older summaries.
        available = max(0, budget - len(prefix) - len(recent) - len(summary_label))
        summary = self.compressed_summary[-available:] if available else ''
        return (prefix + summary_label + summary + recent)[:budget]

    def to_checkpoint_dict(self) -> dict[str, Any]:
        return self.model_dump(mode='json')

    @classmethod
    def from_checkpoint_dict(cls, data: dict[str, Any], *, summarizer: Callable[[list[ReactStepRecord]], str] | None = None) -> 'WorkingMemory':
        return cls(summarizer=summarizer, **data)
