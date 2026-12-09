import asyncio
import importlib
import json
import math
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import nonebot
import pytest


@pytest.fixture(scope="module")
def tetr_chercher_modules():
    try:
        driver = nonebot.get_driver()
    except ValueError:
        nonebot.init(superusers={"12345"})
        driver = nonebot.get_driver()

    from nonebot.adapters.onebot.v11 import Adapter

    try:
        driver.register_adapter(Adapter)
    except ValueError:
        pass

    if nonebot.get_plugin("nonebot_plugin_localstore") is None:
        nonebot.load_plugin("nonebot_plugin_localstore")

    plugin_dir = Path(__file__).resolve().parents[1] / "src" / "plugins"
    plugin_dir_text = str(plugin_dir)
    if plugin_dir_text not in sys.path:
        sys.path.insert(0, plugin_dir_text)

    package_name = "tetr_chercher"
    storage_name = "tetr_chercher.user_storage"
    history_name = "tetr_chercher.history_storage"

    if package_name in sys.modules:
        package = importlib.reload(sys.modules[package_name])
    else:
        package = importlib.import_module(package_name)

    if storage_name in sys.modules:
        storage = importlib.reload(sys.modules[storage_name])
    else:
        storage = importlib.import_module(storage_name)

    if history_name in sys.modules:
        history_mod = importlib.reload(sys.modules[history_name])
    else:
        history_mod = importlib.import_module(history_name)

    return package, storage, history_mod


# ── UserStorage ──────────────────────────────────────────────────────────


def test_user_storage_roundtrip(tetr_chercher_modules, tmp_path):
    _, storage, _ = tetr_chercher_modules
    file_path = tmp_path / "user_bindings.json"

    store = storage.UserStorage(file_path)
    assert store.get_all_users() == {}

    assert store.add_user("12345", "trytodupe") is True
    assert store.has_user("12345") is True
    assert store.get_single_user("12345") == "trytodupe"

    persisted = json.loads(file_path.read_text(encoding="utf-8"))
    assert persisted == {
        "users": {
            "12345": "trytodupe",
        }
    }

    reloaded = storage.UserStorage(file_path)
    assert reloaded.get_single_user("12345") == "trytodupe"


def test_user_storage_loads_legacy_binding_format(tetr_chercher_modules, tmp_path):
    _, storage, _ = tetr_chercher_modules
    file_path = tmp_path / "legacy_bindings.json"
    file_path.write_text(
        json.dumps({"users": {"12345": ["trytodupe", "Display"]}}),
        encoding="utf-8",
    )

    reloaded = storage.UserStorage(file_path)
    assert reloaded.get_single_user("12345") == "trytodupe"


# ── HistoryStorage ───────────────────────────────────────────────────────


def test_history_storage_roundtrip(tetr_chercher_modules, tmp_path):
    _, _, history_mod = tetr_chercher_modules
    file_path = tmp_path / "history.json"
    store = history_mod.HistoryStorage(file_path)

    # empty store returns None
    assert store.get_closest_to_24h_ago("key1") is None

    # record a snapshot 25h ago
    t_25h = time.time() - 90000.0
    store.record("key1", {"tr": 100.0, "xp": 5000}, now=t_25h)

    # record a snapshot now
    t_now = time.time()
    store.record("key1", {"tr": 200.0, "xp": 6000}, now=t_now)

    # get_closest_to_24h_ago should find the 25h-ago entry (closest to now-86400)
    prev = store.get_closest_to_24h_ago("key1", now=t_now)
    assert prev is not None
    assert prev["tr"] == 100.0

    # reload from disk, verify persistence
    store2 = history_mod.HistoryStorage(file_path)
    prev2 = store2.get_closest_to_24h_ago("key1", now=t_now)
    assert prev2 is not None
    assert prev2["tr"] == 100.0

    # clear
    store2.clear()
    assert store2.get_closest_to_24h_ago("key1") is None


def test_history_storage_dedup(tetr_chercher_modules, tmp_path):
    _, _, history_mod = tetr_chercher_modules
    store = history_mod.HistoryStorage(tmp_path / "h.json")

    t = time.time()
    store.record("k", {"a": 1}, now=t)
    store.record("k", {"a": 2}, now=t + 5.0)  # within 30s dedup window

    # only one entry
    entries = store._data["k"]
    assert len(entries) == 1
    assert entries[0][1]["a"] == 1


def test_history_storage_trims_old(tetr_chercher_modules, tmp_path):
    _, _, history_mod = tetr_chercher_modules
    store = history_mod.HistoryStorage(tmp_path / "h.json")

    now = time.time()
    # record an entry 72h ago (beyond 48h window)
    store.record("k", {"old": True}, now=now - 259200.0)
    # record a recent entry
    store.record("k", {"new": True}, now=now)

    entries = store._data["k"]
    # old entry should be trimmed
    assert len(entries) == 1
    assert entries[0][1]["new"] is True


# ── Matchers ─────────────────────────────────────────────────────────────


def test_command_matchers_use_command_groups(tetr_chercher_modules):
    module, _, _ = tetr_chercher_modules

    def command_sets(matcher):
        sets = []
        for checker in matcher.rule.checkers:
            call = getattr(checker, "call", None)
            cmds = getattr(call, "cmds", None)
            if cmds is not None:
                sets.append({tuple(cmd) for cmd in cmds})
        return sets

    query_commands = command_sets(module.query_matcher)[0]
    assert ("tetr",) in query_commands
    assert ("TETR",) in query_commands
    assert ("tetR",) in query_commands
    assert ("TtD", "tEtR") in query_commands
    assert command_sets(module.bind_cmd) == [
        {
            ("tetr", "bind "),
        }
    ]


# ── Bind command ─────────────────────────────────────────────────────────


def test_handle_bind_saves_username(tetr_chercher_modules, tmp_path, monkeypatch):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    captured: dict[str, str] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    monkeypatch.setattr(module.bind_cmd, "finish", fake_finish)

    asyncio.run(
        module._handle_bind(
            SimpleNamespace(get_user_id=lambda: 12345),
            SimpleNamespace(extract_plain_text=lambda: "trytodupe"),
        )
    )

    assert captured == {"message": "✅ 绑定成功！"}
    assert module.user_storage.get_single_user("12345") == "trytodupe"


# ── Query: no binding ───────────────────────────────────────────────────


_EXPECTED_MISSING_BINDING_NOTE = (
    "❌ 请先绑定账号：ttd tetr bind <id>.\n\n"
    "你说得对，TETR.IO 是一款由 osk 开发的免费在线多人俄罗斯方块游戏，于 2020 年 3 月发布。"
    "它以现代美术风格、流畅的操作手感和高竞技性著称，核心特色是拥有名为 "
    "TETRA LEAGUE 的排位匹配系统，让全球玩家能实时对战。\n"
    "游戏支持 Windows、macOS 和 Linux，可直接在浏览器游玩或下载桌面客户端。"
    "模式涵盖排位 1v1、爬楼“QUICK PLAY”，以及 40 行、两分钟闪电战等单机挑战。"
)


def test_missing_binding_note_is_hardcoded(tetr_chercher_modules):
    module, _, _ = tetr_chercher_modules
    assert module.MISSING_BINDING_NOTE == _EXPECTED_MISSING_BINDING_NOTE


def test_handle_query_requires_binding(tetr_chercher_modules, tmp_path, monkeypatch):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    captured: dict[str, str] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    monkeypatch.setattr(module.query_matcher, "finish", fake_finish)

    asyncio.run(
        module.handle_query(SimpleNamespace(get_user_id=lambda: 12345), module.query_matcher)
    )

    assert captured == {"message": _EXPECTED_MISSING_BINDING_NOTE}


# ── Query: full stats format ─────────────────────────────────────────────

_FAKE_USER_DATA = {
    "username": "trytodupe",
    "tr": 1234.56,
    "v": 3.21,
    "rank": "S",
    "gl_standing": 1234,
    "country": "US",
    "country_rank": 56,
    "sprint": 12.345,
    "blitz": 6789,
    "zen_score": 42,
    "zen_level": 7,
    "xp": 9999,
    "playtime": 3661,
}


def _expected_level(xp: int) -> int:
    if xp <= 0:
        return 1
    return math.floor((xp / 500) ** 0.6 + xp / (5000 + max(0, xp - 4_000_000) / 5000) + 1)


def test_handle_query_formats_bound_user_stats(tetr_chercher_modules, tmp_path, monkeypatch):
    module, storage, history_mod = tetr_chercher_modules
    module.history_storage = history_mod.HistoryStorage(tmp_path / "history.json")
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "trytodupe")

    captured: dict[str, str] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    async def fake_fetch_user_data(username: str):
        assert username == "trytodupe"
        return _FAKE_USER_DATA.copy()

    monkeypatch.setattr(module.query_matcher, "finish", fake_finish)
    monkeypatch.setattr(module, "fetch_user_data", fake_fetch_user_data)

    asyncio.run(
        module.handle_query(SimpleNamespace(get_user_id=lambda: 12345), module.query_matcher)
    )

    message = captured["message"]
    assert message.startswith("trytodupe的个人信息—TETR.IO")
    assert "123.45" not in message
    assert "1,234.56 TR±3.21, S段" in message
    assert "#1,234" in message
    assert "US #56" in message
    assert f"9,999 Exp ( Lv.{_expected_level(9999)} ) 玩家经验" in message
    assert "12.345s 40L成绩" in message
    assert "6,789 Blitz成绩" in message
    assert "42 ( Lv.7 ) Zen分数" in message
    assert "1 小时 1 分钟 1 秒" in message


# ── Query: 24h diff ──────────────────────────────────────────────────────


def test_handle_query_diff_24h(tetr_chercher_modules, tmp_path, monkeypatch):
    module, storage, history_mod = tetr_chercher_modules
    module.history_storage = history_mod.HistoryStorage(tmp_path / "history.json")
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "trytodupe")

    captured: dict[str, str] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    async def fake_fetch_user_data(username: str):
        return _FAKE_USER_DATA.copy()

    monkeypatch.setattr(module.query_matcher, "finish", fake_finish)
    monkeypatch.setattr(module, "fetch_user_data", fake_fetch_user_data)

    # record a snapshot from 24h ago with a lower TR
    old_data = _FAKE_USER_DATA.copy()
    old_data["tr"] = 1100.00
    old_data["xp"] = 9000
    old_data["gl_standing"] = 2000
    old_data["playtime"] = 3000
    hist_key = "12345_trytodupe"
    module.history_storage.record(hist_key, old_data, now=time.time() - 86400.0)

    asyncio.run(
        module.handle_query(SimpleNamespace(get_user_id=lambda: 12345), module.query_matcher)
    )

    message = captured["message"]
    # TR diff: 1234.56 - 1100.00 = 134.56
    assert "(↑134.56)" in message
    # XP diff: 9999 - 9000 = 999
    assert "(+999)" in message
    # standing diff: 1234 - 2000 = -766, improvement → (↑766)
    assert "(↑766)" in message
    # playtime diff: 3661 - 3000 = 661
    assert "(+661)" in message


# ── Query: no data (unranked) ────────────────────────────────────────────


def test_handle_query_unranked_shows_placeholder(tetr_chercher_modules, tmp_path, monkeypatch):
    module, storage, history_mod = tetr_chercher_modules
    module.history_storage = history_mod.HistoryStorage(tmp_path / "history.json")
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "newplayer")

    captured: dict[str, str] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    async def fake_fetch_user_data(username: str):
        return {
            "username": "newplayer",
            "tr": -1,
            "v": 0,
            "rank": "Z",
            "gl_standing": -1,
            "country": "HK",
            "country_rank": -1,
            "sprint": None,
            "blitz": None,
            "zen_score": 0,
            "zen_level": 0,
            "xp": 100,
            "playtime": 0,
        }

    monkeypatch.setattr(module.query_matcher, "finish", fake_finish)
    monkeypatch.setattr(module, "fetch_user_data", fake_fetch_user_data)

    asyncio.run(
        module.handle_query(SimpleNamespace(get_user_id=lambda: 12345), module.query_matcher)
    )

    message = captured["message"]
    assert "暂未进行排位赛" in message
    assert "无40L数据" in message
    assert "无BLITZ数据" in message
    assert "无ZEN数据" in message
    assert f"100 Exp ( Lv.{_expected_level(100)} ) 玩家经验" in message


