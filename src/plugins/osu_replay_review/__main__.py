from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from nonebot import CommandGroup, get_driver, logger, on_command, on_message
from nonebot.adapters.onebot.v11 import Bot, Event, GroupMessageEvent, Message, MessageEvent
from nonebot.exception import FinishedException
from nonebot.params import CommandArg
from nonebot.rule import Rule

from . import config, service


_recording_write_lock = asyncio.Lock()

DINDIN_HELP = (
    "丁丁 用法：\n"
    "丁丁 queue <osu用户名>\n"
    "丁丁 status\n"
    "丁丁 cancel\n"
    "reviewer：丁丁老巢 / 丁丁 review [#] / 丁丁 review cancel\n"
    "superuser：丁丁 reviewer add/remove @用户 / 丁丁 reviewer / 丁丁 reset <QQ号>"
)


def _is_superuser(bot: Bot, user_id: str | int) -> bool:
    normalized = str(user_id)
    configured = {str(item) for item in getattr(bot.config, "superusers", set())}
    adapter_name = bot.adapter.get_name().split(maxsplit=1)[0].lower()
    return normalized in configured or f"{adapter_name}:{normalized}" in configured


async def _is_reviewer(bot: Bot, user_id: str | int) -> bool:
    return _is_superuser(bot, user_id) or await service.is_reviewer(str(user_id))


async def _allowed_group_event(event: Event) -> bool:
    return isinstance(event, GroupMessageEvent) and int(event.group_id) in config.osu_replay_review_allowed_group_ids


def _text(args: Message) -> str:
    return args.extract_plain_text().strip()


def _qq_arg(args: Message) -> str:
    for segment in args:
        if getattr(segment, "type", None) == "at":
            qq = str(getattr(segment, "data", {}).get("qq") or "")
            if qq.isdigit():
                return qq
    value = _text(args).split(maxsplit=1)[0] if _text(args) else ""
    value = value.lstrip("#")
    if not value.isdigit():
        raise ValueError("请提供 QQ 号或 @用户。")
    return value


async def _guard_reviewer(bot: Bot, matcher: Any, event: MessageEvent) -> bool:
    if await _is_reviewer(bot, event.user_id):
        return True
    await matcher.finish("你不是 reviewer。")
    return False


async def _guard_superuser(bot: Bot, matcher: Any, event: MessageEvent) -> bool:
    if _is_superuser(bot, event.user_id):
        return True
    await matcher.finish("只有 superuser 可以使用这个命令。")
    return False


def _request_line(request: service.OsuReplayRequest) -> str:
    reviewer = f" reviewer={request.reviewer_qq}" if request.reviewer_qq else ""
    delivery = ""
    if request.status == "completed":
        delivery = " 已发布" if request.delivered_at is not None else " 发布失败"
    return f"#{request.id} {request.status} {request.osu_username} QQ={request.user_qq}{reviewer}{delivery}"


def _error_message(exc: Exception) -> str:
    if isinstance(exc, FinishedException):
        raise exc
    if isinstance(exc, service.CooldownActive):
        return f"冷却中，下次可申请：{exc.available_at:%Y-%m-%d %H:%M}。"
    if isinstance(exc, (service.ReplayQueueError, ValueError)):
        return str(exc)
    logger.exception("osu replay review command failed", exc_info=exc)
    return "处理失败，请稍后再试。"


command_group = CommandGroup("丁丁", rule=Rule(_allowed_group_event), priority=10, block=True)
queue_cmd = command_group.command("queue")
nest_cmd = on_command(
    "丁丁老巢", rule=Rule(_allowed_group_event), priority=10, block=True
)
spaced_nest_cmd = command_group.command("老巢")
status_cmd = command_group.command("status")
cancel_cmd = command_group.command("cancel")
review_cmd = command_group.command("review")
reviewer_cmd = command_group.command("reviewer")
reset_cmd = command_group.command("reset")

help_cmd = command_group.command("help")


