from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import ssl
import time
from datetime import datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
import nonebot_plugin_localstore as store
from nonebot import Bot, CommandGroup, get_driver, get_plugin_config, on_command, require
from nonebot.adapters.onebot.v11 import (
    GroupMessageEvent,
    Message,
    MessageEvent,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.log import logger
from nonebot.params import CommandArg, CommandWhitespace
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule, to_me

from .config import Config
from .history_storage import HistoryStorage
from .league_graph import (
    LeagueFlowData,
    RankChangeEvent,
    RdHistoryData,
    RdMatchSample,
    TethTarget,
    build_rank_change_event,
    parse_league_flow,
    parse_teth_args,
    render_league_rd_chart,
    render_league_tr_chart,
)
from .league_recent import (
    DEFAULT_MULTI_LEAGUE_MATCHES,
    MAX_RECENT_LEAGUE_MATCHES,
    RecentLeagueMatch,
    build_multi_league_forward_nodes,
    format_multi_league_fallback_text,
    format_single_league_match,
    parse_recent_league_entries,
    parse_tetl_args,
)
from .quickplay_recent import (
    DEFAULT_MULTI_QUICKPLAY_RECORDS,
    MAX_RECENT_QUICKPLAY_RECORDS,
    RecentQuickPlayRecord,
    build_multi_quickplay_forward_nodes,
    format_multi_quickplay_fallback_text,
    format_single_quickplay_record,
    merge_recent_quickplay_records,
    parse_recent_quickplay_entries,
    parse_tetq_args,
)
from .query_errors import (
    MISSING_BINDING_NOTE,
    PLAYER_NOT_FOUND_NOTE,
    TetrQueryError,
    format_query_failure,
)
from .rank_thresholds import (
    LeagueRanksSnapshot,
    PlayerRankProgress,
    format_player_rank_progress,
    format_rank_window_only,
    normalize_rank_name,
    parse_league_ranks,
    parse_player_rank_progress,
)
from .rd_decay import (
    LeagueRdStatus,
    format_rd_decay_status,
    parse_rd_status_from_summary,
)
from .user_storage import UserStorage

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler  # noqa: E402

__plugin_meta__ = PluginMetadata(
    name="tetr_chercher",
    description=(
        "Query TETR.IO player stats, recent Tetra League matches, "
        "Quick Play records, RD decay status, and TR/RD history charts."
    ),
    usage=(
        "ttd tetr bind <username> / tetr / ttd tetr / "
        "tetl[#<n>] [username] / tetls[#<n>] [username] / "
        "tetq[#<n>] [username] / tetqs[#<n>] [username] / "
        "tetp [username|rank] / tetrd [username] / teth [username]"
    ),
    config=Config,
)

config = get_plugin_config(Config)

PROXY = None
_SSL_CONTEXT = ssl.create_default_context()
_BATCH_CLIENT: ContextVar[Optional[Any]] = ContextVar(
    "tetr_chercher_batch_client", default=None
)
_USER_AGENT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
    "Referer": "https://tetr.io/",
}


@asynccontextmanager
async def _borrow_http_client():
    shared = _BATCH_CLIENT.get()
    if shared is not None:
        yield shared
        return
    async with httpx.AsyncClient(
        proxy=PROXY,
        headers=_USER_AGENT_HEADERS,
        timeout=15.0,
        verify=_SSL_CONTEXT,
    ) as client:
        yield client

DATA_FILE: Path = store.get_data_file(
    plugin_name="nonebot_plugin_tetr_chercher",
    filename="user_bindings.json",
)
user_storage = UserStorage(DATA_FILE)

HISTORY_FILE: Path = store.get_data_file(
    plugin_name="nonebot_plugin_tetr_chercher",
    filename="history.json",
)
history_storage = HistoryStorage(HISTORY_FILE)

tetr_group = CommandGroup("tetr", rule=to_me(), priority=2, block=True)
bind_cmd = tetr_group.command("bind ")


def _case_variants(text: str) -> set[str]:
    variants: list[tuple[str, ...]] = []
    for char in text:
        lowered = char.lower()
        uppered = char.upper()
        if lowered == uppered:
            variants.append((char,))
        else:
            variants.append((lowered, uppered))
    return {"".join(chars) for chars in product(*variants)}


def _command_case_aliases(*commands: tuple[str, ...]) -> set[tuple[str, ...]]:
    aliases: set[tuple[str, ...]] = set()
    for command in commands:
        variants: list[set[str]] = []
        for part in command:
            variants.append(_case_variants(part))
        aliases.update(product(*variants))
    return aliases


query_matcher = on_command(
    "tetr",
    aliases=_command_case_aliases(("tetr",), ("ttd", "tetr")),
    priority=1,
    block=True,
)


async def _tetl_arg_boundary_rule(
    cmd_arg: Message | None = CommandArg(),
    cmd_whitespace: str | None = CommandWhitespace(),
) -> bool:
    if not cmd_arg:
        return True
    if cmd_whitespace:
        return True
    first_seg = cmd_arg[0] if len(cmd_arg) > 0 else None
    if first_seg is not None and getattr(first_seg, "type", None) == "at":
        return True
    return cmd_arg.extract_plain_text().startswith("#")


tetl_matcher = on_command(
    "tetl",
    aliases=_command_case_aliases(("tetl",), ("ttd", "tetl")) - {("tetl",)},
    rule=Rule(_tetl_arg_boundary_rule),
    priority=1,
    block=True,
)

tetls_matcher = on_command(
    "tetls",
    aliases=_command_case_aliases(("tetls",), ("ttd", "tetls")) - {("tetls",)},
    rule=Rule(_tetl_arg_boundary_rule),
    priority=1,
    block=True,
)

tetq_matcher = on_command(
    "tetq",
    aliases=_command_case_aliases(("tetq",), ("ttd", "tetq")) - {("tetq",)},
    rule=Rule(_tetl_arg_boundary_rule),
    priority=1,
    block=True,
)

tetqs_matcher = on_command(
    "tetqs",
    aliases=_command_case_aliases(("tetqs",), ("ttd", "tetqs")) - {("tetqs",)},
    rule=Rule(_tetl_arg_boundary_rule),
    priority=1,
    block=True,
)

async def _simple_arg_boundary_rule(
    cmd_arg: Message | None = CommandArg(),
    cmd_whitespace: str | None = CommandWhitespace(),
) -> bool:
    if not cmd_arg:
        return True
    if cmd_whitespace:
        return True
    first_seg = cmd_arg[0] if len(cmd_arg) > 0 else None
    return first_seg is not None and getattr(first_seg, "type", None) == "at"


tetp_matcher = on_command(
    "tetp",
    aliases=_command_case_aliases(("tetp",), ("ttd", "tetp")) - {("tetp",)},
    rule=Rule(_simple_arg_boundary_rule),
    priority=1,
    block=True,
)

tetrd_matcher = on_command(
    "tetrd",
    aliases=_command_case_aliases(("tetrd",), ("ttd", "tetrd")) - {("tetrd",)},
    priority=1,
    block=True,
    force_whitespace=True,
)

teth_matcher = on_command(
    "teth",
    aliases=_command_case_aliases(("teth",), ("ttd", "teth")) - {("teth",)},
    priority=1,
    block=True,
    force_whitespace=True,
)


def xp_to_level(xp: float) -> int:
    import math
    if xp <= 0:
        return 1
    return math.floor((xp / 500) ** 0.6 + xp / (5000 + max(0, xp - 4_000_000) / 5000) + 1)


def format_playtime(seconds: float) -> str:
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    return f"{hours} 小时 {minutes} 分钟 {secs} 秒"


