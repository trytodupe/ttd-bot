from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from nonebot.adapters.onebot.v11 import Message, MessageSegment

from .models import WarInfo, WarReport, format_duration
from .scheduler_logic import TZ_UTC8
from .storage import PlayerBinding, PollStateStore


@dataclass(frozen=True)
class PollDecision:
    message: Message | None
    on_sent: Callable[[], None]


def _format_local_minute(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(TZ_UTC8).strftime("%m-%d %H:%M")


_CN_DAYS = {
    1: "一",
    2: "二",
    3: "三",
    4: "四",
    5: "五",
    6: "六",
    7: "七",
}


def _war_label(war: WarInfo) -> str:
    if war.kind == "cwl":
        if war.round_number is not None:
            day_str = _CN_DAYS.get(war.round_number, str(war.round_number))
            return f"部落冲突: 联赛 第{day_str}天"
        return "部落冲突: 联赛"
    return "部落冲突: 部落战"


def _format_in_war_section(
    war: WarInfo,
    bindings: Mapping[str, PlayerBinding],
    *,
    mention_unattacked: bool,
    now: datetime,
) -> Message:
    remaining = war.time_remaining(now)
    rem_text = format_duration(remaining) if remaining is not None else "未知"

    lines = [
        f"[{_war_label(war)}] vs {war.opponent_name} ({war.opponent_tag})",
        f"状态：战斗中 | 剩余：{rem_text}"
        + (f"（{_format_local_minute(war.end_time)} 截止）" if war.end_time else ""),
        f"胜利之星：{war.clan_stars} : {war.opponent_stars} | 已出刀：{war.clan_attacks}/{war.total_attacks}",
    ]

    unattacked = war.unattacked_members
    if not unattacked:
        lines.append("全员已出刀！")
        return Message(MessageSegment.text("\n".join(lines)))

    lines.append(f"未出刀 ({len(unattacked)}人)：")
    mention_qqs: list[int] = []
    seen_qqs: set[int] = set()

    for idx, member in enumerate(unattacked, start=1):
        binding = bindings.get(member.tag)
        rem_suffix = (
            f" (剩{member.remaining_attacks}刀)"
            if war.attacks_per_member > 1
            else ""
        )
        bind_suffix = "" if binding is not None else " [未绑定QQ]"
        lines.append(
            f"{idx}. #{member.map_position} {member.name}{rem_suffix}{bind_suffix}"
        )
        if mention_unattacked and binding is not None and binding.qq_id not in seen_qqs:
            seen_qqs.add(binding.qq_id)
            mention_qqs.append(binding.qq_id)

    msg = Message(MessageSegment.text("\n".join(lines)))
    if mention_unattacked and mention_qqs:
        msg += MessageSegment.text("\n催刀：")
        for qq_id in mention_qqs:
            msg += MessageSegment.at(qq_id) + MessageSegment.text(" ")
    return msg


def _format_preparation_section(war: WarInfo, *, now: datetime) -> Message:
    remaining = war.time_remaining(now)
    rem_text = format_duration(remaining) if remaining is not None else "未知"
    lines = [
        f"[{_war_label(war)} 备战] vs {war.opponent_name} ({war.opponent_tag})",
        f"状态：备战中 | {rem_text}后开战"
        + (f"（{_format_local_minute(war.start_time)}）" if war.start_time else "")
        + f" | 规模：{war.team_size}v{war.team_size}",
    ]
    return Message(MessageSegment.text("\n".join(lines)))


def format_war_message(
    report: WarReport,
    bindings: Mapping[str, PlayerBinding],
    *,
    mention_unattacked: bool,
    now: datetime | None = None,
    include_active: bool = True,
    include_next_preparation: bool = True,
    header_line: str = "",
) -> Message:
    current = now or datetime.now(timezone.utc)
    prefix = Message(MessageSegment.text(f"{header_line}\n")) if header_line else Message()

    if report.active_war is None:
        if report.access_denied:
            return prefix + MessageSegment.text(
                "无法查询普通部落战（部落未开启公开对战日志 Public War Log），且当前无进行中的联赛。"
            )
        return prefix + MessageSegment.text("当前未开战（无进行中的部落战或联赛）。")

    parts: list[Message] = []
    if include_active:
        if report.active_war.state == "inWar":
            parts.append(
                _format_in_war_section(
                    report.active_war,
                    bindings,
                    mention_unattacked=mention_unattacked,
                    now=current,
                )
            )
        elif report.active_war.state == "preparation":
            parts.append(_format_preparation_section(report.active_war, now=current))

    if include_next_preparation and report.next_preparation is not None:
        parts.append(_format_preparation_section(report.next_preparation, now=current))

    if not parts:
        return prefix + MessageSegment.text("当前未开战（无进行中的部落战或联赛）。")

    combined = Message(prefix)
    for index, part in enumerate(parts):
        if index > 0:
            combined += MessageSegment.text("\n\n")
        combined += part
    return combined


def decide_poll_notification(
    report: WarReport,
    state_store: PollStateStore,
    bindings: Mapping[str, PlayerBinding],
    *,
    now: datetime | None = None,
) -> PollDecision:
    current = now or datetime.now(timezone.utc)

    if report.active_war is None:
        return PollDecision(
            message=format_war_message(
                report,
                bindings,
                mention_unattacked=False,
                now=current,
            ),
            on_sent=lambda: None,
        )

    active = report.active_war
    next_prep = report.next_preparation
    callbacks: list[Callable[[], None]] = []

    send_active = False
    if active.state == "inWar":
        if active.is_all_attacked:
            if not state_store.has_notified_all_attacked(active.war_key):
                send_active = True
                war_key = active.war_key
                callbacks.append(lambda k=war_key: state_store.mark_notified_all_attacked(k))
        else:
            send_active = True
    elif active.state == "preparation":
        if not state_store.has_notified_preparation(active.war_key):
            send_active = True
            war_key = active.war_key
            callbacks.append(lambda k=war_key: state_store.mark_notified_preparation(k))

    send_next_prep = False
    if next_prep is not None and not state_store.has_notified_preparation(next_prep.war_key):
        send_next_prep = True
        prep_key = next_prep.war_key
        callbacks.append(lambda k=prep_key: state_store.mark_notified_preparation(k))

    if not send_active and not send_next_prep:
        return PollDecision(message=None, on_sent=lambda: None)

    should_mention = False
    if send_active and active.state == "inWar" and not active.is_all_attacked:
        if active.end_time is not None:
            should_mention = (active.end_time - current) <= timedelta(hours=12, minutes=5)
        elif active.start_time is not None:
            should_mention = (current - active.start_time) >= timedelta(hours=11, minutes=55)

    message = format_war_message(
        report,
        bindings,
        mention_unattacked=should_mention,
        now=current,
        include_active=send_active,
        include_next_preparation=send_next_prep,
    )

    def _commit() -> None:
        for callback in callbacks:
            callback()

    return PollDecision(message=message, on_sent=_commit)


def format_bindings_list(
    bindings: Mapping[str, PlayerBinding],
    *,
    qq_display_names: Mapping[int, str] | None = None,
) -> str:
    if not bindings:
        return "当前暂无 CoC 玩家标签绑定。使用 ttd coc bind <#TAG> 绑定。"

    names = qq_display_names or {}
    lines = [f"当前已绑定 {len(bindings)} 个 CoC 账号："]
    ordered = sorted(bindings.values(), key=lambda item: (item.qq_id, item.tag))
    for item in ordered:
        name_part = f" {item.player_name}" if item.player_name else ""
        display_name = names.get(item.qq_id, "").strip()
        qq_part = f"{display_name}({item.qq_id})" if display_name else str(item.qq_id)
        lines.append(f"- {item.tag}{name_part} -> QQ {qq_part}")
    return "\n".join(lines)


def format_user_reminder_message(
    report: WarReport,
    bindings: Mapping[str, PlayerBinding],
    *,
    target_qq: int,
    now: datetime | None = None,
) -> Message | None:
    war = report.active_war
    if war is None or war.state != "inWar":
        return None

    user_unattacked = [
        member
        for member in war.unattacked_members
        if (binding := bindings.get(member.tag)) is not None
        and binding.qq_id == target_qq
    ]
    if not user_unattacked:
        return None

    current = now or datetime.now(timezone.utc)
    remaining = war.time_remaining(current)
    rem_text = format_duration(remaining) if remaining is not None else "未知"

    lines = [
        f" [{_war_label(war)}] vs {war.opponent_name}，剩余 {rem_text}"
        + (f"（{_format_local_minute(war.end_time)} 截止）" if war.end_time else "")
        + "，你有未出刀账号：",
    ]
    for member in user_unattacked:
        rem_suffix = (
            f" (剩{member.remaining_attacks}刀)"
            if war.attacks_per_member > 1
            else ""
        )
        lines.append(f"- #{member.map_position} {member.name}{rem_suffix}")

    return Message(MessageSegment.at(target_qq)) + MessageSegment.text("\n".join(lines))
