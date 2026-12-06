"""Database models for durable Code Agent job outbox and inbox."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from module_agent.shared.database.base import Base


class CodeJobOutboxModel(Base):
    __tablename__ = "code_job_outbox"
    __table_args__ = (
        UniqueConstraint(
            "literature_run_id",
            "attempt",
            name="uq_code_job_outbox_execution",
        ),
        Index(
            "ix_code_job_outbox_pending",
            "available_at",
            "message_id",
            postgresql_where=text("published_at IS NULL"),
        ),
    )

    message_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    literature_run_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("literature_runs.id", ondelete="CASCADE"),
    )
    attempt: Mapped[int] = mapped_column(Integer)
    trace_id: Mapped[UUID] = mapped_column(Uuid)
    compute_target: Mapped[str] = mapped_column(String(16), default="cpu")
    request: Mapped[dict[str, object]] = mapped_column(JSONB)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )


class CodeJobInboxModel(Base):
    __tablename__ = "code_job_inbox"

    literature_run_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("literature_runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    message_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
