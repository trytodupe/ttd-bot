from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import importlib.util
import types

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_PKG_DIR = PROJECT_ROOT / "src" / "plugins" / "coc_war_checker"


def _load_submodule(name: str):
    pkg_name = "_coc_war_checker_unit"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(_PKG_DIR)]
        sys.modules[pkg_name] = pkg
    full_name = f"{pkg_name}.{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    spec = importlib.util.spec_from_file_location(full_name, _PKG_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = mod
    spec.loader.exec_module(mod)
    return mod


_models = _load_submodule("models")
_storage = _load_submodule("storage")
_client = _load_submodule("client")
_formatter = _load_submodule("formatter")

CocApiClient = _client.CocApiClient
CocMaintenanceError = _client.CocMaintenanceError
decide_poll_notification = _formatter.decide_poll_notification
format_bindings_list = _formatter.format_bindings_list
format_war_message = _formatter.format_war_message
format_user_reminder_message = _formatter.format_user_reminder_message
WarInfo = _models.WarInfo
WarMember = _models.WarMember
WarReport = _models.WarReport
format_duration = _models.format_duration
normalize_tag = _models.normalize_tag
parse_coc_timestamp = _models.parse_coc_timestamp
parse_war_payload = _models.parse_war_payload
BindingConflictError = _storage.BindingConflictError
BindingNotFoundError = _storage.BindingNotFoundError
BindingPermissionError = _storage.BindingPermissionError
BindingStore = _storage.BindingStore
PollStateStore = _storage.PollStateStore


def _sample_cw_payload(*, state: str = "inWar", all_attacked: bool = False) -> dict:
    m1_attacks = [{"stars": 3}, {"stars": 2}]
    m2_attacks = [{"stars": 3}, {"stars": 3}] if all_attacked else [{"stars": 2}]
    m3_attacks = [{"stars": 3}, {"stars": 3}] if all_attacked else []
    return {
        "state": state,
        "teamSize": 3,
        "attacksPerMember": 2,
        "startTime": "20261204T000000.000Z",
        "endTime": "20261205T000000.000Z",
        "clan": {
            "tag": "#2LL0PRJGU",
            "name": "CN & WORLD",
            "stars": 7,
            "attacks": len(m1_attacks) + len(m2_attacks) + len(m3_attacks),
            "members": [
                {"tag": "#P3", "name": "Charlie", "mapPosition": 3, "attacks": m3_attacks},
                {"tag": "#P1", "name": "Alice", "mapPosition": 1, "attacks": m1_attacks},
                {"tag": "#P2", "name": "Bob", "mapPosition": 2, "attacks": m2_attacks},
            ],
        },
        "opponent": {
            "tag": "#OPP1",
            "name": "Enemy Clan",
            "stars": 5,
            "attacks": 3,
            "members": [],
        },
    }


def _sample_cwl_war_payload(
    *,
    state: str,
    our_tag: str = "#2LL0PRJGU",
    opp_tag: str = "#OPP2",
    opp_name: str = "Srbija",
    on_opponent_side: bool = True,
    all_attacked: bool = False,
) -> dict:
    ours = {
        "tag": our_tag,
        "name": "CN & WORLD",
        "stars": 25,
        "attacks": 2 if all_attacked else 1,
        "members": [
            {
                "tag": "#G2PVLC09G",
                "name": "trytodupe",
                "mapPosition": 19,
                "attacks": [{"stars": 3}] if all_attacked else [],
            },
            {
                "tag": "#GJP8VC209",
                "name": "PlayerOne",
                "mapPosition": 1,
                "attacks": [{"stars": 3}],
            },
        ],
    }
    opp = {
        "tag": opp_tag,
        "name": opp_name,
        "stars": 32,
        "attacks": 2,
        "members": [],
    }
    return {
        "state": state,
        "teamSize": 2,
        "startTime": "20261204T000000.000Z",
        "endTime": "20261205T000000.000Z",
        "clan": opp if on_opponent_side else ours,
        "opponent": ours if on_opponent_side else opp,
    }


def test_normalize_tag_and_time_helpers():
    assert normalize_tag(" 2ll0prjgu ") == "#2LL0PRJGU"
    assert normalize_tag("#G2PVLC09G") == "#G2PVLC09G"
    with pytest.raises(ValueError):
        normalize_tag("invalid-tag!")
    with pytest.raises(ValueError):
        normalize_tag("")

    ts = parse_coc_timestamp("20261204T040500.000Z")
    assert ts == datetime(2026, 12, 4, 4, 5, 0, tzinfo=timezone.utc)
    assert format_duration(timedelta(hours=4, minutes=5, seconds=30)) == "4h 5m"
    assert format_duration(timedelta(seconds=30)) == "<1m"
    assert format_duration(timedelta(seconds=-10)) == "0m"


