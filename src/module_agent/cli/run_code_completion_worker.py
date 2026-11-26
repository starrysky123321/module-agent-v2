"""Resume workflows when Code Workers publish completion events."""

import asyncio
import os
from prometheus_client import start_http_server

from module_agent.bootstrap.worker_factories import (
    build_module_workflow_coordinator,
)
from module_agent.code.adapters.messaging.completion import (
    RabbitMQCodeCompletionConsumer,
)
from module_agent.code.workers.completion import CodeCompletionWorker
from module_agent.shared.database.session import database_engine
from module_agent.shared.messaging.rabbitmq import rabbitmq_connection_manager
from module_agent.shared.llm.qwen_client import qwen_client_manager
from module_agent.code.adapters.github_client import github_client_manager
from module_agent.shared.decision.typesafe_client import typesafe_client_manager


async def run_worker() -> None:
    metrics_port = int(os.getenv("METRICS_PORT", "0"))
    if metrics_port:
        start_http_server(metrics_port)
    consumer = RabbitMQCodeCompletionConsumer(rabbitmq_connection_manager)

    try:
        coordinator = build_module_workflow_coordinator()
        worker = CodeCompletionWorker(
            consumer=consumer, workflow_service=coordinator.workflow_service,
        )
        await worker.run()
    finally:
        await rabbitmq_connection_manager.close()
        await github_client_manager.close()
        await qwen_client_manager.close()
        await typesafe_client_manager.close()
        await database_engine.dispose()


def main() -> None:
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
