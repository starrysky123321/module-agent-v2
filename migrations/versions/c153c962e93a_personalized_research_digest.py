"""Store research preferences in accounts and deduplicate activity events."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c153c962e93a"
down_revision = "b7c8d9e0f123"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_users", sa.Column("research_profile", JSONB, server_default=sa.text("'{}'"), nullable=False))
    op.execute("""
        UPDATE agent_users AS account
        SET research_profile = jsonb_build_object(
            'research_topics', profile.research_topics,
            'keywords', profile.keywords,
            'excluded_keywords', profile.excluded_keywords,
            'preferred_venues', profile.preferred_venues,
            'preferred_frameworks', profile.preferred_frameworks,
            'digest_enabled', profile.digest_enabled,
            'updated_at', profile.updated_at
        )
        FROM agent_user_profiles AS profile
        WHERE profile.user_id = account.id
    """)
    for field, limit in (
        ("research_topics", 20), ("keywords", 100), ("excluded_keywords", 100),
        ("preferred_venues", 100), ("preferred_frameworks", 100),
    ):
        op.execute(f"""
            UPDATE agent_users AS account
            SET research_profile = jsonb_set(research_profile, '{{{field}}}', (
                SELECT COALESCE(jsonb_agg(term ORDER BY position), '[]'::jsonb)
                FROM (
                    SELECT left(value, 120) AS term, position
                    FROM jsonb_array_elements_text(account.research_profile -> '{field}')
                        WITH ORDINALITY AS entry(value, position)
                    WHERE btrim(value) <> ''
                    ORDER BY position
                    LIMIT {limit}
                ) AS preferences
            ))
            WHERE research_profile ? '{field}'
        """)
    op.create_index("ix_agent_digest_user_day", "agent_research_digests", ["user_id", "digest_date"])
    op.add_column("agent_paper_feedback", sa.Column("event_key", sa.String(160), nullable=True))
    op.create_unique_constraint("uq_agent_feedback_user_event", "agent_paper_feedback", ["user_id", "event_key"])


def downgrade() -> None:
    op.drop_constraint("uq_agent_feedback_user_event", "agent_paper_feedback", type_="unique")
    op.drop_column("agent_paper_feedback", "event_key")
    op.drop_index("ix_agent_digest_user_day", table_name="agent_research_digests")
    op.execute("""
        INSERT INTO agent_user_profiles (
            user_id, research_topics, keywords, excluded_keywords, preferred_venues,
            preferred_frameworks, digest_enabled, updated_at
        )
        SELECT id, COALESCE(research_profile -> 'research_topics', '[]'::jsonb),
            COALESCE(research_profile -> 'keywords', '[]'::jsonb),
            COALESCE(research_profile -> 'excluded_keywords', '[]'::jsonb),
            COALESCE(research_profile -> 'preferred_venues', '[]'::jsonb),
            COALESCE(research_profile -> 'preferred_frameworks', '[]'::jsonb),
            COALESCE((research_profile ->> 'digest_enabled')::boolean, true),
            COALESCE((research_profile ->> 'updated_at')::timestamptz, created_at)
        FROM agent_users
        ON CONFLICT (user_id) DO UPDATE SET
            research_topics = EXCLUDED.research_topics,
            keywords = EXCLUDED.keywords,
            excluded_keywords = EXCLUDED.excluded_keywords,
            preferred_venues = EXCLUDED.preferred_venues,
            preferred_frameworks = EXCLUDED.preferred_frameworks,
            digest_enabled = EXCLUDED.digest_enabled,
            updated_at = EXCLUDED.updated_at
    """)
    op.drop_column("agent_users", "research_profile")