def format_sprint(seconds: float) -> str:
    if seconds >= 60:
        mins = int(seconds // 60)
        secs = seconds % 60
        return f"{mins}m {secs:.3f}s"
    return f"{seconds:.3f}s"


def get_diff(curr: float, prev: float | None, is_rank: bool = False, is_time: bool = False, use_sign: bool = False) -> str:
    if prev is None:
        return ""
    diff = curr - prev
    if abs(diff) < 0.0001:
        return ""
    if use_sign:
        sign = "+" if diff > 0 else "-"
        return f" ({sign}{int(abs(diff)):,})"
    if is_rank or is_time:
        return f" (↑{abs(diff)})" if diff < 0 else f" (↓{abs(diff)})"
    return f" (↑{diff:,.2f})" if diff > 0 else f" (↓{abs(diff):,.2f})"


def _safe_stats(raw: dict[str, Any], mode_key: str, field: str) -> float:
    mode = raw.get(mode_key)
    if not isinstance(mode, dict):
        return 0
    record = mode.get("record")
    if not isinstance(record, dict):
        return 0
    results = record.get("results")
    if not isinstance(results, dict):
        return 0
    stats = results.get("stats")
    if not isinstance(stats, dict):
        return 0
    value = stats.get(field, 0)
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0


def _coerce_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _payload_error_reason(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None

    error = payload.get("error")
    if isinstance(error, dict):
        for key in ("msg", "message", "detail"):
            reason = error.get(key)
            if isinstance(reason, str) and reason.strip():
                return reason.strip()
    elif isinstance(error, str) and error.strip():
        return error.strip()

    for key in ("message", "detail", "reason"):
        reason = payload.get(key)
        if isinstance(reason, str) and reason.strip():
            return reason.strip()
    return None


def _is_user_not_found(reason: str | None) -> bool:
    if not reason:
        return False
    lowered = reason.lower()
    return any(
        marker in lowered
        for marker in (
            "no such user",
            "account no longer exists",
            "user not found",
            "用户不存在",
        )
    )


def _failure_from_payload(payload: Any, status: int) -> TetrQueryError:
    reason = _payload_error_reason(payload)
    if status == 404 or _is_user_not_found(reason):
        return TetrQueryError("user_not_found", reason or "玩家不存在或未注册。")
    if status in (400, 422):
        return TetrQueryError("invalid_request", reason or "用户名参数无效")
    if status == 429:
        return TetrQueryError("rate_limited", reason or "TETR.IO 接口限流，请稍后重试")
    if status >= 500:
        return TetrQueryError(
            "service_error",
            reason or f"TETR.IO 服务异常（HTTP {status}）",
        )
    if status >= 400:
        return TetrQueryError("http_error", reason or f"TETR.IO 返回 HTTP {status}")
    return TetrQueryError("api_error", reason or "TETR.IO 返回查询失败")


def _failure_from_response(response: httpx.Response) -> TetrQueryError:
    try:
        payload = response.json()
    except Exception:
        payload = None
    return _failure_from_payload(payload, response.status_code)


async def fetch_user_data(username: str) -> dict[str, Any]:
    clean_name = username.strip().lower()
    if not clean_name:
        raise TetrQueryError("invalid_request", "用户名不能为空")

    url = f"https://ch.tetr.io/api/users/{clean_name}/summaries"

    try:
        async with _borrow_http_client() as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                raise _failure_from_response(resp)
            try:
                json_data = resp.json()
            except Exception as exc:
                raise TetrQueryError(
                    "invalid_response", "TETR.IO 返回数据无法解析"
                ) from exc

            gametime_val = 0.0
            profile_user: dict[str, Any] | None = None
            info_url = f"https://ch.tetr.io/api/users/{clean_name}"
            try:
                info_resp = await client.get(info_url)
            except Exception as exc:
                logger.warning(f"[Tetrio] playtime fetch failed: {exc}")
            else:
                if info_resp.status_code == 200:
                    try:
                        info_json = info_resp.json()
                    except Exception as exc:
                        logger.warning(f"[Tetrio] playtime response parse failed: {exc}")
                    else:
                        if isinstance(info_json, dict) and info_json.get("success"):
                            info_data = info_json.get("data")
                            if isinstance(info_data, dict):
                                gametime_val = _coerce_float(info_data.get("gametime", 0))
                                if info_data.get("username") or info_data.get("_id"):
                                    profile_user = info_data
                else:
                    logger.warning(
                        f"[Tetrio] playtime fetch returned HTTP {info_resp.status_code}"
                    )

        if not isinstance(json_data, dict):
            raise TetrQueryError("invalid_response", "TETR.IO 返回数据格式异常")
        if not json_data.get("success"):
            raise _failure_from_payload(json_data, 200)

        raw = json_data.get("data")
        if not isinstance(raw, dict):
            raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少玩家信息")

        mode_40l = raw.get("40l")
        record_40l = mode_40l.get("record") if isinstance(mode_40l, dict) else None
        user_obj = record_40l.get("user") if isinstance(record_40l, dict) else None
        if not isinstance(user_obj, dict):
            mode_blitz = raw.get("blitz")
            record_blitz = (
                mode_blitz.get("record") if isinstance(mode_blitz, dict) else None
            )
            blitz_user = (
                record_blitz.get("user") if isinstance(record_blitz, dict) else None
            )
            user_obj = blitz_user if isinstance(blitz_user, dict) else profile_user
        if not isinstance(user_obj, dict):
            raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少玩家信息")

        country_code = str(user_obj.get("country") or "??").upper()
        league_raw = raw.get("league")
        league = league_raw if isinstance(league_raw, dict) else {}
        tr_val = _coerce_float(league.get("tr", 0))

        v_val = league.get("v")
        if v_val is None:
            v_val = league.get("volatility", 0)
        v_val = _coerce_float(v_val)
        if v_val <= 0:
            v_val = max(_coerce_float(league.get("rd", 0)), 0.0)

        rank_val = str(league.get("rank") or "z").upper()
        gl_stand = _coerce_int(league.get("standing", -1), -1)
        lc_stand = _coerce_int(league.get("standing_local", -1), -1)

        achievements = raw.get("achievements")
        xp_val = 0
        if isinstance(achievements, list):
            for achievement in achievements:
                if isinstance(achievement, dict) and achievement.get("n") == "xp":
                    xp_val = _coerce_int(achievement.get("v", 0))
                    break

        zen_raw = raw.get("zen")
        zen = zen_raw if isinstance(zen_raw, dict) else {}

        return {
            "username": str(user_obj.get("username") or raw.get("username") or clean_name),
            "tr": tr_val,
            "v": v_val,
            "rank": rank_val,
            "gl_standing": gl_stand,
            "country": country_code,
            "country_rank": lc_stand,
            "sprint": (_safe_stats(raw, "40l", "finaltime") / 1000) or None,
            "blitz": _safe_stats(raw, "blitz", "score") or None,
            "zen_score": _coerce_int(zen.get("score", 0)),
            "zen_level": _coerce_int(zen.get("level", 0)),
            "xp": xp_val,
            "playtime": gametime_val,
        }
    except TetrQueryError:
        raise
    except httpx.TimeoutException as exc:
        raise TetrQueryError("timeout", "TETR.IO 查询超时，请稍后重试") from exc
    except httpx.RequestError as exc:
        raise TetrQueryError("network_error", f"网络连接失败：{exc}") from exc
    except Exception as exc:
        logger.exception(f"[Tetrio] data fetch failed: {exc}")
        raise TetrQueryError(
            "unknown_error", f"查询异常：{type(exc).__name__}: {exc}"
        ) from exc


async def fetch_recent_league_matches(
    username: str,
    limit: int = 1,
) -> list[RecentLeagueMatch]:
    clean_name = username.strip().lower()
    if not clean_name:
        raise TetrQueryError("invalid_request", "用户名不能为空")
    if limit < 1 or limit > MAX_RECENT_LEAGUE_MATCHES:
        raise TetrQueryError(
            "invalid_request",
            f"局数范围为 1–{MAX_RECENT_LEAGUE_MATCHES}",
        )

    encoded_name = quote(clean_name, safe="")
    url = f"https://ch.tetr.io/api/users/{encoded_name}/records/league/recent?limit={limit}"

    try:
        async with _borrow_http_client() as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                raise _failure_from_response(resp)
            try:
                json_data = resp.json()
            except Exception as exc:
                raise TetrQueryError(
                    "invalid_response", "TETR.IO 返回数据无法解析"
                ) from exc

        if not isinstance(json_data, dict):
            raise TetrQueryError("invalid_response", "TETR.IO 返回数据格式异常")
        if not json_data.get("success"):
            raise _failure_from_payload(json_data, 200)

        raw_data = json_data.get("data")
        if not isinstance(raw_data, dict):
            raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少排位记录")

        return parse_recent_league_entries(raw_data.get("entries"), clean_name)
    except TetrQueryError:
        raise
    except httpx.TimeoutException as exc:
        raise TetrQueryError("timeout", "TETR.IO 查询超时，请稍后重试") from exc
    except httpx.RequestError as exc:
        raise TetrQueryError("network_error", f"网络连接失败：{exc}") from exc
    except Exception as exc:
        logger.exception(f"[Tetrio] league recent fetch failed: {exc}")
        raise TetrQueryError(
            "unknown_error", f"查询异常：{type(exc).__name__}: {exc}"
        ) from exc


async def _send_forward_nodes(
    bot: Bot,
    event: MessageEvent,
    nodes: list[dict[str, Any]],
) -> bool:
    if isinstance(event, GroupMessageEvent):
        try:
            await bot.call_api(
                "send_group_forward_msg",
                group_id=event.group_id,
                messages=nodes,
            )
            return True
        except Exception as exc:
            logger.warning(
                f"[Tetrio] failed to send group forward league matches: {exc!r}"
            )
            return False

    if isinstance(event, PrivateMessageEvent):
        try:
            await bot.call_api(
                "send_private_forward_msg",
                user_id=event.user_id,
                messages=nodes,
            )
            return True
        except Exception as exc:
            logger.warning(
                f"[Tetrio] failed to send private forward league matches: {exc!r}"
            )
            return False

    return False


def _resolve_target_username(
    username: str | None,
    qq_id: str | None,
    sender_uid: str,
) -> tuple[str | None, str | None]:
    if username:
        return username.lower(), None
    lookup_uid = qq_id or sender_uid
    if user_storage.has_user(lookup_uid):
        return user_storage.get_single_user(lookup_uid), None
    if lookup_uid == sender_uid:
        return None, MISSING_BINDING_NOTE
    return None, "❌ 目标用户尚未绑定 TETR.IO 账号。"


def _parse_simple_target_args(args: Message | str) -> tuple[str | None, str | None]:
    if isinstance(args, str):
        cleaned = args.strip().lower()
        return (cleaned or None), None

    text_parts: list[str] = []
    at_qqs: list[str] = []
    for seg in args:
        seg_type = getattr(seg, "type", None)
        seg_data = getattr(seg, "data", None) or {}
        if seg_type == "text":
            text = str(seg_data.get("text") or "").strip()
            if text:
                text_parts.append(text)
        elif seg_type == "at":
            qq = str(seg_data.get("qq") or "").strip()
            if not qq:
                continue
            if qq.lower() == "all":
                raise TetrQueryError("invalid_request", "不能使用 @全体成员 作为查询目标")
            at_qqs.append(qq)

    if at_qqs and not text_parts and len(at_qqs) == 1:
        return None, at_qqs[0]
    if at_qqs:
        raise TetrQueryError("invalid_request", "请只指定一个用户名或 @一位用户")

    cleaned = " ".join(text_parts).strip().lower()
    return (cleaned or None), None


async def handle_tetl_query(
    bot: Bot,
    event: MessageEvent,
    matcher: Any,
    args: Message | str = "",
) -> None:
    try:
        query = parse_tetl_args(args, default_count=1, command_name="tetl")
    except TetrQueryError as exc:
        await matcher.finish(format_query_failure(exc))
        return

    uid = str(event.get_user_id())
    username, err = _resolve_target_username(query.username, query.qq_id, uid)
    if err or not username:
        await matcher.finish(err or MISSING_BINDING_NOTE)
        return

    try:
        matches = await fetch_recent_league_matches(username, limit=query.count)
    except TetrQueryError as exc:
        logger.warning(
            f"[Tetrio] league recent query {username} (limit={query.count}) "
            f"failed ({exc.kind}): {exc.reason}"
        )
        await matcher.finish(format_query_failure(exc))
        return

    if not matches:
        await matcher.finish(f"玩家 {username} 暂无排位赛记录。")
        return

    if len(matches) < query.count:
        await matcher.finish(
            f"玩家 {username} 仅有 {len(matches)} 场排位赛记录，无法查看第 {query.count} 场。"
        )
        return

    target_match = matches[query.count - 1]
    if query.count == 1:
        await matcher.finish(format_single_league_match(target_match))
    else:
        await matcher.finish(format_single_league_match(target_match, index=query.count))
    return


async def handle_tetls_query(
    bot: Bot,
    event: MessageEvent,
    matcher: Any,
    args: Message | str = "",
) -> None:
    try:
        query = parse_tetl_args(
            args,
            default_count=DEFAULT_MULTI_LEAGUE_MATCHES,
            command_name="tetls",
        )
    except TetrQueryError as exc:
        await matcher.finish(format_query_failure(exc))
        return

    uid = str(event.get_user_id())
    username, err = _resolve_target_username(query.username, query.qq_id, uid)
    if err or not username:
        await matcher.finish(err or MISSING_BINDING_NOTE)
        return

    try:
        matches = await fetch_recent_league_matches(username, limit=query.count)
    except TetrQueryError as exc:
        logger.warning(
            f"[Tetrio] league recent list query {username} (limit={query.count}) "
            f"failed ({exc.kind}): {exc.reason}"
        )
        await matcher.finish(format_query_failure(exc))
        return

    if not matches:
        await matcher.finish(f"玩家 {username} 暂无排位赛记录。")
        return

    if query.count == 1:
        await matcher.finish(format_single_league_match(matches[0]))
        return

    nodes = build_multi_league_forward_nodes(
        matches,
        requested_count=query.count,
        bot_self_id=str(bot.self_id),
    )
    if await _send_forward_nodes(bot, event, nodes):
        await matcher.finish()
        return

    await matcher.finish(format_multi_league_fallback_text(matches, query.count))
    return


async def _fetch_quickplay_stream(
    client: Any,
    encoded_name: str,
    clean_name: str,
    gamemode: str,
    limit: int,
) -> list[RecentQuickPlayRecord]:
    url = f"https://ch.tetr.io/api/users/{encoded_name}/records/{gamemode}/recent?limit={limit}"
    try:
        resp = await client.get(url)
        if resp.status_code != 200:
            raise _failure_from_response(resp)
        try:
            json_data = resp.json()
        except Exception as exc:
            raise TetrQueryError(
                "invalid_response", "TETR.IO 返回数据无法解析"
            ) from exc

        if not isinstance(json_data, dict):
            raise TetrQueryError("invalid_response", "TETR.IO 返回数据格式异常")
        if not json_data.get("success"):
            raise _failure_from_payload(json_data, 200)

        raw_data = json_data.get("data")
        if not isinstance(raw_data, dict):
            raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少 Quick Play 记录")

        return parse_recent_quickplay_entries(
            raw_data.get("entries"),
            clean_name,
            default_gamemode=gamemode,
        )
    except TetrQueryError:
        raise
    except httpx.TimeoutException as exc:
        raise TetrQueryError("timeout", "TETR.IO 查询超时，请稍后重试") from exc
    except httpx.RequestError as exc:
        raise TetrQueryError("network_error", f"网络连接失败：{exc}") from exc
    except Exception as exc:
        logger.exception(f"[Tetrio] quickplay {gamemode} fetch failed: {exc}")
        raise TetrQueryError(
            "unknown_error", f"查询异常：{type(exc).__name__}: {exc}"
        ) from exc


async def fetch_recent_quickplay_records(
    username: str,
    limit: int = 1,
) -> list[RecentQuickPlayRecord]:
    clean_name = username.strip().lower()
    if not clean_name:
        raise TetrQueryError("invalid_request", "用户名不能为空")
    if limit < 1 or limit > MAX_RECENT_QUICKPLAY_RECORDS:
        raise TetrQueryError(
            "invalid_request",
            f"局数范围为 1–{MAX_RECENT_QUICKPLAY_RECORDS}",
        )

    encoded_name = quote(clean_name, safe="")
    modes = ("zenith", "zenithex")

    async with _borrow_http_client() as client:
        results = await asyncio.gather(
            *(
                _fetch_quickplay_stream(client, encoded_name, clean_name, mode, limit)
                for mode in modes
            ),
            return_exceptions=True,
        )

    collected: list[RecentQuickPlayRecord] = []
    errors: list[TetrQueryError] = []
    for mode, outcome in zip(modes, results):
        if isinstance(outcome, TetrQueryError):
            errors.append(outcome)
            logger.warning(
                f"[Tetrio] quickplay {mode} query {clean_name} (limit={limit}) "
                f"failed ({outcome.kind}): {outcome.reason}"
            )
        elif isinstance(outcome, BaseException):
            err = TetrQueryError(
                "unknown_error", f"查询异常：{type(outcome).__name__}: {outcome}"
            )
            errors.append(err)
            logger.warning(
                f"[Tetrio] quickplay {mode} query {clean_name} (limit={limit}) raised {outcome!r}"
            )
        else:
            collected.extend(outcome)

    if len(errors) == len(modes):
        for err in errors:
            if err.kind == "user_not_found":
                raise err
        raise errors[0]

    if errors and not collected:
        for err in errors:
            if err.kind == "user_not_found":
                raise err

    return merge_recent_quickplay_records(collected, limit=limit)


async def handle_tetq_query(
    bot: Bot,
    event: MessageEvent,
    matcher: Any,
    args: Message | str = "",
) -> None:
    try:
        query = parse_tetq_args(args, default_count=1, command_name="tetq")
    except TetrQueryError as exc:
        await matcher.finish(format_query_failure(exc))
        return

    uid = str(event.get_user_id())
    username, err = _resolve_target_username(query.username, query.qq_id, uid)
    if err or not username:
        await matcher.finish(err or MISSING_BINDING_NOTE)
        return

    try:
        records = await fetch_recent_quickplay_records(username, limit=query.count)
    except TetrQueryError as exc:
        logger.warning(
            f"[Tetrio] quickplay recent query {username} (limit={query.count}) "
            f"failed ({exc.kind}): {exc.reason}"
        )
        await matcher.finish(format_query_failure(exc))
        return

    if not records:
        await matcher.finish(f"玩家 {username} 暂无 Quick Play 记录。")
        return

    if len(records) < query.count:
        await matcher.finish(
            f"玩家 {username} 仅有 {len(records)} 场 Quick Play 记录，无法查看第 {query.count} 场。"
        )
        return

    target_record = records[query.count - 1]
    if query.count == 1:
        await matcher.finish(format_single_quickplay_record(target_record))
    else:
        await matcher.finish(
            format_single_quickplay_record(target_record, index=query.count)
        )
    return


async def handle_tetqs_query(
    bot: Bot,
    event: MessageEvent,
    matcher: Any,
    args: Message | str = "",
) -> None:
    try:
        query = parse_tetq_args(
            args,
            default_count=DEFAULT_MULTI_QUICKPLAY_RECORDS,
            command_name="tetqs",
        )
    except TetrQueryError as exc:
        await matcher.finish(format_query_failure(exc))
        return

    uid = str(event.get_user_id())
    username, err = _resolve_target_username(query.username, query.qq_id, uid)
    if err or not username:
        await matcher.finish(err or MISSING_BINDING_NOTE)
        return

    try:
        records = await fetch_recent_quickplay_records(username, limit=query.count)
    except TetrQueryError as exc:
        logger.warning(
            f"[Tetrio] quickplay recent list query {username} (limit={query.count}) "
            f"failed ({exc.kind}): {exc.reason}"
        )
        await matcher.finish(format_query_failure(exc))
        return

    if not records:
        await matcher.finish(f"玩家 {username} 暂无 Quick Play 记录。")
        return

    if query.count == 1:
        await matcher.finish(format_single_quickplay_record(records[0]))
        return

    nodes = build_multi_quickplay_forward_nodes(
        records,
        requested_count=query.count,
        bot_self_id=str(bot.self_id),
    )
    if await _send_forward_nodes(bot, event, nodes):
        await matcher.finish()
        return

    await matcher.finish(format_multi_quickplay_fallback_text(records, query.count))
    return


async def fetch_rd_decay_status(username: str) -> LeagueRdStatus:
    clean_name = username.strip().lower()
    if not clean_name:
        raise TetrQueryError("invalid_request", "用户名不能为空")

    encoded_name = quote(clean_name, safe="")
    summary_url = f"https://ch.tetr.io/api/users/{encoded_name}/summaries"
    recent_url = f"https://ch.tetr.io/api/users/{encoded_name}/records/league/recent?limit=1"

    try:
        async with _borrow_http_client() as client:
            resp = await client.get(summary_url)
            if resp.status_code != 200:
                raise _failure_from_response(resp)
            try:
                summary_json = resp.json()
            except Exception as exc:
                raise TetrQueryError(
                    "invalid_response", "TETR.IO 返回数据无法解析"
                ) from exc

            if not isinstance(summary_json, dict):
                raise TetrQueryError("invalid_response", "TETR.IO 返回数据格式异常")
            if not summary_json.get("success"):
                raise _failure_from_payload(summary_json, 200)

            raw_summary = summary_json.get("data")
            if not isinstance(raw_summary, dict):
                raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少玩家信息")

            league_raw = raw_summary.get("league")
            gamesplayed = (
                _coerce_int(league_raw.get("gamesplayed", 0))
                if isinstance(league_raw, dict)
                else 0
            )

            last_match_ts: str | None = None
            recent_username: str | None = None
            if gamesplayed > 0:
                try:
                    recent_resp = await client.get(recent_url)
                except Exception as exc:
                    logger.warning(f"[Tetrio] tetrd recent match fetch failed: {exc}")
                else:
                    if recent_resp.status_code == 200:
                        try:
                            recent_json = recent_resp.json()
                        except Exception as exc:
                            logger.warning(
                                f"[Tetrio] tetrd recent match parse failed: {exc}"
                            )
                        else:
                            if (
                                isinstance(recent_json, dict)
                                and recent_json.get("success")
                                and isinstance(recent_json.get("data"), dict)
                            ):
                                entries = recent_json["data"].get("entries")
                                if isinstance(entries, list) and entries:
                                    try:
                                        parsed_matches = parse_recent_league_entries(
                                            entries[:1], clean_name
                                        )
                                    except TetrQueryError as exc:
                                        logger.warning(
                                            f"[Tetrio] tetrd recent match decode failed: {exc.reason}"
                                        )
                                    else:
                                        if parsed_matches:
                                            last_match_ts = parsed_matches[0].timestamp
                                            recent_username = parsed_matches[0].self_player.username
                    else:
                        logger.warning(
                            f"[Tetrio] tetrd recent match returned HTTP {recent_resp.status_code}"
                        )

        return parse_rd_status_from_summary(
            raw_summary,
            fallback_username=clean_name,
            last_match_ts=last_match_ts,
            recent_username=recent_username,
        )
    except TetrQueryError:
        raise
    except httpx.TimeoutException as exc:
        raise TetrQueryError("timeout", "TETR.IO 查询超时，请稍后重试") from exc
    except httpx.RequestError as exc:
        raise TetrQueryError("network_error", f"网络连接失败：{exc}") from exc
    except Exception as exc:
        logger.exception(f"[Tetrio] rd decay fetch failed: {exc}")
        raise TetrQueryError(
            "unknown_error", f"查询异常：{type(exc).__name__}: {exc}"
        ) from exc


_LEAGUE_RANKS_CACHE_TTL_SECONDS = 600.0
_LEAGUE_RANKS_CACHE: tuple[float, LeagueRanksSnapshot] | None = None


async def fetch_league_ranks(*, use_cache: bool = True) -> LeagueRanksSnapshot:
    global _LEAGUE_RANKS_CACHE
    now_mono = time.monotonic()
    if use_cache and _LEAGUE_RANKS_CACHE is not None:
        cached_at, cached_snapshot = _LEAGUE_RANKS_CACHE
        if now_mono - cached_at < _LEAGUE_RANKS_CACHE_TTL_SECONDS:
            return cached_snapshot

    url = "https://ch.tetr.io/api/labs/league_ranks"
    try:
        async with _borrow_http_client() as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                raise _failure_from_response(resp)
            try:
                json_data = resp.json()
            except Exception as exc:
                raise TetrQueryError(
                    "invalid_response", "TETR.IO 返回数据无法解析"
                ) from exc

        if not isinstance(json_data, dict):
            raise TetrQueryError("invalid_response", "TETR.IO 返回数据格式异常")
        if not json_data.get("success"):
            raise _failure_from_payload(json_data, 200)

        snapshot = parse_league_ranks(json_data.get("data"))
        _LEAGUE_RANKS_CACHE = (now_mono, snapshot)
        return snapshot
    except TetrQueryError:
        raise
    except httpx.TimeoutException as exc:
        raise TetrQueryError("timeout", "TETR.IO 查询超时，请稍后重试") from exc
    except httpx.RequestError as exc:
        raise TetrQueryError("network_error", f"网络连接失败：{exc}") from exc
    except Exception as exc:
        logger.exception(f"[Tetrio] league_ranks fetch failed: {exc}")
        raise TetrQueryError(
            "unknown_error", f"查询异常：{type(exc).__name__}: {exc}"
        ) from exc


async def fetch_player_rank_progress(
    username: str,
) -> tuple[PlayerRankProgress, LeagueRanksSnapshot]:
    clean_name = username.strip().lower()
    if not clean_name:
        raise TetrQueryError("invalid_request", "用户名不能为空")

    encoded_name = quote(clean_name, safe="")
    summary_url = f"https://ch.tetr.io/api/users/{encoded_name}/summaries"

    async def _fetch_summary(client: Any) -> dict[str, Any]:
        try:
            resp = await client.get(summary_url)
            if resp.status_code != 200:
                raise _failure_from_response(resp)
            try:
                summary_json = resp.json()
            except Exception as exc:
                raise TetrQueryError(
                    "invalid_response", "TETR.IO 返回数据无法解析"
                ) from exc
            if not isinstance(summary_json, dict):
                raise TetrQueryError("invalid_response", "TETR.IO 返回数据格式异常")
            if not summary_json.get("success"):
                raise _failure_from_payload(summary_json, 200)
            raw_summary = summary_json.get("data")
            if not isinstance(raw_summary, dict):
                raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少玩家信息")
            return raw_summary
        except TetrQueryError:
            raise
        except httpx.TimeoutException as exc:
            raise TetrQueryError("timeout", "TETR.IO 查询超时，请稍后重试") from exc
        except httpx.RequestError as exc:
            raise TetrQueryError("network_error", f"网络连接失败：{exc}") from exc
        except Exception as exc:
            logger.exception(f"[Tetrio] tetp summary fetch failed: {exc}")
            raise TetrQueryError(
                "unknown_error", f"查询异常：{type(exc).__name__}: {exc}"
            ) from exc

    async with _borrow_http_client() as shared_client:
        token = _BATCH_CLIENT.set(shared_client)
        try:
            raw_summary, snapshot = await asyncio.gather(
                _fetch_summary(shared_client),
                fetch_league_ranks(),
            )
        finally:
            _BATCH_CLIENT.reset(token)

    progress = parse_player_rank_progress(raw_summary, fallback_username=clean_name)
    return progress, snapshot


async def handle_tetp_query(
    event: MessageEvent,
    matcher: Any,
    args: Message | str = "",
) -> None:
    uid = str(event.get_user_id())
    try:
        arg_name, target_qq = _parse_simple_target_args(args)
    except TetrQueryError as exc:
        await matcher.finish(format_query_failure(exc))
        return

    # Valid TETR.IO usernames are >= 3 chars, so 1-2 char rank keys never collide.
    direct_rank = normalize_rank_name(arg_name) if (arg_name and not target_qq) else None
    if direct_rank is not None:
        try:
            snapshot = await fetch_league_ranks()
            await matcher.finish(format_rank_window_only(snapshot, direct_rank))
        except TetrQueryError as exc:
            logger.warning(
                f"[Tetrio] tetp rank query {direct_rank} failed ({exc.kind}): {exc.reason}"
            )
            await matcher.finish(format_query_failure(exc))
        return

    username, err = _resolve_target_username(arg_name, target_qq, uid)
    if err or not username:
        await matcher.finish(err or MISSING_BINDING_NOTE)
        return

    try:
        progress, snapshot = await fetch_player_rank_progress(username)
    except TetrQueryError as exc:
        logger.warning(
            f"[Tetrio] tetp query {username} failed ({exc.kind}): {exc.reason}"
        )
        await matcher.finish(format_query_failure(exc))
        return

    await matcher.finish(format_player_rank_progress(progress, snapshot))
    return


async def handle_tetrd_query(
    event: MessageEvent,
    matcher: Any,
    args: Message | str = "",
) -> None:
    uid = str(event.get_user_id())
    try:
        arg_name, target_qq = _parse_simple_target_args(args)
    except TetrQueryError as exc:
        await matcher.finish(format_query_failure(exc))
        return

    username, err = _resolve_target_username(arg_name, target_qq, uid)
    if err or not username:
        await matcher.finish(err or MISSING_BINDING_NOTE)
        return

    try:
        status = await fetch_rd_decay_status(username)
    except TetrQueryError as exc:
        logger.warning(
            f"[Tetrio] tetrd query {username} failed ({exc.kind}): {exc.reason}"
        )
        await matcher.finish(format_query_failure(exc))
        return

    await matcher.finish(format_rd_decay_status(status))
    return


async def _fetch_recent_rank_changes(
    client: Any,
    encoded_name: str,
    clean_name: str,
    *,
    days: int = 10,
    now: datetime | None = None,
) -> tuple[RankChangeEvent, ...]:
    ref_now = now if now is not None else datetime.now(_RD_DISPLAY_TZ)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=_RD_DISPLAY_TZ)
    else:
        ref_now = ref_now.astimezone(_RD_DISPLAY_TZ)
    cutoff = ref_now - timedelta(days=days)

    events: list[RankChangeEvent] = []
    seen_ids: set[str] = set()
    after_cursor: str | None = None

    try:
        for _page in range(_RD_HISTORY_MAX_PAGES):
            recent_url = (
                f"https://ch.tetr.io/api/users/{encoded_name}/records/league/recent"
                f"?limit={_RD_HISTORY_PAGE_LIMIT}"
            )
            if after_cursor:
                recent_url += f"&after={quote(after_cursor, safe=':')}"

            recent_resp = await client.get(recent_url)
            if recent_resp.status_code != 200:
                logger.warning(
                    f"[Tetrio] teth rank changes recent fetch returned HTTP {recent_resp.status_code}"
                )
                break
            try:
                recent_json = recent_resp.json()
            except Exception as exc:
                logger.warning(f"[Tetrio] teth rank changes parse failed: {exc}")
                break

            if (
                not isinstance(recent_json, dict)
                or not recent_json.get("success")
                or not isinstance(recent_json.get("data"), dict)
            ):
                break

            entries = recent_json["data"].get("entries")
            if not isinstance(entries, list) or not entries:
                break

            parsed = parse_recent_league_entries(entries, clean_name)
            oldest_dt: datetime | None = None
            for match in parsed:
                if match.record_id and match.record_id in seen_ids:
                    continue
                if match.record_id:
                    seen_ids.add(match.record_id)
                match_dt = _parse_iso_ts_for_rd(match.timestamp)
                if match_dt is None:
                    continue
                if oldest_dt is None or match_dt < oldest_dt:
                    oldest_dt = match_dt
                event = build_rank_change_event(
                    timestamp=match_dt,
                    rank_before=match.self_player.rank_before,
                    rank_after=match.self_player.rank_after,
                    tr_after=match.self_player.tr_after,
                    rd_after=match.self_player.rd_after,
                )
                if event is not None:
                    events.append(event)

            if len(entries) < _RD_HISTORY_PAGE_LIMIT:
                break
            if oldest_dt is not None and oldest_dt < cutoff:
                break
            after_cursor = _extract_prisecter_cursor(entries[-1])
            if not after_cursor:
                break
    except Exception as exc:
        logger.warning(f"[Tetrio] teth rank changes fetch degraded for {clean_name}: {exc}")
        return ()

    events.sort(key=lambda item: item.timestamp)
    return tuple(events)


async def fetch_league_flow(username: str) -> LeagueFlowData:
    clean_name = username.strip().lower()
    if not clean_name:
        raise TetrQueryError("invalid_request", "用户名不能为空")

    encoded_name = quote(clean_name, safe="")
    url = f"https://ch.tetr.io/api/labs/leagueflow/{encoded_name}"

    try:
        async with _borrow_http_client() as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                raise _failure_from_response(resp)
            try:
                json_data = resp.json()
            except Exception as exc:
                raise TetrQueryError(
                    "invalid_response", "TETR.IO 返回数据无法解析"
                ) from exc

            if not isinstance(json_data, dict):
                raise TetrQueryError("invalid_response", "TETR.IO 返回数据格式异常")
            if not json_data.get("success"):
                raise _failure_from_payload(json_data, 200)

            flow = parse_league_flow(json_data.get("data"), clean_name)
            if not flow.points:
                return flow

            rank_changes = await _fetch_recent_rank_changes(client, encoded_name, clean_name)
            if not rank_changes:
                return flow
            return LeagueFlowData(
                username=flow.username,
                points=flow.points,
                rank_changes=rank_changes,
            )
    except TetrQueryError:
        raise
    except httpx.TimeoutException as exc:
        raise TetrQueryError("timeout", "TETR.IO 查询超时，请稍后重试") from exc
    except httpx.RequestError as exc:
        raise TetrQueryError("network_error", f"网络连接失败：{exc}") from exc
    except Exception as exc:
        logger.exception(f"[Tetrio] league flow fetch failed: {exc}")
        raise TetrQueryError(
            "unknown_error", f"查询异常：{type(exc).__name__}: {exc}"
        ) from exc


def _resolve_teth_target(target: TethTarget, sender_uid: str) -> tuple[str | None, str | None]:
    if target.username:
        return target.username, None
    lookup_uid = target.qq_id or sender_uid
    if user_storage.has_user(lookup_uid):
        return user_storage.get_single_user(lookup_uid), None
    if lookup_uid == sender_uid:
        return None, MISSING_BINDING_NOTE
    return None, "❌ 目标用户尚未绑定 TETR.IO 账号。"


async def _fetch_league_flows(usernames: list[str]) -> list[LeagueFlowData]:
    if len(usernames) == 1:
        return [await fetch_league_flow(usernames[0])]

    async def _fetch_labeled(name: str) -> LeagueFlowData:
        try:
            return await fetch_league_flow(name)
        except TetrQueryError as exc:
            raise TetrQueryError(exc.kind, f"{name}: {exc.reason}") from exc

    async with _borrow_http_client() as shared_client:
        token = _BATCH_CLIENT.set(shared_client)
        try:
            return list(await asyncio.gather(*(_fetch_labeled(name) for name in usernames)))
        finally:
            _BATCH_CLIENT.reset(token)


_RD_HISTORY_DAYS = 15
_RD_HISTORY_PAGE_LIMIT = 100
_RD_HISTORY_MAX_PAGES = 3
_RD_DISPLAY_TZ = ZoneInfo("Asia/Shanghai")


def _parse_iso_ts_for_rd(raw_ts: str | None) -> datetime | None:
    if not raw_ts:
        return None
    try:
        normalized = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_RD_DISPLAY_TZ)
    return dt.astimezone(_RD_DISPLAY_TZ)


