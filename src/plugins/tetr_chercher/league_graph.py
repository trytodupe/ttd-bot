from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import AutoDateLocator, DateFormatter
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties
from matplotlib.ticker import FuncFormatter, MaxNLocator

from .query_errors import TetrQueryError

_DISPLAY_TZ = ZoneInfo("Asia/Shanghai")
_LINE_COLOR = "#A5383B"
_VS_LINE_COLORS = ("#C23B3B", "#2F4554")
_AXIS_COLOR = "#555555"
_BORDER_COLOR = "#CCCCCC"
_GRID_COLOR = "#E2E2E2"
_TITLE_COLOR = "#222222"
_SUBTITLE_COLOR = "#888888"
_RECENT_DAYS = 30
_TETH_USAGE_HINT = (
    "格式：teth [用户名/@用户] 或 teth [用户名/@用户] vs <用户名/@用户>"
)

_BUNDLED_FONT_PATH = (
    Path(__file__).resolve().parents[1]
    / "chat_statistics"
    / "assets"
    / "MonuTitl-0.96Cond.ttf"
)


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


@dataclass(frozen=True)
class TethTarget:
    username: str | None = None
    qq_id: str | None = None


@dataclass(frozen=True)
class TethQuery:
    primary: TethTarget
    opponent: TethTarget | None = None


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
    if not tokens:
        return TethQuery(primary=TethTarget())

    vs_indices = [
        idx
        for idx, (kind, value) in enumerate(tokens)
        if kind == "text" and value.lower() == "vs"
    ]
    if not vs_indices:
        if len(tokens) != 1:
            raise TetrQueryError("invalid_request", _TETH_USAGE_HINT)
        return TethQuery(primary=_token_to_target(tokens[0]))

    if len(vs_indices) > 1:
        raise TetrQueryError("invalid_request", _TETH_USAGE_HINT)

    vs_idx = vs_indices[0]
    left = tokens[:vs_idx]
    right = tokens[vs_idx + 1 :]
    if len(left) > 1 or len(right) != 1:
        raise TetrQueryError("invalid_request", _TETH_USAGE_HINT)

    primary = _token_to_target(left[0]) if left else TethTarget()
    opponent = _token_to_target(right[0])
    return TethQuery(primary=primary, opponent=opponent)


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
        "TR",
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


def _plot_tr_panel(
    ax: Any,
    series: Sequence[tuple[str, Sequence[LeagueFlowPoint], str]],
    *,
    font_path: Path,
    panel_title: str,
    empty_message: str,
    is_recent: bool,
) -> None:
    _apply_reference_axes_style(
        ax,
        font_path=font_path,
        panel_title=panel_title,
        summary_text=_format_panel_summary(series),
    )

    tick_font = _make_font(font_path, 10.5)
    non_empty = [(name, pts, color) for name, pts, color in series if pts]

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
        return

    all_xs: list[datetime] = []
    all_ys: list[float] = []

    for idx, (_name, pts, color) in enumerate(non_empty):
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
        ax.set_xlim(x_min - timedelta(hours=12), x_max + timedelta(hours=12))
    else:
        pad_x = max(span * 0.04, timedelta(minutes=30))
        ax.set_xlim(x_min - pad_x, x_max + pad_x)

    y_min = min(all_ys)
    y_max = max(all_ys)
    y_span = y_max - y_min
    if y_span < 1.0:
        pad_y = 200.0
    else:
        pad_y = max(y_span * 0.12, 50.0)
    ax.set_ylim(max(0.0, y_min - pad_y), y_max + pad_y)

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


def render_league_tr_chart(
    flows: LeagueFlowData | Sequence[LeagueFlowData],
    *,
    now: datetime | None = None,
    recent_days: int = _RECENT_DAYS,
    font_path: Path | None = None,
) -> bytes:
    """Render a two-panel TR line chart (recent 30d + full S2) for one or more players."""
    flow_list: list[LeagueFlowData] = (
        [flows] if isinstance(flows, LeagueFlowData) else list(flows)
    )
    if not flow_list:
        raise ValueError("At least one LeagueFlowData is required")

    resolved_font = _resolve_font_path(font_path)
    palette = (_LINE_COLOR,) if len(flow_list) == 1 else _VS_LINE_COLORS
    colors = [palette[idx % len(palette)] for idx in range(len(flow_list))]

    recent_series = [
        (flow.username, filter_recent_points(flow.points, days=recent_days, now=now), color)
        for flow, color in zip(flow_list, colors)
    ]
    season_series = [
        (flow.username, flow.points, color)
        for flow, color in zip(flow_list, colors)
    ]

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

    # Top-right player legend(s) matching the reference chart.
    if len(flow_list) == 1:
        legend_ys = [0.942]
    else:
        legend_ys = [0.954 - idx * 0.032 for idx in range(len(flow_list))]

    for flow, color, y_pos in zip(flow_list, colors, legend_ys):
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

    ax_recent = fig.add_subplot(2, 1, 1)
    ax_season = fig.add_subplot(2, 1, 2)

    _plot_tr_panel(
        ax_recent,
        recent_series,
        font_path=resolved_font,
        panel_title=f"近 {recent_days} 天",
        empty_message=f"近 {recent_days} 天暂无排位赛记录",
        is_recent=True,
    )
    _plot_tr_panel(
        ax_season,
        season_series,
        font_path=resolved_font,
        panel_title="S2 赛季整体",
        empty_message="S2 赛季暂无排位赛记录",
        is_recent=False,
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
