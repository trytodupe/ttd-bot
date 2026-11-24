from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from typing import Any

from .league_recent import _DISPLAY_TZ, _optional_float, _parse_match_datetime

DECAY_GRACE_PERIOD = timedelta(days=7)
RD_HIDE_THRESHOLD = 100.0
PLACEMENT_MATCH_COUNT = 10


@dataclass(frozen=True)
class LeagueRdStatus:
    username: str
    gamesplayed: int
    tr: float | None
    rd: float | None
    rank: str | None
    decaying: bool
    last_match_ts: str | None


def _coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_rank(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().upper()
    if not cleaned or cleaned == "Z":
        return None
    return cleaned


def _extract_summary_username(raw_summary: dict[str, Any]) -> str | None:
    for mode_key in ("40l", "blitz"):
        mode = raw_summary.get(mode_key)
        record = mode.get("record") if isinstance(mode, dict) else None
        user_obj = record.get("user") if isinstance(record, dict) else None
        if isinstance(user_obj, dict):
            uname = str(user_obj.get("username") or "").strip()
            if uname:
                return uname
    uname = str(raw_summary.get("username") or "").strip()
    return uname or None


def parse_rd_status_from_summary(
    raw_summary: dict[str, Any],
    *,
    fallback_username: str,
    last_match_ts: str | None = None,
    recent_username: str | None = None,
) -> LeagueRdStatus:
    league_raw = raw_summary.get("league")
    league = league_raw if isinstance(league_raw, dict) else {}

    tr = _optional_float(league.get("tr"))
    if tr is not None and tr < 0:
        tr = None

    rd = _optional_float(league.get("rd"))
    if rd is not None and rd < 0:
        rd = None

    username = (
        recent_username
        or _extract_summary_username(raw_summary)
        or fallback_username
    )

    return LeagueRdStatus(
        username=username,
        gamesplayed=_coerce_int(league.get("gamesplayed", 0)),
        tr=tr,
        rd=rd,
        rank=_normalize_rank(league.get("rank")),
        decaying=bool(league.get("decaying", False)),
        last_match_ts=last_match_ts,
    )


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(_DISPLAY_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=_DISPLAY_TZ)
    return now.astimezone(_DISPLAY_TZ)


def format_signed_time_delta(target_dt: datetime, now: datetime) -> str:
    ref_now = _normalize_now(now)
    target_local = (
        target_dt.replace(tzinfo=_DISPLAY_TZ)
        if target_dt.tzinfo is None
        else target_dt.astimezone(_DISPLAY_TZ)
    )
    diff_seconds = int((target_local - ref_now).total_seconds())
    sign = "+" if diff_seconds >= 0 else "-"
    abs_seconds = abs(diff_seconds)
    if abs_seconds < 60:
        return f"{sign}{abs_seconds}s"
    if abs_seconds < 3600:
        return f"{sign}{abs_seconds // 60}m"
    if abs_seconds < 86400:
        return f"{sign}{abs_seconds // 3600}h"
    return f"{sign}{abs_seconds // 86400}d"


def _format_datetime_with_delta(dt: datetime, now: datetime) -> str:
    return f"{dt.strftime('%Y-%m-%d %H:%M')} ({format_signed_time_delta(dt, now)})"


def _estimate_hide_datetime(
    *,
    rd: float,
    is_decaying: bool,
    decay_start_dt: datetime | None,
    now: datetime,
) -> datetime:
    # TETR.IO increases RD by +1/24 every full hour after the 7-day grace period.
    remaining_rd = RD_HIDE_THRESHOLD - rd
    hours_needed = max(1, math.ceil(remaining_rd * 24.0))

    if not is_decaying:
        base_dt = decay_start_dt if decay_start_dt is not None else now + DECAY_GRACE_PERIOD
        return base_dt + timedelta(hours=hours_needed)

    if decay_start_dt is not None and now >= decay_start_dt:
        elapsed_hours = int((now - decay_start_dt).total_seconds() // 3600)
        last_tick_dt = decay_start_dt + timedelta(hours=elapsed_hours)
        return last_tick_dt + timedelta(hours=hours_needed)

    return now + timedelta(hours=hours_needed)


def _format_header_lines(status: LeagueRdStatus) -> list[str]:
    in_placements = status.gamesplayed < PLACEMENT_MATCH_COUNT and status.tr is None
    if in_placements:
        lines = [
            f"{status.username} 未定级（已完成 {status.gamesplayed}/{PLACEMENT_MATCH_COUNT} 场定级赛）"
        ]
        if status.rd is not None:
            lines.append(f"±{status.rd:.2f}")
        return lines

    if status.tr is None:
        lines = [
            f"{status.username} {status.rank}段"
            if status.rank
            else f"{status.username} 未定级"
        ]
        if status.rd is not None:
            lines.append(f"±{status.rd:.2f}")
        return lines

    name_line = (
        f"{status.username} {status.rank}段" if status.rank else status.username
    )
    rating_line = (
        f"{status.tr:.2f}TR (±{status.rd:.2f})"
        if status.rd is not None
        else f"{status.tr:.2f}TR"
    )
    return [name_line, rating_line]


def format_rd_decay_status(
    status: LeagueRdStatus,
    *,
    now: datetime | None = None,
) -> str:
    if status.gamesplayed <= 0 or status.rd is None:
        return f"玩家 {status.username} 本赛季暂未进行排位赛。"

    ref_now = _normalize_now(now)
    last_match_dt = _parse_match_datetime(status.last_match_ts)
    decay_start_dt = (
        last_match_dt + DECAY_GRACE_PERIOD if last_match_dt is not None else None
    )

    # Prefer the server flag, but stay consistent if the 7-day mark has already passed.
    is_decaying = status.decaying or (
        decay_start_dt is not None and ref_now >= decay_start_dt
    )
    in_placements = status.gamesplayed < PLACEMENT_MATCH_COUNT and status.tr is None
    is_hidden_by_rd = not in_placements and status.rd > RD_HIDE_THRESHOLD

    if is_hidden_by_rd:
        if is_decaying:
            state_line = "当前状态：衰减中（RD 已超过 100，段位已隐藏）"
        else:
            state_line = "当前状态：未衰减（7天宽限期内，RD 超过 100 暂隐藏段位）"
    elif is_decaying:
        state_line = "当前状态：衰减中（每天 +1.00 RD）"
    else:
        state_line = "当前状态：未衰减（7天宽限期内）"

    lines = [
        f"玩家 {status.username} 的 TETR.IO 排位 RD 状态：",
        "",
        *_format_header_lines(status),
        state_line,
    ]

    time_lines: list[str] = []
    if last_match_dt is not None:
        time_lines.append(
            f"最近排位：{_format_datetime_with_delta(last_match_dt, ref_now)}"
        )
    if decay_start_dt is not None:
        time_lines.append(
            f"开始增加：{_format_datetime_with_delta(decay_start_dt, ref_now)}"
        )
    if not in_placements and not is_hidden_by_rd:
        hide_dt = _estimate_hide_datetime(
            rd=status.rd,
            is_decaying=is_decaying,
            decay_start_dt=decay_start_dt,
            now=ref_now,
        )
        time_lines.append(
            f"预计隐藏段位 (RD>100)：{_format_datetime_with_delta(hide_dt, ref_now)}"
        )

    if time_lines:
        lines.append("")
        lines.extend(time_lines)

    return "\n".join(lines)