def _extract_prisecter_cursor(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    p = entry.get("p")
    if not isinstance(p, dict):
        return None
    pri = p.get("pri")
    sec = p.get("sec")
    ter = p.get("ter")
    if pri is None or sec is None or ter is None:
        return None
    return f"{pri}:{sec}:{ter}"


async def fetch_rd_history(
    username: str,
    *,
    days: int = _RD_HISTORY_DAYS,
    now: datetime | None = None,
) -> RdHistoryData:
    clean_name = username.strip().lower()
    if not clean_name:
        raise TetrQueryError("invalid_request", "用户名不能为空")

    encoded_name = quote(clean_name, safe="")
    summary_url = f"https://ch.tetr.io/api/users/{encoded_name}/summaries"
    ref_now = now if now is not None else datetime.now(_RD_DISPLAY_TZ)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=_RD_DISPLAY_TZ)
    else:
        ref_now = ref_now.astimezone(_RD_DISPLAY_TZ)
    cutoff = ref_now - timedelta(days=days)

    try:
        async with _borrow_http_client() as client:
            resp = await client.get(summary_url)
            if resp.status_code != 200:
                raise _failure_from_response(resp)
            try:
                summary_json = resp.json()
            except Exception as exc:
                raise TetrQueryError(
                    "invalid_response", "TETR.IO 返回数据无法解析"
                ) from exc

            if not isinstance(summary_json, dict):
                raise TetrQueryError("invalid_response", "TETR.IO 返回数据格式异常")
            if not summary_json.get("success"):
                raise _failure_from_payload(summary_json, 200)

            raw_summary = summary_json.get("data")
            if not isinstance(raw_summary, dict):
                raise TetrQueryError("invalid_response", "TETR.IO 返回数据缺少玩家信息")

            rd_status = parse_rd_status_from_summary(
                raw_summary, fallback_username=clean_name
            )
            samples: list[RdMatchSample] = []
            seen_ids: set[str] = set()

            if rd_status.gamesplayed > 0:
                after_cursor: str | None = None
                for _page in range(_RD_HISTORY_MAX_PAGES):
                    recent_url = (
                        f"https://ch.tetr.io/api/users/{encoded_name}/records/league/recent"
                        f"?limit={_RD_HISTORY_PAGE_LIMIT}"
                    )
                    if after_cursor:
                        recent_url += f"&after={quote(after_cursor, safe=':')}"

                    recent_resp = await client.get(recent_url)
                    if recent_resp.status_code != 200:
                        logger.warning(
                            f"[Tetrio] teth rd recent fetch returned HTTP {recent_resp.status_code}"
                        )
                        break
                    try:
                        recent_json = recent_resp.json()
                    except Exception as exc:
                        logger.warning(f"[Tetrio] teth rd recent parse failed: {exc}")
                        break

                    if (
                        not isinstance(recent_json, dict)
                        or not recent_json.get("success")
                        or not isinstance(recent_json.get("data"), dict)
                    ):
                        break

                    entries = recent_json["data"].get("entries")
                    if not isinstance(entries, list) or not entries:
                        break

                    parsed = parse_recent_league_entries(entries, clean_name)
                    oldest_dt: datetime | None = None
                    for match in parsed:
                        if match.record_id and match.record_id in seen_ids:
                            continue
                        if match.record_id:
                            seen_ids.add(match.record_id)
                        match_dt = _parse_iso_ts_for_rd(match.timestamp)
                        if match_dt is None:
                            continue
                        if oldest_dt is None or match_dt < oldest_dt:
                            oldest_dt = match_dt
                        samples.append(
                            RdMatchSample(
                                timestamp=match_dt,
                                rd_before=match.self_player.rd_before,
                                rd_after=match.self_player.rd_after,
                                rank_before=match.self_player.rank_before,
                                rank_after=match.self_player.rank_after,
                            )
                        )

                    if len(entries) < _RD_HISTORY_PAGE_LIMIT:
                        break
                    if oldest_dt is not None and oldest_dt < cutoff:
                        break
                    after_cursor = _extract_prisecter_cursor(entries[-1])
                    if not after_cursor:
                        break

            samples.sort(key=lambda item: item.timestamp)
            return RdHistoryData(
                username=rd_status.username,
                current_rd=rd_status.rd,
                decaying=rd_status.decaying,
                gamesplayed=rd_status.gamesplayed,
                matches=tuple(samples),
            )
    except TetrQueryError:
        raise
    except httpx.TimeoutException as exc:
        raise TetrQueryError("timeout", "TETR.IO 查询超时，请稍后重试") from exc
    except httpx.RequestError as exc:
        raise TetrQueryError("network_error", f"网络连接失败：{exc}") from exc
    except Exception as exc:
        logger.exception(f"[Tetrio] rd history fetch failed: {exc}")
        raise TetrQueryError(
            "unknown_error", f"查询异常：{type(exc).__name__}: {exc}"
        ) from exc


