import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from module_agent.cli import run_literature_completion_worker as worker_cli


@pytest.mark.parametrize("worker_error", [None, RuntimeError("worker failed")])
def test_completion_worker_closes_all_process_resources(
    monkeypatch: pytest.MonkeyPatch,
    worker_error: RuntimeError | None,
) -> None:
    close_rabbitmq = AsyncMock()
    close_github = AsyncMock()
    close_qwen = AsyncMock()
    dispose_database = AsyncMock()
    run = AsyncMock(side_effect=worker_error)
    consumer = MagicMock(run=run)
    consumer_class = MagicMock(return_value=consumer)

    monkeypatch.setattr(worker_cli, "build_module_workflow_coordinator", MagicMock())
    monkeypatch.setattr(
        worker_cli.rabbitmq_connection_manager,
        "close",
        close_rabbitmq,
    )
    monkeypatch.setattr(
        worker_cli.github_client_manager,
        "close",
        close_github,
    )
    monkeypatch.setattr(
        worker_cli.qwen_client_manager,
        "close",
        close_qwen,
    )
    monkeypatch.setattr(
        worker_cli,
        "database_engine",
        SimpleNamespace(dispose=dispose_database),
    )
    monkeypatch.setattr(
        worker_cli,
        "RabbitMQLiteratureCompletionConsumer",
        consumer_class,
    )

    if worker_error is None:
        asyncio.run(worker_cli.run_worker())
    else:
        with pytest.raises(RuntimeError, match="worker failed"):
            asyncio.run(worker_cli.run_worker())

    consumer_class.assert_called_once_with(
        worker_cli.rabbitmq_connection_manager
    )
    run.assert_awaited_once()
    assert callable(run.await_args.args[0])
    close_rabbitmq.assert_awaited_once_with()
    close_github.assert_awaited_once_with()
    close_qwen.assert_awaited_once_with()
    dispose_database.assert_awaited_once_with()
