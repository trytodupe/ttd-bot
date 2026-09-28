from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from nonebot import CommandGroup, get_driver, logger, on_message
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
    "reviewer：丁丁 list / confirm <#> / take [#] / start / end\n"
    "丁丁 reject <#> [理由]\n"
    "丁丁 release <#> / discard / resend <#>\n"
    "superuser：丁丁 reviewer add/remove/list @用户 / reset <QQ号>"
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


def _first_arg(args: Message) -> str | None:
    value = _text(args)
    return value.split(maxsplit=1)[0] if value else None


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
    return f"#{request.id} {request.status} {request.osu_username} QQ={request.user_qq}{reviewer}"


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
status_cmd = command_group.command("status")
cancel_cmd = command_group.command("cancel")
list_cmd = command_group.command("list")
confirm_cmd = command_group.command("confirm")
take_cmd = command_group.command("take")
start_cmd = command_group.command("start")
end_cmd = command_group.command("end")
reject_cmd = command_group.command("reject")
release_cmd = command_group.command("release")
discard_cmd = command_group.command("discard")
resend_cmd = command_group.command("resend")

reviewer_add_cmd = command_group.command(("reviewer", "add"))
reviewer_remove_cmd = command_group.command(("reviewer", "remove"))
reviewer_list_cmd = command_group.command(("reviewer", "list"))
reset_cmd = command_group.command("reset")

help_cmd = command_group.command("help")


@queue_cmd.handle()
async def handle_queue(event: MessageEvent, args: Message = CommandArg()) -> None:
    if not isinstance(event, GroupMessageEvent):
        await queue_cmd.finish("queue 请在群聊中使用。")
    try:
        request = await service.submit_request(str(event.user_id), _text(args), str(event.group_id))
        await queue_cmd.finish(f"已提交 #{request.id}，等待 reviewer 确认入队。")
    except Exception as exc:
        await queue_cmd.finish(_error_message(exc))


@status_cmd.handle()
async def handle_status(event: MessageEvent) -> None:
    requests = await service.get_user_requests(str(event.user_id))
    if not requests:
        await status_cmd.finish("你还没有 replay review 申请。")
    lines = [_request_line(request) for request in requests]
    latest = requests[0]
    available_at = service.cooldown_until(latest) if latest.status == "completed" else None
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


@list_cmd.handle()
async def handle_list(bot: Bot, event: MessageEvent) -> None:
    if not await _guard_reviewer(bot, list_cmd, event):
        return
    requests = await service.list_requests()
    await list_cmd.finish("\n".join(_request_line(request) for request in requests) or "队列为空。")


