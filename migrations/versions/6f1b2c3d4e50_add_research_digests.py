"""Add research digests.

Revision ID: 6f1b2c3d4e50
Revises: 9d25a1c3e740
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '6f1b2c3d4e50'
down_revision = '9d25a1c3e740'
branch_labels = None
depends_on = None


def upgrade():
    json_type = sa.JSON().with_variant(postgresql.JSONB(), 'postgresql')
    op.create_table('agent_research_digests',
        sa.Column('digest_id', sa.String(36), primary_key=True),
        sa.Column('user_id', sa.String(255), nullable=False),
        sa.Column('digest_date', sa.String(10), nullable=False),
        sa.Column('topics_queried', json_type, nullable=False),
        sa.Column('total_fetched', sa.Integer(), nullable=False),
        sa.Column('items', json_type, nullable=False),
        sa.Column('markdown_summary', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_agent_research_digests_user_id', 'agent_research_digests', ['user_id'])


def downgrade():
    op.drop_index('ix_agent_research_digests_user_id', table_name='agent_research_digests')
    op.drop_table('agent_research_digests')
