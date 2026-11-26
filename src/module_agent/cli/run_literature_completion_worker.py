import asyncio

from module_agent.shared.database.session import database_engine
from module_agent.shared.messaging.rabbitmq import (
    rabbitmq_connection_manager,
)
from module_agent.literature.adapters.messaging.completion_consumer import (
    RabbitMQLiteratureCompletionConsumer,
)
from module_agent.bootstrap.worker_factories import (
    build_module_workflow_coordinator,
)
from module_agent.literature.workers.completion import LiteratureCompletionWorker

from module_agent.code.adapters.github_client import github_client_manager
from module_agent.shared.llm.qwen_client import qwen_client_manager
from module_agent.shared.decision.typesafe_client import (
    typesafe_client_manager,
)


async def run_worker() -> None:
    """执行当前任务。"""
    consumer = RabbitMQLiteratureCompletionConsumer(
        rabbitmq_connection_manager
    )

    try:
        coordinator = build_module_workflow_coordinator()
        await LiteratureCompletionWorker(consumer, coordinator).run()
    finally:
        await rabbitmq_connection_manager.close()
        await github_client_manager.close()
        await qwen_client_manager.close()
        await typesafe_client_manager.close()
        await database_engine.dispose()

def main() -> None:
    """运行命令行入口。"""
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
