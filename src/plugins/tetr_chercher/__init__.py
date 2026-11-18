from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import ssl
import time
from itertools import product
from pathlib import Path
from typing import Any, Optional

import httpx
import nonebot_plugin_localstore as store
from nonebot import CommandGroup, get_driver, get_plugin_config, on_command, require
from nonebot.adapters.onebot.v11 import Message, MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg
from nonebot.plugin import PluginMetadata
from nonebot.rule import to_me

from .config import Config
from .history_storage import HistoryStorage
from .query_errors import PLAYER_NOT_FOUND_NOTE, TetrQueryError, format_query_failure
from .user_storage import UserStorage

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler  # noqa: E402

__plugin_meta__ = PluginMetadata(
    name="tetr_chercher",
    description="Query TETR.IO player stats.",
    usage="ttd tetr bind <username> / tetr / ttd tetr",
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


async def handle_query(event: MessageEvent, matcher: Any, args: str = "") -> None:
    uid = str(event.get_user_id())
    arg_name = args.strip().lower()

    if arg_name:
        username = arg_name
    elif user_storage.has_user(uid):
        username = user_storage.get_single_user(uid)
    else:
        await matcher.finish("❌ 请先绑定账号：ttd tetr bind <id>.")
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
    await handle_query(event, query_matcher, args.extract_plain_text())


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
