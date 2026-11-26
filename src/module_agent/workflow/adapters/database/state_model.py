from sqlalchemy import BigInteger, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from module_agent.shared.database.base import Base
from module_agent.workflow.domain import ModuleGraphState


class WorkflowStateModel(Base):
    __tablename__ = "module_workflow_states"

    literature_run_id: Mapped[int] = mapped_column(
        ForeignKey("literature_runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    node: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[ModuleGraphState] = mapped_column(JSONB, nullable=False)
    accepted_code_run_id: Mapped[int | None] = mapped_column(BigInteger)
