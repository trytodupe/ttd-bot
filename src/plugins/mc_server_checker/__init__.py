from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, cast

from mcstatus import JavaServer
from nonebot import (
    CommandGroup,
    get_bots,
    get_driver,
    get_plugin_config,
    on_message,
    require,
)
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebot.log import logger
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule, is_type, to_me
from nonebot.params import CommandArg

from .config import Config
from .storage import (
    add_server,
    append_check_log,
    get_group_servers,
    get_preset_state,
    get_server_state,
    load_presets,
    load_state,
    remove_server,
    save_state,
)

require("nonebot_plugin_localstore")
require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler


__plugin_meta__ = PluginMetadata(
    name="mc-server-checker",
    description="Check Java server status per group and notify on changes.",
    usage="Trigger by sending specific keywords; admins can add/remove servers.",
    config=Config,
)

plugin_config = get_plugin_config(Config)
_POLL_INTERVAL_SECONDS = max(1, int(plugin_config.mc_server_checker_interval_seconds))
_PLAYER_POLL_INTERVAL_SECONDS = max(
    1, int(plugin_config.mc_server_checker_player_poll_interval_seconds)
)
_PLAYER_DEBOUNCE_SECONDS = max(
    0, int(plugin_config.mc_server_checker_player_debounce_seconds)
)
_OFFLINE_FAILURE_THRESHOLD = 5
_ONLINE_SUCCESS_THRESHOLD = 5

_STATE_LOCK = asyncio.Lock()
_POLL_LOCK = asyncio.Lock()

_PLAYER_ONLINE_PLAYERS: dict[tuple[int, str], dict[str, float]] = {}
_PLAYER_LAST_OFFLINE_AT: dict[tuple[int, str], dict[str, float]] = {}
_PLAYER_PENDING_JOINS: dict[tuple[int, str], dict[str, float]] = {}
_PLAYER_PENDING_LEAVES: dict[tuple[int, str], dict[str, float]] = {}

_QUERY_TRIGGERS = frozenset(
    {
        "\u4fe1\u606f",
        "\u798f",
    }
)

_HEX_FORMATTING_RE = re.compile("\u00a7x(?:\u00a7[0-9A-Fa-f]){6}")
_FORMATTING_CODE_RE = re.compile("\u00a7[0-9A-FK-ORa-fk-or]")


@dataclass
class ServerCheckResult:
    ip: str
    online: bool
    version: str | None = None
    motd: str | None = None
    players_online: int = 0
    players_max: int = 0
    player_sample: list[str] = field(default_factory=list)
    ping_ms: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class QueryPreset:
    trigger: str
    target_ip: str
    display_name: str
    broadcast_group_ids: tuple[int, ...] = ()
    primary_trigger: str = ""  # empty means trigger IS the primary

    @property
    def state_trigger(self) -> str:
        """Trigger key used for state tracking. Aliases share state with the primary."""
        return self.primary_trigger or self.trigger


def _list_query_presets() -> list[QueryPreset]:
    presets: list[QueryPreset] = []
    for trigger, raw_preset in load_presets().items():
        target_ip = str(raw_preset.get("target_ip") or "").strip()
        display_name = str(raw_preset.get("display_name") or trigger).strip() or trigger
        raw_group_ids = raw_preset.get("broadcast_group_ids") or []
        if isinstance(raw_group_ids, list):
            broadcast_group_ids = tuple(
                group_id for group_id in raw_group_ids if isinstance(group_id, int)
            )
        else:
            broadcast_group_ids = ()
        presets.append(
            QueryPreset(
                trigger=trigger,
                target_ip=target_ip,
                display_name=display_name,
                broadcast_group_ids=broadcast_group_ids,
            )
        )
        raw_aliases = raw_preset.get("aliases") or []
        if isinstance(raw_aliases, list):
            for alias in raw_aliases:
                if isinstance(alias, str) and alias.strip():
                    presets.append(
                        QueryPreset(
                            trigger=alias.strip(),
                            target_ip=target_ip,
                            display_name=display_name,
                            broadcast_group_ids=broadcast_group_ids,
                            primary_trigger=trigger,
                        )
                    )
    return presets


