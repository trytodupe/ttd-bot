"""Seed the configured initial reviewer."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "7d8f6c1b2a91"
down_revision: str | Sequence[str] | None = "7d8f6c1b2a90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade(name: str = "") -> None:
    if name:
        return
    op.execute(
        sa.text(
            "INSERT INTO osu_replay_reviewer (user_qq, added_by, added_at) "
            "VALUES (:user_qq, :added_by, CURRENT_TIMESTAMP) "
            "ON CONFLICT (user_qq) DO NOTHING"
        ).bindparams(user_qq="2591482572", added_by="system")
    )


def downgrade(name: str = "") -> None:
    if name:
        return
    op.execute(
        sa.text(
            "DELETE FROM osu_replay_reviewer "
            "WHERE user_qq = :user_qq AND added_by = :added_by"
        ).bindparams(user_qq="2591482572", added_by="system")
    )