async def _fetch_rd_histories(usernames: list[str]) -> list[RdHistoryData]:
    if len(usernames) == 1:
        return [await fetch_rd_history(usernames[0])]

    async def _fetch_labeled(name: str) -> RdHistoryData:
        try:
            return await fetch_rd_history(name)
        except TetrQueryError as exc:
            raise TetrQueryError(exc.kind, f"{name}: {exc.reason}") from exc

    async with _borrow_http_client() as shared_client:
        token = _BATCH_CLIENT.set(shared_client)
        try:
            return list(await asyncio.gather(*(_fetch_labeled(name) for name in usernames)))
        finally:
            _BATCH_CLIENT.reset(token)


async def handle_teth_query(
    event: MessageEvent,
    matcher: Any,
    args: Message | str = "",
) -> None:
    try:
        query = parse_teth_args(args)
    except TetrQueryError as exc:
        await matcher.finish(format_query_failure(exc))
        return

    uid = str(event.get_user_id())
    primary_name, primary_err = _resolve_teth_target(query.primary, uid)
    if primary_err or not primary_name:
        await matcher.finish(primary_err or MISSING_BINDING_NOTE)
        return

    usernames = [primary_name]
    if query.opponent is not None:
        opponent_name, opponent_err = _resolve_teth_target(query.opponent, uid)
        if opponent_err or not opponent_name:
            await matcher.finish(opponent_err or "❌ 目标用户尚未绑定 TETR.IO 账号。")
            return
        if opponent_name != primary_name:
            usernames.append(opponent_name)

    if query.metric == "rd":
        try:
            histories = await _fetch_rd_histories(usernames)
        except TetrQueryError as exc:
            logger.warning(
                f"[Tetrio] teth rd query {','.join(usernames)} failed ({exc.kind}): {exc.reason}"
            )
            await matcher.finish(format_query_failure(exc))
            return

        if not any(h.current_rd is not None or h.matches for h in histories):
            if len(histories) == 1:
                await matcher.finish(f"玩家 {histories[0].username} 本赛季暂无排位 RD 记录。")
            else:
                await matcher.finish(
                    f"玩家 {histories[0].username} 与 {histories[1].username} 本赛季均暂无排位 RD 记录。"
                )
            return

        try:
            chart_bytes = await asyncio.to_thread(render_league_rd_chart, histories)
        except Exception as exc:
            logger.exception(
                f"[Tetrio] teth rd chart render failed for {','.join(usernames)}: {exc}"
            )
            await matcher.finish(f"❌ 生成 RD 历史曲线失败：{type(exc).__name__}: {exc}")
            return

        await matcher.finish(MessageSegment.image(chart_bytes))
        return

    try:
        flows = await _fetch_league_flows(usernames)
    except TetrQueryError as exc:
        logger.warning(
            f"[Tetrio] teth query {','.join(usernames)} failed ({exc.kind}): {exc.reason}"
        )
        await matcher.finish(format_query_failure(exc))
        return

    if not any(flow.points for flow in flows):
        if len(flows) == 1:
            await matcher.finish(f"玩家 {flows[0].username} 本赛季暂无已定级排位赛记录。")
        else:
            await matcher.finish(
                f"玩家 {flows[0].username} 与 {flows[1].username} 本赛季均暂无已定级排位赛记录。"
            )
        return

    try:
        chart_bytes = await asyncio.to_thread(render_league_tr_chart, flows)
    except Exception as exc:
        logger.exception(
            f"[Tetrio] teth chart render failed for {','.join(usernames)}: {exc}"
        )
        await matcher.finish(f"❌ 生成 TR 历史曲线失败：{type(exc).__name__}: {exc}")
        return

    await matcher.finish(MessageSegment.image(chart_bytes))
    return