# ── Query: failure reasons ───────────────────────────────────────────────


_EXPECTED_PLAYER_NOT_FOUND_NOTE = (
    "玩家不存在或未注册。\n"
    "TETR.IO 是一款由 osk 开发的免费在线多人俄罗斯方块游戏，于 2020 年 3 月发布。"
    "它以现代美术风格、流畅的操作手感和高竞技性著称，核心特色是拥有名为 "
    "TETRA LEAGUE 的排位匹配系统，让全球玩家能实时对战。\n"
    "游戏支持 Windows、macOS 和 Linux，可直接在浏览器游玩或下载桌面客户端。"
    "模式涵盖排位 1v1、爬楼“QUICK PLAY”，以及 40 行、两分钟闪电战等单机挑战。"
)


def test_player_not_found_note_is_hardcoded(tetr_chercher_modules):
    module, _, _ = tetr_chercher_modules
    assert module.PLAYER_NOT_FOUND_NOTE == _EXPECTED_PLAYER_NOT_FOUND_NOTE


def test_handle_query_returns_player_not_found_note(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    captured: dict[str, str] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    async def fake_fetch_user_data(username: str):
        raise module.TetrQueryError("user_not_found", "No such user!")

    monkeypatch.setattr(module.query_matcher, "finish", fake_finish)
    monkeypatch.setattr(module, "fetch_user_data", fake_fetch_user_data)

    asyncio.run(
        module.handle_query(
            SimpleNamespace(get_user_id=lambda: 12345),
            module.query_matcher,
            "missing-player",
        )
    )

    assert captured == {"message": _EXPECTED_PLAYER_NOT_FOUND_NOTE}


@pytest.mark.parametrize(
    ("kind", "reason", "expected"),
    [
        ("invalid_request", "用户名参数无效", "❌ 查询失败：用户名参数无效"),
        ("rate_limited", "Too many requests", "❌ 查询失败：Too many requests"),
        ("service_error", "HTTP 503", "❌ 查询失败：HTTP 503"),
        ("timeout", "查询超时", "❌ 查询失败：查询超时"),
    ],
)
def test_handle_query_returns_failure_reason(
    tetr_chercher_modules, tmp_path, monkeypatch, kind, reason, expected
):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    captured: dict[str, str] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    async def fake_fetch_user_data(username: str):
        raise module.TetrQueryError(kind, reason)

    monkeypatch.setattr(module.query_matcher, "finish", fake_finish)
    monkeypatch.setattr(module, "fetch_user_data", fake_fetch_user_data)

    asyncio.run(
        module.handle_query(
            SimpleNamespace(get_user_id=lambda: 12345),
            module.query_matcher,
            "some-player",
        )
    )

    assert captured == {"message": expected}


class _FakeResponse:
    def __init__(self, status_code: int, payload=None, invalid_json: bool = False):
        self.status_code = status_code
        self.payload = payload
        self.invalid_json = invalid_json

    def json(self):
        if self.invalid_json:
            raise ValueError("invalid JSON")
        return self.payload


class _FakeAsyncClient:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url: str):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _install_fake_client(monkeypatch, module, outcomes):
    def make_client(**kwargs):
        return _FakeAsyncClient(outcomes)

    monkeypatch.setattr(module.httpx, "AsyncClient", make_client)


def _summary_payload():
    return {
        "success": True,
        "data": {
            "40l": {
                "record": {
                    "user": {"username": "trytodupe", "country": "HK"},
                    "results": {"stats": {"finaltime": 12345}},
                }
            },
            "blitz": {"record": {"results": {"stats": {"score": 6789}}}},
            "league": {
                "tr": 1234.56,
                "v": 3.21,
                "rank": "s",
                "standing": 1234,
                "standing_local": 56,
            },
            "achievements": [{"n": "xp", "v": 9999}],
            "zen": {"score": 42, "level": 7},
        },
    }


@pytest.mark.parametrize(
    ("response", "kind", "reason"),
    [
        (
            _FakeResponse(
                404,
                {"success": False, "error": {"msg": "No such user!"}},
            ),
            "user_not_found",
            "No such user!",
        ),
        (
            _FakeResponse(
                422,
                {"success": False, "error": {"msg": "invalid user param"}},
            ),
            "invalid_request",
            "invalid user param",
        ),
        (
            _FakeResponse(429, {"success": False}),
            "rate_limited",
            "TETR.IO 接口限流，请稍后重试",
        ),
        (
            _FakeResponse(
                503,
                {"success": False, "error": {"msg": "maintenance"}},
            ),
            "service_error",
            "maintenance",
        ),
        (
            _FakeResponse(
                200,
                {"success": False, "error": {"msg": "upstream failure"}},
            ),
            "api_error",
            "upstream failure",
        ),
        (
            _FakeResponse(
                200,
                {"success": False, "error": {"msg": "account no longer exists"}},
            ),
            "user_not_found",
            "account no longer exists",
        ),
        (_FakeResponse(200, invalid_json=True), "invalid_response", "TETR.IO 返回数据无法解析"),
        (
            _FakeResponse(200, {"success": True, "data": {}}),
            "invalid_response",
            "TETR.IO 返回数据缺少玩家信息",
        ),
    ],
)
def test_fetch_user_data_preserves_failure_reason(
    tetr_chercher_modules, monkeypatch, response, kind, reason
):
    module, _, _ = tetr_chercher_modules
    _install_fake_client(monkeypatch, module, [response])

    with pytest.raises(module.TetrQueryError) as exc_info:
        asyncio.run(module.fetch_user_data("missing-player"))

    assert exc_info.value.kind == kind
    assert exc_info.value.reason == reason


@pytest.mark.parametrize(
    ("exception", "kind"),
    [
        (httpx.TimeoutException("timed out"), "timeout"),
        (httpx.ConnectError("connection refused"), "network_error"),
    ],
)
def test_fetch_user_data_preserves_transport_failure(
    tetr_chercher_modules, monkeypatch, exception, kind
):
    module, _, _ = tetr_chercher_modules
    _install_fake_client(monkeypatch, module, [exception])

    with pytest.raises(module.TetrQueryError) as exc_info:
        asyncio.run(module.fetch_user_data("trytodupe"))

    assert exc_info.value.kind == kind
    assert exc_info.value.reason


def test_fetch_user_data_does_not_fail_when_playtime_fetch_fails(
    tetr_chercher_modules, monkeypatch
):
    module, _, _ = tetr_chercher_modules
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, _summary_payload()), httpx.ConnectError("info unavailable")],
    )

    data = asyncio.run(module.fetch_user_data("trytodupe"))

    assert data is not None
    assert data["username"] == "trytodupe"
    assert data["playtime"] == 0


def test_fetch_user_data_rejects_empty_username(tetr_chercher_modules):
    module, _, _ = tetr_chercher_modules

    with pytest.raises(module.TetrQueryError) as exc_info:
        asyncio.run(module.fetch_user_data("   "))

    assert exc_info.value.kind == "invalid_request"
    assert exc_info.value.reason == "用户名不能为空"


def test_fetch_user_data_falls_back_to_user_profile_when_40l_record_missing(
    tetr_chercher_modules, monkeypatch
):
    module, _, _ = tetr_chercher_modules
    no_40l_summary = {
        "success": True,
        "data": {
            "40l": {"record": None},
            "league": {"tr": 20000.0, "v": 45.0, "rank": "u", "standing": 500, "standing_local": 20},
            "zen": {"score": 10, "level": 2},
        },
    }
    user_profile = {
        "success": True,
        "data": {"_id": "abc", "username": "reimo", "country": "CN", "gametime": 3600.0},
    }
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, no_40l_summary), _FakeResponse(200, user_profile)],
    )

    data = asyncio.run(module.fetch_user_data("reimo"))
    assert data["username"] == "reimo"
    assert data["country"] == "CN"
    assert data["sprint"] is None
    assert data["playtime"] == 3600.0


def test_fetch_one_with_retry_skips_retries_for_user_not_found(
    tetr_chercher_modules, monkeypatch
):
    module, _, _ = tetr_chercher_modules
    calls = 0

    async def fake_fetch(username: str):
        nonlocal calls
        calls += 1
        raise module.TetrQueryError("user_not_found", "No such user!")

    monkeypatch.setattr(module, "fetch_user_data", fake_fetch)
    assert asyncio.run(module._fetch_one_with_retry("ghost_user")) is None
    assert calls == 1


# ── Recent Tetra League (tetl) ───────────────────────────────────────────


def _league_entry(
    *,
    record_id: str = "rec1",
    ts: str = "2026-11-21T15:51:14.013Z",
    result: str = "victory",
    leaderboard: list[dict],
    otherusers: list[dict],
    league: dict,
    rounds: list[list[dict]] | None = None,
) -> dict:
    return {
        "_id": record_id,
        "ts": ts,
        "otherusers": otherusers,
        "results": {"leaderboard": leaderboard, "rounds": rounds or []},
        "extras": {"league": league, "result": result},
    }


def _victory_entry() -> dict:
    return _league_entry(
        record_id="rec_win",
        ts="2026-11-21T15:51:14.013Z",
        result="victory",
        leaderboard=[
            {
                "id": "self_id",
                "username": "fluctuate",
                "wins": 7,
                "stats": {
                    "apm": 100.30157,
                    "pps": 2.49268,
                    "vsscore": 207.40874,
                },
            },
            {
                "id": "opp_id",
                "username": "iamnewblol",
                "wins": 1,
                "stats": {
                    "apm": 80.63198,
                    "pps": 1.87171,
                    "vsscore": 165.35751,
                },
            },
        ],
        otherusers=[{"id": "opp_id", "username": "iamnewblol"}],
        league={
            "self_id": [
                {"tr": 20472.7968, "rd": 92.5720, "rank": "u"},
                {"tr": 20636.9774, "rd": 90.0910, "rank": "u"},
            ],
            "opp_id": [
                {"tr": 20666.9753, "rd": 60.8542, "rank": "u"},
                {"tr": 20597.9380, "rd": 60.8530, "rank": "u"},
            ],
        },
        rounds=[
            [{"id": "self_id", "lifetime": 200000}, {"id": "opp_id", "lifetime": 199500}],
            [{"id": "self_id", "lifetime": 174282}, {"id": "opp_id", "lifetime": 174000}],
        ],
    )


def _defeat_entry() -> dict:
    # Winner is listed first in TETR.IO leaderboard even when queried user lost.
    return _league_entry(
        record_id="rec_loss",
        ts="2026-11-20T12:00:00.000Z",
        result="defeat",
        leaderboard=[
            {
                "id": "opp2_id",
                "username": "yetthechild",
                "wins": 7,
                "stats": {"apm": 110.5, "pps": 2.8, "vsscore": 220.0},
            },
            {
                "id": "self_id",
                "username": "fluctuate",
                "wins": 3,
                "stats": {"apm": 95.25, "pps": 2.4, "vsscore": 190.5},
            },
        ],
        otherusers=[{"id": "opp2_id", "username": "yetthechild"}],
        league={
            "opp2_id": [
                {"tr": 21296.06, "rd": 61.39, "rank": "u"},
                {"tr": 21331.75, "rd": 61.47, "rank": "u"},
            ],
            "self_id": [
                {"tr": 20483.68, "rd": 97.87, "rank": "u"},
                {"tr": 20298.78, "rd": 95.25, "rank": "ss"},
            ],
        },
    )


def test_tetl_matcher_aliases_and_boundary_rule(tetr_chercher_modules):
    from nonebot.adapters.onebot.v11 import Message
    from nonebot.rule import TrieRule

    module, _, _ = tetr_chercher_modules

    tetl_commands = None
    for checker in module.tetl_matcher.rule.checkers:
        call = getattr(checker, "call", None)
        cmds = getattr(call, "cmds", None)
        if cmds is not None:
            tetl_commands = {tuple(cmd) for cmd in cmds}
            break

    assert tetl_commands is not None
    assert ("tetl",) in tetl_commands
    assert ("TETL",) in tetl_commands
    assert ("TtD", "tEtL") in tetl_commands

    async def check_boundary(arg_text: str, whitespace: str | None) -> bool:
        arg_msg = Message(arg_text) if arg_text else Message()
        return await module._tetl_arg_boundary_rule(
            cmd_arg=arg_msg,
            cmd_whitespace=whitespace,
        )

    assert asyncio.run(check_boundary("", None)) is True
    assert asyncio.run(check_boundary("fluctuate", " ")) is True
    assert asyncio.run(check_boundary("#7", None)) is True
    assert asyncio.run(check_boundary("#7 fluctuate", None)) is True
    assert asyncio.run(check_boundary("foo", None)) is False

    # Verify TrieRule matches tetl separately from tetr using active command_start.
    cmd_start = next(iter(nonebot.get_driver().config.command_start), "")
    event = SimpleNamespace(
        get_type=lambda: "message",
        get_message=lambda: Message(f"{cmd_start}tetl#7 fluctuate"),
    )
    state: dict = {}
    parsed = TrieRule.get_value(SimpleNamespace(), event, state)
    assert parsed["command"] == ("tetl",)
    assert parsed["command_arg"].extract_plain_text() == "#7 fluctuate"


