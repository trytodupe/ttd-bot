from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import AutoDateLocator, DateFormatter
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties
from matplotlib.patches import Rectangle
from matplotlib.ticker import FuncFormatter, MaxNLocator

from .query_errors import TetrQueryError

_DISPLAY_TZ = ZoneInfo("Asia/Shanghai")
_LINE_COLOR = "#A5383B"
_VS_LINE_COLORS = ("#C23B3B", "#2B6CB0")
_DECAY_OVERLAY_COLOR = "#E05A5A"
_DECAY_OVERLAY_ALPHA = 0.14
_RANK_PROMOTION_COLOR = "#2B8A3E"
_RANK_DEMOTION_COLOR = "#C94A38"
_RANK_PLACEMENT_COLOR = "#3B6EA5"
_RANK_ORDER: dict[str, int] = {
    rank: idx
    for idx, rank in enumerate(
        (
            "D",
            "D+",
            "C-",
            "C",
            "C+",
            "B-",
            "B",
            "B+",
            "A-",
            "A",
            "A+",
            "S-",
            "S",
            "S+",
            "SS",
            "U",
            "X",
            "X+",
        )
    )
}
_RD_HIDE_THRESHOLD = 100.0
_RD_GRACE_PERIOD = timedelta(days=7)
_AXIS_COLOR = "#555555"
_BORDER_COLOR = "#CCCCCC"
_GRID_COLOR = "#E2E2E2"
_TITLE_COLOR = "#222222"
_SUBTITLE_COLOR = "#888888"
_RECENT_DAYS = 10
_RD_RECENT_DAYS = 15
_TETH_USAGE_HINT = (
    "格式：teth [rd] [用户名/@用户] 或 teth [rd] [用户名/@用户] vs <用户名/@用户>"
)

_BUNDLED_FONT_PATH = (
    Path(__file__).resolve().parents[1]
    / "chat_statistics"
    / "assets"
    / "MonuTitl-0.96Cond.ttf"
)


@dataclass(frozen=True)
class RankChangeEvent:
    timestamp: datetime
    rank_before: str | None
    rank_after: str
    tr_after: float | None = None
    rd_after: float | None = None


@dataclass(frozen=True)
class LeagueFlowPoint:
    timestamp: datetime
    result_code: int
    tr: float
    opponent_tr: float | None = None


@dataclass(frozen=True)
class LeagueFlowData:
    username: str
    points: tuple[LeagueFlowPoint, ...]
    rank_changes: tuple[RankChangeEvent, ...] = ()


@dataclass(frozen=True)
class TethTarget:
    username: str | None = None
    qq_id: str | None = None


@dataclass(frozen=True)
class TethQuery:
    primary: TethTarget
    opponent: TethTarget | None = None
    metric: Literal["tr", "rd"] = "tr"


@dataclass(frozen=True)
class RdMatchSample:
    timestamp: datetime
    rd_before: float | None
    rd_after: float | None
    rank_before: str | None = None
    rank_after: str | None = None


@dataclass(frozen=True)
class RdHistoryData:
    username: str
    current_rd: float | None
    decaying: bool
    gamesplayed: int
    matches: tuple[RdMatchSample, ...]


@dataclass(frozen=True)
class RdTimeline:
    points: tuple[tuple[datetime, float], ...]
    decay_spans: tuple[tuple[datetime, datetime], ...]
    match_count: int
    current_rd: float | None


def _tokenize_teth_args(raw_args: Any) -> list[tuple[str, str]]:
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


def _token_to_target(token: tuple[str, str]) -> TethTarget:
    kind, value = token
    if kind == "at":
        return TethTarget(qq_id=value)
    return TethTarget(username=value.lower())


def parse_teth_args(raw_args: Any) -> TethQuery:
    tokens = _tokenize_teth_args(raw_args)
    metric: Literal["tr", "rd"] = "tr"
    if tokens and tokens[0][0] == "text" and tokens[0][1].lower() == "rd":
        metric = "rd"
        tokens = tokens[1:]

    if not tokens:
        return TethQuery(primary=TethTarget(), metric=metric)

    vs_indices = [
        idx
        for idx, (kind, value) in enumerate(tokens)
        if kind == "text" and value.lower() == "vs"
    ]
    if not vs_indices:
        if len(tokens) != 1:
            raise TetrQueryError("invalid_request", _TETH_USAGE_HINT)
        return TethQuery(primary=_token_to_target(tokens[0]), metric=metric)

    if len(vs_indices) > 1:
        raise TetrQueryError("invalid_request", _TETH_USAGE_HINT)

    vs_idx = vs_indices[0]
    left = tokens[:vs_idx]
    right = tokens[vs_idx + 1 :]
    if len(left) > 1 or len(right) != 1:
        raise TetrQueryError("invalid_request", _TETH_USAGE_HINT)

    primary = _token_to_target(left[0]) if left else TethTarget()
    opponent = _token_to_target(right[0])
    return TethQuery(primary=primary, opponent=opponent, metric=metric)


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


