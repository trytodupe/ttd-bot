from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any

from nonebot import get_driver, get_plugin_config, logger, on_notice
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupDecreaseNoticeEvent,
    GroupIncreaseNoticeEvent,
    GroupMessageEvent,
    PrivateMessageEvent,
)
from nonebot.plugin import PluginMetadata
from pydantic import BaseModel

GROUP_SUPERUSER_GATE_INTERFACE_VERSION = 2
_EVENT_CACHE_LIMIT = 1024
# Membership changes trigger immediate invalidation via GroupIncrease/Decrease
# notices, so a 30-minute TTL avoids redundant get_group_member_list RPCs.
_GROUP_CACHE_TTL_SECONDS = 1800.0
_FAILURE_CACHE_TTL_SECONDS = 15.0
# Maps (self_id, group_id) -> (allowed, expires_at_monotonic)
_event_access_cache: OrderedDict[tuple[str, int], tuple[bool, float]] = OrderedDict()


class Config(BaseModel):
    group_superuser_gate_private_enabled: bool = True


__plugin_meta__ = PluginMetadata(
    name="group-superuser-gate",
    description="Shared same-group superuser access gate for internal plugins.",
    usage="Internal plugin.",
    type="library",
    config=Config,
    supported_adapters={"~onebot.v11"},
)
pconfig = get_plugin_config(Config)


@get_driver().on_startup
def log_gate_config() -> None:
    logger.info(
        "Group superuser gate configured: "
        f"private_enabled={pconfig.group_superuser_gate_private_enabled}"
    )


def _configured_superusers() -> set[str]:
    configured = getattr(get_driver().config, "superusers", set()) or set()
    return {str(user_id).strip() for user_id in configured if str(user_id).strip()}


def _group_cache_key(bot: Bot, group_id: int) -> tuple[str, int]:
    return str(bot.self_id), int(group_id)


def _get_cached_result(key: tuple[str, int]) -> bool | None:
    entry = _event_access_cache.get(key)
    if entry is None:
        return None
    allowed, expires_at = entry
    if expires_at <= time.monotonic():
        _event_access_cache.pop(key, None)
        return None
    _event_access_cache.move_to_end(key)
    return allowed


def _cache_result(
    key: tuple[str, int] | None, allowed: bool, *, ttl: float = _GROUP_CACHE_TTL_SECONDS
) -> None:
    if key is None:
        return
    _event_access_cache[key] = (allowed, time.monotonic() + ttl)
    _event_access_cache.move_to_end(key)
    while len(_event_access_cache) > _EVENT_CACHE_LIMIT:
        _event_access_cache.popitem(last=False)


def invalidate_group_cache(self_id: str | int, group_id: int) -> None:
    _event_access_cache.pop((str(self_id), int(group_id)), None)


def _matches_superuser(bot: Bot, user_id: Any, superusers: set[str]) -> bool:
    normalized = str(user_id).strip()
    adapter_name = bot.adapter.get_name().split(maxsplit=1)[0].lower()
    return normalized in superusers or f"{adapter_name}:{normalized}" in superusers


async def _group_has_superuser(bot: Bot, event: GroupMessageEvent) -> bool:
    cache_key = _group_cache_key(bot, event.group_id)
    cached = _get_cached_result(cache_key)
    if cached is not None:
        return cached

    superusers = _configured_superusers()
    if not superusers:
        _cache_result(cache_key, False)
        return False

    try:
        members = await bot.get_group_member_list(group_id=event.group_id)
    except Exception:
        logger.warning(
            f"Failed to check superuser membership for group {event.group_id}",
            exc_info=True,
        )
        _cache_result(cache_key, False, ttl=_FAILURE_CACHE_TTL_SECONDS)
        return False

    allowed = any(
        _matches_superuser(bot, member["user_id"], superusers)
        for member in members
        if member.get("user_id") is not None
    )
    _cache_result(cache_key, allowed)
    return allowed


async def event_access_allowed(bot: Bot, event: Any) -> bool:
    if isinstance(event, PrivateMessageEvent):
        return pconfig.group_superuser_gate_private_enabled
    if isinstance(event, GroupMessageEvent):
        return await _group_has_superuser(bot, event)
    return False


async def _is_superuser_membership_change(
    bot: Bot, event: GroupIncreaseNoticeEvent | GroupDecreaseNoticeEvent
) -> bool:
    superusers = _configured_superusers()
    if not superusers:
        return False
    return _matches_superuser(bot, event.user_id, superusers)


_membership_notice = on_notice(
    rule=_is_superuser_membership_change,
    priority=1,
    block=False,
)


@_membership_notice.handle()
async def _handle_superuser_membership_change(
    bot: Bot, event: GroupIncreaseNoticeEvent | GroupDecreaseNoticeEvent
) -> None:
    invalidate_group_cache(bot.self_id, event.group_id)


__all__ = [
    "GROUP_SUPERUSER_GATE_INTERFACE_VERSION",
    "event_access_allowed",
    "invalidate_group_cache",
]
