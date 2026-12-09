from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .league_recent import (
    _DISPLAY_TZ,
    _format_match_duration,
    _format_match_timestamp,
    _optional_float,
    _parse_match_datetime,
    TetlQuery,
    parse_tetl_args,
)
from .query_errors import TetrQueryError

MAX_RECENT_QUICKPLAY_RECORDS = 50
DEFAULT_MULTI_QUICKPLAY_RECORDS = 5
FORWARD_NODE_NAME = "TETR.IO Quick Play 记录"
_REPLAY_URL_PREFIX = "https://tetr.io/#R:"

_MOD_LABELS: dict[str, str] = {
    "expert": "Expert",
    "nohold": "No Hold",
    "messy": "Messy",
    "gravity": "Gravity",
    "volatile": "Volatile",
    "doublehole": "Double Hole",
    "invisible": "Invisible",
    "allspin": "All-Spin",
    "duo": "Duo",
}

_GAMEOVER_REASON_LABELS: dict[str, str] = {
    "garbagesmash": "被垃圾行击杀",
    "topout": "顶出",
    "blockout": "卡块顶出",
    "lockout": "锁块顶出",
    "drop": "中途退出",
    "disconnect": "因红猪射线摧毁路由器导致消失",
    "winner": "登顶获胜",
    "clear": "通关",
    "surge": "被 Surge 击杀",
}


@dataclass(frozen=True)
class RecentQuickPlayRecord:
    record_id: str
    replay_id: str | None
    gamemode: str
    username: str
    timestamp: str | None
    sort_pri: float | None
    pb: bool
    altitude: float | None
    floor: int | None
    final_pos: int | None
    final_count: int | None
    peak_pos: int | None
    peak_count: int | None
    mods: tuple[str, ...]
    gameover_reason: str | None
    duration_ms: int | None
    apm: float | None
    pps: float | None
    vsscore: float | None
    kills: int | None
    peak_rank: float | None
    top_btb: int | None
    top_combo: int | None
    speedrun: bool = False
    speedrun_seen: bool = False
    splits: tuple[int, ...] = ()

    @property
    def is_expert(self) -> bool:
        if self.gamemode == "zenithex":
            return True
        return any(mod.lower() in ("expert", "expert_reversed") for mod in self.mods)


def parse_tetq_args(
    raw_args: Any,
    *,
    max_count: int = MAX_RECENT_QUICKPLAY_RECORDS,
    default_count: int = 1,
    command_name: str = "tetq",
) -> TetlQuery:
    return parse_tetl_args(
        raw_args,
        max_count=max_count,
        default_count=default_count,
        command_name=command_name,
    )


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_positive_int(value: Any) -> int | None:
    parsed = _optional_int(value)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _extract_sort_pri(entry: dict[str, Any]) -> float | None:
    p = entry.get("p")
    if not isinstance(p, dict):
        return None
    return _optional_float(p.get("pri"))


