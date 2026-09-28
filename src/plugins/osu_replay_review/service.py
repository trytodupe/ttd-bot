from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from nonebot.adapters.onebot.v11 import Bot, Message, MessageSegment
from nonebot_plugin_orm import get_session
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from .model import (
    ACTIVE_STATES,
    OsuReplayRequest,
    OsuReplayReviewMessage,
    OsuReplayReviewer,
)
from .logic import (
    cooldown_until,
    serialize_message_blocks,
    validate_osu_username,
)


_recording_session_lock = asyncio.Lock()


class ReplayQueueError(Exception):
    pass


class NotFound(ReplayQueueError):
    pass


class InvalidTransition(ReplayQueueError):
    pass


class CooldownActive(ReplayQueueError):
    def __init__(self, available_at: datetime):
        self.available_at = available_at
        super().__init__(f"cooldown until {available_at.isoformat()}")


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _request_id(value: str | int | None) -> int | None:
    if value is None or not str(value).strip():
        return None
    try:
        result = int(str(value).strip().lstrip("#"))
    except ValueError as exc:
        raise ValueError("工单号必须是数字。") from exc
    if result <= 0:
        raise ValueError("工单号必须是正数。")
    return result


async def is_reviewer(user_qq: str) -> bool:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayReviewer.id).where(OsuReplayReviewer.user_qq == str(user_qq))
        )
        return result.scalar_one_or_none() is not None


async def add_reviewer(user_qq: str, added_by: str) -> None:
    async with get_session() as session:
        existing = await session.execute(
            select(OsuReplayReviewer).where(OsuReplayReviewer.user_qq == str(user_qq))
        )
        if existing.scalar_one_or_none() is not None:
            raise ReplayQueueError("该用户已经是 reviewer。")
        session.add(
            OsuReplayReviewer(
                user_qq=str(user_qq), added_by=str(added_by), added_at=utc_now()
            )
        )
        await session.commit()


async def remove_reviewer(user_qq: str) -> None:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayReviewer).where(OsuReplayReviewer.user_qq == str(user_qq))
        )
        reviewer = result.scalar_one_or_none()
        if reviewer is None:
            raise NotFound("该用户不是 reviewer。")
        await session.delete(reviewer)
        await session.commit()


async def list_reviewers() -> list[OsuReplayReviewer]:
    async with get_session() as session:
        result = await session.execute(select(OsuReplayReviewer).order_by(OsuReplayReviewer.user_qq))
        return list(result.scalars().all())


async def submit_request(user_qq: str, osu_username: str, origin_group_id: str) -> OsuReplayRequest:
    now = utc_now()
    username = validate_osu_username(osu_username)
    async with get_session() as session:
        active = await session.execute(
            select(OsuReplayRequest)
            .where(
                OsuReplayRequest.user_qq == str(user_qq),
                OsuReplayRequest.status.in_(ACTIVE_STATES),
            )
            .with_for_update()
        )
        if active.scalar_one_or_none() is not None:
            raise ReplayQueueError("你已经有一条进行中的申请。")
        previous_result = await session.execute(
            select(OsuReplayRequest)
            .where(
                OsuReplayRequest.user_qq == str(user_qq),
                OsuReplayRequest.status == "completed",
            )
            .order_by(OsuReplayRequest.recording_ended_at.desc())
            .limit(1)
        )
        previous = previous_result.scalar_one_or_none()
        if previous is not None:
            available_at = cooldown_until(previous)
            if available_at is not None and now < available_at:
                raise CooldownActive(available_at)
        request = OsuReplayRequest(
            user_qq=str(user_qq),
            osu_username=username,
            status="pending",
            created_at=now,
            origin_group_id=str(origin_group_id),
        )
        session.add(request)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ReplayQueueError("你已经有一条进行中的申请。") from exc
        await session.refresh(request)
        return request


async def get_user_requests(user_qq: str) -> list[OsuReplayRequest]:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest)
            .where(OsuReplayRequest.user_qq == str(user_qq))
            .order_by(OsuReplayRequest.created_at.desc())
            .limit(5)
        )
        return list(result.scalars().all())


async def get_request(request_id: str | int) -> OsuReplayRequest:
    parsed_id = _request_id(request_id)
    async with get_session() as session:
        request = await session.get(OsuReplayRequest, parsed_id)
        if request is None:
            raise NotFound("没有找到这个工单。")
        return request


