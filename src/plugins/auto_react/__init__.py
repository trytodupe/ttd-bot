import asyncio
import logging
import random
from dataclasses import dataclass
from pathlib import Path

from nonebot import Bot, CommandGroup, on_message, require
from nonebot.adapters.onebot.v11 import Event, GroupMessageEvent, Message, MessageEvent
from nonebot.params import CommandArg
from nonebot.permission import SUPERUSER
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule, to_me
import nonebot_plugin_localstore as store

from src.plugins._reaction_catalog import ENABLED_RANDOM_REACTIONS, ReactionChoice, find_reaction
from .user_storage import FixedReactionStorage, UserStorage

require("nonebot_plugin_localstore")

DATA_FILE: Path = store.get_data_file(
    plugin_name="nonebot_plugin_auto_react", filename="target_users.json"
)
FIXED_REACTIONS_FILE: Path = store.get_data_file(
    plugin_name="nonebot_plugin_auto_react", filename="fixed_reactions.json"
)
LOOP_DATA_FILE: Path = store.get_data_file(
    plugin_name="nonebot_plugin_auto_react", filename="loop_target_users.json"
)
user_storage = UserStorage(DATA_FILE)
fixed_reaction_storage = FixedReactionStorage(FIXED_REACTIONS_FILE)
loop_user_storage = UserStorage(LOOP_DATA_FILE)


@dataclass(slots=True)
class _ReactionSession:
    user_id: str
    message_id: int
    active: bool = True


_reaction_sessions: dict[str, _ReactionSession] = {}
_reaction_tasks: set[asyncio.Task[None]] = set()
_reaction_sessions_lock = asyncio.Lock()
REACTION_OPERATION_DELAY_SECONDS = 3.0
REACTION_CYCLE_DELAY_SECONDS = 1.0
NORMAL_REACTION_PROBABILITY = 0.05


__plugin_meta__ = PluginMetadata(
    name="auto-react",
    description="",
    usage="",
)


async def target_user(event: Event):
    user_id = event.get_user_id()
    return user_storage.has_user(user_id) and not loop_user_storage.has_user(user_id)


async def loop_target_user(event: Event):
    return loop_user_storage.has_user(event.get_user_id())


matcher = on_message(
    rule=Rule(target_user),
    priority=1000,
    block=False,
)
loop_matcher = on_message(
    rule=Rule(loop_target_user),
    priority=1000,
    block=False,
)


@matcher.handle()
async def handle(bot: Bot, event: GroupMessageEvent):
    if random.random() >= NORMAL_REACTION_PROBABILITY:
        return

    try:
        fixed_reaction_id = fixed_reaction_storage.get_reaction(event.get_user_id())
        reaction = find_reaction(fixed_reaction_id) if fixed_reaction_id else None
        if reaction is None:
            reaction = random.choice(ENABLED_RANDOM_REACTIONS)

        await bot.call_api(
            "set_msg_emoji_like",
            message_id=event.message_id,
            emoji_id=reaction.reaction_id,
            set=True,
        )
    except Exception as exc:
        logging.error("Failed to add emoji reaction: %r", exc)


async def _session_is_current(session: _ReactionSession) -> bool:
    async with _reaction_sessions_lock:
        return session.active and _reaction_sessions.get(session.user_id) is session


def _reaction_candidates() -> tuple[ReactionChoice, ...]:
    return ENABLED_RANDOM_REACTIONS


def _parse_set_args(args: Message) -> tuple[str, str] | None:
    plain_text_parts = args.extract_plain_text().strip().split(maxsplit=1)
    if len(plain_text_parts) == 2:
        return plain_text_parts[0], plain_text_parts[1]
    if len(plain_text_parts) != 1:
        return None

    face_ids = [
        str(segment.data.get("id", "")).strip()
        for segment in args
        if segment.type == "face" and str(segment.data.get("id", "")).strip()
    ]
    if len(face_ids) != 1:
        return None
    return plain_text_parts[0], face_ids[0]


