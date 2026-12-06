"""Add agent research profiles, feedback, and episodic memory."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '48e9b60c3d12'
down_revision = '7c9d4e2a1f85'
branch_labels = None
depends_on = None


def upgrade() -> None:
    jsonb = postgresql.JSONB()
    op.create_table('agent_user_profiles',
        sa.Column('user_id', sa.String(255), primary_key=True),
        *[sa.Column(name, jsonb, nullable=False) for name in ('research_topics', 'keywords', 'excluded_keywords', 'preferred_venues', 'preferred_frameworks')],
        sa.Column('digest_enabled', sa.Boolean(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False))
    op.create_table('agent_paper_feedback',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('user_id', sa.String(255), nullable=False),
        sa.Column('paper_source_id', sa.String(255), nullable=False),
        sa.Column('title', sa.Text(), nullable=False), sa.Column('action', sa.String(32), nullable=False),
        sa.Column('keywords', jsonb, nullable=False), sa.Column('note', sa.Text()),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_agent_paper_feedback_user_id', 'agent_paper_feedback', ['user_id'])
    op.create_index('ix_agent_paper_feedback_paper_source_id', 'agent_paper_feedback', ['paper_source_id'])
    op.create_table('agent_episodic_memories',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column('paper_title', sa.Text(), nullable=False), sa.Column('repo_url', sa.Text()),
        sa.Column('error_signature', sa.Text(), nullable=False), sa.Column('error_category', sa.String(255), nullable=False),
        sa.Column('root_cause', sa.Text(), nullable=False), sa.Column('fix_strategy', sa.Text(), nullable=False),
        sa.Column('verified', sa.Boolean(), nullable=False), sa.Column('tags', jsonb, nullable=False),
        sa.Column('embedding', jsonb), sa.Column('hit_count', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_agent_episodic_memories_error_category', 'agent_episodic_memories', ['error_category'])


def downgrade() -> None:
    op.drop_table('agent_episodic_memories')
    op.drop_table('agent_paper_feedback')
    op.drop_table('agent_user_profiles')
