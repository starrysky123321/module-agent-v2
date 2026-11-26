from module_agent.shared.database.session import database_engine
from module_agent.workflow.adapters.database.state_store import (
    PostgresWorkflowStateStore,
)

workflow_state_store = PostgresWorkflowStateStore(database_engine)