async def handle_query(event: MessageEvent, matcher: Any, args: Message | str = "") -> None:
    uid = str(event.get_user_id())
    try:
        arg_name, target_qq = _parse_simple_target_args(args)
    except TetrQueryError as exc:
        await matcher.finish(format_query_failure(exc))
        return

    username, err = _resolve_target_username(arg_name, target_qq, uid)
    if err or not username:
        await matcher.finish(err or MISSING_BINDING_NOTE)
        return

    try:
        data = await fetch_user_data(username)
    except TetrQueryError as exc:
        logger.warning(f"[Tetrio] query {username} failed ({exc.kind}): {exc.reason}")
        await matcher.finish(format_query_failure(exc))
        return
    if not data:
        await matcher.finish("❌ 查询失败：未获取到玩家数据")
        return

    hist_key = f"{uid}_{username}"
    now = time.time()
    prev = history_storage.get_closest_to_24h_ago(hist_key, now=now)
    history_storage.record(hist_key, data.copy(), now=now)

    title = data["username"]

    res = [f"{title}的个人信息—TETR.IO", ""]

    has_league = (
        data["tr"] != -1
        or data["gl_standing"] != -1
        or data["country_rank"] != -1
    )

    if has_league:
        tr_diff = get_diff(data["tr"], prev["tr"] if prev else None)
        res.append(f"{data['tr']:,.2f} TR±{data['v']:.2f}, {data['rank']}段{tr_diff}")
        if data["gl_standing"] != -1:
            gl_diff = get_diff(data["gl_standing"], prev["gl_standing"] if prev else None, is_rank=True)
            res.append(f"#{data['gl_standing']:,}{gl_diff}")
        if data["country_rank"] != -1:
            lc_diff = get_diff(data["country_rank"], prev["country_rank"] if prev else None, is_rank=True)
            res.append(f"{data['country']} #{data['country_rank']:,}{lc_diff}")
    else:
        res.append("暂未进行排位赛")

    res.append(f"{int(data['xp']):,} Exp ( Lv.{xp_to_level(data['xp'])} ) 玩家经验{get_diff(data['xp'], prev['xp'] if prev else None, use_sign=True)}")

    if data["sprint"]:
        res.append(f"{format_sprint(data['sprint'])} 40L成绩")
    else:
        res.append("无40L数据")

    if data["blitz"]:
        res.append(f"{data['blitz']:,.0f} Blitz成绩")
    else:
        res.append("无BLITZ数据")

    if data["zen_score"]:
        res.append(f"{int(data['zen_score']):,} ( Lv.{data['zen_level']} ) Zen分数")
    else:
        res.append("无ZEN数据")

    if data["playtime"] > 0:
        t_diff = get_diff(data["playtime"], prev["playtime"] if prev else None, use_sign=True)
        res.append(f"{format_playtime(data['playtime'])} 游玩时间{t_diff}")

    await matcher.finish("\n".join(res))
    return


