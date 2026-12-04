from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

TZ_UTC8 = timezone(timedelta(hours=8))
_SIX_HOURS = timedelta(hours=6)
_WAR_OFFSETS_HOURS = (0, 6, 12, 18)


def parse_fallback_hours(hours_expr: str) -> list[int]:
    result: list[int] = []
    for part in hours_expr.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            val = int(cleaned)
            if 0 <= val <= 23:
                result.append(val)
    return sorted(set(result)) or [0, 6, 12, 18]


def _is_in_quiet_hours(dt: datetime, start_hour: int, end_hour: int) -> bool:
    if start_hour == end_hour:
        return False
    local = dt.astimezone(TZ_UTC8)
    h = local.hour
    if start_hour < end_hour:
        return start_hour <= h < end_hour
    # Overnight range, e.g., 23:00 -> 08:00
    return h >= start_hour or h < end_hour


def _quiet_window_end(dt: datetime, start_hour: int, end_hour: int) -> datetime:
    local = dt.astimezone(TZ_UTC8)
    end_date = local.date()
    if start_hour > end_hour and local.hour >= start_hour:
        end_date = end_date + timedelta(days=1)
    return datetime(
        end_date.year,
        end_date.month,
        end_date.day,
        end_hour,
        0,
        0,
        tzinfo=TZ_UTC8,
    ).astimezone(timezone.utc)


def compute_fallback_next_run(
    now: datetime,
    *,
    hours_expr: str = "0,6,12,18",
    minute: int = 5,
) -> datetime:
    now_local = now.astimezone(TZ_UTC8)
    hours = parse_fallback_hours(hours_expr)
    base_date = now_local.date()

    for day_offset in (0, 1):
        day = base_date + timedelta(days=day_offset)
        for hour in hours:
            candidate_local = datetime(
                day.year,
                day.month,
                day.day,
                hour,
                minute,
                0,
                tzinfo=TZ_UTC8,
            )
            if candidate_local > now_local:
                return candidate_local.astimezone(timezone.utc)

    return (now + _SIX_HOURS).astimezone(timezone.utc)


def _compute_raw_next_poll_time(
    now_utc: datetime,
    *,
    anchor_time: datetime | None,
    known_windows: Sequence[tuple[str, datetime, datetime]],
    buffer_seconds: int,
    min_gap_seconds: int,
    fallback_hours: str,
    fallback_minute: int,
) -> datetime:
    cutoff = now_utc + timedelta(seconds=max(0, min_gap_seconds))
    buf = timedelta(seconds=max(0, buffer_seconds))

    candidates: list[datetime] = []

    for _, start_dt, end_dt in known_windows:
        start_utc = start_dt.astimezone(timezone.utc)
        end_utc = end_dt.astimezone(timezone.utc)
        if end_utc <= now_utc:
            continue
        for offset_h in _WAR_OFFSETS_HOURS:
            pt = start_utc + timedelta(hours=offset_h) + buf
            if pt < end_utc + buf and pt > cutoff:
                candidates.append(pt)
        final_hour_pt = end_utc - timedelta(hours=1) + buf
        if final_hour_pt > start_utc and final_hour_pt > cutoff:
            candidates.append(final_hour_pt)

    if anchor_time is not None:
        anchor_base = anchor_time.astimezone(timezone.utc) + buf
        if anchor_base > cutoff:
            candidates.append(anchor_base)
        else:
            elapsed_seconds = (cutoff - anchor_base).total_seconds()
            step_seconds = _SIX_HOURS.total_seconds()
            k = math.floor(elapsed_seconds / step_seconds) + 1
            candidates.append(anchor_base + timedelta(seconds=k * step_seconds))

    if candidates:
        return min(candidates)

    return compute_fallback_next_run(
        now_utc,
        hours_expr=fallback_hours,
        minute=fallback_minute,
    )


def compute_next_poll_time(
    now: datetime,
    *,
    anchor_time: datetime | None,
    known_windows: Sequence[tuple[str, datetime, datetime]],
    buffer_seconds: int = 60,
    min_gap_seconds: int = 120,
    fallback_hours: str = "0,6,12,18",
    fallback_minute: int = 5,
    quiet_start_hour: int = 0,
    quiet_end_hour: int = 8,
    quiet_catchup_min_gap_hours: float = 3.0,
) -> datetime:
    now_utc = now.astimezone(timezone.utc)
    raw_next = _compute_raw_next_poll_time(
        now_utc,
        anchor_time=anchor_time,
        known_windows=known_windows,
        buffer_seconds=buffer_seconds,
        min_gap_seconds=min_gap_seconds,
        fallback_hours=fallback_hours,
        fallback_minute=fallback_minute,
    )

    if not _is_in_quiet_hours(raw_next, quiet_start_hour, quiet_end_hour):
        return raw_next

    wake_up = _quiet_window_end(raw_next, quiet_start_hour, quiet_end_hour)
    # Find the next non-quiet scheduled point at or after wake_up.
    probe = wake_up - timedelta(seconds=1)
    after_wake = _compute_raw_next_poll_time(
        probe,
        anchor_time=anchor_time,
        known_windows=known_windows,
        buffer_seconds=buffer_seconds,
        min_gap_seconds=0,
        fallback_hours=fallback_hours,
        fallback_minute=fallback_minute,
    )
    while _is_in_quiet_hours(after_wake, quiet_start_hour, quiet_end_hour):
        after_wake = _compute_raw_next_poll_time(
            after_wake,
            anchor_time=anchor_time,
            known_windows=known_windows,
            buffer_seconds=buffer_seconds,
            min_gap_seconds=min_gap_seconds,
            fallback_hours=fallback_hours,
            fallback_minute=fallback_minute,
        )

    min_gap = timedelta(hours=max(0.0, quiet_catchup_min_gap_hours))
    if wake_up > now_utc + timedelta(seconds=max(0, min_gap_seconds)) and (
        after_wake - wake_up > min_gap
    ):
        return wake_up
    return after_wake
