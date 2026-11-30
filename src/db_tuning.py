"""Idempotent PostgreSQL index maintenance for third-party ORM tables."""

from __future__ import annotations

from typing import Any

from nonebot import logger
from sqlalchemy import text


_TUNED_INDEX_NAMES = frozenset(
    {
        "ix_chatrecorder_msg_id",
        "ix_chatrecorder_session_time",
    }
)

_STARTUP_INDEX_STATEMENTS = (
    (
        "CREATE INDEX IF NOT EXISTS ix_chatrecorder_msg_id "
        "ON nonebot_plugin_chatrecorder_messagerecord_v2 (message_id)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_chatrecorder_session_time "
        'ON nonebot_plugin_chatrecorder_messagerecord_v2 (session_persist_id, "time" DESC)'
    ),
)


def register_alembic_index_filter() -> None:
    """Keep custom performance indexes invisible to nonebot-plugin-orm autogenerate checks."""
    from nonebot_plugin_orm import plugin_config as orm_config
    from nonebot_plugin_orm.env import no_drop_table

    existing = orm_config.alembic_context.get("include_object")
    if getattr(existing, "_ttd_db_tuning_wrapped", False):
        return

    base_filter = existing or no_drop_table

    def _include_object(
        obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
    ) -> bool:
        if type_ == "index" and name in _TUNED_INDEX_NAMES:
            return False
        return base_filter(obj, name, type_, reflected, compare_to)

    _include_object._ttd_db_tuning_wrapped = True  # type: ignore[attr-defined]
    orm_config.alembic_context["include_object"] = _include_object


async def ensure_chatrecorder_indexes() -> None:
    """Ensure hot-path indexes exist on chatrecorder without altering its Alembic tree."""
    from nonebot_plugin_orm import get_session

    try:
        async with get_session() as session:
            conn = await session.connection()
            if conn.dialect.name != "postgresql":
                return
            for stmt in _STARTUP_INDEX_STATEMENTS:
                await session.execute(text(stmt))
            preload = (
                await session.scalar(text("SHOW shared_preload_libraries")) or ""
            )
            if "pg_stat_statements" in preload:
                async with session.begin_nested():
                    await session.execute(
                        text("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
                    )
            await session.commit()
    except Exception as exc:
        logger.warning(f"Skipped chatrecorder index check: {exc}")
