from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .query_errors import TetrQueryError

MAX_RECENT_LEAGUE_MATCHES = 50
DEFAULT_MULTI_LEAGUE_MATCHES = 5
FORWARD_NODE_NAME = "TETR.IO 排位记录"
_DISPLAY_TZ = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class TetlQuery:
    count: int
    username: str | None
    explicit_count: bool = False
    qq_id: str | None = None


@dataclass(frozen=True)
class LeaguePlayerMatch:
    user_id: str
    username: str
    wins: int
    apm: float | None
    pps: float | None
    vsscore: float | None
    tr_before: float | None
    rd_before: float | None
    tr_after: float | None
    rd_after: float | None
    rank_before: str | None = None
    rank_after: str | None = None

    @property
    def tr_delta(self) -> float | None:
        if (
            self.tr_before is None
            or self.tr_after is None
            or self.tr_before < 0
            or self.tr_after < 0
        ):
            return None
        return self.tr_after - self.tr_before


@dataclass(frozen=True)
class RecentLeagueMatch:
    record_id: str
    timestamp: str | None
    result: str
    self_player: LeaguePlayerMatch
    opponent: LeaguePlayerMatch
    duration_ms: int | None = None


def _tokenize_recent_args(raw_args: Any) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    if isinstance(raw_args, str):
        for part in raw_args.strip().split():
            tokens.append(("text", part))
        return tokens

    for seg in raw_args:
        seg_type = getattr(seg, "type", None)
        seg_data = getattr(seg, "data", None) or {}
        if seg_type == "text":
            text = str(seg_data.get("text") or "")
            for part in text.strip().split():
                tokens.append(("text", part))
        elif seg_type == "at":
            qq = str(seg_data.get("qq") or "").strip()
            if not qq:
                continue
            if qq.lower() == "all":
                raise TetrQueryError("invalid_request", "不能使用 @全体成员 作为查询目标")
            tokens.append(("at", qq))
    return tokens


def parse_tetl_args(
    raw_args: Any,
    *,
    max_count: int = MAX_RECENT_LEAGUE_MATCHES,
    default_count: int = 1,
    command_name: str = "tetl",
) -> TetlQuery:
    tokens = _tokenize_recent_args(raw_args)
    if not tokens:
        return TetlQuery(count=default_count, username=None, explicit_count=False, qq_id=None)

    count = default_count
    explicit_count = False
    first_kind, first_val = tokens[0]
    if first_kind == "text" and first_val.startswith("#"):
        count_text = first_val[1:]
        if not count_text or not count_text.isascii() or not count_text.isdigit():
            raise TetrQueryError(
                "invalid_request",
                f"局数必须为 1–{max_count} 之间的正整数，例如：{command_name}#3 或 {command_name}#3 <用户名/@用户>",
            )
        count = int(count_text)
        if count < 1 or count > max_count:
            raise TetrQueryError(
                "invalid_request",
                f"局数范围为 1–{max_count}，例如：{command_name}#3 或 {command_name}#3 <用户名/@用户>",
            )
        explicit_count = True
        tokens = tokens[1:]

    if not tokens:
        return TetlQuery(count=count, username=None, explicit_count=explicit_count, qq_id=None)

    if len(tokens) == 1 and tokens[0][0] == "at":
        return TetlQuery(
            count=count,
            username=None,
            explicit_count=explicit_count,
            qq_id=tokens[0][1],
        )

    if any(kind == "at" for kind, _ in tokens):
        raise TetrQueryError(
            "invalid_request",
            f"格式错误，请使用：{command_name} [用户名/@用户] 或 {command_name}#<数字> [用户名/@用户]",
        )

    username = " ".join(val for _, val in tokens).strip()
    return TetlQuery(
        count=count,
        username=username or None,
        explicit_count=explicit_count,
        qq_id=None,
    )


def _optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _extract_snapshot(
    snapshot: Any,
) -> tuple[float | None, float | None, str | None]:
    if not isinstance(snapshot, dict):
        return None, None, None
    tr = _optional_float(snapshot.get("tr"))
    if tr is not None and tr < 0:
        tr = None
    rd = _optional_float(snapshot.get("rd"))
    if rd is not None and rd < 0:
        rd = None
    raw_rank = snapshot.get("rank")
    rank: str | None = None
    if isinstance(raw_rank, str):
        cleaned_rank = raw_rank.strip().upper()
        if cleaned_rank and cleaned_rank != "Z":
            rank = cleaned_rank
    return tr, rd, rank