def _get_preset_broadcasts() -> list[QueryPreset]:
    return [
        preset
        for preset in _list_query_presets()
        if preset.target_ip and preset.broadcast_group_ids and not preset.primary_trigger
    ]


def _resolve_query_preset(text: str) -> QueryPreset | None:
    normalized_text = text.strip()
    if not normalized_text:
        return None

    for preset in _list_query_presets():
        if normalized_text.casefold() != preset.trigger.casefold():
            continue
        return preset
    return None


def _match_query_trigger(event: GroupMessageEvent) -> bool:
    text = event.get_plaintext().strip()
    if not text:
        return False
    return text in _QUERY_TRIGGERS or _resolve_query_preset(text) is not None


def _is_admin(user_id: int) -> bool:
    return int(user_id) in set(plugin_config.mc_server_checker_admins)


def _compact_text(text: Any) -> str:
    if text is None:
        return ""
    return " ".join(str(text).replace("\r", " ").replace("\n", " ").split())


def _strip_minecraft_formatting(text: str) -> str:
    if not text:
        return ""
    without_hex = _HEX_FORMATTING_RE.sub("", text)
    without_codes = _FORMATTING_CODE_RE.sub("", without_hex)
    return without_codes.replace("\u00a7", "")


def _format_motd(description: Any) -> str:
    if description is None:
        return ""
    if isinstance(description, str):
        return _strip_minecraft_formatting(_compact_text(description))
    try:
        plain = description.to_plain()
    except Exception:
        plain = str(description)
    return _strip_minecraft_formatting(_compact_text(plain))


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    total = int(max(0, seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return "".join(parts)


def _normalize_player_name(name: Any) -> str | None:
    if not isinstance(name, str):
        return None
    normalized = name.strip()
    if not normalized:
        return None
    if any(char.isspace() for char in normalized):
        return None
    return normalized


def _format_online_result(
    result: ServerCheckResult,
    server_state: dict[str, Any],
    now: float,
    *,
    display_name: str | None = None,
) -> str:
    online_since = server_state.get("online_since")
    uptime = (
        _format_duration(now - float(online_since))
        if online_since is not None
        else "unknown"
    )
    server_label = display_name or result.ip
    ping = f"{result.ping_ms}ms" if result.ping_ms is not None else "unknown"
    version = result.version or "unknown"
    motd = result.motd or "unknown"
    players = f"{result.players_online}/{result.players_max}"
    sample_players = [
        normalized_name
        for name in result.player_sample
        if (normalized_name := _normalize_player_name(name)) is not None
    ]
    sample = ", ".join(sample_players) if sample_players else "愣着干嘛, 上号啊"
    return (
        f"Server: {server_label} [{version}]\n"
        f"Players: {players} | Ping: {ping} | Uptime: {uptime}\n"
        f"MOTD: {motd}\n"
        f"Online players: {sample}"
    )


def _format_offline_result(
    result: ServerCheckResult,
    server_state: dict[str, Any],
    now: float,
    *,
    display_name: str | None = None,
) -> str:
    last_seen = server_state.get("last_seen_online_at")
    last_seen_text = (
        _format_duration(now - float(last_seen)) if last_seen is not None else "unknown"
    )
    server_label = display_name or result.ip
    error = result.error or "unknown"
    return (
        f"Server: {server_label}\n"
        f"Status: offline | Last seen: {last_seen_text}\n"
        f"Error: {error}"
    )


def _format_change_message(
    result: ServerCheckResult,
    server_state: dict[str, Any],
    now: float,
    *,
    display_name: str | None = None,
) -> str:
    server_label = display_name or result.ip
    if result.online:
        last_seen = server_state.get("last_seen_online_at")
        last_seen_text = (
            _format_duration(now - float(last_seen))
            if last_seen is not None
            else "unknown"
        )
        return f"[+] server {server_label} | offline for: {last_seen_text}"
    online_since = server_state.get("online_since")
    uptime_text = (
        _format_duration(now - float(online_since))
        if online_since is not None
        else "unknown"
    )
    return f"[-] server {server_label} | online for: {uptime_text}"


def _queue_broadcast_messages(
    broadcast_messages: dict[int, list[str]],
    group_ids: tuple[int, ...],
    message: str,
    *,
    exclude_group_id: int | None = None,
) -> None:
    for group_id in group_ids:
        if exclude_group_id is not None and group_id == exclude_group_id:
            continue
        broadcast_messages.setdefault(group_id, []).append(message)


def _presence_key(group_id: int, ip: str) -> tuple[int, str]:
    return (group_id, ip)


def _clear_player_presence(group_id: int, ip: str) -> None:
    key = _presence_key(group_id, ip)
    _PLAYER_ONLINE_PLAYERS.pop(key, None)
    _PLAYER_LAST_OFFLINE_AT.pop(key, None)
    _PLAYER_PENDING_JOINS.pop(key, None)
    _PLAYER_PENDING_LEAVES.pop(key, None)


def _mark_all_players_offline(group_id: int, ip: str, now: float) -> None:
    key = _presence_key(group_id, ip)
    previous = _PLAYER_ONLINE_PLAYERS.pop(key, None)
    _PLAYER_PENDING_JOINS.pop(key, None)
    _PLAYER_PENDING_LEAVES.pop(key, None)
    if not previous:
        return
    offline_map = _PLAYER_LAST_OFFLINE_AT.setdefault(key, {})
    for player_name in previous.keys():
        offline_map[player_name] = now


def _build_player_diff_messages(
    group_id: int,
    result: ServerCheckResult,
    now: float,
    *,
    display_name: str | None = None,
) -> list[str]:
    if not result.online:
        _mark_all_players_offline(group_id, result.ip, now)
        return []

    key = _presence_key(group_id, result.ip)
    server_label = display_name or result.ip
    sample_players = {
        normalized_name
        for name in result.player_sample
        if (normalized_name := _normalize_player_name(name)) is not None
    }

    if key not in _PLAYER_ONLINE_PLAYERS:
        _PLAYER_ONLINE_PLAYERS[key] = {name: now for name in sample_players}
        _PLAYER_LAST_OFFLINE_AT.setdefault(key, {})
        _PLAYER_PENDING_JOINS.pop(key, None)
        _PLAYER_PENDING_LEAVES.pop(key, None)
        return []

    previous_online = _PLAYER_ONLINE_PLAYERS.get(key, {})
    offline_map = _PLAYER_LAST_OFFLINE_AT.setdefault(key, {})
    pending_joins = _PLAYER_PENDING_JOINS.setdefault(key, {})
    pending_leaves = _PLAYER_PENDING_LEAVES.setdefault(key, {})
    messages: list[str] = []
    next_online: dict[str, float] = {}

    for player_name in sorted(sample_players):
        pending_leaves.pop(player_name, None)
        if player_name in previous_online:
            next_online[player_name] = previous_online[player_name]
            pending_joins.pop(player_name, None)
            continue

        pending_since = pending_joins.setdefault(player_name, now)
        if now - pending_since < _PLAYER_DEBOUNCE_SECONDS:
            continue

        next_online[player_name] = pending_since
        pending_joins.pop(player_name, None)
        offline_at = offline_map.get(player_name)
        offline_for = (
            _format_duration(pending_since - float(offline_at))
            if offline_at is not None
            else "unknown"
        )
        messages.append(f"[+] {player_name} {server_label} | offline for: {offline_for}")

    full_sample = len(sample_players) == result.players_online
    for player_name, online_since in previous_online.items():
        if player_name in sample_players:
            continue
        if not full_sample:
            next_online[player_name] = online_since
            continue

        pending_since = pending_leaves.setdefault(player_name, now)
        if now - pending_since < _PLAYER_DEBOUNCE_SECONDS:
            next_online[player_name] = online_since
            continue

        online_for = _format_duration(pending_since - float(online_since))
        messages.append(f"[-] {player_name} {server_label} | online for: {online_for}")
        offline_map[player_name] = pending_since
        pending_leaves.pop(player_name, None)

    _PLAYER_ONLINE_PLAYERS[key] = next_online
    return messages


async def _check_server(ip: str) -> ServerCheckResult:
    timeout = max(1, int(plugin_config.mc_server_checker_timeout_seconds))
    try:
        server = await JavaServer.async_lookup(ip, timeout=timeout)
        status = await asyncio.wait_for(server.async_status(), timeout=timeout)
        version = getattr(status.version, "name", None) if status.version else None
        motd = _format_motd(getattr(status, "description", None))
        players_online = int(getattr(status.players, "online", 0) or 0)
        players_max = int(getattr(status.players, "max", 0) or 0)
        sample = []
        if status.players and status.players.sample:
            for player in status.players.sample:
                name = getattr(player, "name", None)
                if name:
                    sample.append(str(name))
        ping_ms = None
        if hasattr(status, "latency") and status.latency is not None:
            ping_ms = int(round(float(status.latency)))
        return ServerCheckResult(
            ip=ip,
            online=True,
            version=version,
            motd=motd,
            players_online=players_online,
            players_max=players_max,
            player_sample=sample,
            ping_ms=ping_ms,
        )
    except Exception as exc:
        return ServerCheckResult(
            ip=ip,
            online=False,
            error=f"{type(exc).__name__}: {exc}",
        )


def _apply_status_update(
    group_id: int,
    server_state: dict[str, Any],
    result: ServerCheckResult,
    now: float,
    *,
    display_name: str | None = None,
) -> str | None:
    prev_status = server_state.get("last_status", "unknown")
    consecutive_failures = int(server_state.get("consecutive_failures", 0) or 0)
    consecutive_successes = int(server_state.get("consecutive_successes", 0) or 0)
    change_message: str | None = None
    if result.online:
        next_successes = consecutive_successes + 1
        server_state["consecutive_successes"] = next_successes
        server_state["consecutive_failures"] = max(0, consecutive_failures - 1)
        server_state["pending_offline_since"] = None
        server_state["last_error"] = None
        if prev_status == "offline":
            pending_online_since = server_state.get("pending_online_since")
            if pending_online_since is None:
                pending_online_since = now
                server_state["pending_online_since"] = pending_online_since
            if next_successes < _ONLINE_SUCCESS_THRESHOLD:
                server_state["last_check_at"] = now
                return None

            server_state["online_since"] = float(pending_online_since)
            change_message = _format_change_message(
                result,
                server_state,
                now,
                display_name=display_name,
            )
        elif prev_status != "online":
            server_state["online_since"] = now
            server_state["last_seen_online_at"] = now
            change_message = _format_change_message(
                result,
                server_state,
                now,
                display_name=display_name,
            )
        else:
            server_state["last_seen_online_at"] = now
        if server_state.get("online_since") is None:
            server_state["online_since"] = now
        server_state["pending_online_since"] = None
        server_state["last_status"] = "online"
    else:
        next_failures = consecutive_failures + 1
        server_state["consecutive_failures"] = next_failures
        server_state["consecutive_successes"] = max(0, consecutive_successes - 1)
        server_state["pending_online_since"] = None
        server_state["last_error"] = result.error
        if prev_status == "online":
            pending_offline_since = server_state.get("pending_offline_since")
            if pending_offline_since is None:
                pending_offline_since = now
                server_state["pending_offline_since"] = pending_offline_since
            if next_failures < _OFFLINE_FAILURE_THRESHOLD:
                server_state["last_check_at"] = now
                return None
            server_state["last_seen_online_at"] = float(pending_offline_since)
            change_message = _format_change_message(
                result,
                server_state,
                now,
                display_name=display_name,
            )
            _mark_all_players_offline(group_id, result.ip, float(pending_offline_since))
            server_state["pending_offline_since"] = None
        server_state["last_status"] = "offline"
    server_state["last_check_at"] = now
    return change_message


def _select_bot() -> Bot | None:
    bots = get_bots()
    if not bots:
        return None
    return cast(Bot, next(iter(bots.values())))


async def _send_group_message(group_id: int, message: str) -> None:
    bot = _select_bot()
    if bot is None:
        logger.warning("No available bot to send group message.")
        return
    try:
        await bot.call_api("send_group_msg", group_id=group_id, message=message)
    except Exception as exc:
        logger.warning(f"Failed to send group message: {exc}")


def _collect_group_servers(
    state: dict[str, Any], only_online_servers: bool
) -> dict[int, list[str]]:
    groups = state.get("groups", {})
    group_servers: dict[int, list[str]] = {}
    for group_id_str, group_data in groups.items():
        if not isinstance(group_data, dict):
            continue
        servers = group_data.get("servers", {})
        if not isinstance(servers, dict):
            continue
        try:
            group_id = int(group_id_str)
        except ValueError:
            continue

        ips: list[str] = []
        for ip, server_state in servers.items():
            if not isinstance(ip, str):
                continue
            if not only_online_servers:
                ips.append(ip)
                continue
            if isinstance(server_state, dict) and server_state.get("last_status") == "online":
                ips.append(ip)

        if ips:
            group_servers[group_id] = ips
    return group_servers


def _log_check_result(
    result: ServerCheckResult,
    server_state: dict[str, Any],
    source: str,
    change_message: str | None,
    now: float,
) -> None:
    players_str: str | None = None
    if result.online:
        players_str = f"{result.players_online}/{result.players_max}"
    logger.debug(
        "MC check src={} ip={} ok={} players={} ping={} err={} prev={} cf={} cs={} msg={}",
        source,
        result.ip,
        result.online,
        players_str,
        result.ping_ms,
        result.error,
        server_state.get("last_status"),
        server_state.get("consecutive_failures", 0),
        server_state.get("consecutive_successes", 0),
        change_message,
    )


async def _run_check(
    send_changes: bool,
    include_player_changes: bool = False,
    only_online_servers: bool = False,
    save: bool = True,
) -> None:
    async with _POLL_LOCK:
        broadcast_presets = _get_preset_broadcasts() if send_changes else []
        async with _STATE_LOCK:
            state = load_state()
            group_servers = _collect_group_servers(state, only_online_servers)

        if not group_servers and not broadcast_presets:
            return

        # Deduplicate: check each IP once, use the first group as state owner.
        unique_ips: dict[str, tuple[int, tuple[int, ...]]] = {}
        for group_id, servers in group_servers.items():
            for ip in servers:
                if ip not in unique_ips:
                    unique_ips[ip] = (group_id, (group_id,))
                else:
                    owner, groups = unique_ips[ip]
                    unique_ips[ip] = (owner, groups + (group_id,))

        all_target_ips = list(unique_ips)
        for preset in broadcast_presets:
            if preset.target_ip not in unique_ips and preset.target_ip not in all_target_ips:
                all_target_ips.append(preset.target_ip)

        all_checks = await asyncio.gather(
            *[_check_server(ip) for ip in all_target_ips]
        )
        all_results_by_ip: dict[str, ServerCheckResult] = dict(
            zip(all_target_ips, all_checks)
        )
        unique_results: dict[str, ServerCheckResult] = {
            ip: all_results_by_ip[ip] for ip in unique_ips
        }
        preset_results: list[tuple[QueryPreset, ServerCheckResult]] = [
            (preset, all_results_by_ip[preset.target_ip])
            for preset in broadcast_presets
        ]

        now = time.time()
        change_messages: dict[int, list[str]] = {}

        async with _STATE_LOCK:
            state = load_state()
            # Re-filter using fresh state so the player poll doesn't re-check
            # servers the status poll just marked offline.
            fresh_group_servers = _collect_group_servers(state, only_online_servers)
            fresh_ips: set[str] = set()
            for servers in fresh_group_servers.values():
                fresh_ips.update(servers)

            for ip, (owner_group, all_groups) in unique_ips.items():
                if ip not in fresh_ips:
                    continue
                result = unique_results[ip]
                server_state = get_server_state(state, owner_group, result.ip)
                change_message = _apply_status_update(
                    owner_group, server_state, result, now
                )
                _log_check_result(
                    result, server_state,
                    f"group:{owner_group}", change_message, now,
                )
                if change_message:
                    _queue_broadcast_messages(
                        change_messages, all_groups, change_message,
                    )
                if include_player_changes and result.online:
                    for group_id in all_groups:
                        player_messages = _build_player_diff_messages(group_id, result, now)
                        if player_messages:
                            change_messages.setdefault(group_id, []).extend(player_messages)
            for preset, result in preset_results:
                server_state = get_preset_state(state, preset.state_trigger)
                direct_groups = set(unique_ips.get(result.ip, (0, ()))[1])
                broadcast_group_ids = tuple(
                    group_id
                    for group_id in preset.broadcast_group_ids
                    if group_id not in direct_groups
                )
                change_message = _apply_status_update(
                    0,
                    server_state,
                    result,
                    now,
                    display_name=preset.display_name,
                )
                _log_check_result(
                    result, server_state,
                    f"preset:{preset.trigger}", change_message, now,
                )
                if not result.online and server_state.get("last_status") == "offline":
                    for group_id in broadcast_group_ids:
                        _mark_all_players_offline(group_id, result.ip, now)
                if not change_message:
                    if include_player_changes and result.online:
                        for group_id in broadcast_group_ids:
                            player_messages = _build_player_diff_messages(
                                group_id,
                                result,
                                now,
                                display_name=preset.display_name,
                            )
                            if player_messages:
                                change_messages.setdefault(group_id, []).extend(player_messages)
                    continue

                _queue_broadcast_messages(
                    change_messages,
                    broadcast_group_ids,
                    change_message,
                )
                if include_player_changes and result.online:
                    for group_id in broadcast_group_ids:
                        player_messages = _build_player_diff_messages(
                            group_id,
                            result,
                            now,
                            display_name=preset.display_name,
                        )
                        if player_messages:
                            change_messages.setdefault(group_id, []).extend(player_messages)
            if save:
                await asyncio.to_thread(save_state, state)

        if send_changes:
            for group_id, messages in change_messages.items():
                if messages:
                    await _send_group_message(group_id, "\n".join(messages))


_JOB_ID = "mc_server_checker_poll"
_PLAYER_JOB_ID = "mc_server_checker_player_poll"
driver = get_driver()


@driver.on_startup
async def _start_polling() -> None:
    if scheduler.get_job(_JOB_ID):
        pass
    else:
        scheduler.add_job(
            _run_check,
            "interval",
            seconds=_POLL_INTERVAL_SECONDS,
            id=_JOB_ID,
            coalesce=True,
            misfire_grace_time=30,
            kwargs={
                "send_changes": True,
                "include_player_changes": False,
                "only_online_servers": False,
            },
        )

    if scheduler.get_job(_PLAYER_JOB_ID):
        return
    scheduler.add_job(
        _run_check,
        "interval",
        seconds=_PLAYER_POLL_INTERVAL_SECONDS,
        id=_PLAYER_JOB_ID,
        coalesce=True,
        misfire_grace_time=15,
        kwargs={
            "send_changes": True,
            "include_player_changes": True,
            "only_online_servers": True,
            "save": False,
        },
    )


@driver.on_shutdown
async def _stop_polling() -> None:
    job = scheduler.get_job(_JOB_ID)
    if job:
        job.remove()
    player_job = scheduler.get_job(_PLAYER_JOB_ID)
    if player_job:
        player_job.remove()


command_rule = is_type(GroupMessageEvent) & to_me()
mc_cmd_group = CommandGroup("mc", rule=command_rule, priority=10, block=True)
mc_add_cmd = mc_cmd_group.command("add")
mc_remove_cmd = mc_cmd_group.command("remove")


@mc_add_cmd.handle()
async def handle_add(event: GroupMessageEvent, args: Message = CommandArg()) -> None:
    if not _is_admin(int(event.user_id)):
        await mc_add_cmd.finish("Permission denied.")

    ip = args.extract_plain_text().strip()
    if not ip:
        await mc_add_cmd.finish("Usage: ttd mc add <ip>")

    async with _STATE_LOCK:
        state = load_state()
        added = add_server(state, int(event.group_id), ip)
        if added:
            save_state(state)
            response = f"Server added: {ip}"
        else:
            response = f"Server already exists: {ip}"

    await mc_add_cmd.finish(response)


@mc_remove_cmd.handle()
async def handle_remove(event: GroupMessageEvent, args: Message = CommandArg()) -> None:
    if not _is_admin(int(event.user_id)):
        await mc_remove_cmd.finish("Permission denied.")

    ip = args.extract_plain_text().strip()
    if not ip:
        await mc_remove_cmd.finish("Usage: ttd mc remove <ip>")

    async with _STATE_LOCK:
        state = load_state()
        removed = remove_server(state, int(event.group_id), ip)
        if removed:
            save_state(state)
            _clear_player_presence(int(event.group_id), ip)
            response = f"Server removed: {ip}"
        else:
            response = f"Server not found: {ip}"

    await mc_remove_cmd.finish(response)


status_matcher = on_message(
    rule=is_type(GroupMessageEvent) & Rule(_match_query_trigger),
    priority=20,
    block=True,
)


@status_matcher.handle()
async def handle_status(event: GroupMessageEvent) -> None:
    source_group_id = int(event.group_id)
    query_text = event.get_plaintext().strip()
    query_preset = _resolve_query_preset(query_text)
    broadcast_messages: dict[int, list[str]] = {}

    if query_preset is not None:
        if not query_preset.target_ip:
            await status_matcher.finish(
                f"Preset {query_preset.trigger} is not configured. "
                "Please set target_ip in presets.json."
            )
        servers = [query_preset.target_ip]
    else:
        async with _STATE_LOCK:
            state = load_state()
            servers = list(get_group_servers(state, source_group_id).keys())

    if not servers:
        await status_matcher.finish("No servers configured for this group.")

    results = await asyncio.gather(*[_check_server(ip) for ip in servers])
    now = time.time()
    change_messages: list[str] = []
    blocks: list[str] = []

    async with _STATE_LOCK:
        state = load_state()
        for result in results:
            if query_preset is not None:
                server_state = get_preset_state(state, query_preset.state_trigger)
                display_name = query_preset.display_name
                change_message = _apply_status_update(
                    0,
                    server_state,
                    result,
                    now,
                    display_name=display_name,
                )
                _log_check_result(
                    result, server_state,
                    f"preset:{query_preset.trigger}", change_message, now,
                )
                if change_message:
                    change_messages.append(change_message)
                    _queue_broadcast_messages(
                        broadcast_messages,
                        query_preset.broadcast_group_ids,
                        change_message,
                        exclude_group_id=source_group_id,
                    )
            else:
                server_state = get_server_state(state, source_group_id, result.ip)
                display_name = None
                change_message = _apply_status_update(
                    source_group_id,
                    server_state,
                    result,
                    now,
                    display_name=display_name,
                )
                _log_check_result(
                    result, server_state,
                    f"group:{source_group_id}", change_message, now,
                )
                if change_message:
                    change_messages.append(change_message)

            if result.online:
                blocks.append(
                    _format_online_result(
                        result,
                        server_state,
                        now,
                        display_name=display_name,
                    )
                )
            else:
                blocks.append(
                    _format_offline_result(
                        result,
                        server_state,
                        now,
                        display_name=display_name,
                    )
                )
        save_state(state)

    message = "\n===\n".join(blocks)
    if change_messages:
        message = "Status changes:\n" + "\n".join(change_messages) + "\n\n" + message

    for broadcast_group_id, messages in broadcast_messages.items():
        if messages:
            await _send_group_message(broadcast_group_id, "\n".join(messages))

    await status_matcher.finish(message)