def parse_league_flow(
    payload_data: Any,
    username: str,
) -> LeagueFlowData:
    if not isinstance(payload_data, dict):
        raise TetrQueryError("invalid_response", "TETR.IO 返回的排位曲线数据格式异常")

    raw_points = payload_data.get("points")
    if raw_points is None:
        return LeagueFlowData(username=username, points=())
    if not isinstance(raw_points, list):
        raise TetrQueryError("invalid_response", "TETR.IO 返回的排位曲线点列表格式异常")
    if not raw_points:
        return LeagueFlowData(username=username, points=())

    start_time_ms = _optional_float(payload_data.get("startTime"))
    if start_time_ms is None:
        raise TetrQueryError("invalid_response", "TETR.IO 返回的排位曲线缺少起始时间戳")

    parsed: list[LeagueFlowPoint] = []
    for entry in raw_points:
        if not isinstance(entry, (list, tuple)) or len(entry) < 3:
            continue
        offset_ms = _optional_float(entry[0])
        tr_val = _optional_float(entry[2])
        if offset_ms is None or tr_val is None or tr_val < 0:
            continue
        opp_tr = _optional_float(entry[3]) if len(entry) >= 4 else None
        if opp_tr is not None and opp_tr < 0:
            opp_tr = None
        ts_sec = (start_time_ms + offset_ms) / 1000.0
        dt = datetime.fromtimestamp(ts_sec, tz=_DISPLAY_TZ)
        parsed.append(
            LeagueFlowPoint(
                timestamp=dt,
                result_code=_coerce_int(entry[1], 0),
                tr=tr_val,
                opponent_tr=opp_tr,
            )
        )

    parsed.sort(key=lambda item: item.timestamp)
    return LeagueFlowData(username=username, points=tuple(parsed))


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(_DISPLAY_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=_DISPLAY_TZ)
    return now.astimezone(_DISPLAY_TZ)


def filter_recent_points(
    points: Sequence[LeagueFlowPoint],
    *,
    days: int = _RECENT_DAYS,
    now: datetime | None = None,
) -> list[LeagueFlowPoint]:
    ref_now = _normalize_now(now)
    cutoff = ref_now - timedelta(days=days)
    return [point for point in points if point.timestamp >= cutoff]


def _resolve_font_path(font_path: Path | None = None) -> Path:
    candidate = font_path or _BUNDLED_FONT_PATH
    if not candidate.exists():
        raise FileNotFoundError(f"Bundled font not found: {candidate}")
    return candidate


def _make_font(font_path: Path, size: float, *, bold: bool = False) -> FontProperties:
    return FontProperties(
        fname=str(font_path),
        size=size,
        weight="bold" if bold else "normal",
    )


def _format_single_summary(points: Sequence[LeagueFlowPoint]) -> str:
    if not points:
        return "0 场"
    trs = [point.tr for point in points]
    peak = max(trs)
    latest = trs[-1]
    delta = latest - trs[0]
    delta_text = f"{delta:+,.0f}" if len(points) > 1 else "0"
    return (
        f"{len(points)} 场  |  当前 {latest:,.0f}  |  "
        f"最高 {peak:,.0f}  |  区间 {delta_text}"
    )


def _format_panel_summary(
    series: Sequence[tuple[str, Sequence[LeagueFlowPoint], str]],
) -> str:
    if len(series) == 1:
        return _format_single_summary(series[0][1])

    parts: list[str] = []
    for name, points, _color in series:
        if not points:
            parts.append(f"{name}: 0场")
        else:
            parts.append(f"{name}: {points[-1].tr:,.0f} ({len(points)}场)")
    return "  vs  ".join(parts)


def _choose_date_format(
    all_timestamps: Sequence[datetime],
    *,
    is_recent: bool,
) -> str:
    if len(all_timestamps) <= 1:
        return "%m-%d %H:%M" if is_recent else "%Y-%m-%d"
    span = max(all_timestamps) - min(all_timestamps)
    if span <= timedelta(days=2):
        return "%m-%d %H:%M"
    if is_recent or span <= timedelta(days=120):
        return "%m-%d"
    return "%Y-%m"


def _apply_reference_axes_style(
    ax: Any,
    *,
    font_path: Path,
    panel_title: str,
    summary_text: str,
    y_label: str = "TR",
) -> None:
    ax.set_facecolor("#FFFFFF")
    ax.grid(True, which="major", color=_GRID_COLOR, linewidth=0.9, linestyle="-")
    ax.set_axisbelow(True)

    ax.spines["left"].set_color(_AXIS_COLOR)
    ax.spines["left"].set_linewidth(1.1)
    ax.spines["bottom"].set_color(_AXIS_COLOR)
    ax.spines["bottom"].set_linewidth(1.1)
    ax.spines["top"].set_color(_BORDER_COLOR)
    ax.spines["top"].set_linewidth(0.9)
    ax.spines["right"].set_color(_BORDER_COLOR)
    ax.spines["right"].set_linewidth(0.9)

    ax.tick_params(
        axis="both",
        which="major",
        direction="in",
        length=5,
        width=1.0,
        colors=_AXIS_COLOR,
        pad=6,
    )

    ax.text(
        0.0,
        1.035,
        panel_title,
        transform=ax.transAxes,
        ha="left",
        va="bottom",
        color=_TITLE_COLOR,
        fontproperties=_make_font(font_path, 13, bold=True),
    )
    ax.text(
        1.0,
        1.035,
        summary_text,
        transform=ax.transAxes,
        ha="right",
        va="bottom",
        color=_SUBTITLE_COLOR,
        fontproperties=_make_font(font_path, 10.5),
    )

    # Axis unit labels positioned like the reference chart (top-left Y, bottom-right X).
    ax.text(
        -0.02,
        1.02,
        y_label,
        transform=ax.transAxes,
        ha="right",
        va="bottom",
        color=_AXIS_COLOR,
        fontproperties=_make_font(font_path, 11),
    )
    ax.text(
        1.015,
        -0.015,
        "日期",
        transform=ax.transAxes,
        ha="left",
        va="center",
        color=_AXIS_COLOR,
        fontproperties=_make_font(font_path, 11),
    )


