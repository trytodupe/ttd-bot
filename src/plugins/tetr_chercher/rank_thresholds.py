from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .league_recent import _optional_float
from .query_errors import TetrQueryError

# Ordered from highest rank to lowest rank as returned by TETR.IO league_ranks.
RANK_ORDER_DESC: tuple[str, ...] = (
    "X+",
    "X",
    "U",
    "SS",
    "S+",
    "S",
    "S-",
    "A+",
    "A",
    "A-",
    "B+",
    "B",
    "B-",
    "C+",
    "C",
    "C-",
    "D+",
    "D",
)

RANK_RADIUS = 3
_VALID_RANK_KEYS = frozenset(RANK_ORDER_DESC)


@dataclass(frozen=True)
class RankThreshold:
    rank: str
    tr: float
    pos: int | None = None
    percentile: float | None = None
    count: int | None = None


@dataclass(frozen=True)
class LeagueRanksSnapshot:
    ranks: tuple[RankThreshold, ...]
    total: int | None = None

    def index_of(self, rank: str) -> int | None:
        normalized = normalize_rank_name(rank)
        if not normalized:
            return None
        for idx, item in enumerate(self.ranks):
            if item.rank == normalized:
                return idx
        return None

    def infer_rank_by_tr(self, tr: float) -> str | None:
        if not self.ranks:
            return None
        for item in self.ranks:
            if tr >= item.tr:
                return item.rank
        return self.ranks[-1].rank


@dataclass(frozen=True)
class PlayerRankProgress:
    username: str
    tr: float | None
    rank: str | None
    gamesplayed: int
    hidden_rank: bool = False


