"""Persist outbound code jobs and inbound processing receipts."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "7c9d4e2a1f85"
down_revision = "2a1e78204e6b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "code_job_outbox",
        sa.Column("message_id", sa.String(255), primary_key=True),
        sa.Column(
            "literature_run_id",
            sa.BigInteger(),
            sa.ForeignKey("literature_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("trace_id", sa.Uuid(), nullable=False),
        sa.Column("compute_target", sa.String(16), nullable=False, server_default="cpu"),
        sa.Column("request", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint(
            "literature_run_id",
            "attempt",
            name="uq_code_job_outbox_execution",
        ),
    )
    op.create_index(
        "ix_code_job_outbox_pending",
        "code_job_outbox",
        ["available_at", "message_id"],
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.create_table(
        "code_job_inbox",
        sa.Column(
            "literature_run_id",
            sa.BigInteger(),
            sa.ForeignKey("literature_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("message_id", sa.String(255), primary_key=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )


def downgrade() -> None:
    op.drop_table("code_job_inbox")
    op.drop_table("code_job_outbox")
