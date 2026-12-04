from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

WarKind = Literal["cw", "cwl"]
WarState = Literal["notInWar", "preparation", "inWar", "warEnded"]

_TAG_RE = re.compile(r"^#[0289PYLQGRJCUV]{3,15}$")


def normalize_tag(raw: str) -> str:
    cleaned = raw.strip().upper()
    if not cleaned:
        raise ValueError("Tag cannot be empty")
    if not cleaned.startswith("#"):
        cleaned = f"#{cleaned}"
    if not _TAG_RE.match(cleaned):
        raise ValueError(f"Invalid Clash of Clans tag: {raw!r}")
    return cleaned


def parse_coc_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def format_duration(delta: timedelta) -> str:
    total_seconds = int(delta.total_seconds())
    if total_seconds <= 0:
        return "0m"
    if total_seconds < 60:
        return "<1m"
    hours, rem = divmod(total_seconds, 3600)
    minutes = rem // 60
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


@dataclass(frozen=True)
class WarMember:
    tag: str
    name: str
    map_position: int
    attacks_used: int
    attacks_allowed: int

    @property
    def remaining_attacks(self) -> int:
        return max(0, self.attacks_allowed - self.attacks_used)


@dataclass(frozen=True)
class WarInfo:
    kind: WarKind
    war_key: str
    state: WarState
    clan_tag: str
    clan_name: str
    opponent_tag: str
    opponent_name: str
    team_size: int
    attacks_per_member: int
    clan_stars: int
    opponent_stars: int
    clan_attacks: int
    start_time: datetime | None
    end_time: datetime | None
    members: tuple[WarMember, ...]
    round_number: int | None = None
    war_tag: str | None = None

    @property
    def total_attacks(self) -> int:
        return self.team_size * self.attacks_per_member

    @property
    def unattacked_members(self) -> tuple[WarMember, ...]:
        return tuple(m for m in self.members if m.remaining_attacks > 0)

    @property
    def is_all_attacked(self) -> bool:
        return self.state == "inWar" and len(self.unattacked_members) == 0

    def time_remaining(self, now: datetime | None = None) -> timedelta | None:
        current = now or datetime.now(timezone.utc)
        target = self.start_time if self.state == "preparation" else self.end_time
        if target is None:
            return None
        return target - current


@dataclass(frozen=True)
class WarReport:
    clan_tag: str
    active_war: WarInfo | None
    next_preparation: WarInfo | None = None
    access_denied: bool = False
    fetched_at: datetime | None = None


def parse_war_payload(
    payload: dict[str, Any],
    *,
    target_clan_tag: str,
    kind: WarKind,
    war_tag: str | None = None,
    round_number: int | None = None,
) -> WarInfo | None:
    state = payload.get("state")
    if state not in ("preparation", "inWar", "warEnded"):
        return None

    normalized_target = normalize_tag(target_clan_tag)
    clan_obj = payload.get("clan") or {}
    opponent_obj = payload.get("opponent") or {}

    clan_tag = str(clan_obj.get("tag") or "").upper()
    opponent_tag = str(opponent_obj.get("tag") or "").upper()

    if clan_tag == normalized_target:
        ours, opp = clan_obj, opponent_obj
    elif opponent_tag == normalized_target:
        ours, opp = opponent_obj, clan_obj
    else:
        return None

    default_attacks = 1 if kind == "cwl" else 2
    attacks_per_member = int(payload.get("attacksPerMember") or default_attacks)
    raw_members = ours.get("members") or []
    sorted_raw = sorted(raw_members, key=lambda item: int(item.get("mapPosition") or 0))
    members = tuple(
        WarMember(
            tag=str(item.get("tag") or "").upper(),
            name=str(item.get("name") or ""),
            map_position=int(item.get("mapPosition") or 0),
            attacks_used=len(item.get("attacks") or []),
            attacks_allowed=attacks_per_member,
        )
        for item in sorted_raw
    )

    team_size = int(payload.get("teamSize") or len(members))
    start_raw = str(payload.get("startTime") or "")
    end_raw = str(payload.get("endTime") or "")
    opp_tag = str(opp.get("tag") or "").upper()

    if kind == "cwl" and war_tag:
        war_key = f"cwl:{war_tag.upper()}"
    else:
        war_key = f"cw:{start_raw}:{opp_tag}"

    return WarInfo(
        kind=kind,
        war_key=war_key,
        state=state,
        clan_tag=str(ours.get("tag") or normalized_target).upper(),
        clan_name=str(ours.get("name") or ""),
        opponent_tag=opp_tag,
        opponent_name=str(opp.get("name") or ""),
        team_size=team_size,
        attacks_per_member=attacks_per_member,
        clan_stars=int(ours.get("stars") or 0),
        opponent_stars=int(opp.get("stars") or 0),
        clan_attacks=int(ours.get("attacks") or sum(m.attacks_used for m in members)),
        start_time=parse_coc_timestamp(start_raw),
        end_time=parse_coc_timestamp(end_raw),
        members=members,
        round_number=round_number,
        war_tag=war_tag.upper() if war_tag else None,
    )
