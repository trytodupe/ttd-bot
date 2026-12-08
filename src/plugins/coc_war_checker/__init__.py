from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

from nonebot import (
    CommandGroup,
    get_bots,
    get_driver,
    get_plugin_config,
    logger,
    on_fullmatch,
    require,
)
from nonebot.adapters.onebot.v11 import Bot, Event, GroupMessageEvent, Message
from nonebot.matcher import Matcher
from nonebot.params import CommandArg
from nonebot.permission import SUPERUSER
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule, is_type, to_me

from .client import CocApiClient, CocApiError, CocAuthError, CocMaintenanceError
from .config import Config, UserReminderConfig
from .formatter import (
    decide_poll_notification,
    format_bindings_list,
    format_user_reminder_message,
    format_war_message,
)
from .models import normalize_tag
from .scheduler_logic import TZ_UTC8, compute_next_poll_time
from .storage import (
    BindingConflictError,
    BindingNotFoundError,
    BindingPermissionError,
    BindingStore,
    PollStateStore,
)

require("nonebot_plugin_apscheduler")
require("nonebot_plugin_localstore")

import nonebot_plugin_localstore as store
from nonebot_plugin_apscheduler import scheduler

__plugin_meta__ = PluginMetadata(
    name="coc-war-checker",
    description="Read-only Clash of Clans Clan War / CWL status checker and attack reminder.",
    usage=(
        "ttd coc / ttd coc war / cocl\n"
        "吐刀乐\n"
        "ttd coc bind <#TAG> [@QQ]\n"
        "ttd coc unbind <#TAG>\n"
        "ttd coc binds"
    ),
    config=Config,
)

plugin_config = get_plugin_config(Config)
driver = get_driver()

_JOB_ID = "coc_war_checker_poll"
_POLL_LOCK = asyncio.Lock()
_STORAGE_LOCK = asyncio.Lock()

def _resolve_data_dir() -> Path:
    try:
        return store.get_plugin_data_dir()
    except RuntimeError:
        return Path("data/coc_war_checker")


_DATA_DIR: Path = _resolve_data_dir()
binding_store = BindingStore(_DATA_DIR / "bindings.json")
poll_state_store = PollStateStore(_DATA_DIR / "poll_state.json")

api_client = CocApiClient(
    clan_tag=plugin_config.coc_war_clan_tag,
    api_token=plugin_config.coc_war_api_token,
    base_url=plugin_config.coc_war_api_base_url,
    proxy=plugin_config.coc_war_proxy,
    timeout_seconds=plugin_config.coc_war_timeout_seconds,
    min_cache_seconds=plugin_config.coc_war_min_cache_seconds,
    max_cache_seconds=plugin_config.coc_war_max_cache_seconds,
)


def _is_target_group(event: Event) -> bool:
    return (
        isinstance(event, GroupMessageEvent)
        and event.group_id == plugin_config.coc_war_group_id
    )


_GROUP_RULE = Rule(_is_target_group)
_ANY_GROUP_RULE = is_type(GroupMessageEvent)

coc_public_group = CommandGroup("coc", rule=_ANY_GROUP_RULE & to_me(), priority=10, block=True)
coc_status_cmd = coc_public_group.command(tuple())
coc_war_cmd = coc_public_group.command("war")

coc_group = CommandGroup("coc", rule=_GROUP_RULE & to_me(), priority=10, block=True)
coc_bind_cmd = coc_group.command("bind")
coc_unbind_cmd = coc_group.command("unbind")
coc_binds_cmd = coc_group.command("binds")
coc_list_cmd = coc_group.command("list")

cocl_cmd = on_fullmatch("cocl", ignorecase=True, rule=_ANY_GROUP_RULE, priority=10, block=True)
tudaole_cmd = on_fullmatch("吐刀乐", rule=_GROUP_RULE, priority=10, block=True)


def _format_api_error(exc: CocApiError) -> str:
    if isinstance(exc, CocMaintenanceError):
        return "Clash of Clans 官方接口当前处于维护中（503），请稍后再试。"
    if isinstance(exc, CocAuthError):
        return f"Clash of Clans API 认证失败：{exc}"
    return f"查询 Clash of Clans 接口失败：{exc}"