def _compute_flow_decay_spans(
    points: Sequence[LeagueFlowPoint],
    *,
    now: datetime,
) -> list[tuple[datetime, datetime]]:
    if not points:
        return []
    spans: list[tuple[datetime, datetime]] = []
    for prev, curr in zip(points, points[1:]):
        decay_start = prev.timestamp + _RD_GRACE_PERIOD
        if curr.timestamp > decay_start:
            spans.append((decay_start, curr.timestamp))
    last_decay_start = points[-1].timestamp + _RD_GRACE_PERIOD
    if now > last_decay_start:
        spans.append((last_decay_start, now))
    return spans


def _clip_spans_to_range(
    spans: Sequence[tuple[datetime, datetime]],
    start: datetime,
    end: datetime,
) -> list[tuple[datetime, datetime]]:
    return [
        (max(s, start), min(e, end))
        for s, e in spans
        if e > start and s < end and min(e, end) > max(s, start)
    ]


def is_rank_promotion(
    rank_before: str | None,
    rank_after: str | None,
) -> bool | None:
    """Return True for promotion, False for demotion, None for placement/unknown."""
    if not rank_before or not rank_after:
        return None
    before_idx = _RANK_ORDER.get(rank_before.strip().upper())
    after_idx = _RANK_ORDER.get(rank_after.strip().upper())
    if before_idx is None or after_idx is None or before_idx == after_idx:
        return None
    return after_idx > before_idx


def build_rank_change_event(
    *,
    timestamp: datetime,
    rank_before: str | None,
    rank_after: str | None,
    tr_after: float | None = None,
    rd_after: float | None = None,
) -> RankChangeEvent | None:
    after_clean = rank_after.strip().upper() if isinstance(rank_after, str) and rank_after.strip() else None
    if not after_clean or after_clean == "Z":
        return None
    before_clean = rank_before.strip().upper() if isinstance(rank_before, str) and rank_before.strip() else None
    if before_clean == "Z":
        before_clean = None
    if before_clean == after_clean:
        return None
    return RankChangeEvent(
        timestamp=timestamp,
        rank_before=before_clean,
        rank_after=after_clean,
        tr_after=tr_after,
        rd_after=rd_after,
    )


def extract_rank_changes_from_rd_samples(
    samples: Sequence[RdMatchSample],
) -> list[RankChangeEvent]:
    events: list[RankChangeEvent] = []
    for sample in samples:
        if sample.rd_after is None:
            continue
        event = build_rank_change_event(
            timestamp=sample.timestamp,
            rank_before=sample.rank_before,
            rank_after=sample.rank_after,
            rd_after=sample.rd_after,
        )
        if event is not None:
            events.append(event)
    events.sort(key=lambda item: item.timestamp)
    return events


def _format_rank_change_label(event: RankChangeEvent) -> str:
    promo = is_rank_promotion(event.rank_before, event.rank_after)
    if promo is True:
        return f"▲{event.rank_after}"
    if promo is False:
        return f"▼{event.rank_after}"
    if event.rank_before is None:
        return f"定级 {event.rank_after}"
    return event.rank_after


def _rank_change_marker_style(
    event: RankChangeEvent,
    *,
    line_color: str,
    single_player: bool,
) -> tuple[str, str]:
    promo = is_rank_promotion(event.rank_before, event.rank_after)
    if promo is True:
        marker = "^"
        semantic_color = _RANK_PROMOTION_COLOR
    elif promo is False:
        marker = "v"
        semantic_color = _RANK_DEMOTION_COLOR
    else:
        marker = "D"
        semantic_color = _RANK_PLACEMENT_COLOR
    color = semantic_color if single_player else line_color
    return marker, color


def _collapse_dense_rank_markers(
    markers: Sequence[tuple[datetime, float, RankChangeEvent, str]],
    *,
    total_sec: float,
    min_norm_gap: float = 0.045,
) -> list[tuple[datetime, float, str, str, str]]:
    """Merge yo-yo rank changes that fall within a tiny x-distance per player.

    Returns tuples of (timestamp, y_val, label, marker_shape, accent_color)
    where accent_color is None-free (resolved later or kept per player).
    """
    # Group by line_color (player) so vs-mode players never merge into each other.
    by_player: dict[str, list[tuple[datetime, float, RankChangeEvent]]] = {}
    for ts, y_val, event, line_color in markers:
        by_player.setdefault(line_color, []).append((ts, y_val, event))

    collapsed: list[tuple[datetime, float, str, str, str]] = []
    for line_color, items in by_player.items():
        items.sort(key=lambda item: item[0])
        clusters: list[list[tuple[datetime, float, RankChangeEvent]]] = []
        for item in items:
            if not clusters:
                clusters.append([item])
                continue
            prev_ts = clusters[-1][-1][0]
            if (item[0] - prev_ts).total_seconds() / total_sec < min_norm_gap:
                clusters[-1].append(item)
            else:
                clusters.append([item])

        for cluster in clusters:
            if len(cluster) == 1:
                ts, y_val, event = cluster[0]
                label = _format_rank_change_label(event)
                promo = is_rank_promotion(event.rank_before, event.rank_after)
                shape = "^" if promo is True else ("v" if promo is False else "D")
                collapsed.append((ts, y_val, label, shape, line_color))
                continue

            # Multiple rank transitions at virtually the same x position:
            # summarize net direction or yo-yo boundary with a single crisp badge.
            first_before = cluster[0][2].rank_before
            last_ts, last_y, last_event = cluster[-1]
            last_after = last_event.rank_after

            if first_before and first_before != last_after:
                promo = is_rank_promotion(first_before, last_after)
                if promo is True:
                    collapsed.append((last_ts, last_y, f"▲{last_after}", "^", line_color))
                elif promo is False:
                    collapsed.append((last_ts, last_y, f"▼{last_after}", "v", line_color))
                else:
                    collapsed.append((last_ts, last_y, last_after, "D", line_color))
            else:
                # Yo-yo returned to starting rank (e.g. U -> SS -> U): show compact pair.
                ranks_seen: list[str] = []
                for _ts, _y, evt in cluster:
                    for r in (evt.rank_before, evt.rank_after):
                        if r and r not in ranks_seen:
                            ranks_seen.append(r)
                ranks_seen.sort(key=lambda r: _RANK_ORDER.get(r, -1))
                if len(ranks_seen) >= 2:
                    pair_label = f"{ranks_seen[0]}↔{ranks_seen[-1]}"
                else:
                    pair_label = last_after
                collapsed.append((last_ts, last_y, pair_label, "D", line_color))

    collapsed.sort(key=lambda item: item[0])
    return collapsed