@pytest.mark.parametrize(
    ("raw_args", "expected_count", "expected_username"),
    [
        ("", 1, None),
        ("   ", 1, None),
        ("fluctuate", 1, "fluctuate"),
        ("#7", 7, None),
        ("#7 fluctuate", 7, "fluctuate"),
        ("  #1   Fluctuate  ", 1, "Fluctuate"),
        ("#50 player_1", 50, "player_1"),
    ],
)
def test_parse_tetl_args_valid(tetr_chercher_modules, raw_args, expected_count, expected_username):
    module, _, _ = tetr_chercher_modules
    parsed = module.parse_tetl_args(raw_args)
    assert parsed.count == expected_count
    assert parsed.username == expected_username


@pytest.mark.parametrize("raw_args", ["#", "#0", "#-3", "#51", "#abc", "#7x"])
def test_parse_tetl_args_rejects_invalid_count(tetr_chercher_modules, raw_args):
    module, _, _ = tetr_chercher_modules
    with pytest.raises(module.TetrQueryError) as exc_info:
        module.parse_tetl_args(raw_args)
    assert exc_info.value.kind == "invalid_request"


@pytest.mark.parametrize(
    ("raw_ts", "now_iso", "expected"),
    [
        (
            "2026-11-22T06:00:00Z",
            "2026-11-22T14:00:23+08:00",
            "2026-11-22 14:00 (-23s)",
        ),
        (
            "2026-11-22T05:55:00Z",
            "2026-11-22T14:00:00+08:00",
            "2026-11-22 13:55 (-5m)",
        ),
        (
            "2026-11-21T15:51:14.013Z",
            "2026-11-22T12:10:00+08:00",
            "2026-11-21 23:51 (-12h)",
        ),
        (
            "2026-11-21T06:00:00Z",
            "2026-11-22T14:00:00+08:00",
            "2026-11-21 14:00 (-1d)",
        ),
        (
            "2026-10-29T06:00:00Z",
            "2026-11-22T14:00:00+08:00",
            "2026-10-29 14:00 (-24d)",
        ),
        (None, "2026-11-22T14:00:00+08:00", ""),
        ("invalid-ts", "2026-11-22T14:00:00+08:00", ""),
    ],
)
def test_format_match_timestamp_with_trimmed_delta(
    tetr_chercher_modules, raw_ts, now_iso, expected
):
    from datetime import datetime
    from tetr_chercher.league_recent import _format_match_timestamp

    now = datetime.fromisoformat(now_iso)
    assert _format_match_timestamp(raw_ts, now=now) == expected


@pytest.mark.parametrize(
    ("duration_ms", "expected"),
    [
        (374282, "6:14"),
        (740000, "12:20"),
        (3725000, "1:02:05"),
        (0, ""),
        (None, ""),
    ],
)
def test_format_match_duration(tetr_chercher_modules, duration_ms, expected):
    from tetr_chercher.league_recent import _format_match_duration

    assert _format_match_duration(duration_ms) == expected


def test_tetl_single_match_formats_exact_template(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from datetime import datetime
    from tetr_chercher import league_recent

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "fluctuate")

    fixed_now = datetime.fromisoformat("2026-11-22T14:16:00+08:00")
    monkeypatch.setattr(
        module,
        "format_single_league_match",
        lambda match: league_recent.format_single_league_match(match, now=fixed_now),
    )

    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, {"success": True, "data": {"entries": [_victory_entry()]}})],
    )

    captured: dict[str, object] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    monkeypatch.setattr(module.tetl_matcher, "finish", fake_finish)

    bot = SimpleNamespace(self_id="99999")
    event = SimpleNamespace(get_user_id=lambda: 12345)
    asyncio.run(module.handle_tetl_query(bot, event, module.tetl_matcher, ""))

    expected = (
        "玩家 fluctuate 最近在 TETR.IO 的排位赛记录：\n"
        "比赛时间：2026-11-21 23:51 (-14h) 用时 6:14\n"
        "\n"
        "fluctuate U段\n"
        "20636.98TR (±90.09)\n"
        "vs\n"
        "iamnewblol U段\n"
        "20597.94TR (±60.85)\n"
        "7 - 1 获胜 （FT7）\n"
        "\n"
        "己方本场数据：\n"
        "100.30APM 2.49PPS 207.41VS分数 (+164.18TR)\n"
        "对方本场数据：\n"
        "80.63APM 1.87PPS 165.36VS分数 (-69.04TR)"
    )
    assert captured["message"] == expected


def test_tetl_single_match_defeat_preserves_queried_player_perspective(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, {"success": True, "data": {"entries": [_defeat_entry()]}})],
    )

    captured: dict[str, object] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    monkeypatch.setattr(module.tetl_matcher, "finish", fake_finish)

    bot = SimpleNamespace(self_id="99999")
    event = SimpleNamespace(get_user_id=lambda: 12345)
    asyncio.run(module.handle_tetl_query(bot, event, module.tetl_matcher, "fluctuate"))

    message = str(captured["message"])
    assert (
        "fluctuate SS段\n20298.78TR (±95.25)\nvs\nyetthechild U段\n21331.75TR (±61.47)"
        in message
    )
    assert "3 - 7 落败 （FT7）" in message
    assert "己方本场数据：\n95.25APM 2.40PPS 190.50VS分数 (-184.90TR)" in message
    assert "对方本场数据：\n110.50APM 2.80PPS 220.00VS分数 (+35.69TR)" in message


def test_tetl_handles_dq_null_stats_and_unranked_players(tetr_chercher_modules):
    from tetr_chercher.league_recent import format_single_league_match, parse_recent_league_entry

    entry = _league_entry(
        record_id="rec_dq",
        result="dqvictory",
        leaderboard=[
            {
                "id": "self_id",
                "username": "fluctuate",
                "wins": 2,
                "stats": {"apm": None, "pps": None, "vsscore": None},
            },
            {
                "id": "opp_id",
                "username": "rookie",
                "wins": 0,
                "stats": {"apm": 0, "pps": 0, "vsscore": 0},
            },
        ],
        otherusers=[{"id": "opp_id", "username": "rookie"}],
        league={
            "self_id": [
                {"tr": -1, "rd": 120.0, "rank": "z"},
                {"tr": 18500.0, "rd": 95.0, "rank": "s+"},
            ],
            "opp_id": [
                {"tr": None, "rd": 250.0, "rank": "z"},
                {"tr": None, "rd": 230.0, "rank": "z"},
            ],
        },
    )

    parsed = parse_recent_league_entry(entry, "fluctuate")
    text = format_single_league_match(parsed)
    assert "fluctuate S+段\n18500.00TR (±95.00)" in text
    assert "rookie 未定级" in text
    assert "2 - 0 对手弃权判胜" in text
    assert "FT2" not in text
    assert "-APM -PPS -VS分数 (定级)" in text
    assert "0.00APM 0.00PPS 0.00VS分数" in text


def test_tetl_multi_match_sends_group_forward_msg(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from nonebot.adapters.onebot.v11 import GroupMessageEvent

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "fluctuate")

    requested_urls: list[str] = []

    class _RecordingClient(_FakeAsyncClient):
        async def get(self, url: str):
            requested_urls.append(url)
            return await super().get(url)

    def make_client(**kwargs):
        return _RecordingClient(
            [
                _FakeResponse(
                    200,
                    {
                        "success": True,
                        "data": {"entries": [_victory_entry(), _defeat_entry()]},
                    },
                )
            ]
        )

    monkeypatch.setattr(module.httpx, "AsyncClient", make_client)

    api_calls: list[tuple[str, dict]] = []

    async def fake_call_api(api: str, **kwargs):
        api_calls.append((api, kwargs))
        return {"message_id": 1}

    finish_calls: list[object] = []

    async def fake_finish(message=None, **kwargs):
        finish_calls.append(message)

    monkeypatch.setattr(module.tetls_matcher, "finish", fake_finish)

    bot = SimpleNamespace(self_id="99999", call_api=fake_call_api)
    event = GroupMessageEvent.model_validate(
        {
            "time": 1700000000,
            "self_id": 99999,
            "post_type": "message",
            "sub_type": "normal",
            "user_id": 12345,
            "group_id": 54321,
            "message_type": "group",
            "message_id": 1,
            "message": [{"type": "text", "data": {"text": "tetls#7"}}],
            "raw_message": "tetls#7",
            "font": 0,
            "sender": {"user_id": 12345, "nickname": "tester"},
        }
    )

    asyncio.run(module.handle_tetls_query(bot, event, module.tetls_matcher, "#7"))

    assert requested_urls == [
        "https://ch.tetr.io/api/users/fluctuate/records/league/recent?limit=7"
    ]
    assert len(api_calls) == 1
    api_name, payload = api_calls[0]
    assert api_name == "send_group_forward_msg"
    assert payload["group_id"] == 54321
    nodes = payload["messages"]
    assert len(nodes) == 3  # 1 summary + 2 matches
    assert all(node["type"] == "node" and node["data"]["uin"] == "99999" for node in nodes)
    assert "最近在 TETR.IO 的 2 场排位赛记录（请求 7 场，共找到 2 场）" in nodes[0]["data"]["content"]
    assert "战绩：1 胜 1 负 | TR 变化：-20.72TR" in nodes[0]["data"]["content"]
    assert nodes[1]["data"]["content"].startswith("#1\n比赛时间：2026-11-21 23:51 (-")
    assert " 用时 6:14\n\n" in nodes[1]["data"]["content"]
    assert "7 - 1 获胜 （FT7）" in nodes[1]["data"]["content"]
    assert nodes[2]["data"]["content"].startswith("#2\n比赛时间：2026-11-20 20:00 (-")
    assert " 用时 " not in nodes[2]["data"]["content"]
    assert "3 - 7 落败 （FT7）" in nodes[2]["data"]["content"]
    assert finish_calls == [None]


def test_tetl_multi_match_private_forward_and_fallback_on_failure(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from nonebot.adapters.onebot.v11 import PrivateMessageEvent

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    _install_fake_client(
        monkeypatch,
        module,
        [
            _FakeResponse(
                200,
                {"success": True, "data": {"entries": [_victory_entry(), _defeat_entry()]}},
            )
        ],
    )

    api_calls: list[tuple[str, dict]] = []

    async def failing_call_api(api: str, **kwargs):
        api_calls.append((api, kwargs))
        raise RuntimeError("forward rejected")

    captured: dict[str, object] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    monkeypatch.setattr(module.tetls_matcher, "finish", fake_finish)

    bot = SimpleNamespace(self_id="99999", call_api=failing_call_api)
    event = PrivateMessageEvent.model_validate(
        {
            "time": 1700000000,
            "self_id": 99999,
            "post_type": "message",
            "sub_type": "friend",
            "user_id": 12345,
            "message_type": "private",
            "message_id": 2,
            "message": [{"type": "text", "data": {"text": "tetls#2 fluctuate"}}],
            "raw_message": "tetls#2 fluctuate",
            "font": 0,
            "sender": {"user_id": 12345, "nickname": "tester"},
        }
    )

    asyncio.run(module.handle_tetls_query(bot, event, module.tetls_matcher, "#2 fluctuate"))

    assert len(api_calls) == 1
    assert api_calls[0][0] == "send_private_forward_msg"
    assert api_calls[0][1]["user_id"] == 12345
    fallback = str(captured["message"])
    assert "玩家 fluctuate 最近在 TETR.IO 的 2 场排位赛记录：" in fallback
    assert "7 - 1 获胜 （FT7）" in fallback
    assert "3 - 7 落败 （FT7）" in fallback


def test_tetl_empty_records_and_unbound_and_not_found(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.tetl_matcher, "finish", fake_finish)
    bot = SimpleNamespace(self_id="99999")
    event = SimpleNamespace(get_user_id=lambda: 12345)

    # 1. Unbound user
    asyncio.run(module.handle_tetl_query(bot, event, module.tetl_matcher, ""))
    assert captured[-1] == _EXPECTED_MISSING_BINDING_NOTE

    # 2. Empty league records
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, {"success": True, "data": {"entries": []}})],
    )
    asyncio.run(module.handle_tetl_query(bot, event, module.tetl_matcher, "freshplayer"))
    assert captured[-1] == "玩家 freshplayer 暂无排位赛记录。"

    # 3. 404 user not found reuses PLAYER_NOT_FOUND_NOTE
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(404, {"success": False, "error": {"msg": "No such user!"}})],
    )
    asyncio.run(module.handle_tetl_query(bot, event, module.tetl_matcher, "ghost"))
    assert captured[-1] == _EXPECTED_PLAYER_NOT_FOUND_NOTE