def parse_recent_quickplay_entry(
    entry: Any,
    queried_key: str,
    *,
    default_gamemode: str = "zenith",
) -> RecentQuickPlayRecord:
    if not isinstance(entry, dict):
        raise TetrQueryError("invalid_response", "TETR.IO 返回的 Quick Play 数据格式异常")

    results = entry.get("results")
    if not isinstance(results, dict):
        raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少 Quick Play 对局结果")

    agg_raw = results.get("aggregatestats")
    agg = agg_raw if isinstance(agg_raw, dict) else {}

    stats_raw = results.get("stats")
    stats = stats_raw if isinstance(stats_raw, dict) else {}

    zenith_stats_raw = stats.get("zenith")
    zenith_stats = zenith_stats_raw if isinstance(zenith_stats_raw, dict) else {}

    extras_raw = entry.get("extras")
    extras = extras_raw if isinstance(extras_raw, dict) else {}
    zenith_extras_raw = extras.get("zenith")
    zenith_extras = zenith_extras_raw if isinstance(zenith_extras_raw, dict) else {}

    raw_gamemode = entry.get("gamemode")
    gamemode = (
        str(raw_gamemode).strip().lower()
        if isinstance(raw_gamemode, str) and raw_gamemode.strip()
        else default_gamemode
    )

    user_raw = entry.get("user")
    user_dict = user_raw if isinstance(user_raw, dict) else {}
    username = str(user_dict.get("username") or queried_key or "unknown").strip()

    raw_ts = entry.get("ts")
    timestamp = str(raw_ts).strip() if isinstance(raw_ts, str) and raw_ts.strip() else None

    raw_replay = entry.get("replayid")
    replay_id = (
        str(raw_replay).strip()
        if isinstance(raw_replay, str) and raw_replay.strip()
        else None
    )

    raw_mods = zenith_extras.get("mods")
    mods: list[str] = []
    if isinstance(raw_mods, list):
        for item in raw_mods:
            if isinstance(item, str) and item.strip():
                mods.append(item.strip())

    raw_reason = results.get("gameoverreason")
    gameover_reason = (
        str(raw_reason).strip()
        if isinstance(raw_reason, str) and raw_reason.strip()
        else None
    )

    raw_finaltime = _optional_float(stats.get("finaltime"))
    duration_ms = round(raw_finaltime) if raw_finaltime is not None and raw_finaltime > 0 else None

    raw_splits = zenith_stats.get("splits")
    splits: list[int] = []
    if isinstance(raw_splits, list):
        for item in raw_splits:
            ms = _optional_float(item)
            splits.append(round(ms) if ms is not None and ms > 0 else 0)

    return RecentQuickPlayRecord(
        record_id=str(entry.get("_id") or ""),
        replay_id=replay_id,
        gamemode=gamemode,
        username=username,
        timestamp=timestamp,
        sort_pri=_extract_sort_pri(entry),
        pb=bool(entry.get("pb", False)),
        altitude=_optional_float(zenith_stats.get("altitude")),
        floor=_optional_positive_int(zenith_stats.get("floor")),
        final_pos=_optional_positive_int(zenith_extras.get("finalPos")),
        final_count=_optional_positive_int(zenith_extras.get("finalCount")),
        peak_pos=_optional_positive_int(zenith_extras.get("peakPos")),
        peak_count=_optional_positive_int(zenith_extras.get("peakCount")),
        mods=tuple(mods),
        gameover_reason=gameover_reason,
        duration_ms=duration_ms,
        apm=_optional_float(agg.get("apm")),
        pps=_optional_float(agg.get("pps")),
        vsscore=_optional_float(agg.get("vsscore")),
        kills=_optional_int(stats.get("kills")),
        peak_rank=_optional_float(zenith_stats.get("peakrank")),
        top_btb=_optional_int(stats.get("topbtb")),
        top_combo=_optional_int(stats.get("topcombo")),
        speedrun=bool(zenith_stats.get("speedrun", False)),
        speedrun_seen=bool(zenith_stats.get("speedrun_seen", False)),
        splits=tuple(splits),
    )


def parse_recent_quickplay_entries(
    entries: Any,
    queried_key: str,
    *,
    default_gamemode: str = "zenith",
) -> list[RecentQuickPlayRecord]:
    if not isinstance(entries, list):
        raise TetrQueryError("invalid_response", "TETR.IO 返回的 Quick Play 记录列表格式异常")
    return [
        parse_recent_quickplay_entry(entry, queried_key, default_gamemode=default_gamemode)
        for entry in entries
    ]


def _record_sort_key(record: RecentQuickPlayRecord) -> tuple[float, float]:
    dt = _parse_match_datetime(record.timestamp)
    ts_epoch = dt.timestamp() if dt is not None else float("-inf")
    pri = record.sort_pri if record.sort_pri is not None else float("-inf")
    # Fall back to p.pri (epoch ms) when ISO timestamp is missing or unparseable.
    primary = ts_epoch if ts_epoch != float("-inf") else (pri / 1000.0 if pri != float("-inf") else float("-inf"))
    return primary, pri


def merge_recent_quickplay_records(
    records: Sequence[RecentQuickPlayRecord],
    *,
    limit: int,
) -> list[RecentQuickPlayRecord]:
    deduped: list[RecentQuickPlayRecord] = []
    seen_ids: set[str] = set()
    for record in records:
        if record.record_id:
            if record.record_id in seen_ids:
                continue
            seen_ids.add(record.record_id)
        deduped.append(record)

    deduped.sort(key=_record_sort_key, reverse=True)
    return deduped[:limit]


def _format_mod_name(raw_mod: str) -> str:
    lowered = raw_mod.strip().lower()
    is_reversed = lowered.endswith("_reversed")
    base = lowered[: -len("_reversed")] if is_reversed else lowered
    label = _MOD_LABELS.get(base)
    if label is None:
        label = " ".join(part.capitalize() for part in base.split("_") if part) or raw_mod
    return f"{label} (Reversed)" if is_reversed else label


def _format_mods_line(record: RecentQuickPlayRecord) -> str:
    labels = [_format_mod_name(mod) for mod in record.mods]
    if record.gamemode == "zenithex" and not any(
        mod.lower() in ("expert", "expert_reversed") for mod in record.mods
    ):
        labels.insert(0, "Expert")
    if not labels:
        return ""
    return f"模组：{' / '.join(labels)}"