def _draw_rank_change_markers(
    ax: Any,
    markers: Sequence[tuple[datetime, float, RankChangeEvent, str]],
    *,
    x_lo: datetime,
    x_hi: datetime,
    font_path: Path,
    single_player: bool,
) -> int:
    total_sec = (x_hi - x_lo).total_seconds()
    if total_sec <= 0:
        return 0

    visible = [
        item for item in markers if x_lo <= item[0] <= x_hi
    ]
    if not visible:
        return 0

    y_lo, y_hi = ax.get_ylim()
    y_span = y_hi - y_lo
    collapsed = _collapse_dense_rank_markers(visible, total_sec=total_sec)
    label_font = _make_font(font_path, 8.5, bold=True)
    placed_slots: list[tuple[float, int]] = []

    for ts, y_val, label, shape, line_color in collapsed:
        if single_player:
            if shape == "^":
                accent_color = _RANK_PROMOTION_COLOR
            elif shape == "v":
                accent_color = _RANK_DEMOTION_COLOR
            else:
                accent_color = _RANK_PLACEMENT_COLOR
        else:
            accent_color = line_color

        ax.scatter(
            [ts],
            [y_val],
            marker=shape,
            s=42,
            color=accent_color,
            edgecolors="#FFFFFF",
            linewidths=1.0,
            zorder=5,
        )

        norm_x = (ts - x_lo).total_seconds() / total_sec
        norm_y = (y_val - y_lo) / y_span if y_span > 0 else 0.5

        # Keep badges strictly inside the axes frame (never colliding with panel title).
        if norm_y > 0.72:
            preferred = (-15, -29)
        elif norm_y < 0.25:
            preferred = (14, 28)
        elif shape == "v":
            preferred = (-15, 14, -29, 28)
        else:
            preferred = (14, -15, 28, -29)

        chosen_offset = preferred[0]
        for offset in preferred:
            conflict = any(
                abs(norm_x - prev_x) < 0.085 and prev_offset == offset
                for prev_x, prev_offset in placed_slots
            )
            if not conflict:
                chosen_offset = offset
                break
        placed_slots.append((norm_x, chosen_offset))

        va = "bottom" if chosen_offset > 0 else "top"
        ha = "center"
        if norm_x < 0.07:
            ha = "left"
        elif norm_x > 0.93:
            ha = "right"

        ax.annotate(
            label,
            xy=(ts, y_val),
            xytext=(0, chosen_offset),
            textcoords="offset points",
            ha=ha,
            va=va,
            color=accent_color,
            fontproperties=label_font,
            bbox={
                "boxstyle": "round,pad=0.2,rounding_size=0.25",
                "facecolor": "#FFFFFF",
                "edgecolor": accent_color,
                "linewidth": 0.9,
                "alpha": 0.92,
            },
            arrowprops={
                "arrowstyle": "-",
                "color": accent_color,
                "linewidth": 0.8,
                "alpha": 0.75,
                "shrinkA": 0,
                "shrinkB": 3.5,
            },
            zorder=6,
            annotation_clip=True,
        )

    return len(collapsed)


