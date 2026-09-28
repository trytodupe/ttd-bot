from __future__ import annotations

from datetime import datetime

from nonebot_plugin_orm import Model
from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column


ACTIVE_STATES = ("pending", "queued", "reviewing")


class OsuReplayRequest(Model):
    __tablename__ = "osu_replay_request"
    __table_args__ = (
        Index("ix_osu_replay_request_status_created_at", "status", "created_at"),
        Index("ix_osu_replay_request_user_qq_status", "user_qq", "status"),
        Index(
            "uq_osu_replay_request_active_user",
            "user_qq",
            unique=True,
            postgresql_where=text("status IN ('pending', 'queued', 'reviewing')"),
            sqlite_where=text("status IN ('pending', 'queued', 'reviewing')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_qq: Mapped[str] = mapped_column(String(32))
    osu_username: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending")

    created_at: Mapped[datetime] = mapped_column(DateTime())
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    confirmed_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    taken_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    reviewer_qq: Mapped[str | None] = mapped_column(String(32), nullable=True)
    recording_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(), nullable=True
    )
    recording_ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(), nullable=True
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    cooldown_cleared_at: Mapped[datetime | None] = mapped_column(
        DateTime(), nullable=True
    )

    origin_group_id: Mapped[str] = mapped_column(String(32))
    recording_group_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text(), nullable=True)


class OsuReplayReviewMessage(Model):
    __tablename__ = "osu_replay_review_message"
    __table_args__ = (
        UniqueConstraint(
            "request_id",
            "seq",
            name="uq_osu_replay_review_message_request_seq",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[int] = mapped_column(
        ForeignKey("osu_replay_request.id"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    sender_qq: Mapped[str] = mapped_column(String(32), nullable=False)
    sent_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    message_blocks: Mapped[list] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False
    )


class OsuReplayReviewer(Model):
    __tablename__ = "osu_replay_reviewer"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_qq: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    added_by: Mapped[str] = mapped_column(String(32), nullable=False)
    added_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