def _format_altitude_line(record: RecentQuickPlayRecord) -> str:
    parts: list[str] = []
    if record.altitude is not None:
        parts.append(f"{record.altitude:,.2f}m")
    if record.floor is not None:
        parts.append(f"(F{record.floor})")
    if not parts:
        return ""
    line = f"高度：{' '.join(parts)}"
    if record.pb:
        line = f"{line} 🏆 PB"
    return line


def _format_position_line(record: RecentQuickPlayRecord) -> str:
    if record.final_pos is None or record.final_count is None:
        return ""
    line = f"排名：#{record.final_pos} / {record.final_count}"
    if (
        record.peak_pos is not None
        and record.peak_count is not None
        and (record.peak_pos != record.final_pos or record.peak_count != record.final_count)
    ):
        line = f"{line}（最高 #{record.peak_pos} / {record.peak_count}）"
    return line


def _format_gameover_reason(reason: str | None) -> str:
    if not reason:
        return ""
    mapped = _GAMEOVER_REASON_LABELS.get(reason.strip().lower(), reason.strip())
    return f"死亡原因：{mapped}"


def _format_time_line(
    record: RecentQuickPlayRecord,
    *,
    now: datetime | None = None,
) -> str:
    ts_text = _format_match_timestamp(record.timestamp, now=now)
    duration_text = _format_match_duration(record.duration_ms)
    if ts_text and duration_text:
        return f"游玩时间：{ts_text} 用时 {duration_text}"
    if ts_text:
        return f"游玩时间：{ts_text}"
    if duration_text:
        return f"游玩用时：{duration_text}"
    return ""


def _format_aggregate_stats_line(record: RecentQuickPlayRecord) -> str:
    apm_text = f"{record.apm:.2f}APM" if record.apm is not None else "-APM"
    pps_text = f"{record.pps:.2f}PPS" if record.pps is not None else "-PPS"
    vs_text = f"{record.vsscore:.2f}VS分数" if record.vsscore is not None else "-VS分数"
    return f"{apm_text} {pps_text} {vs_text}"


def _format_detail_stats_line(record: RecentQuickPlayRecord) -> str:
    items: list[str] = []
    if record.kills is not None:
        items.append(f"击杀：{record.kills}")
    if record.peak_rank is not None:
        items.append(f"最高推进器：{record.peak_rank:.2f}")
    if record.top_btb is not None:
        items.append(f"最高 B2B：{record.top_btb}")
    if record.top_combo is not None:
        items.append(f"最高连击：{record.top_combo}")
    return " | ".join(items)


def _format_speedrun_ms(ms: int) -> str:
    total_seconds, millis = divmod(ms, 1000)
    if total_seconds >= 3600:
        hours, rem = divmod(total_seconds, 3600)
        minutes, seconds = divmod(rem, 60)
        return f"{hours}:{minutes:02d}:{seconds:02d}.{millis:03d}"
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes}:{seconds:02d}.{millis:03d}"


def _format_speedrun_line(record: RecentQuickPlayRecord) -> str:
    if not (record.speedrun or record.speedrun_seen):
        return ""

    # splits[0..8] correspond to cumulative times reaching F2..F10.
    f10_ms = record.splits[8] if len(record.splits) >= 9 and record.splits[8] > 0 else None
    if record.speedrun and f10_ms is not None:
        return f"速通：⚡ {_format_speedrun_ms(f10_ms)}"

    last_floor: int | None = None
    last_ms: int | None = None
    for idx, ms in enumerate(record.splits):
        if ms > 0:
            last_floor = idx + 2
            last_ms = ms

    if record.speedrun:
        if last_floor is not None and last_ms is not None:
            return f"速通：⚡ 达成（F{last_floor} · {_format_speedrun_ms(last_ms)}）"
        return "速通：⚡ 达成"

    if last_floor is not None and last_ms is not None:
        return f"速通：未完成（到达 F{last_floor} · {_format_speedrun_ms(last_ms)}）"
    return "速通：已触发（未完成）"


def format_quickplay_body(record: RecentQuickPlayRecord) -> str:
    summary_lines = [
        line
        for line in (
            _format_altitude_line(record),
            _format_position_line(record),
            _format_mods_line(record),
            _format_speedrun_line(record),
            _format_gameover_reason(record.gameover_reason),
        )
        if line
    ]

    stats_lines = ["本场数据：", _format_aggregate_stats_line(record)]
    detail_line = _format_detail_stats_line(record)
    if detail_line:
        stats_lines.append(detail_line)
    if record.replay_id:
        stats_lines.append(f"回放：{_REPLAY_URL_PREFIX}{record.replay_id}")

    if summary_lines:
        return "\n".join(summary_lines) + "\n\n" + "\n".join(stats_lines)
    return "\n".join(stats_lines)


