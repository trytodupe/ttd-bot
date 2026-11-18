from __future__ import annotations

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Message, MessageEvent, MessageSegment
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule

__plugin_meta__ = PluginMetadata(
    name="sticker-to-image",
    description="Reply to stickers with a normal image in private chats and group to_me messages.",
    usage="Send a sticker image in private chat, or @ the bot with one in group chat.",
)

_STICKER_SUMMARIES = {"[动画表情]", "[图片]"}


def _should_handle_event(event: MessageEvent) -> bool:
    message_type = str(getattr(event, "message_type", "")).strip().lower()
    if message_type == "private":
        return True
    if message_type == "group":
        return bool(getattr(event, "to_me", False))
    return False


def _is_sticker_image_segment(segment: MessageSegment) -> bool:
    if getattr(segment, "type", None) != "image":
        return False

    data = dict(getattr(segment, "data", {}) or {})

    # Market face (商城表情) converted to image by SnowLuma/NapCat
    if data.get("emoji_id"):
        return True

    sub_type = str(
        data.get("sub_type")
        or data.get("subtype")
        or data.get("subType")
        or ""
    ).strip()
    if sub_type == "1":
        return True

    summary = str(data.get("summary") or "").strip()
    return summary in _STICKER_SUMMARIES


def _extract_sticker_source(message: Message) -> str | None:
    for segment in message:
        if not _is_sticker_image_segment(segment):
            continue

        data = dict(getattr(segment, "data", {}) or {})
        for key in ("url", "file"):
            value = str(data.get(key, "")).strip()
            if value:
                return value
    return None


def _extract_control_text(message: Message) -> str:
    text_parts: list[str] = []
    for segment in message:
        if getattr(segment, "type", None) != "text":
            continue
        text_parts.append(str(getattr(segment, "data", {}).get("text", "")))
    return "".join(text_parts).strip().lower()


def _coerce_message(value: object) -> Message | None:
    if value is None:
        return None
    if isinstance(value, Message):
        return value

    try:
        return Message(value)
    except Exception:
        return None


def _extract_reply_sticker_source(event: MessageEvent) -> str | None:
    if not _should_handle_event(event):
        return None

    control_text = _extract_control_text(event.message)
    if control_text not in {"", "url"}:
        return None

    reply = getattr(event, "reply", None)
    if reply is None:
        return None

    reply_message = _coerce_message(getattr(reply, "message", None))
    if reply_message is None:
        return None
    return _extract_sticker_source(reply_message)


def _build_image_reply(source: str, as_file: bool = False) -> MessageSegment:
    if as_file:
        return MessageSegment("file", {"file": source, "name": "sticker.gif"})
    return MessageSegment.image(source)


def _matches_sticker_event(event: MessageEvent) -> bool:
    if not _should_handle_event(event):
        return False
    return (
        _extract_sticker_source(event.message) is not None
        or _extract_reply_sticker_source(event) is not None
    )


matcher = on_message(rule=Rule(_matches_sticker_event), priority=50, block=False)


@matcher.handle()
async def handle_sticker(event: MessageEvent) -> None:
    if not _should_handle_event(event):
        return

    is_private = str(getattr(event, "message_type", "")).strip().lower() == "private"

    source = _extract_sticker_source(event.message)
    if source:
        return await matcher.finish(_build_image_reply(source, as_file=is_private))

    reply_source = _extract_reply_sticker_source(event)
    if not reply_source:
        return

    if _extract_control_text(event.message) == "url":
        return await matcher.finish(reply_source)

    return await matcher.finish(_build_image_reply(reply_source, as_file=is_private))
