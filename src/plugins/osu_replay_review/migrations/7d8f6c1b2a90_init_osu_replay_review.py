"""Create the osu replay review queue tables."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "7d8f6c1b2a90"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = ("osu_replay_review",)
depends_on: str | Sequence[str] | None = None


def upgrade(name: str = "") -> None:
    if name:
        return

    op.create_table(
        "osu_replay_request",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_qq", sa.String(length=32), nullable=False),
        sa.Column("osu_username", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(), nullable=True),
        sa.Column("confirmed_by", sa.String(length=32), nullable=True),
        sa.Column("taken_at", sa.DateTime(), nullable=True),
        sa.Column("reviewer_qq", sa.String(length=32), nullable=True),
        sa.Column("recording_started_at", sa.DateTime(), nullable=True),
        sa.Column("recording_ended_at", sa.DateTime(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("cooldown_cleared_at", sa.DateTime(), nullable=True),
        sa.Column("origin_group_id", sa.String(length=32), nullable=False),
        sa.Column("recording_group_id", sa.String(length=32), nullable=True),
        sa.Column("reject_reason", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_osu_replay_request")),
        info={"bind_key": "osu_replay_review"},
    )
    op.create_index(
        "ix_osu_replay_request_status_created_at",
        "osu_replay_request",
        ["status", "created_at"],
    )
    op.create_index(
        "ix_osu_replay_request_user_qq_status",
        "osu_replay_request",
        ["user_qq", "status"],
    )
    op.create_index(
        "uq_osu_replay_request_active_user",
        "osu_replay_request",
        ["user_qq"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'queued', 'reviewing')"),
        sqlite_where=sa.text("status IN ('pending', 'queued', 'reviewing')"),
    )
    op.create_table(
        "osu_replay_review_message",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.Integer(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("sender_qq", sa.String(length=32), nullable=False),
        sa.Column("sent_at", sa.DateTime(), nullable=False),
        sa.Column(
            "message_blocks",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["osu_replay_request.id"],
            name=op.f("fk_osu_replay_review_message_request_id_osu_replay_request"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_osu_replay_review_message")),
        sa.UniqueConstraint(
            "request_id",
            "seq",
            name="uq_osu_replay_review_message_request_seq",
        ),
        info={"bind_key": "osu_replay_review"},
    )
    op.create_table(
        "osu_replay_reviewer",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_qq", sa.String(length=32), nullable=False),
        sa.Column("added_by", sa.String(length=32), nullable=False),
        sa.Column("added_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_osu_replay_reviewer")),
        sa.UniqueConstraint("user_qq", name="uq_osu_replay_reviewer_user_qq"),
        info={"bind_key": "osu_replay_review"},
    )


def downgrade(name: str = "") -> None:
    if name:
        return
    op.drop_table("osu_replay_reviewer")
    op.drop_table("osu_replay_review_message")
    op.drop_index("uq_osu_replay_request_active_user", table_name="osu_replay_request")
    op.drop_index("ix_osu_replay_request_user_qq_status", table_name="osu_replay_request")
    op.drop_index("ix_osu_replay_request_status_created_at", table_name="osu_replay_request")
    op.drop_table("osu_replay_request")
