"""Persist the module workflow state machine cursor and state."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "2a1e78204e6b"
down_revision = "93b74deba104"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "module_workflow_states",
        sa.Column(
            "literature_run_id",
            sa.BigInteger(),
            sa.ForeignKey("literature_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("node", sa.String(32), nullable=False),
        sa.Column("state", JSONB(), nullable=False),
        sa.Column("accepted_code_run_id", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("module_workflow_states")
