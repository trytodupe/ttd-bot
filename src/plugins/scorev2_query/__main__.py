from __future__ import annotations

from typing import Any

from nonebot import logger, on_command
from nonebot.adapters.onebot.v11 import Message
from nonebot.params import CommandArg
from nonebot.rule import to_me

from .client import ScoreV2QueryError, fetch_scorev2, format_scorev2, normalize_username


USAGE = "用法：ttd sv2 <osu! 用户名>"
scorev2_cmd = on_command("sv2", rule=to_me(), priority=10, block=True)


def _extract_username(args: Message) -> str | None:
    parts: list[str] = []
    for segment in args:
        if getattr(segment, "type", None) != "text":
            return None
        parts.append(str(segment.data.get("text", "")))
    return normalize_username("".join(parts))


def _failure_message(exc: ScoreV2QueryError) -> str:
    if exc.kind == "invalid_request":
        return USAGE
    if exc.kind == "not_found":
        return "用户不存在，请检查 osu! 用户名。"
    if exc.kind == "network_error":
        return "ScoreV2 查询失败：网络超时，请稍后重试。"
    if exc.kind == "invalid_response":
        return "ScoreV2 查询失败：服务返回数据异常。"
    return "ScoreV2 查询失败：deranker 服务暂时不可用或用户不存在。"


async def run_scorev2_query(username: str | None, matcher: Any) -> None:
    if username is None:
        await matcher.finish(USAGE)
        return

    try:
        payload = await fetch_scorev2(username)
    except ScoreV2QueryError as exc:
        logger.warning("[ScoreV2] query %s failed (%s): %s", username, exc.kind, exc.reason)
        await matcher.finish(_failure_message(exc))
        return

    await matcher.finish(format_scorev2(payload))


@scorev2_cmd.handle()
async def handle_scorev2(args: Message = CommandArg()) -> None:
    await run_scorev2_query(_extract_username(args), scorev2_cmd)