async def _fill_message(
    bot: Bot,
    session: _ReactionSession,
    added_reaction_ids: list[str],
) -> None:
    attempted_reaction_ids: set[str] = set()
    candidates = _reaction_candidates()

    while await _session_is_current(session):
        remaining = tuple(
            reaction
            for reaction in candidates
            if reaction.reaction_id not in attempted_reaction_ids
        )
        if not remaining:
            return

        reaction = random.choice(remaining)
        attempted_reaction_ids.add(reaction.reaction_id)
        await asyncio.sleep(REACTION_OPERATION_DELAY_SECONDS)
        try:
            await bot.call_api(
                "set_msg_emoji_like",
                message_id=session.message_id,
                emoji_id=reaction.reaction_id,
                set=True,
            )
        except Exception as exc:
            logging.debug(
                "Stopping reaction fill for message %s after emoji %s: %r",
                session.message_id,
                reaction.reaction_id,
                exc,
            )
            return

        added_reaction_ids.append(reaction.reaction_id)


async def _clear_message_reactions(
    bot: Bot,
    message_id: int,
    reaction_ids: list[str],
) -> None:
    for reaction_id in reaction_ids:
        await asyncio.sleep(REACTION_OPERATION_DELAY_SECONDS)
        try:
            await bot.call_api(
                "set_msg_emoji_like",
                message_id=message_id,
                emoji_id=reaction_id,
                set=False,
            )
        except Exception as exc:
            logging.warning(
                "Failed to remove emoji %s from message %s: %r",
                reaction_id,
                message_id,
                exc,
            )


async def _run_reaction_session(bot: Bot, session: _ReactionSession) -> None:
    try:
        while await _session_is_current(session):
            added_reaction_ids: list[str] = []
            try:
                await _fill_message(bot, session, added_reaction_ids)
            finally:
                await _clear_message_reactions(
                    bot,
                    session.message_id,
                    added_reaction_ids,
                )

            if await _session_is_current(session):
                await asyncio.sleep(REACTION_CYCLE_DELAY_SECONDS)
    except Exception:
        logging.exception(
            "Reaction session failed for user %s and message %s",
            session.user_id,
            session.message_id,
        )
    finally:
        async with _reaction_sessions_lock:
            if _reaction_sessions.get(session.user_id) is session:
                _reaction_sessions.pop(session.user_id, None)


async def _start_reaction_session(bot: Bot, event: GroupMessageEvent) -> None:
    user_id = event.get_user_id()
    async with _reaction_sessions_lock:
        previous_session = _reaction_sessions.get(user_id)
        if previous_session is not None:
            previous_session.active = False
        session = _ReactionSession(user_id=user_id, message_id=event.message_id)
        _reaction_sessions[user_id] = session

    task = asyncio.create_task(_run_reaction_session(bot, session))
    _reaction_tasks.add(task)
    task.add_done_callback(_reaction_tasks.discard)


@loop_matcher.handle()
async def handle_loop(bot: Bot, event: GroupMessageEvent):
    await _start_reaction_session(bot, event)


async def _stop_reaction_session(user_id: str) -> None:
    async with _reaction_sessions_lock:
        session = _reaction_sessions.pop(user_id, None)
        if session is not None:
            session.active = False


react_cmd_group = CommandGroup(
    "react", rule=to_me(), permission=SUPERUSER, priority=10, block=True
)
add_cmd = react_cmd_group.command("add ")
remove_cmd = react_cmd_group.command("remove ")
set_cmd = react_cmd_group.command("set ")
unset_cmd = react_cmd_group.command("unset ")
loop_add_cmd = react_cmd_group.command(("loop", "add "))
loop_remove_cmd = react_cmd_group.command(("loop", "remove "))


@add_cmd.handle()
async def handle_add(event: MessageEvent, args: Message = CommandArg()):
    parts = args.extract_plain_text().strip().split()
    if not parts:
        await add_cmd.finish("[!] 用法：ttd react add <QQ号>")
    user_id = parts[0]

    if not user_id.isdigit():
        await add_cmd.finish("[!] 用户ID 应该只包含数字")
    if loop_user_storage.has_user(user_id):
        await add_cmd.finish("[!] 该用户已在轮转模式，请先使用 ttd react loop remove")

    if user_storage.add_user(user_id):
        await add_cmd.finish(f"[+] 已添加用户 {user_id}")
    else:
        await add_cmd.finish(f"[!] 用户 {user_id} 已存在")