# ── RD Decay Status (tetrd) ──────────────────────────────────────────────


def test_tetrd_matcher_aliases_and_trie_precedence(tetr_chercher_modules):
    from nonebot.adapters.onebot.v11 import Message
    from nonebot.rule import TrieRule

    module, _, _ = tetr_chercher_modules

    tetrd_commands = None
    force_ws = None
    for checker in module.tetrd_matcher.rule.checkers:
        call = getattr(checker, "call", None)
        cmds = getattr(call, "cmds", None)
        if cmds is not None:
            tetrd_commands = {tuple(cmd) for cmd in cmds}
            force_ws = getattr(call, "force_whitespace", None)
            break

    assert tetrd_commands is not None
    assert ("tetrd",) in tetrd_commands
    assert ("TETRD",) in tetrd_commands
    assert ("TtD", "tEtRd") in tetrd_commands
    assert force_ws is True

    cmd_start = next(iter(nonebot.get_driver().config.command_start), "")
    event = SimpleNamespace(
        get_type=lambda: "message",
        get_message=lambda: Message(f"{cmd_start}tetrd fluctuate"),
    )
    state: dict = {}
    parsed = TrieRule.get_value(SimpleNamespace(), event, state)
    assert parsed["command"] == ("tetrd",)
    assert parsed["command_arg"].extract_plain_text() == "fluctuate"


@pytest.mark.parametrize(
    ("target_iso", "now_iso", "expected"),
    [
        ("2026-11-21T23:51:14+08:00", "2026-11-25T00:00:00+08:00", "-3d"),
        ("2026-11-24T12:00:00+08:00", "2026-11-25T00:00:00+08:00", "-12h"),
        ("2026-11-24T23:55:00+08:00", "2026-11-25T00:00:00+08:00", "-5m"),
        ("2026-11-24T23:59:37+08:00", "2026-11-25T00:00:00+08:00", "-23s"),
        ("2026-11-25T00:00:23+08:00", "2026-11-25T00:00:00+08:00", "+23s"),
        ("2026-11-25T00:05:00+08:00", "2026-11-25T00:00:00+08:00", "+5m"),
        ("2026-11-25T01:20:00+08:00", "2026-11-25T00:00:00+08:00", "+1h"),
        ("2026-11-28T23:51:14+08:00", "2026-11-25T00:00:00+08:00", "+3d"),
        ("2026-12-08T21:51:14+08:00", "2026-11-25T00:00:00+08:00", "+13d"),
    ],
)
def test_format_signed_time_delta(tetr_chercher_modules, target_iso, now_iso, expected):
    from datetime import datetime
    from tetr_chercher.rd_decay import format_signed_time_delta

    target = datetime.fromisoformat(target_iso)
    now = datetime.fromisoformat(now_iso)
    assert format_signed_time_delta(target, now) == expected


def test_tetrd_formats_grace_period_sample(tetr_chercher_modules, tmp_path, monkeypatch):
    from datetime import datetime
    from tetr_chercher import rd_decay

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "fluctuate")

    fixed_now = datetime.fromisoformat("2026-11-25T00:00:00+08:00")
    monkeypatch.setattr(
        module,
        "format_rd_decay_status",
        lambda status: rd_decay.format_rd_decay_status(status, now=fixed_now),
    )

    summary_payload = {
        "success": True,
        "data": {
            "40l": {"record": {"user": {"username": "fluctuate"}}},
            "league": {
                "gamesplayed": 219,
                "tr": 20636.97738480947,
                "rd": 90.09096339346212,
                "rank": "u",
                "decaying": False,
            },
        },
    }
    _install_fake_client(
        monkeypatch,
        module,
        [
            _FakeResponse(200, summary_payload),
            _FakeResponse(200, {"success": True, "data": {"entries": [_victory_entry()]}}),
        ],
    )

    captured: dict[str, object] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    monkeypatch.setattr(module.tetrd_matcher, "finish", fake_finish)
    event = SimpleNamespace(get_user_id=lambda: 12345)
    asyncio.run(module.handle_tetrd_query(event, module.tetrd_matcher, ""))

    expected = (
        "玩家 fluctuate 的 TETR.IO 排位 RD 状态：\n"
        "\n"
        "fluctuate U段\n"
        "20636.98TR (±90.09)\n"
        "当前状态：未衰减（7天宽限期内）\n"
        "\n"
        "最近排位：2026-11-21 23:51 (-3d)\n"
        "开始增加：2026-11-28 23:51 (+3d)\n"
        "预计隐藏段位 (RD>100)：2026-12-08 21:51 (+13d)"
    )
    assert captured["message"] == expected


def test_tetrd_formats_decaying_hidden_placements_and_unplayed(tetr_chercher_modules):
    from datetime import datetime
    from tetr_chercher.rd_decay import LeagueRdStatus, format_rd_decay_status

    fixed_now = datetime.fromisoformat("2026-11-25T00:00:00+08:00")

    # 1. Actively decaying with RD <= 100
    decaying_status = LeagueRdStatus(
        username="example",
        gamesplayed=50,
        tr=20636.98,
        rd=96.090963,
        rank="U",
        decaying=True,
        last_match_ts="2026-11-11T15:51:14Z",
    )
    text_decaying = format_rd_decay_status(decaying_status, now=fixed_now)
    assert "当前状态：衰减中（每天 +1.00 RD）" in text_decaying
    assert "最近排位：2026-11-11 23:51 (-13d)" in text_decaying
    assert "开始增加：2026-11-18 23:51 (-6d)" in text_decaying
    assert "预计隐藏段位 (RD>100)：2026-11-28 21:51 (+3d)" in text_decaying

    # 2. Hidden rank due to RD > 100
    hidden_status = LeagueRdStatus(
        username="example",
        gamesplayed=50,
        tr=None,
        rd=108.5,
        rank=None,
        decaying=True,
        last_match_ts="2026-10-25T15:51:14Z",
    )
    text_hidden = format_rd_decay_status(hidden_status, now=fixed_now)
    assert "example 未定级\n±108.50" in text_hidden
    assert "当前状态：衰减中（RD 已超过 100，段位已隐藏）" in text_hidden
    assert "预计隐藏段位" not in text_hidden

    # 3. In placements (< 10 games)
    placement_status = LeagueRdStatus(
        username="rookie",
        gamesplayed=4,
        tr=None,
        rd=140.25,
        rank=None,
        decaying=False,
        last_match_ts="2026-11-23T12:00:00Z",
    )
    text_placement = format_rd_decay_status(placement_status, now=fixed_now)
    assert "rookie 未定级（已完成 4/10 场定级赛）\n±140.25" in text_placement
    assert "当前状态：未衰减（7天宽限期内）" in text_placement
    assert "预计隐藏段位" not in text_placement

    # 4. No league games this season
    unplayed_status = LeagueRdStatus(
        username="fresh",
        gamesplayed=0,
        tr=None,
        rd=None,
        rank=None,
        decaying=False,
        last_match_ts=None,
    )
    assert format_rd_decay_status(unplayed_status, now=fixed_now) == "玩家 fresh 本赛季暂未进行排位赛。"


def test_tetrd_degrades_gracefully_and_handles_errors(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.tetrd_matcher, "finish", fake_finish)
    event = SimpleNamespace(get_user_id=lambda: 12345)

    # 1. Unbound user
    asyncio.run(module.handle_tetrd_query(event, module.tetrd_matcher, ""))
    assert captured[-1] == _EXPECTED_MISSING_BINDING_NOTE

    # 2. Recent match fetch fails, still renders RD summary without timestamps
    summary_payload = {
        "success": True,
        "data": {
            "40l": {"record": {"user": {"username": "fluctuate"}}},
            "league": {
                "gamesplayed": 20,
                "tr": 20000.0,
                "rd": 80.0,
                "rank": "u",
                "decaying": False,
            },
        },
    }
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, summary_payload), httpx.ConnectError("recent unavailable")],
    )
    asyncio.run(module.handle_tetrd_query(event, module.tetrd_matcher, "fluctuate"))
    msg = str(captured[-1])
    assert "fluctuate U段\n20000.00TR (±80.00)" in msg
    assert "当前状态：未衰减（7天宽限期内）" in msg
    assert "最近排位：" not in msg

    # 3. 404 reuses PLAYER_NOT_FOUND_NOTE
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(404, {"success": False, "error": {"msg": "No such user!"}})],
    )
    asyncio.run(module.handle_tetrd_query(event, module.tetrd_matcher, "ghost"))
    assert captured[-1] == _EXPECTED_PLAYER_NOT_FOUND_NOTE


# ── teth (TR history chart) ──────────────────────────────────────────────


def test_teth_matcher_aliases_and_whitespace_rule(tetr_chercher_modules):
    module, _, _ = tetr_chercher_modules
    cmd_checkers = [
        checker.call
        for checker in module.teth_matcher.rule.checkers
        if hasattr(checker.call, "cmds")
    ]
    assert len(cmd_checkers) == 1
    cmds = set(cmd_checkers[0].cmds)
    assert ("teth",) in cmds
    assert ("TETH",) in cmds
    assert ("ttd", "teth") in cmds
    assert ("TTD", "Teth") in cmds
    assert cmd_checkers[0].force_whitespace is True


def test_parse_league_flow_and_filter_recent_points(tetr_chercher_modules):
    from datetime import datetime, timezone
    from tetr_chercher.league_graph import filter_recent_points, parse_league_flow

    start_dt = datetime(2026, 9, 1, 0, 0, 0, tzinfo=timezone.utc)
    start_ms = int(start_dt.timestamp() * 1000)
    day_ms = 86_400_000

    payload = {
        "startTime": start_ms,
        "points": [
            [0, 1, 18000, 17950],
            [40 * day_ms, 2, 18500, 18600],
            [70 * day_ms, 1, 19200, 19100],
            [80 * day_ms, 1, -1, 19000],  # unranked TR filtered out
        ],
    }
    flow = parse_league_flow(payload, "example")
    assert flow.username == "example"
    assert len(flow.points) == 3
    assert [p.tr for p in flow.points] == [18000.0, 18500.0, 19200.0]

    now = datetime(2026, 11, 20, 0, 0, 0, tzinfo=timezone.utc)
    recent = filter_recent_points(flow.points, days=30, now=now)
    assert len(recent) == 1
    assert recent[0].tr == 19200.0


def test_render_league_tr_chart_produces_png_for_multi_single_and_stale_recent(
    tetr_chercher_modules,
):
    from datetime import datetime, timedelta, timezone
    from tetr_chercher.league_graph import (
        LeagueFlowData,
        LeagueFlowPoint,
        render_league_tr_chart,
    )

    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)

    # Multi-point spanning > 30d and within 30d
    multi_flow = LeagueFlowData(
        username="example",
        points=(
            LeagueFlowPoint(now - timedelta(days=200), 1, 15000.0, 14900.0),
            LeagueFlowPoint(now - timedelta(days=90), 2, 17500.0, 17600.0),
            LeagueFlowPoint(now - timedelta(days=15), 1, 18200.0, 18100.0),
            LeagueFlowPoint(now - timedelta(days=2), 1, 18950.0, 18800.0),
        ),
    )
    png_multi = render_league_tr_chart(multi_flow, now=now)
    assert png_multi.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png_multi) > 10_000

    # Single point older than 30d (exercises single-point S2 + empty recent panel)
    single_stale_flow = LeagueFlowData(
        username="rookie",
        points=(LeagueFlowPoint(now - timedelta(days=60), 1, 12000.0, 12100.0),),
    )
    png_single = render_league_tr_chart(single_stale_flow, now=now)
    assert png_single.startswith(b"\x89PNG\r\n\x1a\n")


