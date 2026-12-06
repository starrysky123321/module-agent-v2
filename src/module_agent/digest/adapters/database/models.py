from datetime import datetime
from sqlalchemy import DateTime, Index, Integer, JSON, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from module_agent.shared.database.base import Base

json_type = JSON().with_variant(JSONB(), 'postgresql')


class AgentResearchDigestModel(Base):
    __tablename__ = 'agent_research_digests'
    __table_args__ = (Index('ix_agent_digest_user_day', 'user_id', 'digest_date'),)
    digest_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(255), index=True)
    digest_date: Mapped[str] = mapped_column(String(10))
    topics_queried: Mapped[list] = mapped_column(json_type)
    total_fetched: Mapped[int] = mapped_column(Integer)
    items: Mapped[list] = mapped_column(json_type)
    markdown_summary: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