@confirm_cmd.handle()
async def handle_confirm(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_reviewer(bot, confirm_cmd, event):
        return
    try:
        request = await service.confirm_request(_first_arg(args), str(event.user_id))
        await confirm_cmd.finish(f"#{request.id} 已确认入队。")
    except Exception as exc:
        await confirm_cmd.finish(_error_message(exc))


@take_cmd.handle()
async def handle_take(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_reviewer(bot, take_cmd, event):
        return
    try:
        request = await service.take_request(str(event.user_id), _first_arg(args))
        await take_cmd.finish(f"已接 #{request.id}，请在录制群发送 丁丁 start。")
    except Exception as exc:
        await take_cmd.finish(_error_message(exc))


@start_cmd.handle()
async def handle_start(bot: Bot, event: MessageEvent) -> None:
    if not await _guard_reviewer(bot, start_cmd, event):
        return
    if not isinstance(event, GroupMessageEvent):
        await start_cmd.finish("start 请在录制群中使用。")
    try:
        request = await service.start_recording(str(event.user_id), str(event.group_id))
        await start_cmd.finish(f"已开始录制 #{request.id}。")
    except Exception as exc:
        await start_cmd.finish(_error_message(exc))


@end_cmd.handle()
async def handle_end(bot: Bot, event: MessageEvent) -> None:
    if not await _guard_reviewer(bot, end_cmd, event):
        return
    if not isinstance(event, GroupMessageEvent):
        await end_cmd.finish("end 请在录制群中使用。")
    try:
        async with _recording_write_lock:
            request = await service.end_recording(str(event.user_id), str(event.group_id))
        delivered = await service.deliver_request(bot, request)
        if delivered:
            await end_cmd.finish(f"录制结束，#{request.id} 已发布。")
        await end_cmd.finish(f"录制结束，但 #{request.id} 投递失败，请使用 丁丁 resend {request.id}。")
    except Exception as exc:
        await end_cmd.finish(_error_message(exc))


@reject_cmd.handle()
async def handle_reject(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_reviewer(bot, reject_cmd, event):
        return
    parts = _text(args).split(maxsplit=1)
    try:
        request = await service.reject_request(parts[0] if parts else None, parts[1] if len(parts) > 1 else None)
        await reject_cmd.finish(f"已拒绝 #{request.id}。")
    except Exception as exc:
        await reject_cmd.finish(_error_message(exc))


@release_cmd.handle()
async def handle_release(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_reviewer(bot, release_cmd, event):
        return
    try:
        request = await service.release_request(str(event.user_id), _first_arg(args))
        await release_cmd.finish(f"#{request.id} 已放回队列。")
    except Exception as exc:
        await release_cmd.finish(_error_message(exc))


@discard_cmd.handle()
async def handle_discard(bot: Bot, event: MessageEvent) -> None:
    if not await _guard_reviewer(bot, discard_cmd, event):
        return
    try:
        request = await service.discard_current(str(event.user_id))
        await discard_cmd.finish(f"已丢弃当前 review #{request.id}。")
    except Exception as exc:
        await discard_cmd.finish(_error_message(exc))


@resend_cmd.handle()
async def handle_resend(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_reviewer(bot, resend_cmd, event):
        return
    try:
        request = await service.get_request(_first_arg(args))
        if request.status != "completed":
            raise service.InvalidTransition("只有 completed 工单可以 resend。")
        if await service.deliver_request(bot, request):
            await resend_cmd.finish(f"#{request.id} 已重新投递。")
        await resend_cmd.finish(f"#{request.id} 投递失败，未标记 delivered。")
    except Exception as exc:
        await resend_cmd.finish(_error_message(exc))


@reviewer_add_cmd.handle()
async def handle_reviewer_add(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_superuser(bot, reviewer_add_cmd, event):
        return
    try:
        await service.add_reviewer(_qq_arg(args), str(event.user_id))
        await reviewer_add_cmd.finish("已添加 reviewer。")
    except Exception as exc:
        await reviewer_add_cmd.finish(_error_message(exc))


@reviewer_remove_cmd.handle()
async def handle_reviewer_remove(bot: Bot, event: MessageEvent, args: Message = CommandArg()) -> None:
    if not await _guard_superuser(bot, reviewer_remove_cmd, event):
        return
    try:
        await service.remove_reviewer(_qq_arg(args))
        await reviewer_remove_cmd.finish("已移除 reviewer。")
    except Exception as exc:
        await reviewer_remove_cmd.finish(_error_message(exc))


@reviewer_list_cmd.handle()
async def handle_reviewer_list(bot: Bot, event: MessageEvent) -> None:
    if not await _guard_superuser(bot, reviewer_list_cmd, event):
        return
    reviewers = await service.list_reviewers()
    await reviewer_list_cmd.finish("\n".join(item.user_qq for item in reviewers) or "暂无 reviewer。")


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
        await service.append_recorded_message(
            active.id,
            str(event.user_id),
            str(event.group_id),
            str(event.user_id),
            blocks,
            sent_at,
        )


@get_driver().on_startup
async def _log_plugin_start() -> None:
    logger.info("osu replay review queue loaded")
