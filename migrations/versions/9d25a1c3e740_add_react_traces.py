"""Add ReAct run traces."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '9d25a1c3e740'
down_revision = '48e9b60c3d12'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('agent_react_traces',
        sa.Column('trace_id', sa.String(36), primary_key=True),
        sa.Column('paper_title', sa.Text(), nullable=False),
        sa.Column('workspace_path', sa.Text(), nullable=False),
        sa.Column('status', sa.String(32), nullable=False),
        sa.Column('steps_taken', sa.Integer(), nullable=False),
        sa.Column('max_steps', sa.Integer(), nullable=False),
        sa.Column('final_summary', sa.Text()),
        sa.Column('working_memory_snapshot', sa.JSON().with_variant(postgresql.JSONB(), 'postgresql'), nullable=False),
        sa.Column('episode_memory_id', sa.Integer()),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('finished_at', sa.DateTime(timezone=True)))
    op.create_index('ix_agent_react_traces_created_at', 'agent_react_traces', ['created_at'])


def downgrade():
    op.drop_index('ix_agent_react_traces_created_at', table_name='agent_react_traces')
    op.drop_table('agent_react_traces')