def normalize_rank_name(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().upper()
    if cleaned in _VALID_RANK_KEYS:
        return cleaned
    return None


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_league_ranks(payload_data: Any) -> LeagueRanksSnapshot:
    if not isinstance(payload_data, dict):
        raise TetrQueryError("invalid_response", "TETR.IO 返回的段位分数线格式异常")

    raw_ranks = payload_data.get("data")
    if not isinstance(raw_ranks, dict):
        raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少段位分数线")

    parsed: list[RankThreshold] = []
    for rank_name in RANK_ORDER_DESC:
        entry = raw_ranks.get(rank_name.lower())
        if not isinstance(entry, dict):
            continue
        tr_val = _optional_float(entry.get("tr"))
        if tr_val is None or tr_val < 0:
            continue
        pos_val = _optional_int(entry.get("pos"))
        if pos_val is not None and pos_val <= 0:
            pos_val = None
        parsed.append(
            RankThreshold(
                rank=rank_name,
                tr=tr_val,
                pos=pos_val,
                percentile=_optional_float(entry.get("percentile")),
                count=_optional_int(entry.get("count")),
            )
        )

    if not parsed:
        raise TetrQueryError("invalid_response", "TETR.IO 返回的段位分数线为空")

    return LeagueRanksSnapshot(
        ranks=tuple(parsed),
        total=_optional_int(raw_ranks.get("total")),
    )


def parse_player_rank_progress(
    raw_summary: dict[str, Any],
    *,
    fallback_username: str,
) -> PlayerRankProgress:
    league_raw = raw_summary.get("league")
    league = league_raw if isinstance(league_raw, dict) else {}

    tr = _optional_float(league.get("tr"))
    if tr is not None and tr < 0:
        tr = None

    raw_rank = league.get("rank")
    rank = normalize_rank_name(raw_rank) if isinstance(raw_rank, str) else None
    gamesplayed = _optional_int(league.get("gamesplayed")) or 0

    username = fallback_username
    for mode_key in ("40l", "blitz"):
        mode = raw_summary.get(mode_key)
        record = mode.get("record") if isinstance(mode, dict) else None
        user_obj = record.get("user") if isinstance(record, dict) else None
        if isinstance(user_obj, dict):
            candidate = str(user_obj.get("username") or "").strip()
            if candidate:
                username = candidate
                break

    hidden_rank = rank is None and tr is not None and gamesplayed > 0
    return PlayerRankProgress(
        username=username,
        tr=tr,
        rank=rank,
        gamesplayed=gamesplayed,
        hidden_rank=hidden_rank,
    )


def _format_rank_row(item: RankThreshold, *, is_current: bool) -> str:
    prefix = "▶ " if is_current else ""
    pos_suffix = f" (#{item.pos:,})" if item.pos is not None else ""
    return f"{prefix}{item.rank}：{item.tr:,.2f} TR{pos_suffix}"


def _slice_surrounding_ranks(
    snapshot: LeagueRanksSnapshot,
    center_idx: int,
    *,
    radius: int = RANK_RADIUS,
    min_count: int = 6,
) -> tuple[RankThreshold, ...]:
    total = len(snapshot.ranks)
    start = max(0, center_idx - radius)
    end = min(total, center_idx + radius + 1)
    target_size = min(total, min_count)
    if end - start < target_size:
        if start == 0:
            end = target_size
        elif end == total:
            start = total - target_size
    return snapshot.ranks[start:end]


def format_rank_window_only(
    snapshot: LeagueRanksSnapshot,
    target_rank: str,
    *,
    radius: int = RANK_RADIUS,
) -> str:
    idx = snapshot.index_of(target_rank)
    if idx is None:
        raise TetrQueryError("invalid_request", f"未找到段位 {target_rank} 的分数线数据")
    center = snapshot.ranks[idx]
    window = _slice_surrounding_ranks(snapshot, idx, radius=radius)
    rows = [
        _format_rank_row(item, is_current=(item.rank == center.rank))
        for item in window
    ]
    return f"{center.rank} 段周围段位分数线：\n\n" + "\n".join(rows)


def format_player_rank_progress(
    progress: PlayerRankProgress,
    snapshot: LeagueRanksSnapshot,
    *,
    radius: int = RANK_RADIUS,
) -> str:
    if progress.tr is None:
        return f"玩家 {progress.username} 暂未定级，无法查询段位分数线。"

    effective_rank = progress.rank or snapshot.infer_rank_by_tr(progress.tr)
    if not effective_rank:
        return f"玩家 {progress.username} 暂未定级，无法查询段位分数线。"

    idx = snapshot.index_of(effective_rank)
    if idx is None:
        return f"未找到段位 {effective_rank} 的分数线数据。"

    current_item = snapshot.ranks[idx]
    window = _slice_surrounding_ranks(snapshot, idx, radius=radius)
    rows = [
        _format_rank_row(item, is_current=(item.rank == current_item.rank))
        for item in window
    ]

    if progress.hidden_rank:
        header = (
            f"{progress.username} 段位线（RD 隐藏 · 约 {current_item.rank} · "
            f"{progress.tr:,.2f} TR）"
        )
    else:
        header = f"{progress.username} 段位线（{current_item.rank} · {progress.tr:,.2f} TR）"

    footer_lines: list[str] = []
    if idx == 0:
        diff_top = progress.tr - current_item.tr
        if diff_top >= 0:
            footer_lines.append(f"您已达到最高段位 {current_item.rank}！")
            footer_lines.append(f"高出当前 {current_item.rank} 线 +{diff_top:,.2f} TR")
        else:
            footer_lines.append(f"您已达到最高段位 {current_item.rank}！")
            footer_lines.append(f"低于当前 {current_item.rank} 线 -{abs(diff_top):,.2f} TR")
    else:
        next_item = snapshot.ranks[idx - 1]
        gap_to_next = next_item.tr - progress.tr
        if gap_to_next > 0:
            footer_lines.append(f"您离下一段位 {next_item.rank} 还差 {gap_to_next:,.2f} TR")
        else:
            footer_lines.append(
                f"您已超过下一段位 {next_item.rank} 分数线 +{abs(gap_to_next):,.2f} TR"
            )

        diff_curr = progress.tr - current_item.tr
        if diff_curr >= 0:
            footer_lines.append(f"高出当前 {current_item.rank} 线 +{diff_curr:,.2f} TR")
        else:
            footer_lines.append(f"低于当前 {current_item.rank} 线 -{abs(diff_curr):,.2f} TR")

    return f"{header}\n\n" + "\n".join(rows) + "\n\n" + "\n".join(footer_lines)