@remove_cmd.handle()
async def handle_remove(event: MessageEvent, args: Message = CommandArg()):
    parts = args.extract_plain_text().strip().split()
    if not parts:
        await remove_cmd.finish("[!] 用法：ttd react remove <QQ号>")
    user_id = parts[0]

    if not user_id.isdigit():
        await remove_cmd.finish("[!] 用户ID 应该只包含数字")
    if loop_user_storage.has_user(user_id):
        await remove_cmd.finish("[!] 该用户在轮转模式，请使用 ttd react loop remove")

    removed_user = user_storage.remove_user(user_id)
    removed_fixed_reaction = fixed_reaction_storage.remove_reaction(user_id)
    await _stop_reaction_session(user_id)
    if removed_user:
        await remove_cmd.finish(f"[-] 已移除用户 {user_id}")
    if removed_fixed_reaction:
        await remove_cmd.finish(f"[-] 已移除用户 {user_id} 的固定表情配置")
    else:
        await remove_cmd.finish(f"[!] 用户 {user_id} 不存在")


@set_cmd.handle()
async def handle_set(event: MessageEvent, args: Message = CommandArg()):
    parsed_args = _parse_set_args(args)
    if parsed_args is None:
        await set_cmd.finish("[!] 用法：ttd react set <QQ号> <表情或ID>")

    user_id, reaction_input = parsed_args
    if not user_id.isdigit():
        await set_cmd.finish("[!] 用户ID 应该只包含数字")
    if loop_user_storage.has_user(user_id):
        await set_cmd.finish("[!] 该用户已在轮转模式，轮转模式不使用固定表情")

    reaction = find_reaction(reaction_input)
    if reaction is None:
        await set_cmd.finish("[!] 不支持该表情，请使用已知表情或其 emoji ID")

    fixed_reaction_storage.set_reaction(user_id, reaction.reaction_id)
    user_storage.add_user(user_id)
    await set_cmd.finish(
        f"[+] 已为用户 {user_id} 设置固定表情 {reaction_input} "
        f"(emoji_id={reaction.reaction_id})"
    )


@unset_cmd.handle()
async def handle_unset(event: MessageEvent, args: Message = CommandArg()):
    parts = args.extract_plain_text().strip().split()
    if not parts:
        await unset_cmd.finish("[!] 用法：ttd react unset <QQ号>")

    user_id = parts[0]
    if not user_id.isdigit():
        await unset_cmd.finish("[!] 用户ID 应该只包含数字")

    if fixed_reaction_storage.remove_reaction(user_id):
        await unset_cmd.finish(f"[+] 已取消用户 {user_id} 的固定表情，之后使用随机表情")
    else:
        await unset_cmd.finish(f"[!] 用户 {user_id} 未设置固定表情")


@loop_add_cmd.handle()
async def handle_loop_add(event: MessageEvent, args: Message = CommandArg()):
    parts = args.extract_plain_text().strip().split()
    if not parts:
        await loop_add_cmd.finish("[!] 用法：ttd react loop add <QQ号>")
    user_id = parts[0]

    if not user_id.isdigit():
        await loop_add_cmd.finish("[!] 用户ID 应该只包含数字")
    if user_storage.has_user(user_id):
        await loop_add_cmd.finish("[!] 该用户已在普通模式，请先使用 ttd react remove")

    if loop_user_storage.add_user(user_id):
        await loop_add_cmd.finish(f"[+] 已添加轮转用户 {user_id}")
    else:
        await loop_add_cmd.finish(f"[!] 轮转用户 {user_id} 已存在")


@loop_remove_cmd.handle()
async def handle_loop_remove(event: MessageEvent, args: Message = CommandArg()):
    parts = args.extract_plain_text().strip().split()
    if not parts:
        await loop_remove_cmd.finish("[!] 用法：ttd react loop remove <QQ号>")
    user_id = parts[0]

    if not user_id.isdigit():
        await loop_remove_cmd.finish("[!] 用户ID 应该只包含数字")

    removed_user = loop_user_storage.remove_user(user_id)
    await _stop_reaction_session(user_id)
    if removed_user:
        await loop_remove_cmd.finish(f"[-] 已移除轮转用户 {user_id}")
    else:
        await loop_remove_cmd.finish(f"[!] 轮转用户 {user_id} 不存在")