def _parse_bind_args(args: Message) -> tuple[str | None, int | None]:
    at_qq: int | None = None
    text_tokens: list[str] = []

    for seg in args:
        if seg.type == "at":
            qq_raw = str(seg.data.get("qq") or "").strip()
            if qq_raw.isdigit():
                at_qq = int(qq_raw)
        elif seg.type == "text":
            text_tokens.extend(str(seg.data.get("text") or "").split())

    tag_token: str | None = None
    explicit_qq: int | None = at_qq
    for token in text_tokens:
        if tag_token is None:
            tag_token = token
        elif explicit_qq is None and token.isdigit():
            explicit_qq = int(token)

    return tag_token, explicit_qq


async def _handle_war_query(
    *,
    mention_unattacked: bool,
    header_line: str = "",
) -> Message | str:
    try:
        report = await api_client.fetch_war_report()
    except CocApiError as exc:
        logger.warning("CoC war query failed: {}", exc)
        return _format_api_error(exc)

    async with _STORAGE_LOCK:
        bindings = binding_store.all_bindings()
        poll_state_store.update_schedule_from_report(report)
        if plugin_config.coc_war_poll_enabled:
            _schedule_next_main_poll()

    return format_war_message(
        report,
        bindings,
        mention_unattacked=mention_unattacked,
        header_line=header_line,
    )


async def _react_ack(bot: Bot, message_id: int) -> None:
    emoji_id = plugin_config.coc_war_ack_emoji_id.strip()
    if not emoji_id:
        return
    try:
        await bot.call_api(
            "set_msg_emoji_like",
            message_id=message_id,
            emoji_id=emoji_id,
            set=True,
        )
    except Exception as exc:
        logger.warning("Failed to react to CoC query message {}: {!r}", message_id, exc)


@coc_status_cmd.handle()
@coc_war_cmd.handle()
@cocl_cmd.handle()
async def handle_coc_status(bot: Bot, event: GroupMessageEvent, matcher: Matcher) -> None:
    await _react_ack(bot, event.message_id)
    header_line = ""
    if event.group_id != plugin_config.coc_war_group_id:
        header_line = (
            f"欢迎加入国际服部落{api_client.clan_tag} "
            f"群号{plugin_config.coc_war_group_id}"
        )
    reply = await _handle_war_query(
        mention_unattacked=False,
        header_line=header_line,
    )
    await matcher.finish(reply)


@tudaole_cmd.handle()
async def handle_tudaole(bot: Bot, event: GroupMessageEvent) -> None:
    await _react_ack(bot, event.message_id)
    reply = await _handle_war_query(mention_unattacked=True)
    await tudaole_cmd.finish(reply)


@coc_bind_cmd.handle()
async def handle_coc_bind(
    bot: Bot,
    event: GroupMessageEvent,
    args: Message = CommandArg(),
) -> None:
    raw_tag, explicit_qq = _parse_bind_args(args)
    if not raw_tag:
        await coc_bind_cmd.finish("用法：ttd coc bind <#玩家标签> [@群友]")

    try:
        tag = normalize_tag(raw_tag)
    except ValueError:
        await coc_bind_cmd.finish(f"无效的 CoC 玩家标签：{raw_tag}（示例：#G2PVLC09G）")

    is_su = await SUPERUSER(bot, event)
    target_qq = explicit_qq if explicit_qq is not None else event.user_id
    if target_qq != event.user_id and not is_su:
        await coc_bind_cmd.finish("仅管理员可代绑他人 QQ，请直接发送 ttd coc bind <#玩家标签> 绑定自己。")

    player_name = ""
    verify_note = ""
    if plugin_config.coc_war_api_token.strip():
        try:
            fetched = await api_client.fetch_player_name(tag)
            if fetched is None:
                await coc_bind_cmd.finish(f"未在 CoC 官方接口查到玩家标签 {tag}，请检查拼写。")
            player_name = fetched
        except CocApiError as exc:
            logger.warning("CoC player lookup skipped during bind for {}: {}", tag, exc)
            verify_note = "（接口暂不可用，已先保存标签）"

    async with _STORAGE_LOCK:
        try:
            entry = binding_store.bind(
                tag,
                target_qq,
                player_name=player_name,
                force=is_su,
            )
        except BindingConflictError as exc:
            await coc_bind_cmd.finish(
                f"标签 {exc.tag} 已被 QQ {exc.existing_qq} 绑定，如需改绑请联系管理员。"
            )

    name_part = f"（{entry.player_name}）" if entry.player_name else ""
    await coc_bind_cmd.finish(f"已绑定 {entry.tag}{name_part} -> QQ {entry.qq_id}{verify_note}")