def _plot_tr_panel(
    ax: Any,
    series: Sequence[tuple[str, Sequence[LeagueFlowPoint], str]],
    *,
    decay_spans_per_player: Sequence[Sequence[tuple[datetime, datetime]]],
    rank_changes_per_player: Sequence[Sequence[RankChangeEvent]] = (),
    single_player: bool,
    font_path: Path,
    panel_title: str,
    empty_message: str,
    is_recent: bool,
) -> bool:
    _apply_reference_axes_style(
        ax,
        font_path=font_path,
        panel_title=panel_title,
        summary_text=_format_panel_summary(series),
    )

    tick_font = _make_font(font_path, 10.5)
    non_empty = [
        (idx, name, pts, color)
        for idx, (name, pts, color) in enumerate(series)
        if pts
    ]

    if not non_empty:
        ax.set_xticks([])
        ax.set_yticks([])
        ax.text(
            0.5,
            0.5,
            empty_message,
            transform=ax.transAxes,
            ha="center",
            va="center",
            color=_SUBTITLE_COLOR,
            fontproperties=_make_font(font_path, 13),
        )
        return False

    all_xs: list[datetime] = []
    all_ys: list[float] = []

    for idx, _name, pts, color in non_empty:
        xs = [point.timestamp for point in pts]
        ys = [point.tr for point in pts]
        all_xs.extend(xs)
        all_ys.extend(ys)
        # Keep the primary player on top when lines overlap.
        zorder = 3 if idx == 0 else 2
        if len(pts) == 1:
            ax.plot(
                xs,
                ys,
                color=color,
                linewidth=2.0,
                marker="o",
                markersize=5.5,
                zorder=zorder,
            )
        else:
            ax.plot(
                xs,
                ys,
                color=color,
                linewidth=2.0,
                solid_joinstyle="round",
                solid_capstyle="round",
                zorder=zorder,
            )

    x_min = min(all_xs)
    x_max = max(all_xs)
    span = x_max - x_min
    if span <= timedelta(0):
        x_lo = x_min - timedelta(hours=12)
        x_hi = x_max + timedelta(hours=12)
    else:
        pad_x = max(span * 0.04, timedelta(minutes=30))
        x_lo = x_min - pad_x
        x_hi = x_max + pad_x
    ax.set_xlim(x_lo, x_hi)

    drew_decay = False
    for idx, _name, _pts, color in non_empty:
        span_color = _DECAY_OVERLAY_COLOR if single_player else color
        visible_spans = _clip_spans_to_range(decay_spans_per_player[idx], x_lo, x_hi)
        for s_start, s_end in visible_spans:
            ax.axvspan(
                s_start,
                s_end,
                color=span_color,
                alpha=_DECAY_OVERLAY_ALPHA,
                linewidth=0,
                zorder=1,
            )
            drew_decay = True

    rank_markers: list[tuple[datetime, float, RankChangeEvent, str]] = []
    for idx, _name, _pts, color in non_empty:
        if idx < len(rank_changes_per_player):
            for event in rank_changes_per_player[idx]:
                if event.tr_after is not None and x_lo <= event.timestamp <= x_hi:
                    rank_markers.append((event.timestamp, event.tr_after, event, color))
                    all_ys.append(event.tr_after)

    y_min = min(all_ys)
    y_max = max(all_ys)
    y_span = y_max - y_min
    if y_span < 1.0:
        pad_y = 200.0
    else:
        pad_ratio = 0.20 if rank_markers else 0.12
        pad_y = max(y_span * pad_ratio, 50.0)
    ax.set_ylim(max(0.0, y_min - pad_y), y_max + pad_y)

    if rank_markers:
        _draw_rank_change_markers(
            ax,
            rank_markers,
            x_lo=x_lo,
            x_hi=x_hi,
            font_path=font_path,
            single_player=single_player,
        )

    ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _pos: f"{int(round(value)):,}"))

    date_fmt = _choose_date_format(all_xs, is_recent=is_recent)
    locator = AutoDateLocator(minticks=4, maxticks=8, tz=_DISPLAY_TZ)
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(DateFormatter(date_fmt, tz=_DISPLAY_TZ))

    for label in ax.get_xticklabels():
        label.set_fontproperties(tick_font)
        label.set_rotation(40)
        label.set_horizontalalignment("right")
        label.set_color(_AXIS_COLOR)

    for label in ax.get_yticklabels():
        label.set_fontproperties(tick_font)
        label.set_rotation(15)
        label.set_color(_AXIS_COLOR)

    return drew_decay


