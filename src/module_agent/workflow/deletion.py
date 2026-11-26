"""Delete a task's durable records and its resumable workflow state."""

from typing import Protocol

from module_agent.shared.exceptions import AppException
from module_agent.shared.logging import logger
from module_agent.workflow.state import validate_run_id
from module_agent.workflow.state_store import WorkflowStateStore


class TaskDeletionRepository(Protocol):
    async def delete_if_inactive(self, run_id: int) -> None:
        """Delete related task records, rejecting queued or executing work."""
        ...


class TaskDeletionService:
    def __init__(
        self,
        repository: TaskDeletionRepository,
        state_store: WorkflowStateStore,
    ) -> None:
        self.repository = repository
        self.state_store = state_store

    async def delete(self, run_id: int) -> None:
        """Delete idempotently; a checkpoint-cleanup failure can be retried."""
        validate_run_id(run_id)
        await self.repository.delete_if_inactive(run_id)
        # PostgreSQL cascades the state row in the relational transaction.
        # The explicit cleanup also supports a store with a separate lifetime.
        try:
            await self.state_store.delete(run_id)
        except Exception as exc:
            logger.warning("task checkpoint cleanup failed | run_id={} error_type={}", run_id, type(exc).__name__)
            raise AppException(
                "任务记录已删除，但恢复断点清理失败，请重试删除。",
                code="task_checkpoint_cleanup_pending",
                status_code=503,
                details={"run_id": run_id},
            ) from exc