@bind_cmd.handle()
async def _handle_bind(event: MessageEvent, args: Message = CommandArg()) -> None:
    user_id = str(event.get_user_id())
    username = args.extract_plain_text().strip()
    if not username:
        await bind_cmd.finish("❌ 格式：ttd tetr bind <username>")
        return

    user_storage.add_user(user_id=user_id, username=username)
    await bind_cmd.finish("✅ 绑定成功！")
    return


@query_matcher.handle()
async def _handle_query(event: MessageEvent, args: Message = CommandArg()) -> None:
    await handle_query(event, query_matcher, args)


@tetl_matcher.handle()
async def _handle_tetl(
    bot: Bot,
    event: MessageEvent,
    args: Message = CommandArg(),
) -> None:
    await handle_tetl_query(bot, event, tetl_matcher, args)


@tetls_matcher.handle()
async def _handle_tetls(
    bot: Bot,
    event: MessageEvent,
    args: Message = CommandArg(),
) -> None:
    await handle_tetls_query(bot, event, tetls_matcher, args)


@tetq_matcher.handle()
async def _handle_tetq(
    bot: Bot,
    event: MessageEvent,
    args: Message = CommandArg(),
) -> None:
    await handle_tetq_query(bot, event, tetq_matcher, args)


@tetqs_matcher.handle()
async def _handle_tetqs(
    bot: Bot,
    event: MessageEvent,
    args: Message = CommandArg(),
) -> None:
    await handle_tetqs_query(bot, event, tetqs_matcher, args)


