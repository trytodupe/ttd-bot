from __future__ import annotations

from typing import Any

import httpx


API_BASE_URL = "https://derankerchecker-57346811168.northamerica-northeast2.run.app"
API_PATH = "/api/scorev2"
REQUEST_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
MAX_USERNAME_LENGTH = 80


class ScoreV2QueryError(Exception):
    """A user-safe query failure with a stable error category."""

    def __init__(self, kind: str, reason: str) -> None:
        self.kind = kind
        self.reason = reason
        super().__init__(reason)


def normalize_username(value: str) -> str | None:
    username = value.strip()
    if not username or len(username) > MAX_USERNAME_LENGTH:
        return None
    if any(character in username for character in "\r\n\t\0"):
        return None
    return username


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _dict(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    return value if isinstance(value, dict) else {}


def _format_count(value: Any) -> str:
    return f"{_number(value):,.0f}"


def _format_percent(value: Any) -> str:
    return f"{_number(value):.2f}%"


def format_scorev2(payload: dict[str, Any]) -> str:
    user = _dict(payload, "user")
    scorev2 = _dict(payload, "scorev2")
    months = _dict(payload, "months")
    playcount = _dict(payload, "playcount")

    username = str(user.get("username", "")).strip() or "unknown"
    rank = user.get("globalRank")
    rank_text = f"#{_format_count(rank)}" if _is_number(rank) else "unranked"

    mode_text = " / ".join(
        (
            f"std {_format_count(playcount.get('std'))}",
            f"taiko {_format_count(playcount.get('taiko'))}",
            f"ctb {_format_count(playcount.get('ctb'))}",
            f"mania {_format_count(playcount.get('mania'))}",
        )
    )
    return "\n".join(
        (
            f"{username} - {rank_text}",
            f"ScoreV2（2022-11 起）：{_format_count(scorev2.get('playcountSinceNov2022'))}",
            f"占总 playcount：{_format_percent(scorev2.get('percentOfPlaysSinceNov2022'))}",
            f"总 playcount：{_format_count(months.get('allTime'))}",
            f"2022-11 起 playcount：{_format_count(months.get('sinceNov2022'))}",
            f"非 V2 playcount：{_format_count(playcount.get('sum'))}",
            f"模式：{mode_text}",
        )
    )


def _error_reason(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict):
        for key in ("message", "detail", "reason", "msg"):
            value = error.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    for key in ("message", "detail", "reason"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _validate_payload(payload: dict[str, Any]) -> None:
    user = payload.get("user")
    scorev2 = payload.get("scorev2")
    if not isinstance(user, dict) or not isinstance(scorev2, dict):
        raise ScoreV2QueryError("invalid_response", "服务返回数据缺少玩家信息")
    if not _is_number(scorev2.get("playcountSinceNov2022")):
        raise ScoreV2QueryError("invalid_response", "服务返回数据缺少 ScoreV2 数量")
    if not _is_number(scorev2.get("percentOfPlaysSinceNov2022")):
        raise ScoreV2QueryError("invalid_response", "服务返回数据缺少 ScoreV2 占比")


async def fetch_scorev2(username: str, *, base_url: str = API_BASE_URL) -> dict[str, Any]:
    normalized = normalize_username(username)
    if normalized is None:
        raise ScoreV2QueryError("invalid_request", "用户名不能为空")

    url = f"{base_url.rstrip('/')}{API_PATH}"
    try:
        async with httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT,
            trust_env=True,
            headers={"Accept": "application/json", "User-Agent": "ttd-bot/1.0"},
        ) as client:
            response = await client.get(url, params={"username": normalized})
    except httpx.TimeoutException as exc:
        raise ScoreV2QueryError("network_error", "查询超时") from exc
    except httpx.RequestError as exc:
        raise ScoreV2QueryError("network_error", "网络连接失败") from exc

    try:
        payload = response.json()
    except Exception:
        payload = None

    if response.status_code != 200:
        reason = _error_reason(payload)
        if response.status_code == 404:
            kind = "not_found"
        elif response.status_code == 400:
            kind = "invalid_request"
        else:
            kind = "service_error"
        raise ScoreV2QueryError(kind, reason or f"HTTP {response.status_code}")

    if not isinstance(payload, dict):
        raise ScoreV2QueryError("invalid_response", "服务返回数据无法解析")
    _validate_payload(payload)
    return payload