def test_handle_teth_query_sends_image_and_handles_edge_cases(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from nonebot.adapters.onebot.v11 import MessageSegment

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.teth_matcher, "finish", fake_finish)
    event = SimpleNamespace(get_user_id=lambda: 12345)

    # 1. Unbound user
    asyncio.run(module.handle_teth_query(event, module.teth_matcher, ""))
    assert captured[-1] == _EXPECTED_MISSING_BINDING_NOTE

    # 2. Empty points -> text notice
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, {"success": True, "data": {"startTime": 0, "points": []}})],
    )
    asyncio.run(module.handle_teth_query(event, module.teth_matcher, "fresh"))
    assert captured[-1] == "玩家 fresh 本赛季暂无已定级排位赛记录。"

    # 3. Valid points -> sends image MessageSegment
    module.user_storage.add_user("12345", "bound_user")
    valid_payload = {
        "success": True,
        "data": {
            "startTime": 1_760_000_000_000,
            "points": [
                [0, 1, 19000, 18900],
                [86_400_000, 1, 19250, 19100],
            ],
        },
    }
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, valid_payload)],
    )
    asyncio.run(module.handle_teth_query(event, module.teth_matcher, ""))
    assert isinstance(captured[-1], MessageSegment)
    assert captured[-1].type == "image"

    # 4. 404 -> PLAYER_NOT_FOUND_NOTE
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(404, {"success": False, "error": {"msg": "No such user!"}})],
    )
    asyncio.run(module.handle_teth_query(event, module.teth_matcher, "ghost"))
    assert captured[-1] == _EXPECTED_PLAYER_NOT_FOUND_NOTE


def test_parse_teth_args_single_vs_and_at_segments(tetr_chercher_modules):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    from tetr_chercher.league_graph import TethQuery, TethTarget, parse_teth_args
    from tetr_chercher.query_errors import TetrQueryError

    # Single modes
    assert parse_teth_args("") == TethQuery(primary=TethTarget())
    assert parse_teth_args("Alice") == TethQuery(primary=TethTarget(username="alice"))
    assert parse_teth_args(Message([MessageSegment.at("99999")])) == TethQuery(
        primary=TethTarget(qq_id="99999")
    )

    # vs modes
    assert parse_teth_args("vs Bob") == TethQuery(
        primary=TethTarget(),
        opponent=TethTarget(username="bob"),
    )
    assert parse_teth_args(
        Message([MessageSegment.text("VS "), MessageSegment.at("88888")])
    ) == TethQuery(
        primary=TethTarget(),
        opponent=TethTarget(qq_id="88888"),
    )
    assert parse_teth_args(
        Message(
            [
                MessageSegment.at("11111"),
                MessageSegment.text(" vs "),
                MessageSegment.text("Charlie"),
            ]
        )
    ) == TethQuery(
        primary=TethTarget(qq_id="11111"),
        opponent=TethTarget(username="charlie"),
    )

    # Invalid inputs
    for bad in (
        "vs",
        "alice vs",
        "alice bob",
        "alice vs bob vs charlie",
        Message([MessageSegment.text("vs "), MessageSegment.at("all")]),
    ):
        with pytest.raises(TetrQueryError) as exc_info:
            parse_teth_args(bad)
        assert exc_info.value.kind == "invalid_request"


def test_render_league_tr_chart_supports_vs_and_partial_empty(tetr_chercher_modules):
    from datetime import datetime, timedelta, timezone
    from tetr_chercher.league_graph import (
        LeagueFlowData,
        LeagueFlowPoint,
        render_league_tr_chart,
    )

    now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
    flow_a = LeagueFlowData(
        username="alpha",
        points=(
            LeagueFlowPoint(now - timedelta(days=120), 1, 18000.0, 17900.0),
            LeagueFlowPoint(now - timedelta(days=10), 1, 19500.0, 19400.0),
            LeagueFlowPoint(now - timedelta(days=1), 1, 20100.0, 20000.0),
        ),
    )
    flow_b = LeagueFlowData(
        username="beta",
        points=(
            LeagueFlowPoint(now - timedelta(days=150), 1, 17000.0, 17100.0),
            LeagueFlowPoint(now - timedelta(days=5), 2, 18800.0, 18900.0),
        ),
    )
    flow_empty = LeagueFlowData(username="gamma", points=())

    png_both = render_league_tr_chart([flow_a, flow_b], now=now)
    assert png_both.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png_both) > 10_000

    # Partial empty: render whoever has data
    png_partial = render_league_tr_chart([flow_a, flow_empty], now=now)
    assert png_partial.startswith(b"\x89PNG\r\n\x1a\n")


def test_handle_teth_vs_flow_and_at_resolution(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "alice")
    module.user_storage.add_user("67890", "bob")

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.teth_matcher, "finish", fake_finish)
    event = SimpleNamespace(get_user_id=lambda: 12345)

    # 1. teth vs @unbound -> clear unbound target error
    asyncio.run(
        module.handle_teth_query(
            event,
            module.teth_matcher,
            Message([MessageSegment.text("vs "), MessageSegment.at("99999")]),
        )
    )
    assert captured[-1] == "❌ 目标用户尚未绑定 TETR.IO 账号。"

    # 2. teth vs @bob where bob has 0 games -> still renders chart (whoever has data)
    payload_alice = {
        "success": True,
        "data": {
            "startTime": 1_760_000_000_000,
            "points": [[0, 1, 19000, 18900], [86_400_000, 1, 19300, 19200]],
        },
    }
    payload_empty = {"success": True, "data": {"startTime": 0, "points": []}}
    _install_url_routed_client(
        monkeypatch,
        module,
        lambda url: (
            _FakeResponse(200, payload_alice)
            if "/labs/leagueflow/alice" in url
            else _FakeResponse(200, payload_empty)
            if "/labs/leagueflow/bob" in url
            else _FakeResponse(200, {"success": True, "data": {"entries": []}})
        ),
    )
    asyncio.run(
        module.handle_teth_query(
            event,
            module.teth_matcher,
            Message([MessageSegment.text("vs "), MessageSegment.at("67890")]),
        )
    )
    assert isinstance(captured[-1], MessageSegment)
    assert captured[-1].type == "image"

    # 3. Both empty -> text notice
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, payload_empty), _FakeResponse(200, payload_empty)],
    )
    asyncio.run(
        module.handle_teth_query(event, module.teth_matcher, "alice vs bob")
    )
    assert captured[-1] == "玩家 alice 与 bob 本赛季均暂无已定级排位赛记录。"

    # 4. Single @user lookup
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, payload_alice)],
    )
    asyncio.run(
        module.handle_teth_query(
            event,
            module.teth_matcher,
            Message([MessageSegment.at("67890")]),
        )
    )
    assert isinstance(captured[-1], MessageSegment)
    assert captured[-1].type == "image"


def test_parse_teth_rd_args_variants(tetr_chercher_modules):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    from tetr_chercher.league_graph import TethQuery, TethTarget, parse_teth_args

    assert parse_teth_args("rd") == TethQuery(primary=TethTarget(), metric="rd")
    assert parse_teth_args("RD Alice") == TethQuery(
        primary=TethTarget(username="alice"), metric="rd"
    )
    assert parse_teth_args("rd vs Bob") == TethQuery(
        primary=TethTarget(),
        opponent=TethTarget(username="bob"),
        metric="rd",
    )
    assert parse_teth_args(
        Message(
            [
                MessageSegment.text("rd "),
                MessageSegment.at("11111"),
                MessageSegment.text(" vs "),
                MessageSegment.at("22222"),
            ]
        )
    ) == TethQuery(
        primary=TethTarget(qq_id="11111"),
        opponent=TethTarget(qq_id="22222"),
        metric="rd",
    )


def test_build_rd_timeline_reconstructs_grace_decay_and_renders_png(
    tetr_chercher_modules,
):
    from datetime import datetime, timedelta, timezone
    from tetr_chercher.league_graph import (
        RdHistoryData,
        RdMatchSample,
        build_rd_timeline,
        render_league_rd_chart,
    )

    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    # Match 14d ago, then 10d gap (7d grace + 3d decay) -> match 4d ago -> flat to now
    hist_a = RdHistoryData(
        username="alpha",
        current_rd=88.5,
        decaying=False,
        gamesplayed=50,
        matches=(
            RdMatchSample(now - timedelta(days=14), 92.0, 90.0),
            RdMatchSample(now - timedelta(days=4), 93.0, 88.5),
        ),
    )
    tl_a = build_rd_timeline(hist_a, days=15, now=now)
    assert tl_a.match_count == 2
    assert len(tl_a.decay_spans) == 1
    span_start, span_end = tl_a.decay_spans[0]
    assert round((span_end - span_start).total_seconds() / 86400.0, 2) == 3.0

    # Player currently decaying for 4 days past grace (last match 11d ago)
    hist_b = RdHistoryData(
        username="beta",
        current_rd=102.0,
        decaying=True,
        gamesplayed=30,
        matches=(RdMatchSample(now - timedelta(days=11), 99.0, 98.0),),
    )
    tl_b = build_rd_timeline(hist_b, days=15, now=now)
    assert tl_b.match_count == 1
    assert len(tl_b.decay_spans) == 1
    b_start, b_end = tl_b.decay_spans[0]
    assert round((b_end - b_start).total_seconds() / 86400.0, 2) == 4.0

    png_single = render_league_rd_chart(hist_a, now=now)
    assert png_single.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png_single) > 10_000

    png_vs = render_league_rd_chart([hist_a, hist_b], now=now)
    assert png_vs.startswith(b"\x89PNG\r\n\x1a\n")


def test_handle_teth_rd_query_sends_image_and_handles_empty(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from nonebot.adapters.onebot.v11 import MessageSegment

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "alice")

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.teth_matcher, "finish", fake_finish)
    event = SimpleNamespace(get_user_id=lambda: 12345)

    # 1. Valid RD history -> sends image
    summary_payload = {
        "success": True,
        "data": {
            "40l": {"record": {"user": {"username": "alice"}}},
            "league": {"gamesplayed": 20, "rd": 89.5, "decaying": False, "tr": 19000.0},
        },
    }
    recent_payload = {
        "success": True,
        "data": {
            "entries": [
                {
                    "_id": "m1",
                    "ts": "2026-11-29T10:00:00.000Z",
                    "results": {
                        "leaderboard": [
                            {"id": "u1", "username": "alice", "wins": 5, "stats": {}},
                            {"id": "u2", "username": "bob", "wins": 2, "stats": {}},
                        ]
                    },
                    "extras": {
                        "result": "victory",
                        "league": {
                            "u1": [{"rd": 91.0, "tr": 18900}, {"rd": 89.5, "tr": 19000}],
                            "u2": [{"rd": 80.0, "tr": 19100}, {"rd": 79.5, "tr": 19000}],
                        },
                    },
                }
            ]
        },
    }
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, summary_payload), _FakeResponse(200, recent_payload)],
    )
    asyncio.run(module.handle_teth_query(event, module.teth_matcher, "rd"))
    assert isinstance(captured[-1], MessageSegment)
    assert captured[-1].type == "image"

    # 2. Unplayed -> text notice
    empty_summary = {
        "success": True,
        "data": {
            "40l": {"record": {"user": {"username": "fresh"}}},
            "league": {"gamesplayed": 0, "rd": -1, "decaying": False},
        },
    }
    _install_fake_client(monkeypatch, module, [_FakeResponse(200, empty_summary)])
    asyncio.run(module.handle_teth_query(event, module.teth_matcher, "rd fresh"))
    assert captured[-1] == "玩家 fresh 本赛季暂无排位 RD 记录。"


# ── Indexed tetl#<n> & Recent Quick Play (tetq / tetqs) ──────────────────


