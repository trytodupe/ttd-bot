from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from nonebot import get_driver, logger, on_message, require
from nonebot.adapters.onebot.v11 import Bot, Event, GroupMessageEvent, Message, MessageSegment
from nonebot.message import event_preprocessor
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule

require("nonebot_plugin_localstore")
require("nonebot_plugin_moellmchats")

import nonebot_plugin_localstore as store
from nonebot_plugin_moellmchats.group_context import register_group_context_provider
from nonebot_plugin_moellmchats.outbound import is_model_reply

from .llm_context import build_context, build_status
from .rules import CABBAGE_ID, GROUP_ID, WINDOW_SIZE, format_probability
from .storage import load_tracker, save_tracker
from .tracker import RepeatTracker

__plugin_meta__ = PluginMetadata(
    name="白菜观察站",
    description="为群 136312506 追踪白菜复读禁言风险，保护危险出站消息并向聊天模型提供现场信息。",
    usage="在群 136312506 中直接发送：白菜",
    supported_adapters={"~onebot.v11"},
)

driver = get_driver()
_trackers: dict[str, RepeatTracker] = {}
_pending_calls: dict[int, tuple[str, int, float, dict[str, Any]]] = {}
_dirty: set[str] = set()
_save_task: asyncio.Task | None = None


def _state_path(self_id: str) -> Path:
    return store.get_data_file(plugin_name="cabbage_guard", filename=f"{int(self_id)}.json")


def _get_tracker(bot: Bot) -> RepeatTracker:
    self_id = str(bot.self_id)
    if self_id not in _trackers:
        _trackers[self_id] = load_tracker(_state_path(self_id))
    return _trackers[self_id]


def _schedule_save(self_id: str) -> None:
    global _save_task
    _dirty.add(str(self_id))
    if _save_task is None or _save_task.done():
        _save_task = asyncio.create_task(_persist())


async def _persist() -> None:
    while _dirty:
        await asyncio.sleep(0.3)
        self_ids = tuple(_dirty)
        _dirty.difference_update(self_ids)
        for self_id in self_ids:
            try:
                payload = _trackers[self_id].to_payload()
                await asyncio.to_thread(save_tracker, _state_path(self_id), payload)
            except Exception:
                logger.exception("Cabbage guard could not persist its window")


@driver.on_shutdown
async def _flush_state() -> None:
    if _save_task is not None:
        await _save_task


def _as_message(value: Any) -> Message:
    if isinstance(value, dict):
        value = [value]
    if isinstance(value, (list, tuple)):
        return Message(
            MessageSegment(segment["type"], dict(segment.get("data") or {}))
            if isinstance(segment, dict) else segment
            for segment in value
        )
    return Message(value)


def _payload_entry(payload: dict[str, Any]) -> dict[str, Any]:
    raw = payload.get("raw_message")
    if not isinstance(raw, str):
        raw = str(_as_message(payload.get("message") or []))
    return {
        "message_id": int(payload["message_id"]),
        "raw": raw,
        "user_id": int(payload["user_id"]),
        "timestamp": float(payload.get("time") or time.time()),
        "sequence": int(payload.get("message_seq") or 0),
    }


async def _fetch_history(bot: Bot) -> list[dict[str, Any]]:
    history: dict[int, dict[str, Any]] = {}
    seen: set[int] = set()
    anchor = 0
    # SnowLuma caps each page at 200 and includes the signed message_id anchor.
    for _ in range(6):
        result = await bot.call_api(
            "get_group_msg_history", group_id=GROUP_ID, count=200, message_id=anchor, reverse_order=True
        )
        page = []
        for item in result.get("messages", []):
            if not isinstance(item, dict):
                continue
            try:
                if int(item.get("group_id", GROUP_ID)) != GROUP_ID:
                    continue
                page.append(_payload_entry(item))
            except (ValueError, TypeError, KeyError):
                continue
        new_ids = {entry["message_id"] for entry in page} - seen
        if not new_ids:
            break
        seen.update(new_ids)
        # Cabbage does not run parseSmoke on its own message_sent events.
        history.update({entry["message_id"]: entry for entry in page if entry["user_id"] != CABBAGE_ID})
        if len(history) >= WINDOW_SIZE:
            break
        oldest = min(page, key=lambda entry: (entry["timestamp"], entry["sequence"]))
        anchor = oldest["message_id"]
        if not anchor:
            break
    return list(history.values())


@driver.on_bot_connect
async def _sync_history(bot: Bot) -> None:
    if not isinstance(bot, Bot):
        return
    tracker = _get_tracker(bot)
    tracker.mark_incomplete()
    try:
        history = await asyncio.wait_for(_fetch_history(bot), timeout=30)
        tracker.replace_history(history)
        logger.info(
            f"Cabbage guard history: {len(history)} messages, "
            f"window {'complete' if tracker.complete else 'incomplete; using conservative protection'}"
        )
    except Exception as error:
        logger.warning(f"Cabbage guard history unavailable ({type(error).__name__}); using conservative protection")
    _schedule_save(bot.self_id)


@driver.on_bot_disconnect
async def _mark_disconnected(bot: Bot) -> None:
    if isinstance(bot, Bot) and str(bot.self_id) in _trackers:
        _trackers[str(bot.self_id)].mark_incomplete()
        _schedule_save(bot.self_id)