@queue_cmd.handle()
async def handle_queue(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not isinstance(event, GroupMessageEvent):
        await queue_cmd.finish("queue 请在群聊中使用。")
    try:
        cooldown_exempt = await _is_reviewer(bot, str(event.user_id))
        request = await service.submit_request(
            str(event.user_id),
            _text(args),
            str(event.group_id),
            cooldown_exempt=cooldown_exempt,
        )
        await queue_cmd.finish(f"已提交 #{request.id}，等待 reviewer 处理。")
    except Exception as exc:
        await queue_cmd.finish(_error_message(exc))


@nest_cmd.handle()
@spaced_nest_cmd.handle()
async def handle_nest(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_reviewer(bot, nest_cmd, event):
        return
    if _text(args):
        await nest_cmd.finish("用法：丁丁老巢")
    requests = await service.list_requests()
    await nest_cmd.finish(
        "\n".join(_request_line(request) for request in requests) or "队列为空。"
    )


@status_cmd.handle()
async def handle_status(bot: Bot, event: MessageEvent) -> None:
    requests = await service.get_user_requests(str(event.user_id))
    if not requests:
        await status_cmd.finish("你还没有 replay review 申请。")
    lines = [_request_line(request) for request in requests]
    latest = requests[0]
    cooldown_exempt = await _is_reviewer(bot, str(event.user_id))
    available_at = (
        service.cooldown_until(latest)
        if latest.status == "completed" and not cooldown_exempt
        else None
    )
    if available_at is not None:
        lines.append(f"下次可申请：{available_at:%Y-%m-%d %H:%M}")
    await status_cmd.finish("\n".join(lines))


@cancel_cmd.handle()
async def handle_cancel(event: MessageEvent) -> None:
    try:
        request = await service.cancel_request(str(event.user_id))
        await cancel_cmd.finish(f"已取消 #{request.id}。")
    except Exception as exc:
        await cancel_cmd.finish(_error_message(exc))


@review_cmd.handle()
async def handle_review(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_reviewer(bot, review_cmd, event):
        return
    parts = _text(args).split()
    action = parts[0].lower() if parts else "take"
    try:
        if action == "cancel":
            if len(parts) != 1:
                await review_cmd.finish("用法：丁丁 review cancel")
            async with _recording_write_lock:
                request = await service.cancel_review(str(event.user_id))
            await review_cmd.finish(f"#{request.id} 已放回队列。")
        if len(parts) > 1:
            await review_cmd.finish("用法：丁丁 review [#] / cancel")
        if action in {"start", "end"}:
            await review_cmd.finish("用法：丁丁 review [#] / cancel")
        if not isinstance(event, GroupMessageEvent):
            await review_cmd.finish("review 请在群聊中使用。")
        request = await service.review_request(
            str(event.user_id), str(event.group_id), parts[0] if parts else None
        )
        await review_cmd.finish(f"已接 #{request.id}，请发送一条审核消息，发送后自动结束。")
    except Exception as exc:
        await review_cmd.finish(_error_message(exc))


@reviewer_cmd.handle()
async def handle_reviewer(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_superuser(bot, reviewer_cmd, event):
        return
    plain_text = _text(args)
    action = plain_text.split(maxsplit=1)[0] if plain_text else ""
    try:
        if not action:
            reviewers = await service.list_reviewers()
            await reviewer_cmd.finish(
                "\n".join(item.user_qq for item in reviewers) or "暂无 reviewer。"
            )
        if action not in {"add", "remove"}:
            await reviewer_cmd.finish("用法：丁丁 reviewer add/remove @用户")
        if any(getattr(segment, "type", None) == "at" for segment in args):
            user_qq = _qq_arg(args)
        else:
            target = plain_text.split(maxsplit=1)
            if len(target) != 2:
                await reviewer_cmd.finish("用法：丁丁 reviewer add/remove @用户")
            user_qq = _qq_arg(Message(target[1]))
        if action == "add":
            await service.add_reviewer(user_qq, str(event.user_id))
            await reviewer_cmd.finish("已添加 reviewer。")
        await service.remove_reviewer(user_qq)
        await reviewer_cmd.finish("已移除 reviewer。")
    except Exception as exc:
        await reviewer_cmd.finish(_error_message(exc))


@reset_cmd.handle()
async def handle_reset(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_superuser(bot, reset_cmd, event):
        return
    try:
        changed = await service.reset_user(_qq_arg(args))
        await reset_cmd.finish(f"已重置 {changed} 条记录。")
    except Exception as exc:
        await reset_cmd.finish(_error_message(exc))


@help_cmd.handle()
async def handle_dindin_help() -> None:
    await help_cmd.finish(DINDIN_HELP)


async def _recording_event(event: Event) -> bool:
    return await _allowed_group_event(event)


recording_matcher = on_message(rule=Rule(_recording_event), priority=1, block=False)


async def _unknown_dindin_event(event: Event) -> bool:
    if not await _allowed_group_event(event):
        return False
    message = getattr(event, "original_message", event.message)
    return message.extract_plain_text().strip().startswith("丁丁")


unknown_command_matcher = on_message(
    rule=Rule(_unknown_dindin_event), priority=11, block=True
)


@unknown_command_matcher.handle()
async def handle_unknown_dindin_command() -> None:
    await unknown_command_matcher.finish(DINDIN_HELP)


@recording_matcher.handle()
async def handle_recording(bot: Bot, event: GroupMessageEvent) -> None:
    raw_message = getattr(event, "original_message", event.message)
    if raw_message.extract_plain_text().strip().startswith("丁丁"):
        return
    try:
        async with _recording_write_lock:
            active = await service.get_active_recording()
            if active is None:
                return
            if str(active.recording_group_id) != str(event.group_id) or str(active.reviewer_qq) != str(event.user_id):
                return
            blocks = service.serialize_message_blocks(raw_message)
            if not blocks:
                return
            sent_at = datetime.fromtimestamp(float(event.time), UTC).replace(tzinfo=None)
            appended = await service.append_recorded_message(
                active.id,
                str(event.user_id),
                str(event.group_id),
                str(event.user_id),
                blocks,
                sent_at,
            )
            if not appended:
                return
            request = await service.end_recording(
                str(event.user_id), str(event.group_id)
            )
        if not await service.deliver_request(bot, request):
            logger.error("automatic replay review delivery failed for #%s", request.id)
    except Exception:
        logger.exception("automatic replay review recording failed")


@get_driver().on_startup
async def _log_plugin_start() -> None:
    logger.info("osu replay review queue loaded")