def test_tetl_hash_index_returns_nth_recent_match_or_insufficient_notice(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "fluctuate")

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.tetl_matcher, "finish", fake_finish)
    bot = SimpleNamespace(self_id="99999")
    event = SimpleNamespace(get_user_id=lambda: 12345)

    # #2 returns the 2nd most recent match as a single message
    _install_fake_client(
        monkeypatch,
        module,
        [
            _FakeResponse(
                200,
                {"success": True, "data": {"entries": [_victory_entry(), _defeat_entry()]}},
            )
        ],
    )
    asyncio.run(module.handle_tetl_query(bot, event, module.tetl_matcher, "#2"))
    msg = str(captured[-1])
    assert msg.startswith("玩家 fluctuate 最近第 2 场在 TETR.IO 的排位赛记录：")
    assert "3 - 7 落败 （FT7）" in msg
    assert "7 - 1 获胜" not in msg

    # #3 when only 2 matches exist -> clear insufficient notice
    _install_fake_client(
        monkeypatch,
        module,
        [
            _FakeResponse(
                200,
                {"success": True, "data": {"entries": [_victory_entry(), _defeat_entry()]}},
            )
        ],
    )
    asyncio.run(module.handle_tetl_query(bot, event, module.tetl_matcher, "#3"))
    assert captured[-1] == "玩家 fluctuate 仅有 2 场排位赛记录，无法查看第 3 场。"


def _quickplay_entry(
    *,
    record_id: str = "qp_1",
    replay_id: str | None = "d6e8e3a31f46",
    gamemode: str = "zenith",
    ts: str = "2026-12-08T12:38:50.647Z",
    pri: int = 1796733530647,
    pb: bool = True,
    altitude: float = 3176.74195,
    floor: int = 10,
    peak_rank: float = 13.85115,
    finaltime: float = 180368.33,
    apm: float = 313.029,
    pps: float = 3.3099,
    vsscore: float = 529.4769,
    kills: int = 7,
    topbtb: int = 71,
    topcombo: int = 4,
    gameoverreason: str = "garbagesmash",
    mods: list[str] | None = None,
    final_pos: int | None = 1,
    final_count: int | None = 522,
    peak_pos: int | None = 1,
    peak_count: int | None = 529,
) -> dict:
    return {
        "_id": record_id,
        "replayid": replay_id,
        "gamemode": gamemode,
        "pb": pb,
        "ts": ts,
        "results": {
            "aggregatestats": {"apm": apm, "pps": pps, "vsscore": vsscore},
            "stats": {
                "kills": kills,
                "topbtb": topbtb,
                "topcombo": topcombo,
                "finaltime": finaltime,
                "zenith": {
                    "altitude": altitude,
                    "floor": floor,
                    "peakrank": peak_rank,
                },
            },
            "gameoverreason": gameoverreason,
        },
        "extras": {
            "zenith": {
                "mods": ["allspin_reversed"] if mods is None else mods,
                "finalPos": final_pos,
                "finalCount": final_count,
                "peakPos": peak_pos,
                "peakCount": peak_count,
            }
        },
        "p": {"pri": pri, "sec": 0, "ter": 0},
    }


def _install_url_routed_client(monkeypatch, module, responder):
    class _RoutedClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str):
            result = responder(url)
            if isinstance(result, BaseException):
                raise result
            return result

    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: _RoutedClient())


def test_tetls_tetq_tetqs_matchers_and_trie_precedence(tetr_chercher_modules):
    from nonebot.adapters.onebot.v11 import Message
    from nonebot.rule import TrieRule

    module, _, _ = tetr_chercher_modules

    def command_set(matcher):
        for checker in matcher.rule.checkers:
            call = getattr(checker, "call", None)
            cmds = getattr(call, "cmds", None)
            if cmds is not None:
                return {tuple(cmd) for cmd in cmds}
        return set()

    assert ("tetls",) in command_set(module.tetls_matcher)
    assert ("TtD", "tEtLs") in command_set(module.tetls_matcher)
    assert ("tetq",) in command_set(module.tetq_matcher)
    assert ("TtD", "tEtQ") in command_set(module.tetq_matcher)
    assert ("tetqs",) in command_set(module.tetqs_matcher)
    assert ("TtD", "tEtQs") in command_set(module.tetqs_matcher)

    cmd_start = next(iter(nonebot.get_driver().config.command_start), "")
    for raw_text, expected_cmd, expected_arg in (
        ("tetl#3 fluctuate", ("tetl",), "#3 fluctuate"),
        ("tetls#3 fluctuate", ("tetls",), "#3 fluctuate"),
        ("tetq#2 miinhuyvcl", ("tetq",), "#2 miinhuyvcl"),
        ("tetqs#3 miinhuyvcl", ("tetqs",), "#3 miinhuyvcl"),
    ):
        event = SimpleNamespace(
            get_type=lambda: "message",
            get_message=lambda text=raw_text: Message(f"{cmd_start}{text}"),
        )
        parsed = TrieRule.get_value(SimpleNamespace(), event, {})
        assert parsed["command"] == expected_cmd
        assert parsed["command_arg"].extract_plain_text() == expected_arg


def test_tetq_single_record_formats_exact_template(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from datetime import datetime
    from tetr_chercher import quickplay_recent

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "miinhuyvcl")

    fixed_now = datetime.fromisoformat("2026-12-08T22:38:51+08:00")
    monkeypatch.setattr(
        module,
        "format_single_quickplay_record",
        lambda rec, **kw: quickplay_recent.format_single_quickplay_record(
            rec, now=fixed_now, **kw
        ),
    )

    def responder(url: str):
        if "/records/zenith/recent" in url:
            return _FakeResponse(200, {"success": True, "data": {"entries": [_quickplay_entry()]}})
        if "/records/zenithex/recent" in url:
            return _FakeResponse(200, {"success": True, "data": {"entries": []}})
        raise AssertionError(f"Unexpected url: {url}")

    _install_url_routed_client(monkeypatch, module, responder)

    captured: dict[str, object] = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    monkeypatch.setattr(module.tetq_matcher, "finish", fake_finish)

    bot = SimpleNamespace(self_id="99999")
    event = SimpleNamespace(get_user_id=lambda: 12345)
    asyncio.run(module.handle_tetq_query(bot, event, module.tetq_matcher, ""))

    expected = (
        "玩家 miinhuyvcl 最近在 TETR.IO 的 Quick Play 记录：\n"
        "游玩时间：2026-12-08 20:38 (-2h) 用时 3:00\n"
        "\n"
        "高度：3,176.74m (F10) 🏆 PB\n"
        "排名：#1 / 522（最高 #1 / 529）\n"
        "模组：All-Spin (Reversed)\n"
        "死亡原因：被垃圾行击杀\n"
        "\n"
        "本场数据：\n"
        "313.03APM 3.31PPS 529.48VS分数\n"
        "击杀：7 | 最高推进器：13.85 | 最高 B2B：71 | 最高连击：4\n"
        "回放：https://tetr.io/#R:d6e8e3a31f46"
    )
    assert captured["message"] == expected


def test_tetq_merges_zenith_and_zenithex_and_supports_nth_index(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    older_normal = _quickplay_entry(
        record_id="qp_old",
        replay_id="aaa111",
        gamemode="zenith",
        ts="2026-12-08T10:00:00.000Z",
        pri=1796724000000,
        pb=False,
        altitude=1200.5,
        floor=6,
        mods=[],
    )
    newer_ex = _quickplay_entry(
        record_id="qp_new_ex",
        replay_id="bbb222",
        gamemode="zenithex",
        ts="2026-12-08T12:09:31.682Z",
        pri=1796731771682,
        pb=False,
        altitude=3.14,
        floor=1,
        peak_rank=2.13,
        finaltime=5400,
        apm=55.56,
        pps=4.81,
        vsscore=92.59,
        kills=0,
        topbtb=4,
        topcombo=3,
        gameoverreason="topout",
        mods=["expert"],
        final_pos=425,
        final_count=453,
        peak_pos=425,
        peak_count=453,
    )

    def responder(url: str):
        if "/records/zenith/recent" in url:
            return _FakeResponse(200, {"success": True, "data": {"entries": [older_normal]}})
        if "/records/zenithex/recent" in url:
            return _FakeResponse(200, {"success": True, "data": {"entries": [newer_ex]}})
        raise AssertionError(f"Unexpected url: {url}")

    _install_url_routed_client(monkeypatch, module, responder)

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.tetq_matcher, "finish", fake_finish)
    bot = SimpleNamespace(self_id="99999")
    event = SimpleNamespace(get_user_id=lambda: 12345)

    # Latest (#1) picks the newer zenithex run and omits duplicate peak position
    asyncio.run(module.handle_tetq_query(bot, event, module.tetq_matcher, "miinhuyvcl"))
    first_msg = str(captured[-1])
    assert "高度：3.14m (F1)" in first_msg
    assert "排名：#425 / 453\n" in first_msg
    assert "最高 #" not in first_msg
    assert "模组：Expert" in first_msg
    assert "死亡原因：顶出" in first_msg
    assert "回放：https://tetr.io/#R:bbb222" in first_msg

    # #2 picks the older normal zenith run
    asyncio.run(module.handle_tetq_query(bot, event, module.tetq_matcher, "#2 miinhuyvcl"))
    second_msg = str(captured[-1])
    assert second_msg.startswith("玩家 miinhuyvcl 最近第 2 场在 TETR.IO 的 Quick Play 记录：")
    assert "高度：1,200.50m (F6)" in second_msg
    assert "模组：" not in second_msg
    assert "回放：https://tetr.io/#R:aaa111" in second_msg

    # #3 exceeds available 2 runs
    asyncio.run(module.handle_tetq_query(bot, event, module.tetq_matcher, "#3 miinhuyvcl"))
    assert captured[-1] == "玩家 miinhuyvcl 仅有 2 场 Quick Play 记录，无法查看第 3 场。"


def test_tetqs_group_forward_and_private_fallback(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, PrivateMessageEvent

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "miinhuyvcl")

    requested_urls: list[str] = []
    normal_entry = _quickplay_entry(record_id="qp_n1", ts="2026-12-08T12:38:50.647Z")
    ex_entry = _quickplay_entry(
        record_id="qp_e1",
        replay_id="33eff530cf2d",
        gamemode="zenithex",
        ts="2026-12-08T12:09:31.682Z",
        pri=1796731771682,
        pb=False,
        altitude=3.14,
        floor=1,
        kills=0,
        mods=["expert"],
        gameoverreason="topout",
        final_pos=425,
        final_count=453,
        peak_pos=425,
        peak_count=453,
    )

    def responder(url: str):
        requested_urls.append(url)
        if "/records/zenith/recent" in url:
            return _FakeResponse(200, {"success": True, "data": {"entries": [normal_entry]}})
        if "/records/zenithex/recent" in url:
            return _FakeResponse(200, {"success": True, "data": {"entries": [ex_entry]}})
        raise AssertionError(f"Unexpected url: {url}")

    _install_url_routed_client(monkeypatch, module, responder)

    api_calls: list[tuple[str, dict]] = []

    async def fake_call_api(api: str, **kwargs):
        api_calls.append((api, kwargs))
        return {"message_id": 1}

    finish_calls: list[object] = []

    async def fake_finish(message=None, **kwargs):
        finish_calls.append(message)

    monkeypatch.setattr(module.tetqs_matcher, "finish", fake_finish)

    bot = SimpleNamespace(self_id="99999", call_api=fake_call_api)
    group_event = GroupMessageEvent.model_validate(
        {
            "time": 1700000000,
            "self_id": 99999,
            "post_type": "message",
            "sub_type": "normal",
            "user_id": 12345,
            "group_id": 54321,
            "message_type": "group",
            "message_id": 10,
            "message": [{"type": "text", "data": {"text": "tetqs#3"}}],
            "raw_message": "tetqs#3",
            "font": 0,
            "sender": {"user_id": 12345, "nickname": "tester"},
        }
    )

    asyncio.run(module.handle_tetqs_query(bot, group_event, module.tetqs_matcher, "#3"))

    assert sorted(requested_urls) == [
        "https://ch.tetr.io/api/users/miinhuyvcl/records/zenith/recent?limit=3",
        "https://ch.tetr.io/api/users/miinhuyvcl/records/zenithex/recent?limit=3",
    ]
    assert len(api_calls) == 1
    assert api_calls[0][0] == "send_group_forward_msg"
    nodes = api_calls[0][1]["messages"]
    assert len(nodes) == 3  # 1 summary + 2 records
    assert "普通 1 场 / EX 1 场" in nodes[0]["data"]["content"]
    assert "请求 3 场，共找到 2 场" in nodes[0]["data"]["content"]
    assert "最高高度：3,176.74m (F10)" in nodes[0]["data"]["content"]
    assert "总击杀：7" in nodes[0]["data"]["content"]
    assert nodes[1]["data"]["content"].startswith("#1\n游玩时间：")
    assert nodes[2]["data"]["content"].startswith("#2\n游玩时间：")
    assert finish_calls == [None]

    # Private fallback when forward fails + default count (5) when no #n provided
    requested_urls.clear()
    finish_calls.clear()

    async def failing_call_api(api: str, **kwargs):
        raise RuntimeError("forward rejected")

    private_bot = SimpleNamespace(self_id="99999", call_api=failing_call_api)
    private_event = PrivateMessageEvent.model_validate(
        {
            "time": 1700000000,
            "self_id": 99999,
            "post_type": "message",
            "sub_type": "friend",
            "user_id": 12345,
            "message_type": "private",
            "message_id": 11,
            "message": [{"type": "text", "data": {"text": "tetqs"}}],
            "raw_message": "tetqs",
            "font": 0,
            "sender": {"user_id": 12345, "nickname": "tester"},
        }
    )
    asyncio.run(module.handle_tetqs_query(private_bot, private_event, module.tetqs_matcher, ""))
    assert sorted(requested_urls) == [
        "https://ch.tetr.io/api/users/miinhuyvcl/records/zenith/recent?limit=5",
        "https://ch.tetr.io/api/users/miinhuyvcl/records/zenithex/recent?limit=5",
    ]
    fallback_text = str(finish_calls[-1])
    assert "玩家 miinhuyvcl 最近在 TETR.IO 的 2 场 Quick Play 记录" in fallback_text
    assert "回放：https://tetr.io/#R:d6e8e3a31f46" in fallback_text


