from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from .models import WarInfo, WarReport, normalize_tag, parse_war_payload

_MAX_AGE_RE = re.compile(r"max-age=(\d+)")


class CocApiError(RuntimeError):
    """Base error for Clash of Clans API requests."""


class CocAuthError(CocApiError):
    """Raised on 403 invalidIp / invalidCredentials."""


class CocMaintenanceError(CocApiError):
    """Raised on 503 inMaintenance."""


def _parse_max_age(cache_control: str | None) -> int | None:
    if not cache_control:
        return None
    match = _MAX_AGE_RE.search(cache_control)
    if not match:
        return None
    return int(match.group(1))


def _encode_tag(tag: str) -> str:
    return quote(normalize_tag(tag), safe="")


class CocApiClient:
    def __init__(
        self,
        *,
        clan_tag: str,
        api_token: str,
        base_url: str = "https://api.clashofclans.com/v1",
        proxy: str = "",
        timeout_seconds: float = 15.0,
        min_cache_seconds: int = 60,
        max_cache_seconds: int = 600,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.clan_tag = normalize_tag(clan_tag)
        self.api_token = api_token.strip()
        self.base_url = base_url.rstrip("/")
        self.proxy = proxy.strip()
        self.timeout_seconds = timeout_seconds
        self.min_cache_seconds = max(0, min_cache_seconds)
        self.max_cache_seconds = max(self.min_cache_seconds, max_cache_seconds)

        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._last_season: str | None = None
        self._war_tag_ownership: dict[str, bool] = {}
        self._ended_war_tags: set[str] = set()
        self._cached_report: tuple[float, WarReport] | None = None

    def _resolve_ttl(self, upstream_max_age: int | None) -> int:
        if self.min_cache_seconds == 0 and self.max_cache_seconds == 0:
            return 0
        if upstream_max_age is None:
            return self.min_cache_seconds
        return max(self.min_cache_seconds, min(upstream_max_age, self.max_cache_seconds))

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            kwargs: dict[str, Any] = {
                "base_url": f"{self.base_url}/",
                "timeout": self.timeout_seconds,
                "headers": {
                    "Authorization": f"Bearer {self.api_token}",
                    "Accept": "application/json",
                },
            }
            if self.proxy:
                kwargs["proxy"] = self.proxy
            self._owned_client = httpx.AsyncClient(**kwargs)
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None

    async def _request_json(
        self,
        path: str,
        *,
        allow_404: bool = False,
        allow_403_access_denied: bool = False,
    ) -> tuple[int, dict[str, Any] | None, int | None]:
        if not self.api_token:
            raise CocAuthError("COC_WAR_API_TOKEN is not configured")

        client = self._get_client()
        try:
            response = await client.get(path)
        except httpx.HTTPError as exc:
            raise CocApiError(f"HTTP request failed for {path}: {exc}") from exc

        max_age = _parse_max_age(response.headers.get("Cache-Control"))

        if response.status_code == 200:
            return 200, response.json(), max_age
        if response.status_code == 404 and allow_404:
            return 404, None, max_age
        if response.status_code == 503:
            raise CocMaintenanceError("Clash of Clans API is in maintenance (503)")

        reason = ""
        try:
            body = response.json()
            reason = str(body.get("reason") or "")
        except Exception:
            body = {}

        if response.status_code == 403:
            if allow_403_access_denied and reason == "accessDenied":
                return 403, body, max_age
            raise CocAuthError(f"CoC API 403 ({reason or 'forbidden'})")

        raise CocApiError(
            f"CoC API returned HTTP {response.status_code} ({reason or 'unknown'}) for {path}"
        )

    async def fetch_player_name(self, player_tag: str) -> str | None:
        encoded = _encode_tag(player_tag)
        status, data, _ = await self._request_json(f"players/{encoded}", allow_404=True)
        if status == 404 or not data:
            return None
        return str(data.get("name") or "")

    async def fetch_war_report(self, *, force_refresh: bool = False) -> WarReport:
        now_mono = time.monotonic()
        if not force_refresh and self._cached_report is not None:
            expires_at, cached = self._cached_report
            if now_mono < expires_at:
                return cached

        async with self._lock:
            now_mono = time.monotonic()
            if not force_refresh and self._cached_report is not None:
                expires_at, cached = self._cached_report
                if now_mono < expires_at:
                    return cached

            report, ttl = await self._fetch_war_report_uncached()
            if ttl > 0:
                self._cached_report = (time.monotonic() + ttl, report)
            return report

    async def _fetch_war_report_uncached(self) -> tuple[WarReport, int]:
        encoded_clan = _encode_tag(self.clan_tag)
        now_utc = datetime.now(timezone.utc)

        # Fetch regular CW and CWL group in parallel to save one full RTT.
        (status, cw_data, cw_max_age), (lg_status, lg_data, lg_max_age) = await asyncio.gather(
            self._request_json(
                f"clans/{encoded_clan}/currentwar",
                allow_403_access_denied=True,
            ),
            self._request_json(
                f"clans/{encoded_clan}/currentwar/leaguegroup",
                allow_404=True,
            ),
        )

        cw_access_denied = status == 403
        if status == 200 and cw_data is not None:
            cw_war = parse_war_payload(
                cw_data,
                target_clan_tag=self.clan_tag,
                kind="cw",
            )
            if cw_war is not None and cw_war.state in ("preparation", "inWar"):
                return (
                    WarReport(
                        clan_tag=self.clan_tag,
                        active_war=cw_war,
                        next_preparation=None,
                        access_denied=False,
                        fetched_at=now_utc,
                    ),
                    self._resolve_ttl(cw_max_age),
                )

        if lg_status == 404 or not lg_data:
            return (
                WarReport(
                    clan_tag=self.clan_tag,
                    active_war=None,
                    next_preparation=None,
                    access_denied=cw_access_denied,
                    fetched_at=now_utc,
                ),
                self._resolve_ttl(cw_max_age or lg_max_age),
            )

        season = str(lg_data.get("season") or "")
        if season and season != self._last_season:
            self._war_tag_ownership.clear()
            self._ended_war_tags.clear()
            self._last_season = season

        candidates: list[tuple[int, str]] = []
        for round_idx, round_obj in enumerate(lg_data.get("rounds") or [], start=1):
            for raw_tag in round_obj.get("warTags") or []:
                tag_str = str(raw_tag).upper()
                if not tag_str or tag_str == "#0":
                    continue
                if self._war_tag_ownership.get(tag_str) is False:
                    continue
                if tag_str in self._ended_war_tags:
                    continue
                candidates.append((round_idx, tag_str))

        semaphore = asyncio.Semaphore(8)
        war_max_ages: list[int] = []

        async def _fetch_one(round_idx: int, war_tag: str) -> WarInfo | None:
            async with semaphore:
                st, wdata, w_max_age = await self._request_json(
                    f"clanwarleagues/wars/{quote(war_tag, safe='')}",
                    allow_404=True,
                )
                if st != 200 or not wdata:
                    return None
                if w_max_age is not None:
                    war_max_ages.append(w_max_age)
                parsed = parse_war_payload(
                    wdata,
                    target_clan_tag=self.clan_tag,
                    kind="cwl",
                    war_tag=war_tag,
                    round_number=round_idx,
                )
                self._war_tag_ownership[war_tag] = parsed is not None
                if parsed is not None and parsed.state == "warEnded":
                    self._ended_war_tags.add(war_tag)
                return parsed

        results = await asyncio.gather(*(_fetch_one(r, t) for r, t in candidates))
        our_wars = [w for w in results if w is not None]

        in_wars = [w for w in our_wars if w.state == "inWar"]
        preps = [w for w in our_wars if w.state == "preparation"]
        in_wars.sort(key=lambda w: w.round_number or 0)
        preps.sort(key=lambda w: w.round_number or 0)

        active_war: WarInfo | None = None
        next_prep: WarInfo | None = None
        if in_wars:
            active_war = in_wars[-1]
            if preps:
                next_prep = preps[-1]
        elif preps:
            active_war = preps[-1]

        upstream_ttl = min(war_max_ages) if war_max_ages else lg_max_age
        return (
            WarReport(
                clan_tag=self.clan_tag,
                active_war=active_war,
                next_preparation=next_prep,
                access_denied=cw_access_denied,
                fetched_at=now_utc,
            ),
            self._resolve_ttl(upstream_ttl),
        )