def format_single_quickplay_record(
    record: RecentQuickPlayRecord,
    *,
    now: datetime | None = None,
    index: int = 1,
) -> str:
    if index > 1:
        header = f"玩家 {record.username} 最近第 {index} 场在 TETR.IO 的 Quick Play 记录："
    else:
        header = f"玩家 {record.username} 最近在 TETR.IO 的 Quick Play 记录："
    time_line = _format_time_line(record, now=now)
    if time_line:
        header = f"{header}\n{time_line}"
    return f"{header}\n\n{format_quickplay_body(record)}"


def format_multi_quickplay_summary(
    records: Sequence[RecentQuickPlayRecord],
    requested_count: int,
) -> str:
    actual = len(records)
    username = records[0].username
    expert_count = sum(1 for item in records if item.is_expert)
    normal_count = actual - expert_count

    mode_parts: list[str] = []
    if normal_count:
        mode_parts.append(f"普通 {normal_count} 场")
    if expert_count:
        mode_parts.append(f"EX {expert_count} 场")
    mode_suffix = f"（{' / '.join(mode_parts)}）" if mode_parts else ""

    if actual < requested_count:
        header = (
            f"玩家 {username} 最近在 TETR.IO 的 {actual} 场 Quick Play 记录{mode_suffix}"
            f"（请求 {requested_count} 场，共找到 {actual} 场）："
        )
    else:
        header = f"玩家 {username} 最近在 TETR.IO 的 {actual} 场 Quick Play 记录{mode_suffix}："

    lines = [header]

    altitudes = [item for item in records if item.altitude is not None]
    if altitudes:
        best = max(altitudes, key=lambda item: item.altitude or 0.0)
        avg_alt = sum(item.altitude or 0.0 for item in altitudes) / len(altitudes)
        best_floor = f" (F{best.floor})" if best.floor is not None else ""
        lines.append(
            f"最高高度：{best.altitude:,.2f}m{best_floor} | 平均高度：{avg_alt:,.2f}m"
        )

    apms = [item.apm for item in records if item.apm is not None]
    ppss = [item.pps for item in records if item.pps is not None]
    vss = [item.vsscore for item in records if item.vsscore is not None]
    kills = [item.kills for item in records if item.kills is not None]

    stat_parts: list[str] = []
    if apms or ppss or vss:
        apm_avg = f"{sum(apms) / len(apms):.2f}APM" if apms else "-APM"
        pps_avg = f"{sum(ppss) / len(ppss):.2f}PPS" if ppss else "-PPS"
        vs_avg = f"{sum(vss) / len(vss):.2f}VS分数" if vss else "-VS分数"
        stat_parts.append(f"场均数据：{apm_avg} {pps_avg} {vs_avg}")
    if kills:
        stat_parts.append(f"总击杀：{sum(kills)}")
    if stat_parts:
        lines.append(" | ".join(stat_parts))

    return "\n".join(lines)


def _format_indexed_quickplay_record(
    index: int,
    record: RecentQuickPlayRecord,
    *,
    now: datetime | None = None,
) -> str:
    time_line = _format_time_line(record, now=now)
    header = f"#{index}\n{time_line}" if time_line else f"#{index}"
    return f"{header}\n\n{format_quickplay_body(record)}"


def build_multi_quickplay_forward_nodes(
    records: Sequence[RecentQuickPlayRecord],
    *,
    requested_count: int,
    bot_self_id: str,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    uin = str(bot_self_id)
    ref_now = now if now is not None else datetime.now(_DISPLAY_TZ)
    contents = [format_multi_quickplay_summary(records, requested_count)]
    contents.extend(
        _format_indexed_quickplay_record(index, record, now=ref_now)
        for index, record in enumerate(records, start=1)
    )
    return [
        {
            "type": "node",
            "data": {
                "name": FORWARD_NODE_NAME,
                "uin": uin,
                "content": content,
            },
        }
        for content in contents
    ]


def format_multi_quickplay_fallback_text(
    records: Sequence[RecentQuickPlayRecord],
    requested_count: int,
    *,
    now: datetime | None = None,
) -> str:
    ref_now = now if now is not None else datetime.now(_DISPLAY_TZ)
    sections = [format_multi_quickplay_summary(records, requested_count)]
    sections.extend(
        _format_indexed_quickplay_record(index, record, now=ref_now)
        for index, record in enumerate(records, start=1)
    )
    return "\n\n".join(sections)