def test_tetq_error_and_partial_degradation_handling(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.tetq_matcher, "finish", fake_finish)
    bot = SimpleNamespace(self_id="99999")
    event = SimpleNamespace(get_user_id=lambda: 12345)

    # 1. Unbound user
    asyncio.run(module.handle_tetq_query(bot, event, module.tetq_matcher, ""))
    assert captured[-1] == _EXPECTED_MISSING_BINDING_NOTE

    # 2. Both streams empty
    _install_url_routed_client(
        monkeypatch,
        module,
        lambda _url: _FakeResponse(200, {"success": True, "data": {"entries": []}}),
    )
    asyncio.run(module.handle_tetq_query(bot, event, module.tetq_matcher, "freshplayer"))
    assert captured[-1] == "玩家 freshplayer 暂无 Quick Play 记录。"

    # 3. Both streams 404 -> PLAYER_NOT_FOUND_NOTE
    _install_url_routed_client(
        monkeypatch,
        module,
        lambda _url: _FakeResponse(404, {"success": False, "error": {"msg": "No such user!"}}),
    )
    asyncio.run(module.handle_tetq_query(bot, event, module.tetq_matcher, "ghost"))
    assert captured[-1] == _EXPECTED_PLAYER_NOT_FOUND_NOTE

    # 4. One stream fails with 502 while the other succeeds -> gracefully returns available stream
    def partial_responder(url: str):
        if "/records/zenith/recent" in url:
            return _FakeResponse(200, {"success": True, "data": {"entries": [_quickplay_entry()]}})
        return _FakeResponse(502, {"success": False})

    _install_url_routed_client(monkeypatch, module, partial_responder)
    asyncio.run(module.handle_tetq_query(bot, event, module.tetq_matcher, "miinhuyvcl"))
    assert "高度：3,176.74m (F10)" in str(captured[-1])

    # 5. disconnect gameover reason custom label
    disconnect_entry = _quickplay_entry(gameoverreason="disconnect")
    _install_url_routed_client(
        monkeypatch,
        module,
        lambda url: (
            _FakeResponse(200, {"success": True, "data": {"entries": [disconnect_entry]}})
            if "/records/zenith/recent" in url
            else _FakeResponse(200, {"success": True, "data": {"entries": []}})
        ),
    )
    asyncio.run(module.handle_tetq_query(bot, event, module.tetq_matcher, "miinhuyvcl"))
    assert "死亡原因：因红猪射线摧毁路由器导致消失" in str(captured[-1])


def test_at_mention_targets_supported_across_tetr_commands(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("22222", "targetuser")

    # Boundary rule allows direct @mention without whitespace (e.g. tetq@user)
    assert asyncio.run(
        module._tetl_arg_boundary_rule(
            cmd_arg=Message([MessageSegment.at("22222")]),
            cmd_whitespace=None,
        )
    ) is True

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.tetq_matcher, "finish", fake_finish)
    monkeypatch.setattr(module.tetl_matcher, "finish", fake_finish)
    monkeypatch.setattr(module.query_matcher, "finish", fake_finish)
    monkeypatch.setattr(module.tetrd_matcher, "finish", fake_finish)

    bot = SimpleNamespace(self_id="99999")
    event = SimpleNamespace(get_user_id=lambda: 12345)  # sender is unbound

    # 1. tetq @bound_user
    requested: list[str] = []

    def qp_responder(url: str):
        requested.append(url)
        if "/records/zenith/recent" in url:
            return _FakeResponse(200, {"success": True, "data": {"entries": [_quickplay_entry()]}})
        return _FakeResponse(200, {"success": True, "data": {"entries": []}})

    _install_url_routed_client(monkeypatch, module, qp_responder)
    asyncio.run(
        module.handle_tetq_query(
            bot, event, module.tetq_matcher, Message([MessageSegment.at("22222")])
        )
    )
    assert any("/users/targetuser/records/zenith/recent?limit=1" in u for u in requested)
    assert "玩家 targetuser 最近在 TETR.IO 的 Quick Play 记录：" in str(captured[-1])

    # 2. tetq#2 @unbound_user -> clear unbound target error
    asyncio.run(
        module.handle_tetq_query(
            bot,
            event,
            module.tetq_matcher,
            Message([MessageSegment.text("#2 "), MessageSegment.at("33333")]),
        )
    )
    assert captured[-1] == "❌ 目标用户尚未绑定 TETR.IO 账号。"

    # 3. @all rejected
    asyncio.run(
        module.handle_tetq_query(
            bot, event, module.tetq_matcher, Message([MessageSegment.at("all")])
        )
    )
    assert "不能使用 @全体成员" in str(captured[-1])

    # 4. tetl#1 @bound_user
    _install_fake_client(
        monkeypatch,
        module,
        [_FakeResponse(200, {"success": True, "data": {"entries": [_victory_entry()]}})],
    )
    asyncio.run(
        module.handle_tetl_query(
            bot,
            event,
            module.tetl_matcher,
            Message([MessageSegment.text("#1 "), MessageSegment.at("22222")]),
        )
    )
    assert "7 - 1 获胜 （FT7）" in str(captured[-1])

    # 5. tetr @unbound_user & tetrd @unbound_user
    asyncio.run(
        module.handle_query(event, module.query_matcher, Message([MessageSegment.at("33333")]))
    )
    assert captured[-1] == "❌ 目标用户尚未绑定 TETR.IO 账号。"

    asyncio.run(
        module.handle_tetrd_query(
            event, module.tetrd_matcher, Message([MessageSegment.at("33333")])
        )
    )
    assert captured[-1] == "❌ 目标用户尚未绑定 TETR.IO 账号。"


def test_quickplay_speedrun_timer_formatting(tetr_chercher_modules):
    from tetr_chercher.quickplay_recent import (
        format_quickplay_body,
        parse_recent_quickplay_entry,
    )

    # 1. Not triggered -> omitted
    normal_entry = _quickplay_entry()
    normal_rec = parse_recent_quickplay_entry(normal_entry, "miinhuyvcl")
    assert "速通：" not in format_quickplay_body(normal_rec)

    # 2. Completed 10F speedrun -> shows exact F10 split time
    completed_entry = _quickplay_entry()
    completed_entry["results"]["stats"]["zenith"]["speedrun"] = True
    completed_entry["results"]["stats"]["zenith"]["speedrun_seen"] = True
    completed_entry["results"]["stats"]["zenith"]["splits"] = [
        13467,
        22933,
        34467,
        42097,
        54325,
        68483,
        84083,
        86867,
        106033,
    ]
    completed_rec = parse_recent_quickplay_entry(completed_entry, "miinhuyvcl")
    assert "速通：⚡ 1:46.033" in format_quickplay_body(completed_rec)

    # 3. Triggered but dropped out before F10 -> shows furthest reached floor + split
    dropped_entry = _quickplay_entry(floor=7)
    dropped_entry["results"]["stats"]["zenith"]["speedrun"] = False
    dropped_entry["results"]["stats"]["zenith"]["speedrun_seen"] = True
    dropped_entry["results"]["stats"]["zenith"]["splits"] = [
        13467,
        22933,
        34467,
        42097,
        54325,
        68483,
        0,
        0,
        0,
    ]
    dropped_rec = parse_recent_quickplay_entry(dropped_entry, "miinhuyvcl")
    assert "速通：未完成（到达 F7 · 1:08.483）" in format_quickplay_body(dropped_rec)