def render_league_tr_chart(
    flows: LeagueFlowData | Sequence[LeagueFlowData],
    *,
    now: datetime | None = None,
    recent_days: int = _RECENT_DAYS,
    font_path: Path | None = None,
) -> bytes:
    """Render a two-panel TR line chart (recent + full S2) for one or more players."""
    flow_list: list[LeagueFlowData] = (
        [flows] if isinstance(flows, LeagueFlowData) else list(flows)
    )
    if not flow_list:
        raise ValueError("At least one LeagueFlowData is required")

    resolved_font = _resolve_font_path(font_path)
    ref_now = _normalize_now(now)
    single_player = len(flow_list) == 1
    palette = (_LINE_COLOR,) if single_player else _VS_LINE_COLORS
    colors = [palette[idx % len(palette)] for idx in range(len(flow_list))]

    recent_series = [
        (flow.username, filter_recent_points(flow.points, days=recent_days, now=ref_now), color)
        for flow, color in zip(flow_list, colors)
    ]
    season_series = [
        (flow.username, flow.points, color)
        for flow, color in zip(flow_list, colors)
    ]
    decay_spans_per_player = [
        _compute_flow_decay_spans(flow.points, now=ref_now)
        for flow in flow_list
    ]
    rank_changes_per_player = [flow.rank_changes for flow in flow_list]

    # Pure OO Figure + FigureCanvasAgg avoids mutating global pyplot state.
    fig = Figure(figsize=(11.0, 9.6), dpi=150, facecolor="#FFFFFF")
    canvas = FigureCanvasAgg(fig)

    fig.subplots_adjust(
        left=0.11,
        right=0.93,
        top=0.84,
        bottom=0.11,
        hspace=0.44,
    )

    fig.text(
        0.5,
        0.955,
        "TR 历史曲线",
        ha="center",
        va="top",
        color=_TITLE_COLOR,
        fontproperties=_make_font(resolved_font, 21, bold=True),
    )
    fig.text(
        0.5,
        0.912,
        "数据由 TETR.IO 提供",
        ha="center",
        va="top",
        color=_SUBTITLE_COLOR,
        fontproperties=_make_font(resolved_font, 11.5),
    )

    ax_recent = fig.add_subplot(2, 1, 1)
    ax_season = fig.add_subplot(2, 1, 2)

    drew_decay_recent = _plot_tr_panel(
        ax_recent,
        recent_series,
        decay_spans_per_player=decay_spans_per_player,
        rank_changes_per_player=rank_changes_per_player,
        single_player=single_player,
        font_path=resolved_font,
        panel_title=f"近 {recent_days} 天",
        empty_message=f"近 {recent_days} 天暂无排位赛记录",
        is_recent=True,
    )
    drew_decay_season = _plot_tr_panel(
        ax_season,
        season_series,
        decay_spans_per_player=decay_spans_per_player,
        rank_changes_per_player=rank_changes_per_player,
        single_player=single_player,
        font_path=resolved_font,
        panel_title="S2 赛季整体",
        empty_message="S2 赛季暂无排位赛记录",
        is_recent=False,
    )
    has_any_decay = drew_decay_recent or drew_decay_season

    # Top-right player legend(s) + decay overlay swatch when applicable.
    legend_rows = len(flow_list) + (1 if has_any_decay else 0)
    if legend_rows == 1:
        legend_ys = [0.942]
    elif legend_rows == 2:
        legend_ys = [0.954, 0.922]
    else:
        legend_ys = [0.962 - idx * 0.03 for idx in range(legend_rows)]

    for idx, (flow, color) in enumerate(zip(flow_list, colors)):
        y_pos = legend_ys[idx]
        fig.text(
            0.895,
            y_pos,
            flow.username,
            ha="right",
            va="center",
            color=_AXIS_COLOR,
            fontproperties=_make_font(resolved_font, 12.5),
        )
        fig.add_artist(_build_legend_line(fig, x0=0.905, x1=0.955, y=y_pos, color=color))

    if has_any_decay:
        y_decay = legend_ys[len(flow_list)]
        fig.text(
            0.895,
            y_decay,
            "RD 衰减区间",
            ha="right",
            va="center",
            color=_SUBTITLE_COLOR,
            fontproperties=_make_font(resolved_font, 11),
        )
        if single_player:
            fig.add_artist(
                Rectangle(
                    (0.905, y_decay - 0.008),
                    0.05,
                    0.016,
                    transform=fig.transFigure,
                    facecolor=_DECAY_OVERLAY_COLOR,
                    alpha=0.28,
                    edgecolor=_DECAY_OVERLAY_COLOR,
                    linewidth=0.6,
                )
            )
        else:
            for idx, color in enumerate(colors[:2]):
                fig.add_artist(
                    Rectangle(
                        (0.905 + idx * 0.026, y_decay - 0.008),
                        0.024,
                        0.016,
                        transform=fig.transFigure,
                        facecolor=color,
                        alpha=0.26,
                        edgecolor=color,
                        linewidth=0.6,
                    )
                )

    buffer = BytesIO()
    canvas.print_png(buffer)
    return buffer.getvalue()


def _build_legend_line(
    fig: Figure,
    *,
    x0: float,
    x1: float,
    y: float,
    color: str = _LINE_COLOR,
) -> Any:
    from matplotlib.lines import Line2D

    return Line2D(
        [x0, x1],
        [y, y],
        transform=fig.transFigure,
        color=color,
        linewidth=2.2,
    )


def _clip_rd_points_to_window(
    points: Sequence[tuple[datetime, float]],
    window_start: datetime,
    window_end: datetime,
) -> list[tuple[datetime, float]]:
    if not points:
        return []

    clipped: list[tuple[datetime, float]] = []
    for idx, (ts, rd) in enumerate(points):
        if ts < window_start:
            continue
        if not clipped and idx > 0:
            prev_ts, prev_rd = points[idx - 1]
            if prev_ts < window_start < ts:
                total_sec = (ts - prev_ts).total_seconds()
                if total_sec > 0:
                    ratio = (window_start - prev_ts).total_seconds() / total_sec
                    interp_rd = prev_rd + (rd - prev_rd) * ratio
                    clipped.append((window_start, interp_rd))
        if ts <= window_end:
            clipped.append((ts, rd))
        else:
            if idx > 0:
                prev_ts, prev_rd = points[idx - 1]
                if prev_ts < window_end < ts:
                    total_sec = (ts - prev_ts).total_seconds()
                    if total_sec > 0:
                        ratio = (window_end - prev_ts).total_seconds() / total_sec
                        interp_rd = prev_rd + (rd - prev_rd) * ratio
                        clipped.append((window_end, interp_rd))
            break
    return clipped