def _extract_league_pair(
    league_map: dict[str, Any],
    user_id: str,
) -> tuple[
    float | None,
    float | None,
    str | None,
    float | None,
    float | None,
    str | None,
]:
    pair = league_map.get(user_id)
    if not isinstance(pair, list) or not pair:
        return None, None, None, None, None, None
    before_tr, before_rd, before_rank = _extract_snapshot(pair[0])
    if len(pair) >= 2:
        after_tr, after_rd, after_rank = _extract_snapshot(pair[1])
    else:
        after_tr, after_rd, after_rank = before_tr, before_rd, before_rank
    return before_tr, before_rd, before_rank, after_tr, after_rd, after_rank


def _build_player_match(
    raw_player: dict[str, Any],
    league_map: dict[str, Any],
) -> LeaguePlayerMatch:
    user_id = str(raw_player.get("id") or "").strip()
    username = str(raw_player.get("username") or user_id or "unknown").strip()
    wins = _coerce_int(raw_player.get("wins", 0))
    stats = raw_player.get("stats")
    stats_dict = stats if isinstance(stats, dict) else {}
    (
        tr_before,
        rd_before,
        rank_before,
        tr_after,
        rd_after,
        rank_after,
    ) = _extract_league_pair(league_map, user_id)

    return LeaguePlayerMatch(
        user_id=user_id,
        username=username,
        wins=wins,
        apm=_optional_float(stats_dict.get("apm")),
        pps=_optional_float(stats_dict.get("pps")),
        vsscore=_optional_float(stats_dict.get("vsscore")),
        tr_before=tr_before,
        rd_before=rd_before,
        tr_after=tr_after,
        rd_after=rd_after,
        rank_before=rank_before,
        rank_after=rank_after,
    )