@coc_unbind_cmd.handle()
async def handle_coc_unbind(
    bot: Bot,
    event: GroupMessageEvent,
    args: Message = CommandArg(),
) -> None:
    raw_tag = args.extract_plain_text().strip()
    if not raw_tag:
        await coc_unbind_cmd.finish("用法：ttd coc unbind <#玩家标签>")

    try:
        tag = normalize_tag(raw_tag)
    except ValueError:
        await coc_unbind_cmd.finish(f"无效的 CoC 玩家标签：{raw_tag}")

    is_su = await SUPERUSER(bot, event)
    async with _STORAGE_LOCK:
        try:
            removed = binding_store.unbind(
                tag,
                requester_qq=event.user_id,
                is_superuser=is_su,
            )
        except BindingNotFoundError:
            await coc_unbind_cmd.finish(f"标签 {tag} 尚未绑定。")
        except BindingPermissionError as exc:
            await coc_unbind_cmd.finish(f"标签 {exc.tag} 属于 QQ {exc.owner_qq}，仅本人或管理员可解绑。")

    await coc_unbind_cmd.finish(f"已解绑 {removed.tag}（原 QQ {removed.qq_id}）。")


async def _fetch_group_display_names(bot: Bot, group_id: int) -> dict[int, str]:
    try:
        members = await bot.get_group_member_list(group_id=group_id)
    except Exception as exc:
        logger.warning("Failed to fetch group member list for {}: {!r}", group_id, exc)
        return {}

    result: dict[int, str] = {}
    for member in members:
        raw_uid = member.get("user_id")
        if raw_uid is None:
            continue
        try:
            uid = int(raw_uid)
        except (TypeError, ValueError):
            continue
        display = str(member.get("card") or "").strip() or str(member.get("nickname") or "").strip()
        if display:
            result[uid] = display
    return result


@coc_binds_cmd.handle()
@coc_list_cmd.handle()
async def handle_coc_binds(bot: Bot, event: GroupMessageEvent) -> None:
    async with _STORAGE_LOCK:
        bindings = binding_store.all_bindings()
    qq_display_names = await _fetch_group_display_names(bot, event.group_id)
    await coc_binds_cmd.finish(
        format_bindings_list(bindings, qq_display_names=qq_display_names)
    )


def _schedule_next_main_poll(*, now: datetime | None = None) -> datetime:
    current = now or datetime.now(timezone.utc)
    anchor_time, known_windows = poll_state_store.get_schedule_state()
    next_run = compute_next_poll_time(
        current,
        anchor_time=anchor_time,
        known_windows=known_windows,
        buffer_seconds=plugin_config.coc_war_align_buffer_seconds,
        fallback_hours=plugin_config.coc_war_poll_hours,
        fallback_minute=plugin_config.coc_war_poll_minute,
        quiet_start_hour=plugin_config.coc_war_quiet_start_hour,
        quiet_end_hour=plugin_config.coc_war_quiet_end_hour,
        quiet_catchup_min_gap_hours=plugin_config.coc_war_quiet_catchup_min_gap_hours,
    )
    scheduler.add_job(
        run_scheduled_poll,
        trigger="date",
        run_date=next_run,
        id=_JOB_ID,
        replace_existing=True,
        misfire_grace_time=300,
    )
    local_str = next_run.astimezone(TZ_UTC8).strftime("%Y-%m-%d %H:%M:%S")
    anchor_str = (
        anchor_time.astimezone(TZ_UTC8).strftime("%m-%d %H:%M")
        if anchor_time is not None
        else "fallback"
    )
    logger.info(
        "Scheduled next CoC war poll at {} (UTC+8) [anchor={}]",
        local_str,
        anchor_str,
    )
    return next_run


