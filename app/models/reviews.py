"""Shared human reviews, isolated by audit even when the conversation repeats."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class _ReviewScope:
    org_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    project_id: Mapped[UUID] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))


class ReviewBoard(_ReviewScope, Base):
    __tablename__ = "review_boards"

    audit_id: Mapped[UUID] = mapped_column(
        ForeignKey("audits.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int]
    reviewer_ids: Mapped[list[str]] = mapped_column(ARRAY(String(64)))


class ReviewCard(_ReviewScope, Base):
    __tablename__ = "review_cards"

    link_id: Mapped[UUID] = mapped_column(
        ForeignKey("audit_conversations.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int]
    stage: Mapped[str] = mapped_column(String(8))
    started: Mapped[bool]
    assignee_id: Mapped[str | None] = mapped_column(ForeignKey("users.public_id"))

    __table_args__ = (
        CheckConstraint("stage IN ('todo','doing','done')", name="review_stage"),
        CheckConstraint("stage = 'todo' OR started", name="review_started"),
    )


class ReviewEntry(_ReviewScope, Base):
    """One note or recorded absence per card version, in chronological order."""

    __tablename__ = "review_entries"

    link_id: Mapped[UUID] = mapped_column(
        ForeignKey("review_cards.link_id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[str] = mapped_column(String(64))
    author_name: Mapped[str] = mapped_column(String(200))
    text: Mapped[str] = mapped_column(Text)
    from_id: Mapped[str | None] = mapped_column(String(64))
    to_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint("(from_id IS NULL) = (to_id IS NULL)", name="review_recovery"),
    )