def _merge_time_spans(
    spans: Sequence[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    valid = sorted((s, e) for s, e in spans if e > s)
    if not valid:
        return []
    merged: list[tuple[datetime, datetime]] = [valid[0]]
    for start, end in valid[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def build_rd_timeline(
    history: RdHistoryData,
    *,
    days: int = _RD_RECENT_DAYS,
    now: datetime | None = None,
) -> RdTimeline:
    """Reconstruct continuous RD curve and decay intervals over the recent window."""
    window_end = _normalize_now(now)
    window_start = window_end - timedelta(days=days)

    ordered = sorted(
        (
            m
            for m in history.matches
            if m.rd_before is not None or m.rd_after is not None
        ),
        key=lambda item: item.timestamp,
    )
    match_count = sum(
        1 for m in ordered if window_start <= m.timestamp <= window_end
    )

    raw_points: list[tuple[datetime, float]] = []
    raw_decay_spans: list[tuple[datetime, datetime]] = []

    prev_ts: datetime | None = None
    prev_rd_after: float | None = None

    for match in ordered:
        rb = match.rd_before if match.rd_before is not None else match.rd_after
        ra = match.rd_after if match.rd_after is not None else match.rd_before
        if rb is None or ra is None:
            continue

        if prev_ts is not None and prev_rd_after is not None:
            gap = match.timestamp - prev_ts
            decay_start = prev_ts + _RD_GRACE_PERIOD
            if gap > _RD_GRACE_PERIOD and rb > prev_rd_after + 0.05:
                # 7-day flat grace period followed by linear decay up to next match.
                raw_points.append((decay_start, prev_rd_after))
                raw_decay_spans.append((decay_start, match.timestamp))

        raw_points.append((match.timestamp, rb))
        if abs(ra - rb) > 1e-6:
            raw_points.append((match.timestamp, ra))

        prev_ts = match.timestamp
        prev_rd_after = ra

    if prev_ts is not None and prev_rd_after is not None:
        if prev_ts < window_end:
            end_rd = (
                history.current_rd
                if history.current_rd is not None
                else prev_rd_after
            )
            decay_start = prev_ts + _RD_GRACE_PERIOD
            if window_end > decay_start and (
                history.decaying or end_rd > prev_rd_after + 0.05
            ):
                raw_points.append((decay_start, prev_rd_after))
                raw_decay_spans.append((decay_start, window_end))
            raw_points.append((window_end, end_rd))
    elif history.current_rd is not None:
        raw_points.append((window_end, history.current_rd))

    clipped_points = _clip_rd_points_to_window(raw_points, window_start, window_end)
    clipped_spans = _merge_time_spans(
        [
            (max(s, window_start), min(e, window_end))
            for s, e in raw_decay_spans
            if e > window_start and s < window_end
        ]
    )

    current_rd = (
        history.current_rd
        if history.current_rd is not None
        else (clipped_points[-1][1] if clipped_points else None)
    )
    return RdTimeline(
        points=tuple(clipped_points),
        decay_spans=tuple(clipped_spans),
        match_count=match_count,
        current_rd=current_rd,
    )


def _format_rd_summary(
    series: Sequence[tuple[str, RdTimeline, str]],
) -> str:
    if len(series) == 1:
        _name, timeline, _color = series[0]
        if not timeline.points:
            return "暂无数据"
        rds = [rd for _ts, rd in timeline.points]
        curr = timeline.current_rd if timeline.current_rd is not None else rds[-1]
        return (
            f"{timeline.match_count} 场  |  当前 ±{curr:.2f}  |  "
            f"最低 ±{min(rds):.2f}  |  最高 ±{max(rds):.2f}"
        )

    parts: list[str] = []
    for name, timeline, _color in series:
        if not timeline.points or timeline.current_rd is None:
            parts.append(f"{name}: 无数据")
        else:
            parts.append(
                f"{name}: ±{timeline.current_rd:.2f} ({timeline.match_count}场)"
            )
    return "  vs  ".join(parts)


def render_league_rd_chart(
    histories: RdHistoryData | Sequence[RdHistoryData],
    *,
    now: datetime | None = None,
    recent_days: int = _RD_RECENT_DAYS,
    font_path: Path | None = None,
) -> bytes:
    """Render a recent RD line chart with translucent red decay overlays as PNG bytes."""
    history_list: list[RdHistoryData] = (
        [histories] if isinstance(histories, RdHistoryData) else list(histories)
    )
    if not history_list:
        raise ValueError("At least one RdHistoryData is required")

    resolved_font = _resolve_font_path(font_path)
    palette = (_LINE_COLOR,) if len(history_list) == 1 else _VS_LINE_COLORS
    colors = [palette[idx % len(palette)] for idx in range(len(history_list))]

    ref_now = _normalize_now(now)
    window_start = ref_now - timedelta(days=recent_days)

    series = [
        (
            history.username,
            build_rd_timeline(history, days=recent_days, now=ref_now),
            color,
        )
        for history, color in zip(history_list, colors)
    ]

    fig = Figure(figsize=(11.0, 6.0), dpi=150, facecolor="#FFFFFF")
    canvas = FigureCanvasAgg(fig)
    fig.subplots_adjust(left=0.11, right=0.93, top=0.77, bottom=0.18)

    fig.text(
        0.5,
        0.945,
        "RD 历史曲线",
        ha="center",
        va="top",
        color=_TITLE_COLOR,
        fontproperties=_make_font(resolved_font, 21, bold=True),
    )
    fig.text(
        0.5,
        0.875,
        "数据由 TETR.IO 提供",
        ha="center",
        va="top",
        color=_SUBTITLE_COLOR,
        fontproperties=_make_font(resolved_font, 11.5),
    )

    has_any_decay = any(timeline.decay_spans for _name, timeline, _color in series)

    # Top-right player legend(s) + decay overlay swatch when applicable.
    legend_rows = len(history_list) + (1 if has_any_decay else 0)
    if legend_rows == 1:
        legend_ys = [0.915]
    elif legend_rows == 2:
        legend_ys = [0.935, 0.885]
    else:
        legend_ys = [0.945 - idx * 0.045 for idx in range(legend_rows)]

    for idx, (history, color) in enumerate(zip(history_list, colors)):
        y_pos = legend_ys[idx]
        fig.text(
            0.895,
            y_pos,
            history.username,
            ha="right",
            va="center",
            color=_AXIS_COLOR,
            fontproperties=_make_font(resolved_font, 12.5),
        )
        fig.add_artist(_build_legend_line(fig, x0=0.905, x1=0.955, y=y_pos, color=color))

    if has_any_decay:
        y_decay = legend_ys[len(history_list)]
        fig.text(
            0.895,
            y_decay,
            "RD 衰减区间",
            ha="right",
            va="center",
            color=_SUBTITLE_COLOR,
            fontproperties=_make_font(resolved_font, 11),
        )
        if len(history_list) == 1:
            fig.add_artist(
                Rectangle(
                    (0.905, y_decay - 0.012),
                    0.05,
                    0.024,
                    transform=fig.transFigure,
                    facecolor=_DECAY_OVERLAY_COLOR,
                    alpha=0.28,
                    edgecolor=_DECAY_OVERLAY_COLOR,
                    linewidth=0.6,
                )
            )
        else:
            for idx, color in enumerate(colors[:2]):
                fig.add_artist(
                    Rectangle(
                        (0.905 + idx * 0.026, y_decay - 0.012),
                        0.024,
                        0.024,
                        transform=fig.transFigure,
                        facecolor=color,
                        alpha=0.26,
                        edgecolor=color,
                        linewidth=0.6,
                    )
                )

    ax = fig.add_subplot(1, 1, 1)
    _apply_reference_axes_style(
        ax,
        font_path=resolved_font,
        panel_title=f"近 {recent_days} 天",
        summary_text=_format_rd_summary(series),
        y_label="RD",
    )

    non_empty = [(name, tl, color) for name, tl, color in series if tl.points]
    tick_font = _make_font(resolved_font, 10.5)

    if not non_empty:
        ax.set_xticks([])
        ax.set_yticks([])
        ax.text(
            0.5,
            0.5,
            f"近 {recent_days} 天暂无 RD 记录",
            transform=ax.transAxes,
            ha="center",
            va="center",
            color=_SUBTITLE_COLOR,
            fontproperties=_make_font(resolved_font, 13),
        )
        buffer = BytesIO()
        canvas.print_png(buffer)
        return buffer.getvalue()

    # Draw translucent decay spans behind the RD curves matching each player's color.
    for _name, tl, color in non_empty:
        span_color = _DECAY_OVERLAY_COLOR if len(history_list) == 1 else color
        for span_start, span_end in tl.decay_spans:
            ax.axvspan(
                span_start,
                span_end,
                color=span_color,
                alpha=_DECAY_OVERLAY_ALPHA,
                linewidth=0,
                zorder=1,
            )

    all_ys: list[float] = []
    for idx, (_name, tl, color) in enumerate(non_empty):
        xs = [ts for ts, _rd in tl.points]
        ys = [rd for _ts, rd in tl.points]
        all_ys.extend(ys)
        zorder = 3 if idx == 0 else 2
        if len(tl.points) == 1:
            ax.plot(
                xs,
                ys,
                color=color,
                linewidth=2.0,
                marker="o",
                markersize=5.5,
                zorder=zorder,
            )
        else:
            ax.plot(
                xs,
                ys,
                color=color,
                linewidth=2.0,
                solid_joinstyle="round",
                solid_capstyle="round",
                zorder=zorder,
            )

    pad_x = timedelta(hours=6)
    x_lo = window_start - pad_x
    x_hi = ref_now + pad_x
    ax.set_xlim(x_lo, x_hi)

    rd_rank_markers: list[tuple[datetime, float, RankChangeEvent, str]] = []
    for history, color in zip(history_list, colors):
        for event in extract_rank_changes_from_rd_samples(history.matches):
            if event.rd_after is not None and window_start <= event.timestamp <= ref_now:
                rd_rank_markers.append((event.timestamp, event.rd_after, event, color))
                all_ys.append(event.rd_after)

    y_min = min(all_ys)
    y_max = max(all_ys)
    y_span = y_max - y_min
    pad_ratio = 0.22 if rd_rank_markers else 0.14
    pad_y = 4.0 if y_span < 1.0 else max(y_span * pad_ratio, 2.0)
    y_low = max(0.0, y_min - pad_y)
    y_high = y_max + pad_y
    ax.set_ylim(y_low, y_high)

    if rd_rank_markers:
        _draw_rank_change_markers(
            ax,
            rd_rank_markers,
            x_lo=x_lo,
            x_hi=x_hi,
            font_path=resolved_font,
            single_player=len(history_list) == 1,
        )

    # Show RD = 100 hidden-rank threshold when within visible range.
    if y_low <= _RD_HIDE_THRESHOLD <= y_high:
        ax.axhline(
            _RD_HIDE_THRESHOLD,
            color="#C86D6D",
            linestyle="--",
            linewidth=1.1,
            alpha=0.75,
            zorder=1.5,
        )
        ax.text(
            0.008,
            _RD_HIDE_THRESHOLD,
            "RD 100 (隐藏段位)",
            transform=ax.get_yaxis_transform(),
            ha="left",
            va="bottom",
            color="#B55B5B",
            fontproperties=_make_font(resolved_font, 9.5),
        )

    ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _pos: f"{value:.1f}"))

    locator = AutoDateLocator(minticks=5, maxticks=8, tz=_DISPLAY_TZ)
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(DateFormatter("%m-%d", tz=_DISPLAY_TZ))

    for label in ax.get_xticklabels():
        label.set_fontproperties(tick_font)
        label.set_rotation(40)
        label.set_horizontalalignment("right")
        label.set_color(_AXIS_COLOR)

    for label in ax.get_yticklabels():
        label.set_fontproperties(tick_font)
        label.set_rotation(15)
        label.set_color(_AXIS_COLOR)

    buffer = BytesIO()
    canvas.print_png(buffer)
    return buffer.getvalue()