async def get_active_recording() -> OsuReplayRequest | None:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest).where(
                OsuReplayRequest.status == "reviewing",
                OsuReplayRequest.recording_started_at.is_not(None),
                OsuReplayRequest.recording_ended_at.is_(None),
            )
        )
        return result.scalars().first()


async def cancel_request(user_qq: str) -> OsuReplayRequest:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest)
            .where(
                OsuReplayRequest.user_qq == str(user_qq),
                OsuReplayRequest.status.in_(("pending", "queued")),
            )
            .with_for_update()
        )
        request = result.scalar_one_or_none()
        if request is None:
            raise NotFound("没有可以取消的申请。")
        request.status = "cancelled"
        await session.commit()
        return request


async def list_requests() -> list[OsuReplayRequest]:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest)
            .where(OsuReplayRequest.status.in_(("pending", "queued", "reviewing")))
            .order_by(OsuReplayRequest.created_at)
        )
        return list(result.scalars().all())


async def confirm_request(request_id: str | int, confirmed_by: str) -> OsuReplayRequest:
    parsed_id = _request_id(request_id)
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest).where(OsuReplayRequest.id == parsed_id).with_for_update()
        )
        request = result.scalar_one_or_none()
        if request is None:
            raise NotFound("没有找到这个工单。")
        if request.status != "pending":
            raise InvalidTransition("只有 pending 工单可以确认入队。")
        request.status = "queued"
        request.confirmed_at = utc_now()
        request.confirmed_by = str(confirmed_by)
        await session.commit()
        return request


async def take_request(reviewer_qq: str, request_id: str | int | None = None) -> OsuReplayRequest:
    parsed_id = _request_id(request_id)
    async with get_session() as session:
        own = await session.execute(
            select(OsuReplayRequest.id).where(
                OsuReplayRequest.reviewer_qq == str(reviewer_qq),
                OsuReplayRequest.status == "reviewing",
            )
        )
        if own.scalar_one_or_none() is not None:
            raise ReplayQueueError("你已经接了一条 reviewing 工单。")
        statement = select(OsuReplayRequest).where(OsuReplayRequest.status == "queued")
        if parsed_id is not None:
            statement = statement.where(OsuReplayRequest.id == parsed_id)
        result = await session.execute(statement.order_by(OsuReplayRequest.created_at).with_for_update())
        request = result.scalars().first()
        if request is None:
            raise NotFound("没有找到可以接的 queued 工单。")
        request.status = "reviewing"
        request.taken_at = utc_now()
        request.reviewer_qq = str(reviewer_qq)
        await session.commit()
        return request


async def start_recording(reviewer_qq: str, group_id: str) -> OsuReplayRequest:
    async with _recording_session_lock:
        return await _start_recording(reviewer_qq, group_id)


async def _start_recording(reviewer_qq: str, group_id: str) -> OsuReplayRequest:
    async with get_session() as session:
        active_result = await session.execute(
            select(OsuReplayRequest.id).where(
                OsuReplayRequest.status == "reviewing",
                OsuReplayRequest.recording_started_at.is_not(None),
                OsuReplayRequest.recording_ended_at.is_(None),
            )
        )
        if active_result.scalar_one_or_none() is not None:
            raise ReplayQueueError("已经有一个录制会话在进行中。")
        result = await session.execute(
            select(OsuReplayRequest)
            .where(
                OsuReplayRequest.status == "reviewing",
                OsuReplayRequest.reviewer_qq == str(reviewer_qq),
            )
            .with_for_update()
        )
        request = result.scalar_one_or_none()
        if request is None:
            raise NotFound("你没有 reviewing 工单。")
        request.recording_started_at = utc_now()
        request.recording_ended_at = None
        request.recording_group_id = str(group_id)
        await session.commit()
        return request


async def end_recording(reviewer_qq: str, group_id: str) -> OsuReplayRequest:
    async with _recording_session_lock:
        return await _end_recording(reviewer_qq, group_id)


async def _end_recording(reviewer_qq: str, group_id: str) -> OsuReplayRequest:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest)
            .where(
                OsuReplayRequest.status == "reviewing",
                OsuReplayRequest.reviewer_qq == str(reviewer_qq),
                OsuReplayRequest.recording_group_id == str(group_id),
                OsuReplayRequest.recording_started_at.is_not(None),
                OsuReplayRequest.recording_ended_at.is_(None),
            )
            .with_for_update()
        )
        request = result.scalar_one_or_none()
        if request is None:
            raise NotFound("你没有在这个群进行中的录制。")
        request.recording_ended_at = utc_now()
        request.status = "completed"
        await session.commit()
        return request