def _select_players(
    leaderboard: list[dict[str, Any]],
    other_user_ids: set[str],
    queried_key: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    # Leaderboard is ordered by placement (winner first), not queried player first.
    self_index: int | None = None
    for idx, player in enumerate(leaderboard):
        uname = str(player.get("username") or "").strip().lower()
        uid = str(player.get("id") or "").strip().lower()
        if queried_key and (uname == queried_key or uid == queried_key):
            self_index = idx
            break

    if self_index is None and other_user_ids:
        for idx, player in enumerate(leaderboard):
            uid = str(player.get("id") or "").strip()
            if uid and uid not in other_user_ids:
                self_index = idx
                break

    if self_index is None:
        self_index = 0

    opp_index = 1 if self_index == 0 else 0
    return leaderboard[self_index], leaderboard[opp_index]


def parse_recent_league_entry(
    entry: Any,
    queried_key: str,
) -> RecentLeagueMatch:
    if not isinstance(entry, dict):
        raise TetrQueryError("invalid_response", "TETR.IO 返回的对局数据格式异常")

    results = entry.get("results")
    leaderboard_raw = results.get("leaderboard") if isinstance(results, dict) else None
    if not isinstance(leaderboard_raw, list):
        raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少对局双方信息")

    leaderboard = [p for p in leaderboard_raw if isinstance(p, dict)]
    if len(leaderboard) < 2:
        raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少对手信息")

    other_users_raw = entry.get("otherusers")
    other_user_ids: set[str] = set()
    if isinstance(other_users_raw, list):
        for other in other_users_raw:
            if isinstance(other, dict) and other.get("id"):
                other_user_ids.add(str(other["id"]).strip())

    self_raw, opp_raw = _select_players(
        leaderboard,
        other_user_ids,
        queried_key.strip().lower(),
    )

    extras = entry.get("extras")
    extras_dict = extras if isinstance(extras, dict) else {}
    league_raw = extras_dict.get("league")
    league_map = league_raw if isinstance(league_raw, dict) else {}

    self_player = _build_player_match(self_raw, league_map)
    opponent = _build_player_match(opp_raw, league_map)

    raw_result = extras_dict.get("result")
    if isinstance(raw_result, str) and raw_result.strip():
        result = raw_result.strip().lower()
    elif self_player.wins > opponent.wins:
        result = "victory"
    elif self_player.wins < opponent.wins:
        result = "defeat"
    else:
        result = "tie"

    raw_ts = entry.get("ts")
    timestamp = str(raw_ts).strip() if isinstance(raw_ts, str) and raw_ts.strip() else None
    duration_ms = _extract_match_duration_ms(results.get("rounds"))

    return RecentLeagueMatch(
        record_id=str(entry.get("_id") or ""),
        timestamp=timestamp,
        result=result,
        self_player=self_player,
        opponent=opponent,
        duration_ms=duration_ms,
    )


def _extract_match_duration_ms(rounds: Any) -> int | None:
    if not isinstance(rounds, list) or not rounds:
        return None
    total_ms = 0.0
    for round_players in rounds:
        if not isinstance(round_players, list):
            continue
        lifetimes = [
            value
            for player in round_players
            if isinstance(player, dict)
            and (value := _optional_float(player.get("lifetime"))) is not None
            and value > 0
        ]
        if lifetimes:
            total_ms += max(lifetimes)
    if total_ms <= 0:
        return None
    return round(total_ms)


def parse_recent_league_entries(
    entries: Any,
    queried_key: str,
) -> list[RecentLeagueMatch]:
    if not isinstance(entries, list):
        raise TetrQueryError("invalid_response", "TETR.IO 返回的排位记录列表格式异常")
    return [parse_recent_league_entry(entry, queried_key) for entry in entries]


def _format_player_header(player: LeaguePlayerMatch) -> str:
    if player.tr_after is None:
        if player.rank_after:
            return f"{player.username} {player.rank_after}段\n未定级"
        return f"{player.username} 未定级"

    name_line = (
        f"{player.username} {player.rank_after}段"
        if player.rank_after
        else player.username
    )
    if player.rd_after is not None:
        rating_line = f"{player.tr_after:.2f}TR (±{player.rd_after:.2f})"
    else:
        rating_line = f"{player.tr_after:.2f}TR"
    return f"{name_line}\n{rating_line}"


def _format_score_line(match: RecentLeagueMatch) -> str:
    score = f"{match.self_player.wins} - {match.opponent.wins}"
    max_wins = max(match.self_player.wins, match.opponent.wins)

    if match.result == "victory":
        return f"{score} 获胜 （FT{max_wins}）" if max_wins > 0 else f"{score} 获胜"
    if match.result == "defeat":
        return f"{score} 落败 （FT{max_wins}）" if max_wins > 0 else f"{score} 落败"
    if match.result == "dqvictory":
        return f"{score} 对手弃权判胜"
    if match.result == "dqdefeat":
        return f"{score} 弃权判负"
    if match.result == "tie":
        return f"{score} 平局"
    if match.result == "nocontest":
        return f"{score} 无结果"
    if match.result == "nullified":
        return f"{score} 对局无效"
    return f"{score} ({match.result})"


def _format_stats_line(player: LeaguePlayerMatch) -> str:
    apm_text = f"{player.apm:.2f}APM" if player.apm is not None else "-APM"
    pps_text = f"{player.pps:.2f}PPS" if player.pps is not None else "-PPS"
    vs_text = f"{player.vsscore:.2f}VS分数" if player.vsscore is not None else "-VS分数"

    if player.tr_delta is not None:
        tr_suffix = f" ({player.tr_delta:+.2f}TR)"
    elif player.tr_after is not None and player.tr_before is None:
        tr_suffix = " (定级)"
    else:
        tr_suffix = ""

    return f"{apm_text} {pps_text} {vs_text}{tr_suffix}"


def format_match_body(match: RecentLeagueMatch) -> str:
    return "\n".join(
        [
            _format_player_header(match.self_player),
            "vs",
            _format_player_header(match.opponent),
            _format_score_line(match),
            "",
            "己方本场数据：",
            _format_stats_line(match.self_player),
            "对方本场数据：",
            _format_stats_line(match.opponent),
        ]
    )


def _parse_match_datetime(raw_ts: str | None) -> datetime | None:
    if not raw_ts:
        return None
    try:
        normalized = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_DISPLAY_TZ)
    return dt.astimezone(_DISPLAY_TZ)


def _format_trimmed_time_delta(match_dt: datetime, now: datetime) -> str:
    ref_now = (
        now.replace(tzinfo=_DISPLAY_TZ)
        if now.tzinfo is None
        else now.astimezone(_DISPLAY_TZ)
    )
    elapsed_seconds = max(0, int((ref_now - match_dt).total_seconds()))
    if elapsed_seconds < 60:
        return f"-{elapsed_seconds}s"
    if elapsed_seconds < 3600:
        return f"-{elapsed_seconds // 60}m"
    if elapsed_seconds < 86400:
        return f"-{elapsed_seconds // 3600}h"
    return f"-{elapsed_seconds // 86400}d"