def test_rank_change_events_and_tr_rd_chart_rendering(
    tetr_chercher_modules, monkeypatch
):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from tetr_chercher import league_graph

    module, _, _ = tetr_chercher_modules
    tz = ZoneInfo("Asia/Shanghai")

    # 1. Promotion / demotion / placement / unchanged classification
    assert league_graph.is_rank_promotion("SS", "U") is True
    assert league_graph.is_rank_promotion("U", "SS") is False
    assert league_graph.is_rank_promotion(None, "S+") is None
    assert league_graph.is_rank_promotion("U", "U") is None

    t1 = datetime(2026, 12, 8, 12, 0, tzinfo=tz)
    t2 = datetime(2026, 12, 8, 13, 0, tzinfo=tz)
    t3 = datetime(2026, 12, 9, 14, 0, tzinfo=tz)
    now = datetime(2026, 12, 10, 2, 0, tzinfo=tz)

    assert (
        league_graph.build_rank_change_event(
            timestamp=t1, rank_before="U", rank_after="U", tr_after=21000.0
        )
        is None
    )
    promo_evt = league_graph.build_rank_change_event(
        timestamp=t1, rank_before="SS", rank_after="U", tr_after=20850.0, rd_after=72.0
    )
    demo_evt = league_graph.build_rank_change_event(
        timestamp=t2, rank_before="U", rank_after="SS", tr_after=20620.0, rd_after=70.5
    )
    place_evt = league_graph.build_rank_change_event(
        timestamp=t3, rank_before=None, rank_after="S+", tr_after=18500.0, rd_after=95.0
    )
    assert promo_evt is not None
    assert demo_evt is not None
    assert place_evt is not None
    assert league_graph._format_rank_change_label(promo_evt) == "▲U"
    assert league_graph._format_rank_change_label(demo_evt) == "▼SS"
    assert league_graph._format_rank_change_label(place_evt) == "定级 S+"

    # 2. TR chart (single + vs) renders valid PNGs with dense rank-change markers
    flow_a = league_graph.LeagueFlowData(
        username="alice",
        points=(
            league_graph.LeagueFlowPoint(timestamp=t1, result_code=1, tr=20850.0),
            league_graph.LeagueFlowPoint(timestamp=t2, result_code=2, tr=20620.0),
            league_graph.LeagueFlowPoint(timestamp=t3, result_code=1, tr=20900.0),
        ),
        rank_changes=(promo_evt, demo_evt),
    )
    flow_b = league_graph.LeagueFlowData(
        username="bob",
        points=(
            league_graph.LeagueFlowPoint(timestamp=t1, result_code=1, tr=18200.0),
            league_graph.LeagueFlowPoint(timestamp=t3, result_code=1, tr=18500.0),
        ),
        rank_changes=(place_evt,),
    )
    png_tr_single = league_graph.render_league_tr_chart(flow_a, now=now)
    png_tr_vs = league_graph.render_league_tr_chart([flow_a, flow_b], now=now)
    assert png_tr_single.startswith(b"\x89PNG\r\n\x1a\n")
    assert png_tr_vs.startswith(b"\x89PNG\r\n\x1a\n")

    # 3. RD chart (single + vs) renders valid PNGs with rank-change markers from RdMatchSample
    rd_hist_a = league_graph.RdHistoryData(
        username="alice",
        current_rd=68.0,
        decaying=False,
        gamesplayed=20,
        matches=(
            league_graph.RdMatchSample(t1, 74.0, 72.0, rank_before="SS", rank_after="U"),
            league_graph.RdMatchSample(t2, 72.0, 70.5, rank_before="U", rank_after="SS"),
        ),
    )
    rd_hist_b = league_graph.RdHistoryData(
        username="bob",
        current_rd=95.0,
        decaying=False,
        gamesplayed=10,
        matches=(
            league_graph.RdMatchSample(t3, 105.0, 95.0, rank_before=None, rank_after="S+"),
        ),
    )
    extracted = league_graph.extract_rank_changes_from_rd_samples(rd_hist_a.matches)
    assert [e.rank_after for e in extracted] == ["U", "SS"]
    png_rd_single = league_graph.render_league_rd_chart(rd_hist_a, now=now)
    png_rd_vs = league_graph.render_league_rd_chart([rd_hist_a, rd_hist_b], now=now)
    assert png_rd_single.startswith(b"\x89PNG\r\n\x1a\n")
    assert png_rd_vs.startswith(b"\x89PNG\r\n\x1a\n")

    # 4. fetch_league_flow enriches rank_changes and degrades cleanly when recent fails
    flow_payload = {
        "success": True,
        "data": {
            "startTime": 1765166400000,
            "points": [[0, 1, 20850.0, 20700.0]],
        },
    }
    recent_payload = {
        "success": True,
        "data": {
            "entries": [
                {
                    "_id": "m_promo",
                    "ts": "2026-12-08T04:00:00.000Z",
                    "results": {
                        "leaderboard": [
                            {"id": "u1", "username": "alice", "wins": 7, "stats": {}},
                            {"id": "u2", "username": "bob", "wins": 3, "stats": {}},
                        ]
                    },
                    "extras": {
                        "result": "victory",
                        "league": {
                            "u1": [
                                {"tr": 20700.0, "rd": 74.0, "rank": "ss"},
                                {"tr": 20850.0, "rd": 72.0, "rank": "u"},
                            ],
                            "u2": [
                                {"tr": 20800.0, "rd": 60.0, "rank": "u"},
                                {"tr": 20700.0, "rd": 60.0, "rank": "ss"},
                            ],
                        },
                    },
                }
            ]
        },
    }

    def ok_responder(url: str):
        if "/labs/leagueflow/" in url:
            return _FakeResponse(200, flow_payload)
        if "/records/league/recent" in url:
            return _FakeResponse(200, recent_payload)
        raise AssertionError(f"Unexpected url: {url}")

    _install_url_routed_client(monkeypatch, module, ok_responder)
    enriched = asyncio.run(module.fetch_league_flow("alice"))
    assert len(enriched.rank_changes) == 1
    assert enriched.rank_changes[0].rank_before == "SS"
    assert enriched.rank_changes[0].rank_after == "U"
    assert enriched.rank_changes[0].tr_after == 20850.0

    def degraded_responder(url: str):
        if "/labs/leagueflow/" in url:
            return _FakeResponse(200, flow_payload)
        return _FakeResponse(502, {"success": False})

    _install_url_routed_client(monkeypatch, module, degraded_responder)
    degraded = asyncio.run(module.fetch_league_flow("alice"))
    assert len(degraded.points) == 1
    assert degraded.rank_changes == ()

    # 5. Dense yo-yo transitions within a tight x window collapse into a single badge
    yoyo_markers = [
        (datetime(2026, 12, 8, 12, 0, tzinfo=tz), 20850.0, promo_evt, "#A5383B"),
        (datetime(2026, 12, 8, 12, 10, tzinfo=tz), 20620.0, demo_evt, "#A5383B"),
        (datetime(2026, 12, 8, 12, 20, tzinfo=tz), 20860.0, promo_evt, "#A5383B"),
        (datetime(2026, 12, 8, 12, 30, tzinfo=tz), 20610.0, demo_evt, "#A5383B"),
    ]
    collapsed = league_graph._collapse_dense_rank_markers(
        yoyo_markers,
        total_sec=86400.0 * 30,
    )
    assert len(collapsed) == 1
    assert collapsed[0][2] == "SS↔U"


# ── Rank Thresholds (tetp) ───────────────────────────────────────────────


def _sample_league_ranks_payload() -> dict:
    return {
        "success": True,
        "data": {
            "data": {
                "total": 35861,
                "x+": {"pos": 71, "percentile": 0.002, "tr": 24204.16, "count": 70},
                "x": {"pos": 358, "percentile": 0.01, "tr": 22956.16, "count": 295},
                "u": {"pos": 1793, "percentile": 0.05, "tr": 20524.96, "count": 1461},
                "ss": {"pos": 3944, "percentile": 0.11, "tr": 18321.52, "count": 2152},
                "s+": {"pos": 7120, "percentile": 0.2, "tr": 16210.40, "count": 3176},
                "s": {"pos": 11450, "percentile": 0.32, "tr": 14105.88, "count": 4330},
                "s-": {"pos": 15000, "percentile": 0.42, "tr": 12500.00, "count": 3550},
                "d+": {"pos": 34000, "percentile": 0.95, "tr": 500.00, "count": 1200},
                "d": {"pos": 35861, "percentile": 1.0, "tr": 1.46, "count": 879},
            }
        },
    }


def test_tetp_matcher_aliases_and_boundary_rule(tetr_chercher_modules):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    from nonebot.rule import TrieRule

    module, _, _ = tetr_chercher_modules

    tetp_commands = None
    for checker in module.tetp_matcher.rule.checkers:
        call = getattr(checker, "call", None)
        cmds = getattr(call, "cmds", None)
        if cmds is not None:
            tetp_commands = {tuple(cmd) for cmd in cmds}
            break

    assert tetp_commands is not None
    assert ("tetp",) in tetp_commands
    assert ("TETP",) in tetp_commands
    assert ("TtD", "tEtP") in tetp_commands

    assert asyncio.run(module._simple_arg_boundary_rule(cmd_arg=Message(), cmd_whitespace=None)) is True
    assert asyncio.run(module._simple_arg_boundary_rule(cmd_arg=Message("u"), cmd_whitespace=" ")) is True
    assert asyncio.run(
        module._simple_arg_boundary_rule(
            cmd_arg=Message([MessageSegment.at("22222")]),
            cmd_whitespace=None,
        )
    ) is True
    assert asyncio.run(module._simple_arg_boundary_rule(cmd_arg=Message("foo"), cmd_whitespace=None)) is False

    cmd_start = next(iter(nonebot.get_driver().config.command_start), "")
    event = SimpleNamespace(
        get_type=lambda: "message",
        get_message=lambda: Message(f"{cmd_start}tetp u"),
    )
    parsed = TrieRule.get_value(SimpleNamespace(), event, {})
    assert parsed["command"] == ("tetp",)
    assert parsed["command_arg"].extract_plain_text() == "u"


def test_tetp_player_rank_progress_exact_template_and_cache(
    tetr_chercher_modules, tmp_path, monkeypatch
):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    module, storage, _ = tetr_chercher_modules
    module.user_storage = storage.UserStorage(tmp_path / "bindings.json")
    module.user_storage.add_user("12345", "fluctuate")
    module.user_storage.add_user("22222", "topplayer")
    module._LEAGUE_RANKS_CACHE = None

    ranks_calls = 0

    def responder(url: str):
        nonlocal ranks_calls
        if "/labs/league_ranks" in url:
            ranks_calls += 1
            return _FakeResponse(200, _sample_league_ranks_payload())
        if "/users/fluctuate/summaries" in url:
            return _FakeResponse(
                200,
                {
                    "success": True,
                    "data": {
                        "40l": {"record": {"user": {"username": "fluctuate"}}},
                        "league": {"tr": 20636.98, "rank": "u", "gamesplayed": 50},
                    },
                },
            )
        if "/users/topplayer/summaries" in url:
            return _FakeResponse(
                200,
                {
                    "success": True,
                    "data": {
                        "40l": {"record": {"user": {"username": "topplayer"}}},
                        "league": {"tr": 24516.56, "rank": "x+", "gamesplayed": 100},
                    },
                },
            )
        raise AssertionError(f"Unexpected url: {url}")

    _install_url_routed_client(monkeypatch, module, responder)

    captured: list[object] = []

    async def fake_finish(message=None, **kwargs):
        captured.append(message)

    monkeypatch.setattr(module.tetp_matcher, "finish", fake_finish)
    event = SimpleNamespace(get_user_id=lambda: 12345)

    # 1. Bound player query -> exact mobile-friendly output without parentheses around next rank
    asyncio.run(module.handle_tetp_query(event, module.tetp_matcher, ""))
    expected = (
        "fluctuate 段位线（U · 20,636.98 TR）\n"
        "\n"
        "X+：24,204.16 TR (#71)\n"
        "X：22,956.16 TR (#358)\n"
        "▶ U：20,524.96 TR (#1,793)\n"
        "SS：18,321.52 TR (#3,944)\n"
        "S+：16,210.40 TR (#7,120)\n"
        "S：14,105.88 TR (#11,450)\n"
        "\n"
        "您离下一段位 X 还差 2,319.18 TR\n"
        "高出当前 U 线 +112.02 TR"
    )
    assert captured[-1] == expected
    assert ranks_calls == 1

    # 2. @mention X+ player -> hits league_ranks TTL cache (ranks_calls stays 1)
    asyncio.run(
        module.handle_tetp_query(
            event, module.tetp_matcher, Message([MessageSegment.at("22222")])
        )
    )
    assert "您已达到最高段位 X+！" in str(captured[-1])
    assert "高出当前 X+ 线 +312.40 TR" in str(captured[-1])
    assert ranks_calls == 1

    # 3. Direct rank lookup `tetp u` -> no personal footer
    asyncio.run(module.handle_tetp_query(event, module.tetp_matcher, "u"))
    rank_only_text = str(captured[-1])
    assert rank_only_text.startswith("U 段周围段位分数线：\n\n")
    assert "▶ U：20,524.96 TR (#1,793)" in rank_only_text
    assert "您离下一段位" not in rank_only_text


def test_tetp_edge_cases_hidden_unranked_and_crossed_threshold(tetr_chercher_modules):
    from tetr_chercher.rank_thresholds import (
        PlayerRankProgress,
        format_player_rank_progress,
        parse_league_ranks,
    )

    snapshot = parse_league_ranks(_sample_league_ranks_payload()["data"])

    # 1. Hidden rank (rank="z" due to RD >= 100) infers rank from TR
    hidden = PlayerRankProgress(
        username="rusty", tr=20600.0, rank=None, gamesplayed=20, hidden_rank=True
    )
    hidden_text = format_player_rank_progress(hidden, snapshot)
    assert "RD 隐藏 · 约 U" in hidden_text
    assert "您离下一段位 X 还差 2,356.16 TR" in hidden_text

    # 2. Already crossed next rank threshold waiting for next match
    crossed = PlayerRankProgress(
        username="ready", tr=23000.0, rank="U", gamesplayed=40, hidden_rank=False
    )
    crossed_text = format_player_rank_progress(crossed, snapshot)
    assert "您已超过下一段位 X 分数线 +43.84 TR" in crossed_text

    # 3. Unranked player
    unranked = PlayerRankProgress(
        username="newbie", tr=None, rank=None, gamesplayed=3, hidden_rank=False
    )
    assert (
        format_player_rank_progress(unranked, snapshot)
        == "玩家 newbie 暂未定级，无法查询段位分数线。"
    )

    # 4. Top/bottom boundary padding to at least 6 ranks toward the middle
    from tetr_chercher.rank_thresholds import _slice_surrounding_ranks

    top_window = [r.rank for r in _slice_surrounding_ranks(snapshot, 0)]
    assert top_window == ["X+", "X", "U", "SS", "S+", "S"]
    second_top_window = [r.rank for r in _slice_surrounding_ranks(snapshot, 1)]
    assert second_top_window == ["X+", "X", "U", "SS", "S+", "S"]
    bottom_window = [r.rank for r in _slice_surrounding_ranks(snapshot, len(snapshot.ranks) - 1)]
    assert len(bottom_window) == 6
    assert bottom_window[-1] == "D"