async def release_request(reviewer_qq: str, request_id: str | int) -> OsuReplayRequest:
    parsed_id = _request_id(request_id)
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest)
            .where(
                OsuReplayRequest.id == parsed_id,
                OsuReplayRequest.status == "reviewing",
                OsuReplayRequest.reviewer_qq == str(reviewer_qq),
            )
            .with_for_update()
        )
        request = result.scalar_one_or_none()
        if request is None:
            raise NotFound("没有找到你接的 reviewing 工单。")
        request.status = "queued"
        if request.recording_started_at is not None and request.recording_ended_at is None:
            request.recording_ended_at = utc_now()
        request.reviewer_qq = None
        await session.execute(
            delete(OsuReplayReviewMessage).where(OsuReplayReviewMessage.request_id == request.id)
        )
        await session.commit()
        return request


async def discard_current(reviewer_qq: str) -> OsuReplayRequest:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest)
            .where(
                OsuReplayRequest.status == "reviewing",
                OsuReplayRequest.reviewer_qq == str(reviewer_qq),
            )
            .with_for_update()
        )
        request = result.scalar_one_or_none()
        if request is None:
            raise NotFound("你没有 reviewing 工单。")
        request.status = "cancelled"
        if request.recording_started_at is not None and request.recording_ended_at is None:
            request.recording_ended_at = utc_now()
        await session.execute(
            delete(OsuReplayReviewMessage).where(OsuReplayReviewMessage.request_id == request.id)
        )
        await session.commit()
        return request


async def reject_request(request_id: str | int, reason: str | None) -> OsuReplayRequest:
    parsed_id = _request_id(request_id)
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest).where(OsuReplayRequest.id == parsed_id).with_for_update()
        )
        request = result.scalar_one_or_none()
        if request is None:
            raise NotFound("没有找到这个工单。")
        if request.status != "pending":
            raise InvalidTransition("只有 pending 工单可以拒绝。")
        request.status = "rejected"
        request.reject_reason = (reason or "未说明理由").strip()[:1000]
        await session.commit()
        return request


async def append_recorded_message(
    request_id: int,
    reviewer_qq: str,
    group_id: str,
    sender_qq: str,
    blocks: list[dict[str, Any]],
    sent_at: datetime | None = None,
) -> bool:
    if not blocks:
        return False
    async with get_session() as session:
        request_result = await session.execute(
            select(OsuReplayRequest).where(
                OsuReplayRequest.id == request_id,
                OsuReplayRequest.status == "reviewing",
                OsuReplayRequest.reviewer_qq == str(reviewer_qq),
                OsuReplayRequest.recording_group_id == str(group_id),
                OsuReplayRequest.recording_started_at.is_not(None),
                OsuReplayRequest.recording_ended_at.is_(None),
            )
        )
        request = request_result.scalar_one_or_none()
        if request is None:
            return False
        seq_result = await session.execute(
            select(func.max(OsuReplayReviewMessage.seq)).where(
                OsuReplayReviewMessage.request_id == request_id
            )
        )
        next_seq = (seq_result.scalar_one() or 0) + 1
        session.add(
            OsuReplayReviewMessage(
                request_id=request_id,
                seq=next_seq,
                sender_qq=str(sender_qq),
                sent_at=sent_at or utc_now(),
                message_blocks=blocks,
            )
        )
        await session.commit()
        return True


async def get_review_messages(request_id: int) -> list[OsuReplayReviewMessage]:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayReviewMessage)
            .where(OsuReplayReviewMessage.request_id == request_id)
            .order_by(OsuReplayReviewMessage.seq)
        )
        return list(result.scalars().all())


async def mark_delivered(request_id: int) -> None:
    async with get_session() as session:
        request = await session.get(OsuReplayRequest, request_id)
        if request is not None:
            request.delivered_at = utc_now()
            await session.commit()


async def reset_user(user_qq: str) -> int:
    async with get_session() as session:
        result = await session.execute(
            select(OsuReplayRequest).where(OsuReplayRequest.user_qq == str(user_qq)).with_for_update()
        )
        requests = list(result.scalars().all())
        changed = 0
        for request in requests:
            if request.status in ACTIVE_STATES:
                request.status = "cancelled"
                changed += 1
            if request.status == "completed" and request.cooldown_cleared_at is None:
                request.cooldown_cleared_at = utc_now()
                changed += 1
        await session.commit()
        return changed


