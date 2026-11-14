from __future__ import annotations

import calendar
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any


STATUS_LABELS = {
    "pending": "正在排队",
    "queued": "正在排队",
    "reviewing": "丁一丁处理中",
    "completed": "已完成",
    "cancelled": "已取消",
}


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def _json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def serialize_message_blocks(message: Iterable[Any]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for segment in message:
        if isinstance(segment, Mapping):
            segment_type = str(segment.get("type") or "")
            data = segment.get("data")
        else:
            segment_type = str(getattr(segment, "type", "") or "")
            data = getattr(segment, "data", {})
        if not segment_type:
            continue
        normalized_data = _json_value(data if isinstance(data, Mapping) else {})
        if segment_type == "text" and not str(normalized_data.get("text") or "").strip():
            continue
        blocks.append({"type": segment_type, "data": normalized_data})
    return blocks


def split_video_blocks(blocks: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("type") == "video":
            if current:
                batches.append(current)
                current = []
            batches.append([block])
        else:
            current.append(block)
    if current:
        batches.append(current)
    return batches


def add_natural_months(value: datetime, months: int) -> datetime:
    month_index = value.year * 12 + value.month - 1 + months
    year, month_index = divmod(month_index, 12)
    month = month_index + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def cooldown_until(request: Any) -> datetime | None:
    if request.cooldown_cleared_at is not None or request.recording_ended_at is None:
        return None
    return add_natural_months(request.recording_ended_at, 3)


def validate_osu_username(value: str) -> str:
    username = value.strip()
    if not username or len(username) > 64 or any(char in username for char in "\r\n"):
        raise ValueError("osu! 用户名格式不正确。")
    return username
