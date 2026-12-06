"""Add agent users.

Revision ID: b7c8d9e0f123
Revises: 6f1b2c3d4e50
"""
from alembic import op
import sqlalchemy as sa

revision = 'b7c8d9e0f123'
down_revision = '6f1b2c3d4e50'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'agent_users',
        sa.Column('id', sa.String(64), primary_key=True),
        sa.Column('username', sa.String(64), nullable=False),
        sa.Column('email', sa.String(255), nullable=False),
        sa.Column('display_name', sa.String(128), nullable=False),
        sa.Column('password_hash', sa.String(255), nullable=False),
        sa.Column('onboarding_completed', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_agent_users_username', 'agent_users', ['username'], unique=True)
    op.create_index('ix_agent_users_email', 'agent_users', ['email'], unique=True)


def downgrade():
    op.drop_index('ix_agent_users_email', table_name='agent_users')
    op.drop_index('ix_agent_users_username', table_name='agent_users')
    op.drop_table('agent_users')