def test_parse_war_payload_cw_and_cwl_side_flip():
    cw = parse_war_payload(_sample_cw_payload(), target_clan_tag="#2LL0PRJGU", kind="cw")
    assert cw is not None
    assert cw.attacks_per_member == 2
    assert [m.map_position for m in cw.members] == [1, 2, 3]
    assert [(m.name, m.remaining_attacks) for m in cw.unattacked_members] == [
        ("Bob", 1),
        ("Charlie", 2),
    ]

    cwl = parse_war_payload(
        _sample_cwl_war_payload(state="inWar", on_opponent_side=True),
        target_clan_tag="#2LL0PRJGU",
        kind="cwl",
        war_tag="#8RCJUYR29",
        round_number=2,
    )
    assert cwl is not None
    assert cwl.war_key == "cwl:#8RCJUYR29"
    assert cwl.opponent_name == "Srbija"
    assert cwl.attacks_per_member == 1
    assert [(m.map_position, m.name) for m in cwl.unattacked_members] == [(19, "trytodupe")]


@pytest.mark.asyncio
async def test_client_cwl_overlap_and_war_tag_caching():
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        assert path.startswith('/v1/'), path
        requested_paths.append(path)
        if path.endswith("/currentwar"):
            return httpx.Response(200, json={"state": "notInWar"})
        if path.endswith("/leaguegroup"):
            return httpx.Response(
                200,
                json={
                    "state": "inWar",
                    "season": "2026-12-01",
                    "rounds": [
                        {"warTags": ["#WAR_OTHER", "#WAR_R1"]},
                        {"warTags": ["#WAR_R2", "#WAR_OTHER2"]},
                        {"warTags": ["#WAR_R3", "#0"]},
                    ],
                },
                headers={"Cache-Control": "max-age=120"},
            )
        if path.endswith("/%23WAR_R1"):
            return httpx.Response(
                200,
                json=_sample_cwl_war_payload(state="warEnded", all_attacked=True),
            )
        if path.endswith("/%23WAR_R2"):
            return httpx.Response(
                200,
                json=_sample_cwl_war_payload(state="inWar", all_attacked=False),
            )
        if path.endswith("/%23WAR_R3"):
            return httpx.Response(
                200,
                json=_sample_cwl_war_payload(
                    state="preparation", opp_tag="#OPP3", opp_name="NextClan"
                ),
            )
        if path.endswith("/%23WAR_OTHER") or path.endswith("/%23WAR_OTHER2"):
            return httpx.Response(
                200,
                json=_sample_cwl_war_payload(
                    state="inWar", our_tag="#SOMEONEELSE", opp_tag="#ANOTHER"
                ),
            )
        return httpx.Response(404, json={"reason": "notFound"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(
        base_url="http://coc.internal/v1/", transport=transport
    ) as http_client:
        client = CocApiClient(
            clan_tag="#2LL0PRJGU",
            api_token="test-token",
            min_cache_seconds=0,
            http_client=http_client,
        )
        report = await client.fetch_war_report(force_refresh=True)
        assert report.active_war is not None
        assert report.active_war.war_tag == "#WAR_R2"
        assert report.active_war.round_number == 2
        assert report.next_preparation is not None
        assert report.next_preparation.war_tag == "#WAR_R3"
        assert report.next_preparation.round_number == 3

        requested_paths.clear()
        await client.fetch_war_report(force_refresh=True)
        assert not any("WAR_OTHER" in p for p in requested_paths)
        assert not any("WAR_R1" in p for p in requested_paths)


@pytest.mark.asyncio
async def test_client_handles_cw_access_denied_and_503():
    def handler_403_404(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/currentwar"):
            return httpx.Response(403, json={"reason": "accessDenied"})
        return httpx.Response(404, json={"reason": "notFound"})

    async with httpx.AsyncClient(
        base_url="http://coc.internal/v1/",
        transport=httpx.MockTransport(handler_403_404),
    ) as http_client:
        client = CocApiClient(
            clan_tag="#2LL0PRJGU",
            api_token="test-token",
            http_client=http_client,
        )
        report = await client.fetch_war_report(force_refresh=True)
        assert report.active_war is None
        assert report.access_denied is True

    def handler_503(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"reason": "inMaintenance"})

    async with httpx.AsyncClient(
        base_url="http://coc.internal/v1/",
        transport=httpx.MockTransport(handler_503),
    ) as http_client:
        client = CocApiClient(
            clan_tag="#2LL0PRJGU",
            api_token="test-token",
            http_client=http_client,
        )
        with pytest.raises(CocMaintenanceError):
            await client.fetch_war_report(force_refresh=True)


def test_binding_store_rules(tmp_path: Path):
    store = BindingStore(tmp_path / "bindings.json")
    b1 = store.bind("g2pvlc09g", 11111, player_name="trytodupe")
    b2 = store.bind("#GJP8VC209", 11111, player_name="alt")
    assert b1.tag == "#G2PVLC09G"
    assert b2.qq_id == 11111
    assert len(store.all_bindings()) == 2

    with pytest.raises(BindingConflictError):
        store.bind("#G2PVLC09G", 22222)

    rebound = store.bind("#G2PVLC09G", 22222, force=True)
    assert rebound.qq_id == 22222

    with pytest.raises(BindingPermissionError):
        store.unbind("#G2PVLC09G", requester_qq=11111, is_superuser=False)

    removed = store.unbind("#G2PVLC09G", requester_qq=11111, is_superuser=True)
    assert removed.tag == "#G2PVLC09G"

    with pytest.raises(BindingNotFoundError):
        store.unbind("#G2PVLC09G", requester_qq=11111, is_superuser=True)

    text = format_bindings_list(store.all_bindings())
    assert "#GJP8VC209" in text and "QQ 11111" in text
    text_named = format_bindings_list(
        store.all_bindings(), qq_display_names={11111: "玩家"}
    )
    assert "QQ 玩家(11111)" in text_named


def test_poll_notification_rules_and_mentions(tmp_path: Path):
    now = datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc)
    state_store = PollStateStore(tmp_path / "poll_state.json")
    b_store = BindingStore(tmp_path / "bindings.json")
    b_store.bind("#G2PVLC09G", 123456, player_name="trytodupe")
    b_store.bind("#G2PVLC092", 123456, player_name="trytodupe_alt")
    bindings = b_store.all_bindings()

    # 1. notInWar must ALWAYS send
    not_in_war = WarReport(clan_tag="#2LL0PRJGU", active_war=None)
    d1 = decide_poll_notification(not_in_war, state_store, bindings, now=now)
    assert d1.message is not None
    assert "未开战" in d1.message.extract_plain_text()
    d1.on_sent()
    d2 = decide_poll_notification(not_in_war, state_store, bindings, now=now)
    assert d2.message is not None

    # 2. preparation sends once, suppressed 6 hours later
    prep_war = parse_war_payload(
        _sample_cwl_war_payload(state="preparation"),
        target_clan_tag="#2LL0PRJGU",
        kind="cwl",
        war_tag="#PREP1",
        round_number=1,
    )
    assert prep_war is not None
    prep_report = WarReport(clan_tag="#2LL0PRJGU", active_war=prep_war)
    dp1 = decide_poll_notification(prep_report, state_store, bindings, now=now)
    assert dp1.message is not None
    assert "备战" in dp1.message.extract_plain_text()
    dp1.on_sent()
    dp2 = decide_poll_notification(prep_report, state_store, bindings, now=now)
    assert dp2.message is None

    # 3. inWar with unattacked sends with deduplicated @ mentions every time
    in_war_unattacked = WarInfo(
        kind="cwl",
        war_key="cwl:#WAR2",
        state="inWar",
        clan_tag="#2LL0PRJGU",
        clan_name="CN & WORLD",
        opponent_tag="#OPP2",
        opponent_name="Srbija",
        team_size=2,
        attacks_per_member=1,
        clan_stars=0,
        opponent_stars=3,
        clan_attacks=0,
        start_time=now - timedelta(hours=20),
        end_time=now + timedelta(hours=4),
        members=(
            WarMember("#G2PVLC09G", "trytodupe", 1, 0, 1),
            WarMember("#G2PVLC092", "trytodupe_alt", 2, 0, 1),
        ),
        round_number=2,
        war_tag="#WAR2",
    )
    in_war_report = WarReport(clan_tag="#2LL0PRJGU", active_war=in_war_unattacked)
    msg_no_at = format_war_message(in_war_report, bindings, mention_unattacked=False, now=now)
    assert [seg for seg in msg_no_at if seg.type == "at"] == []

    di1 = decide_poll_notification(in_war_report, state_store, bindings, now=now)
    assert di1.message is not None
    at_segs = [seg for seg in di1.message if seg.type == "at"]
    assert len(at_segs) == 1
    assert str(at_segs[0].data["qq"]) == "123456"
    di1.on_sent()
    di2 = decide_poll_notification(in_war_report, state_store, bindings, now=now)
    assert di2.message is not None

    # 4. inWar with all attacked sends ONCE, then suppressed 6 hours later
    all_done_war = parse_war_payload(
        _sample_cwl_war_payload(state="inWar", all_attacked=True),
        target_clan_tag="#2LL0PRJGU",
        kind="cwl",
        war_tag="#WAR_DONE",
        round_number=2,
    )
    assert all_done_war is not None
    done_report = WarReport(clan_tag="#2LL0PRJGU", active_war=all_done_war)
    dd1 = decide_poll_notification(done_report, state_store, bindings, now=now)
    assert dd1.message is not None
    assert "全员已出刀" in dd1.message.extract_plain_text()
    dd1.on_sent()
    dd2 = decide_poll_notification(done_report, state_store, bindings, now=now)
    assert dd2.message is None


def test_user_reminder_message(tmp_path: Path):
    now = datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc)
    b_store = BindingStore(tmp_path / "bindings.json")
    b_store.bind("#GPVYUQUR8", 2591482572, player_name="The Shock & Awe")
    b_store.bind("#G08PGQUYL", 2591482572, player_name="The Vogues")
    b_store.bind("#GL9G8RY00", 2859692397, player_name="OtherUser")
    bindings = b_store.all_bindings()

    # Not in war -> None
    assert (
        format_user_reminder_message(
            WarReport(clan_tag="#2LL0PRJGU", active_war=None),
            bindings,
            target_qq=2591482572,
            now=now,
        )
        is None
    )

    # inWar where target has 1 attacked and 1 unattacked account
    war = WarInfo(
        kind="cwl",
        war_key="cwl:#WAR_REM",
        state="inWar",
        clan_tag="#2LL0PRJGU",
        clan_name="CN & WORLD",
        opponent_tag="#OPP2",
        opponent_name="Srbija",
        team_size=3,
        attacks_per_member=1,
        clan_stars=3,
        opponent_stars=3,
        clan_attacks=1,
        start_time=now - timedelta(hours=20),
        end_time=now + timedelta(hours=4),
        members=(
            WarMember("#GPVYUQUR8", "The Shock & Awe", 1, 1, 1),
            WarMember("#G08PGQUYL", "The Vogues", 2, 0, 1),
            WarMember("#GL9G8RY00", "OtherUser", 3, 0, 1),
        ),
        round_number=2,
        war_tag="#WAR_REM",
    )
    msg = format_user_reminder_message(
        WarReport(clan_tag="#2LL0PRJGU", active_war=war),
        bindings,
        target_qq=2591482572,
        now=now,
    )
    assert msg is not None
    at_segs = [seg for seg in msg if seg.type == "at"]
    assert len(at_segs) == 1 and str(at_segs[0].data["qq"]) == "2591482572"
    plain = msg.extract_plain_text()
    assert "The Vogues" in plain
    assert "The Shock & Awe" not in plain
    assert "OtherUser" not in plain

    # If target already attacked all accounts -> None
    war_done = WarInfo(
        kind="cwl",
        war_key="cwl:#WAR_REM2",
        state="inWar",
        clan_tag="#2LL0PRJGU",
        clan_name="CN & WORLD",
        opponent_tag="#OPP2",
        opponent_name="Srbija",
        team_size=2,
        attacks_per_member=1,
        clan_stars=3,
        opponent_stars=3,
        clan_attacks=1,
        start_time=now - timedelta(hours=20),
        end_time=now + timedelta(hours=4),
        members=(
            WarMember("#GPVYUQUR8", "The Shock & Awe", 1, 1, 1),
            WarMember("#GL9G8RY00", "OtherUser", 3, 0, 1),
        ),
        round_number=2,
        war_tag="#WAR_REM2",
    )
    assert (
        format_user_reminder_message(
            WarReport(clan_tag="#2LL0PRJGU", active_war=war_done),
            bindings,
            target_qq=2591482572,
            now=now,
        )
        is None
    )
