import logging
import random
from pathlib import Path

from nonebot import on_message, Bot, require, CommandGroup
from nonebot.rule import Rule, to_me
from nonebot.plugin import PluginMetadata
from nonebot.params import CommandArg
from nonebot.adapters.onebot.v11 import (
    GroupMessageEvent,
    Event,
    MessageEvent,
    Message,
)
from nonebot.permission import SUPERUSER
import nonebot_plugin_localstore as store

from src.plugins._reaction_catalog import (
    ENABLED_RANDOM_REACTIONS,
    REACTIONS_BY_ID,
    find_reaction,
)
from .user_storage import FixedReactionStorage, UserStorage

require("nonebot_plugin_localstore")

DATA_FILE: Path = store.get_data_file(plugin_name="nonebot_plugin_auto_react", filename="target_users.json")
FIXED_REACTIONS_FILE: Path = store.get_data_file(
    plugin_name="nonebot_plugin_auto_react", filename="fixed_reactions.json"
)
user_storage = UserStorage(DATA_FILE)
fixed_reaction_storage = FixedReactionStorage(FIXED_REACTIONS_FILE)


__plugin_meta__ = PluginMetadata(
    name="auto-react",
    description="",
    usage="",
)


async def target_user(event: Event):
    return user_storage.has_user(event.get_user_id())


matcher = on_message(
    rule=Rule(target_user),
    priority=1000,
    block=False,
)

@matcher.handle()
async def handle(bot: Bot, event: GroupMessageEvent):
    try:
        fixed_reaction_id = fixed_reaction_storage.get_reaction(event.get_user_id())
        reaction = REACTIONS_BY_ID.get(fixed_reaction_id or "")
        if reaction is None:
            reaction = random.choice(ENABLED_RANDOM_REACTIONS)

        await bot.call_api(
            "set_msg_emoji_like",  # OneBot协议标准API
            message_id=event.message_id,
            emoji_id=reaction.reaction_id,  # 目标表情ID
        )
        
    except Exception as e:
        logging.error(f"Failed to add emoji reaction: {e}")



react_cmd_group = CommandGroup("react", rule=to_me(), permission=SUPERUSER, priority=10, block=True)
add_cmd = react_cmd_group.command("add ")
remove_cmd = react_cmd_group.command("remove ")
set_cmd = react_cmd_group.command("set ")
unset_cmd = react_cmd_group.command("unset ")

@add_cmd.handle()
async def handle_add(event: MessageEvent, args: Message = CommandArg()):
    parts = args.extract_plain_text().strip().split()
    if not parts:
        await add_cmd.finish("[!] 用法：ttd react add <QQ号>")
    user_id = parts[0]

    if not user_id.isdigit():
        await add_cmd.finish("[!] 用户ID 应该只包含数字")
    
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
    
    removed_user = user_storage.remove_user(user_id)
    removed_fixed_reaction = fixed_reaction_storage.remove_reaction(user_id)
    if removed_user:
        await remove_cmd.finish(f"[-] 已移除用户 {user_id}")
    if removed_fixed_reaction:
        await remove_cmd.finish(f"[-] 已移除用户 {user_id} 的固定表情配置")
    else:
        await remove_cmd.finish(f"[!] 用户 {user_id} 不存在")


@set_cmd.handle()
async def handle_set(event: MessageEvent, args: Message = CommandArg()):
    parts = args.extract_plain_text().strip().split(maxsplit=1)
    if len(parts) != 2:
        await set_cmd.finish("[!] 用法：ttd react set <QQ号> <表情或ID>")

    user_id, reaction_input = parts
    if not user_id.isdigit():
        await set_cmd.finish("[!] 用户ID 应该只包含数字")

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