async def _bootstrap_anchor_if_missing() -> None:
    if not plugin_config.coc_war_api_token.strip():
        return
    async with _STORAGE_LOCK:
        anchor_time, _ = poll_state_store.get_schedule_state()
    if anchor_time is not None:
        return
    try:
        report = await api_client.fetch_war_report(force_refresh=True)
    except CocApiError as exc:
        logger.warning("Initial CoC anchor sync failed (using fallback schedule): {}", exc)
        return
    async with _STORAGE_LOCK:
        poll_state_store.update_schedule_from_report(report)
        _schedule_next_main_poll()


async def run_scheduled_poll() -> None:
    if not plugin_config.coc_war_api_token.strip():
        logger.debug("Skipping CoC war poll: COC_WAR_API_TOKEN is empty")
        async with _STORAGE_LOCK:
            _schedule_next_main_poll()
        return

    try:
        async with _POLL_LOCK:
            bots = [b for b in get_bots().values() if isinstance(b, Bot)]
            if not bots:
                logger.warning("Skipping CoC war poll: no connected OneBot V11 bot")
                return

            try:
                report = await api_client.fetch_war_report(force_refresh=True)
            except CocApiError as exc:
                logger.warning("Scheduled CoC war poll failed: {}", exc)
                return

            async with _STORAGE_LOCK:
                poll_state_store.update_schedule_from_report(report)
                bindings = binding_store.all_bindings()
                decision = decide_poll_notification(report, poll_state_store, bindings)

            if decision.message is None:
                logger.info("CoC war poll skipped (already notified for current state)")
                return

            bot = bots[0]
            try:
                await bot.send_group_msg(
                    group_id=plugin_config.coc_war_group_id,
                    message=decision.message,
                )
            except Exception as exc:
                logger.warning("Failed to send scheduled CoC war message: {}", exc)
                return

            async with _STORAGE_LOCK:
                decision.on_sent()
    finally:
        if plugin_config.coc_war_poll_enabled:
            async with _STORAGE_LOCK:
                _schedule_next_main_poll()


async def run_user_reminder(reminder: UserReminderConfig) -> None:
    if not plugin_config.coc_war_api_token.strip():
        logger.debug("Skipping CoC user reminder: COC_WAR_API_TOKEN is empty")
        return

    async with _POLL_LOCK:
        bots = [b for b in get_bots().values() if isinstance(b, Bot)]
        if not bots:
            logger.warning("Skipping CoC user reminder: no connected OneBot V11 bot")
            return

        try:
            report = await api_client.fetch_war_report(force_refresh=True)
        except CocApiError as exc:
            logger.warning(
                "Scheduled CoC user reminder failed for qq={} group={}: {}",
                reminder.qq_id,
                reminder.group_id,
                exc,
            )
            return

        async with _STORAGE_LOCK:
            bindings = binding_store.all_bindings()

        message = format_user_reminder_message(
            report,
            bindings,
            target_qq=reminder.qq_id,
        )
        if message is None:
            logger.info(
                "CoC user reminder skipped for qq={} group={} (no pending attacks)",
                reminder.qq_id,
                reminder.group_id,
            )
            return

        bot = bots[0]
        try:
            await bot.send_group_msg(
                group_id=reminder.group_id,
                message=message,
            )
        except Exception as exc:
            logger.warning(
                "Failed to send CoC user reminder for qq={} group={}: {}",
                reminder.qq_id,
                reminder.group_id,
                exc,
            )


@driver.on_startup
async def _register_coc_war_job() -> None:
    if not plugin_config.coc_war_poll_enabled:
        logger.info("CoC war checker scheduled poll is disabled")
        return

    async with _STORAGE_LOCK:
        _schedule_next_main_poll()
    asyncio.create_task(_bootstrap_anchor_if_missing())

    for idx, reminder in enumerate(plugin_config.coc_war_user_reminders):
        job_id = f"coc_war_user_reminder_{idx}_{reminder.group_id}_{reminder.qq_id}"
        scheduler.add_job(
            run_user_reminder,
            trigger="cron",
            hour=reminder.hours,
            minute=reminder.minute,
            args=[reminder],
            id=job_id,
            replace_existing=True,
            misfire_grace_time=300,
        )
        logger.info(
            "Registered CoC user reminder cron job (qq={}, group={}, hours={}, minute={})",
            reminder.qq_id,
            reminder.group_id,
            reminder.hours,
            reminder.minute,
        )


@driver.on_shutdown
async def _shutdown_coc_war_client() -> None:
    await api_client.aclose()