def _format_match_timestamp(
    raw_ts: str | None,
    *,
    now: datetime | None = None,
) -> str:
    match_dt = _parse_match_datetime(raw_ts)
    if match_dt is None:
        return ""
    ref_now = now if now is not None else datetime.now(_DISPLAY_TZ)
    delta_text = _format_trimmed_time_delta(match_dt, ref_now)
    return f"{match_dt.strftime('%Y-%m-%d %H:%M')} ({delta_text})"


def _format_match_duration(duration_ms: int | None) -> str:
    if duration_ms is None or duration_ms <= 0:
        return ""
    total_seconds = round(duration_ms / 1000)
    if total_seconds <= 0:
        return ""
    if total_seconds >= 3600:
        hours, rem = divmod(total_seconds, 3600)
        minutes, seconds = divmod(rem, 60)
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes}:{seconds:02d}"


def _format_match_time_line(
    match: RecentLeagueMatch,
    *,
    now: datetime | None = None,
) -> str:
    ts_text = _format_match_timestamp(match.timestamp, now=now)
    duration_text = _format_match_duration(match.duration_ms)
    if ts_text and duration_text:
        return f"比赛时间：{ts_text} 用时 {duration_text}"
    if ts_text:
        return f"比赛时间：{ts_text}"
    if duration_text:
        return f"比赛用时：{duration_text}"
    return ""


def format_single_league_match(
    match: RecentLeagueMatch,
    *,
    now: datetime | None = None,
    index: int = 1,
) -> str:
    if index > 1:
        header = f"玩家 {match.self_player.username} 最近第 {index} 场在 TETR.IO 的排位赛记录："
    else:
        header = f"玩家 {match.self_player.username} 最近在 TETR.IO 的排位赛记录："
    time_line = _format_match_time_line(match, now=now)
    if time_line:
        header = f"{header}\n{time_line}"
    return f"{header}\n\n{format_match_body(match)}"


def format_multi_league_summary(
    matches: Sequence[RecentLeagueMatch],
    requested_count: int,
) -> str:
    actual = len(matches)
    username = matches[0].self_player.username
    wins = sum(1 for match in matches if match.result in ("victory", "dqvictory"))
    losses = sum(1 for match in matches if match.result in ("defeat", "dqdefeat"))
    other = actual - wins - losses

    record_parts = [f"{wins} 胜 {losses} 负"]
    if other:
        record_parts.append(f"{other} 场其他")
    record_text = " ".join(record_parts)

    deltas = [
        match.self_player.tr_delta
        for match in matches
        if match.self_player.tr_delta is not None
    ]
    tr_summary = f" | TR 变化：{sum(deltas):+.2f}TR" if deltas else ""

    if actual < requested_count:
        header = (
            f"玩家 {username} 最近在 TETR.IO 的 {actual} 场排位赛记录"
            f"（请求 {requested_count} 场，共找到 {actual} 场）："
        )
    else:
        header = f"玩家 {username} 最近在 TETR.IO 的 {actual} 场排位赛记录："

    return f"{header}\n战绩：{record_text}{tr_summary}"


def _format_indexed_match(
    index: int,
    match: RecentLeagueMatch,
    *,
    now: datetime | None = None,
) -> str:
    time_line = _format_match_time_line(match, now=now)
    header = f"#{index}\n{time_line}" if time_line else f"#{index}"
    return f"{header}\n\n{format_match_body(match)}"


def build_multi_league_forward_nodes(
    matches: Sequence[RecentLeagueMatch],
    *,
    requested_count: int,
    bot_self_id: str,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    uin = str(bot_self_id)
    ref_now = now if now is not None else datetime.now(_DISPLAY_TZ)
    contents = [format_multi_league_summary(matches, requested_count)]
    contents.extend(
        _format_indexed_match(index, match, now=ref_now)
        for index, match in enumerate(matches, start=1)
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


def format_multi_league_fallback_text(
    matches: Sequence[RecentLeagueMatch],
    requested_count: int,
    *,
    now: datetime | None = None,
) -> str:
    ref_now = now if now is not None else datetime.now(_DISPLAY_TZ)
    sections = [format_multi_league_summary(matches, requested_count)]
    sections.extend(
        _format_indexed_match(index, match, now=ref_now)
        for index, match in enumerate(matches, start=1)
    )
    return "\n\n".join(sections)