@tetp_matcher.handle()
async def _handle_tetp(event: MessageEvent, args: Message = CommandArg()) -> None:
    await handle_tetp_query(event, tetp_matcher, args)


@tetrd_matcher.handle()
async def _handle_tetrd(event: MessageEvent, args: Message = CommandArg()) -> None:
    await handle_tetrd_query(event, tetrd_matcher, args)


@teth_matcher.handle()
async def _handle_teth(event: MessageEvent, args: Message = CommandArg()) -> None:
    await handle_teth_query(event, teth_matcher, args)


# ── scheduled background fetch ───────────────────────────────────────────

_FETCH_JOB_ID = "tetr_chercher_fetch"
_FETCH_INTERVAL_SECONDS = 3600  # hourly
_RETRY_BACKOFFS = (2, 4, 8)     # seconds; 3 retries
_DELAY_BETWEEN_USERS = 1.0      # TETR.IO politeness


_NON_RETRYABLE_KINDS = frozenset({"user_not_found", "invalid_request"})


async def _fetch_one_with_retry(username: str) -> Optional[dict[str, Any]]:
    for attempt, delay in enumerate([0, *_RETRY_BACKOFFS]):
        if delay:
            await asyncio.sleep(delay)
        try:
            data = await fetch_user_data(username)
            if data:
                return data
            if attempt < len(_RETRY_BACKOFFS):
                logger.warning(
                    f"[tetr_chercher] fetch {username} returned None, "
                    f"retry {attempt+1}/{len(_RETRY_BACKOFFS)} in {_RETRY_BACKOFFS[attempt]}s"
                )
        except TetrQueryError as e:
            if e.kind in _NON_RETRYABLE_KINDS:
                logger.debug(
                    f"[tetr_chercher] fetch {username} skipped ({e.kind}): {e.reason}"
                )
                return None
            if attempt < len(_RETRY_BACKOFFS):
                logger.warning(
                    f"[tetr_chercher] fetch {username} failed ({e.kind}): {e.reason}, "
                    f"retry {attempt+1}/{len(_RETRY_BACKOFFS)} in {_RETRY_BACKOFFS[attempt]}s"
                )
            else:
                logger.warning(
                    f"[tetr_chercher] fetch {username} failed ({e.kind}): {e.reason}"
                )
        except Exception as e:
            if attempt < len(_RETRY_BACKOFFS):
                logger.warning(
                    f"[tetr_chercher] fetch {username} raised {e!r}, "
                    f"retry in {_RETRY_BACKOFFS[attempt]}s"
                )
    return None


