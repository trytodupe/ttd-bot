from __future__ import annotations

import asyncio
import datetime
import sqlite3

from nonebot import CommandGroup, get_driver, logger, on_message, require
from nonebot.adapters.onebot.v11 import GroupMessageEvent
from nonebot.rule import Rule, is_type, to_me
from sqlalchemy import select

require("nonebot_plugin_orm")
require("nonebot_plugin_uninfo")
require("nonebot_plugin_chatrecorder")

from nonebot_plugin_chatrecorder.model import MessageRecord
from nonebot_plugin_orm import get_session
from nonebot_plugin_uninfo.orm import SessionModel, UserModel

from src.db_tuning import register_alembic_index_filter

register_alembic_index_filter()

from .__init__ import config
from .citation_counter_db import (
    ensure_initialized,
    get_counts_by_date_sync,
    get_total_counts_sync,
    increment_citation_sync,
)


citation_db = config.citation_counter_db_path

command_rule = is_type(GroupMessageEvent) & to_me()
cite_cmd_group = CommandGroup("cite", rule=command_rule, priority=10, block=True)

cmd = cite_cmd_group.command(tuple())
today_cmd = cite_cmd_group.command("today")
yesterday_cmd = cite_cmd_group.command("yesterday")
total_cmd = cite_cmd_group.command("total")


@get_driver().on_startup
async def _init_citation_storage() -> None:
    try:
        await asyncio.to_thread(ensure_initialized, citation_db)
    except Exception as exc:
        logger.warning(f"Failed to initialize citation_counter DB: {exc}")


async def _resolve_user_names(user_ids: list[int]) -> dict[int, str]:
    if not user_ids:
        return {}
    str_ids = [str(uid) for uid in user_ids]
    names: dict[int, str] = {uid: str(uid) for uid in user_ids}
    async with get_session() as db_session:
        statement = select(UserModel.user_id, UserModel.user_data).where(
            UserModel.user_id.in_(str_ids)
        )
        result = await db_session.execute(statement)
        for uid_str, user_data in result.all():
            try:
                uid_int = int(uid_str)
            except (TypeError, ValueError):
                continue
            if isinstance(user_data, dict):
                name = user_data.get("name")
                if name:
                    names[uid_int] = str(name)
    return names


async def handle_command(
    event: GroupMessageEvent,
    date: datetime.date | None,
    prompt: str,
    finish_cmd,
) -> None:
    group_id = event.group_id
    try:
        if date is None:
            counts = await asyncio.to_thread(get_total_counts_sync, citation_db, group_id)
        else:
            counts = await asyncio.to_thread(
                get_counts_by_date_sync, citation_db, group_id, date
            )
    except sqlite3.Error as exc:
        logger.error(f"citation_counter SQLite read failed: {exc}")
        await finish_cmd.finish("出错了..")
        return

    if not counts:
        await finish_cmd.finish(f"{prompt}无数据")
        return

    user_names = await _resolve_user_names(list(counts.keys()))
    lines = [f"{user_names.get(uid, str(uid))}: {cnt}" for uid, cnt in counts.items()]
    await finish_cmd.finish(f"{prompt}引用数：\n" + "\n".join(lines))


@cmd.handle()
async def _(event: GroupMessageEvent) -> None:
    await handle_command(event, datetime.date.today(), "今日", cmd)


@today_cmd.handle()
async def _(event: GroupMessageEvent) -> None:
    await handle_command(event, datetime.date.today(), "今日", today_cmd)


@yesterday_cmd.handle()
async def _(event: GroupMessageEvent) -> None:
    await handle_command(
        event, datetime.date.today() - datetime.timedelta(days=1), "昨日", yesterday_cmd
    )


@total_cmd.handle()
async def _(event: GroupMessageEvent) -> None:
    await handle_command(event, None, "本群", total_cmd)


def _extract_reply_message_id(event: GroupMessageEvent) -> str | None:
    for seg in event.original_message:
        if seg.type == "reply":
            raw_id = seg.data.get("id")
            if raw_id is None:
                return None
            try:
                if int(raw_id) == 0:
                    return None
            except (TypeError, ValueError):
                return None
            return str(raw_id)
    return None


def is_reply(event: GroupMessageEvent) -> bool:
    if str(event.user_id) in config.citation_counter_ignore_user_ids:
        return False
    return _extract_reply_message_id(event) is not None


async def get_user_id_from_message_id(message_id: str) -> str | None:
    async with get_session() as db_session:
        statement = (
            select(UserModel.user_id)
            .join(SessionModel, UserModel.id == SessionModel.user_persist_id)
            .join(MessageRecord, SessionModel.id == MessageRecord.session_persist_id)
            .where(MessageRecord.message_id == message_id)
            .order_by(MessageRecord.id.desc())
            .limit(1)
        )
        result = await db_session.execute(statement)
        return result.scalar_one_or_none()


reply = on_message(rule=Rule(is_reply), priority=50, block=False)


@reply.handle()
async def _(event: GroupMessageEvent) -> None:
    reply_message_id = _extract_reply_message_id(event)
    if reply_message_id is None:
        return

    replied_user_id: str | None = None
    event_reply = getattr(event, "reply", None)
    if event_reply is not None:
        sender = getattr(event_reply, "sender", None)
        sender_uid = getattr(sender, "user_id", None)
        if sender_uid:
            replied_user_id = str(sender_uid)

    if not replied_user_id:
        replied_user_id = await get_user_id_from_message_id(reply_message_id)

    if not replied_user_id:
        logger.debug(f"citation_counter: replied user id not found for msg {reply_message_id}")
        return

    try:
        replied_uid_int = int(replied_user_id)
    except ValueError:
        return

    try:
        await asyncio.to_thread(
            increment_citation_sync,
            citation_db,
            event.group_id,
            datetime.date.today(),
            replied_uid_int,
        )
    except sqlite3.Error as exc:
        logger.error(f"citation_counter SQLite write failed: {exc}")
