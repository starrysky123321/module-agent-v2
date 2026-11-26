"""Durable snapshots and exclusive writers for a workflow run."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from weakref import WeakValueDictionary

from module_agent.workflow.domain import ModuleGraphState


class WorkflowNode(StrEnum):
    SUPERVISOR = "supervisor"
    LITERATURE_DISPATCH = "literature_dispatch"
    LITERATURE_WAIT = "literature_wait"
    PAPER_SELECTION = "paper_selection"
    CODE = "code"
    CODE_WAIT = "code_wait"
    VALIDATION = "validation"
    FINISH = "finish"


WAIT_NODES = frozenset(
    {
        WorkflowNode.LITERATURE_WAIT,
        WorkflowNode.PAPER_SELECTION,
        WorkflowNode.CODE_WAIT,
    }
)


@dataclass(frozen=True)
class WorkflowSnapshot:
    state: ModuleGraphState
    node: WorkflowNode = WorkflowNode.SUPERVISOR
    accepted_code_run_id: int | None = None


class WorkflowStateWriter(Protocol):
    async def load(self) -> WorkflowSnapshot | None: ...

    async def save(self, snapshot: WorkflowSnapshot) -> None:
        """Durably commit a transition before returning."""
        ...


class WorkflowStateStore(Protocol):
    async def load(self, run_id: int) -> WorkflowSnapshot | None: ...

    def lock(self, run_id: int) -> AbstractAsyncContextManager[WorkflowStateWriter]:
        """Serialize execution for one run, including across worker processes."""
        ...

    async def delete(self, run_id: int) -> None: ...

    async def check_health(self) -> None: ...


class InMemoryWorkflowStateStore:
    def __init__(self) -> None:
        self._snapshots: dict[int, WorkflowSnapshot] = {}
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    async def load(self, run_id: int) -> WorkflowSnapshot | None:
        return deepcopy(self._snapshots.get(run_id))

    @asynccontextmanager
    async def lock(self, run_id: int) -> AsyncIterator[WorkflowStateWriter]:
        lock = self._locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            yield _InMemoryWriter(self._snapshots, run_id)

    async def delete(self, run_id: int) -> None:
        async with self.lock(run_id):
            self._snapshots.pop(run_id, None)

    async def check_health(self) -> None:
        pass


@dataclass
class _InMemoryWriter:
    snapshots: dict[int, WorkflowSnapshot]
    run_id: int

    async def load(self) -> WorkflowSnapshot | None:
        return deepcopy(self.snapshots.get(self.run_id))

    async def save(self, snapshot: WorkflowSnapshot) -> None:
        self.snapshots[self.run_id] = deepcopy(snapshot)