async def _scheduled_fetch_all() -> None:
    bindings = user_storage.get_all_users()
    if not bindings:
        return
    logger.info(f"[tetr_chercher] scheduled fetch starting for {len(bindings)} users")
    now = time.time()
    successes = 0
    dirty = False
    async with httpx.AsyncClient(
        proxy=PROXY,
        headers=_USER_AGENT_HEADERS,
        timeout=15.0,
        verify=_SSL_CONTEXT,
    ) as shared_client:
        token = _BATCH_CLIENT.set(shared_client)
        try:
            for qq_uid, tetr_name in bindings.items():
                hist_key = f"{qq_uid}_{tetr_name}"
                data = await _fetch_one_with_retry(tetr_name)
                if data:
                    if history_storage.record(hist_key, data, now=now, save=False):
                        dirty = True
                    successes += 1
                await asyncio.sleep(_DELAY_BETWEEN_USERS)
        finally:
            _BATCH_CLIENT.reset(token)
    if dirty:
        await asyncio.to_thread(history_storage.flush)
    logger.info(f"[tetr_chercher] scheduled fetch done: {successes}/{len(bindings)} succeeded")


@get_driver().on_startup
async def _setup_fetch_scheduler() -> None:
    if scheduler.get_job(_FETCH_JOB_ID):
        return
    scheduler.add_job(
        _scheduled_fetch_all,
        "interval",
        seconds=_FETCH_INTERVAL_SECONDS,
        id=_FETCH_JOB_ID,
        coalesce=True,
        misfire_grace_time=600,
        max_instances=1,
    )