def _block_parts(block: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    block_type = str(block.get("type") or "")
    data = block.get("data")
    return block_type, dict(data) if isinstance(data, Mapping) else {}


async def _member_ids(bot: Bot, group_id: int) -> dict[str, dict[str, Any]]:
    try:
        members = await bot.call_api("get_group_member_list", group_id=group_id)
    except Exception:
        return {}
    return {str(item.get("user_id")): item for item in members if item.get("user_id") is not None}


async def _can_at_all(bot: Bot, group_id: int) -> bool:
    try:
        info = await bot.call_api(
            "get_group_member_info", group_id=group_id, user_id=int(bot.self_id)
        )
    except Exception:
        return False
    return str(info.get("role") or "") in {"owner", "admin"}


async def _convert_blocks(
    bot: Bot,
    blocks: list[dict[str, Any]],
    group_id: int,
    members: dict[str, dict[str, Any]],
    depth: int = 0,
) -> list[Message]:
    result: list[Message] = []
    current = Message()
    can_at_all = await _can_at_all(bot, group_id)

    def flush() -> None:
        nonlocal current
        if current:
            result.append(current)
            current = Message()

    for block in blocks:
        block_type, data = _block_parts(block)
        if block_type == "at":
            qq = str(data.get("qq") or "")
            if qq == str(bot.self_id):
                continue
            if qq == "all":
                if can_at_all:
                    current.append(MessageSegment.at("all"))
                else:
                    current.append(MessageSegment.text("@所有人"))
            elif qq in members:
                current.append(MessageSegment.at(int(qq)))
            else:
                nickname = str(data.get("name") or qq or "某人")
                current.append(MessageSegment.text(f"@{nickname}"))
        elif block_type == "reply":
            flush()
            reply_id = str(data.get("id") or "")
            result.append(Message(MessageSegment.text(f"[引用消息 {reply_id}]")))
        elif block_type == "forward" and data.get("id") and depth < 3:
            flush()
            try:
                response = await bot.call_api("get_forward_msg", id=str(data["id"]))
                nodes = response.get("messages", []) if isinstance(response, dict) else []
                if not isinstance(nodes, list) or not nodes:
                    raise ValueError("empty forward")
                for node in nodes:
                    node_blocks = serialize_message_blocks(node.get("message", []))
                    result.extend(await _convert_blocks(bot, node_blocks, group_id, members, depth + 1))
            except Exception:
                result.append(Message(MessageSegment.text("[转发消息无法获取]")))
        elif block_type == "video":
            flush()
            result.append(Message(MessageSegment("video", data)))
        elif block_type == "image":
            image_data = dict(data)
            file_value = image_data.get("file")
            if file_value:
                try:
                    refreshed = await bot.call_api("get_image", file=str(file_value))
                    if isinstance(refreshed, Mapping) and refreshed.get("url"):
                        image_data["url"] = refreshed["url"]
                except Exception:
                    if not image_data.get("url"):
                        current.append(MessageSegment.text("[图片已失效]"))
                        continue
            current.append(MessageSegment("image", image_data))
        elif block_type == "text":
            text = str(data.get("text") or "")
            if text:
                current.append(MessageSegment.text(text))
        elif block_type:
            current.append(MessageSegment(block_type, data))
    flush()
    return result


async def deliver_request(bot: Bot, request: OsuReplayRequest) -> bool:
    messages = await get_review_messages(request.id)
    group_id = int(request.origin_group_id)
    members = await _member_ids(bot, group_id)
    applicant = str(request.user_qq)
    announce = Message()
    if applicant in members:
        announce.append(MessageSegment.at(int(applicant)))
    else:
        nickname = str(members.get(applicant, {}).get("card") or applicant)
        announce.append(MessageSegment.text(f"@{nickname}"))
    announce.append(MessageSegment.text(f" osu! replay review #{request.id}"))
    outgoing: list[Message] = [announce]
    for row in messages:
        outgoing.extend(
            await _convert_blocks(bot, list(row.message_blocks), group_id, members)
        )
    if not outgoing:
        outgoing = [Message(MessageSegment.text(f"osu! replay review #{request.id}"))]
    for message in outgoing:
        try:
            receipt = await bot.call_api("send_group_msg", group_id=group_id, message=message)
        except Exception:
            return False
        if not isinstance(receipt, Mapping) or receipt.get("message_id") is None:
            return False
    await mark_delivered(request.id)
    return True