@event_preprocessor
async def _observe_event(bot: Bot, event: Event) -> None:
    if not isinstance(bot, Bot) or getattr(event, "group_id", None) != GROUP_ID:
        return
    tracker = _get_tracker(bot)
    payload = event.model_dump()
    post_type = payload.get("post_type")
    if post_type in {"message", "message_sent"} and payload.get("message_type") == "group":
        try:
            entry = _payload_entry(payload)
        except (TypeError, ValueError, KeyError):
            return
        if entry["user_id"] != CABBAGE_ID:
            tracker.observe(**entry)
        if (
            entry["user_id"] == CABBAGE_ID
            and "逃过一劫" in entry["raw"]
            and isinstance(event, GroupMessageEvent)
            and any(
                segment.type == "at" and str(segment.data.get("qq")) == str(bot.self_id)
                for segment in event.original_message
            )
        ):
            tracker.record_notice("escape", text=entry["raw"][:240])
        _schedule_save(bot.self_id)
    elif payload.get("notice_type") == "group_ban" and str(payload.get("user_id")) == str(bot.self_id):
        kind = "lift_ban" if payload.get("sub_type") == "lift_ban" else "ban"
        tracker.record_notice(kind, duration=int(payload.get("duration") or 0), operator_id=payload.get("operator_id"))
        logger.info(f"Cabbage guard observed bot {kind}, duration={payload.get('duration', 0)}s")
        _schedule_save(bot.self_id)


def _is_target_send(bot: Bot, api: str, data: dict[str, Any]) -> bool:
    if not isinstance(bot, Bot) or api not in {"send_msg", "send_group_msg"}:
        return False
    try:
        target_group = int(data.get("group_id") or 0) == GROUP_ID
    except (ValueError, TypeError):
        return False
    return target_group and (api == "send_group_msg" or data.get("message_type", "group") == "group")


def _outgoing_raw(data: dict[str, Any]) -> str:
    value = data["message"]
    if isinstance(value, str) and data.get("auto_escape"):
        return str(MessageSegment.text(value))
    return str(_as_message(value))


@Bot.on_calling_api
async def _protect_send(bot: Bot, api: str, data: dict[str, Any]) -> None:
    if not _is_target_send(bot, api, data) or "message" not in data:
        return
    tracker = _get_tracker(bot)
    raw = _outgoing_raw(data)
    if is_model_reply():
        without_suffix = raw.rstrip("!！")
        risk = tracker.assess(without_suffix)
        if risk.protect:
            logger.info(
                f"Cabbage guard observed group {GROUP_ID} model reply: repeat={risk.count}, "
                f"probability={format_probability(risk.probability)}, "
                f"model_added_suffix={raw != without_suffix}, complete={tracker.complete}"
            )
    elif (risk := tracker.assess(raw)).protect:
        value = data["message"]
        data["message"] = value + "!" if isinstance(value, str) else _as_message(value) + MessageSegment.text("!")
        raw = _outgoing_raw(data)
        logger.info(
            f"Cabbage guard protected group {GROUP_ID} send: repeat={risk.count}, "
            f"probability={format_probability(risk.probability)}, complete={tracker.complete}"
        )
    token = tracker.reserve(raw, user_id=int(bot.self_id))
    now = time.monotonic()
    for key, (_, _, created_at, _) in list(_pending_calls.items()):
        if now - created_at > 120:
            del _pending_calls[key]
    # Retain data until completion/expiry so Python cannot reuse its id for an
    # unrelated API call while a cancelled send is still reserved.
    _pending_calls[id(data)] = (str(bot.self_id), token, now, data)


@Bot.on_called_api
async def _finish_send(bot: Bot, exception: Exception | None, api: str, data: dict[str, Any], result: Any) -> None:
    pending = _pending_calls.pop(id(data), None)
    if pending is None:
        return
    self_id, token, _, _ = pending
    message_id = None
    if exception is None and isinstance(result, dict):
        try:
            message_id = int(result["message_id"])
        except (KeyError, TypeError, ValueError):
            pass
    _trackers[self_id].finish(token, message_id, failed=exception is not None)
    _schedule_save(self_id)


def _provide_llm_context(bot: Bot, event: Event) -> str | None:
    if not isinstance(bot, Bot) or not isinstance(event, GroupMessageEvent) or event.group_id != GROUP_ID:
        return None
    tracker = _trackers.get(str(bot.self_id))
    return build_context(tracker or RepeatTracker(), event.raw_message)


register_group_context_provider("cabbage_guard", _provide_llm_context)


async def _is_status(event: Event) -> bool:
    return (
        isinstance(event, GroupMessageEvent)
        and event.group_id == GROUP_ID
        and event.raw_message == "白菜"
        and len(event.message) == 1
        and event.message[0].type == "text"
        and str(event.message) == "白菜"
    )


status_matcher = on_message(rule=Rule(_is_status), priority=10, block=False)


@status_matcher.handle()
async def _show_status(bot: Bot, event: GroupMessageEvent) -> None:
    await status_matcher.send(MessageSegment.text(build_status(_get_tracker(bot))))
