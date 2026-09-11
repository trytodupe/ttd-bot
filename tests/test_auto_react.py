from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import nonebot
import pytest
from nonebot.adapters.onebot.v11 import Adapter, Message, MessageSegment
from nonebot.plugin import get_plugin

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

PLUGIN_DIR = PROJECT_ROOT / "src" / "plugins"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from src.plugins._reaction_catalog import (  # noqa: E402
    find_reaction,
    TYPE_1_REACTIONS,
)


@pytest.fixture(scope="module")
def auto_react_module():
    try:
        driver = nonebot.get_driver()
    except ValueError:
        nonebot.init(superusers={"12345"})
        driver = nonebot.get_driver()

    try:
        driver.register_adapter(Adapter)
    except ValueError:
        pass

    if get_plugin("nonebot_plugin_localstore") is None:
        nonebot.load_plugin("nonebot_plugin_localstore")

    module_name = "auto_react"
    if module_name in sys.modules:
        return importlib.reload(sys.modules[module_name])
    return importlib.import_module(module_name)


@pytest.mark.asyncio
async def test_normal_handle_reacts_once(auto_react_module, monkeypatch) -> None:
    module = auto_react_module
    selected = next(
        reaction
        for reaction in TYPE_1_REACTIONS
        if reaction.reaction_id == "193"
    )
    calls: list[tuple[str, dict]] = []

    class FakeBot:
        async def call_api(self, api: str, **data) -> None:
            calls.append((api, data))

    monkeypatch.setattr(
        module.fixed_reaction_storage,
        "get_reaction",
        lambda user_id: None,
    )
    monkeypatch.setattr(module.random, "random", lambda: 0.04)
    monkeypatch.setattr(module.random, "choice", lambda population: selected)

    await module.handle(
        FakeBot(), SimpleNamespace(message_id=123, get_user_id=lambda: "42")
    )

    assert calls == [
        (
            "set_msg_emoji_like",
            {"message_id": 123, "emoji_id": "193", "set": True},
        )
    ]


@pytest.mark.asyncio
async def test_normal_handle_skips_when_probability_does_not_hit(
    auto_react_module, monkeypatch
) -> None:
    module = auto_react_module
    calls: list[tuple[str, dict]] = []

    class FakeBot:
        async def call_api(self, api: str, **data) -> None:
            calls.append((api, data))

    monkeypatch.setattr(module.random, "random", lambda: 0.05)

    await module.handle(
        FakeBot(), SimpleNamespace(message_id=124, get_user_id=lambda: "42")
    )

    assert calls == []


def test_normal_reaction_probability_is_five_percent(auto_react_module) -> None:
    assert auto_react_module.NORMAL_REACTION_PROBABILITY == 0.05


@pytest.mark.asyncio
async def test_loop_handle_starts_a_session_for_the_target_message(
    auto_react_module, monkeypatch
) -> None:
    module = auto_react_module
    module._reaction_sessions.clear()
    started: list[object] = []

    class FakeBot:
        async def call_api(self, api: str, **data) -> None:
            raise AssertionError("the session runner should be scheduled")

    async def fake_run(bot, session) -> None:
        started.append(session)

    monkeypatch.setattr(module, "_run_reaction_session", fake_run)

    await module.handle_loop(
        FakeBot(), SimpleNamespace(message_id=123, get_user_id=lambda: "42")
    )
    await asyncio.sleep(0)

    assert len(started) == 1
    assert started[0].message_id == 123
    assert module._reaction_sessions["42"] is started[0]
    module._reaction_sessions.clear()


def test_find_reaction_accepts_unicode_variation_selector() -> None:
    reaction = find_reaction("㊗️")

    assert reaction is not None
    assert reaction.reaction_id == "12951"
    assert find_reaction("㊗").reaction_id == "12951"
    assert find_reaction("12951").reaction_id == "12951"


def test_parse_set_args_accepts_qq_face_segment(auto_react_module) -> None:
    args = Message("2431920182 ") + MessageSegment.face(352)

    assert auto_react_module._parse_set_args(args) == ("2431920182", "352")


def test_loop_operation_delay_is_three_seconds(auto_react_module) -> None:
    assert auto_react_module.REACTION_OPERATION_DELAY_SECONDS == 3.0


def test_fixed_reaction_storage_round_trips(tmp_path, auto_react_module) -> None:
    fixed_reaction_storage = type(auto_react_module.fixed_reaction_storage)
    file_path = tmp_path / "fixed_reactions.json"
    storage = fixed_reaction_storage(file_path)

    assert storage.set_reaction("42", "12951") is True
    assert storage.get_reaction("42") == "12951"
    assert fixed_reaction_storage(file_path).get_reaction("42") == "12951"
    assert storage.remove_reaction("42") is True
    assert storage.get_reaction("42") is None


@pytest.mark.asyncio
async def test_fill_reactions_until_the_api_rejects(auto_react_module, monkeypatch) -> None:
    module = auto_react_module
    module._reaction_sessions.clear()
    session = module._ReactionSession(user_id="42", message_id=456)
    module._reaction_sessions["42"] = session
    monkeypatch.setattr(
        module.fixed_reaction_storage,
        "get_reaction",
        lambda user_id: None,
    )
    delays: list[float] = []

    async def record_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(module.asyncio, "sleep", record_sleep)
    calls: list[tuple[str, dict]] = []

    class FakeBot:
        async def call_api(self, api: str, **data) -> None:
            calls.append((api, data))
            if data["set"] and len(
                [call for call in calls if call[1]["set"]]
            ) > 3:
                raise RuntimeError("reaction capacity reached")

    monkeypatch.setattr(module.random, "choice", lambda population: population[0])
    added: list[str] = []
    await module._fill_message(FakeBot(), session, added)
    await module._clear_message_reactions(FakeBot(), session.message_id, added)

    assert added == [
        TYPE_1_REACTIONS[0].reaction_id,
        TYPE_1_REACTIONS[1].reaction_id,
        TYPE_1_REACTIONS[2].reaction_id,
    ]
    assert calls == [
        ("set_msg_emoji_like", {"message_id": 456, "emoji_id": "0", "set": True}),
        ("set_msg_emoji_like", {"message_id": 456, "emoji_id": "1", "set": True}),
        ("set_msg_emoji_like", {"message_id": 456, "emoji_id": "2", "set": True}),
        ("set_msg_emoji_like", {"message_id": 456, "emoji_id": "3", "set": True}),
        ("set_msg_emoji_like", {"message_id": 456, "emoji_id": "0", "set": False}),
        ("set_msg_emoji_like", {"message_id": 456, "emoji_id": "1", "set": False}),
        ("set_msg_emoji_like", {"message_id": 456, "emoji_id": "2", "set": False}),
    ]
    assert delays == [
        module.REACTION_OPERATION_DELAY_SECONDS,
        module.REACTION_OPERATION_DELAY_SECONDS,
        module.REACTION_OPERATION_DELAY_SECONDS,
        module.REACTION_OPERATION_DELAY_SECONDS,
        module.REACTION_OPERATION_DELAY_SECONDS,
        module.REACTION_OPERATION_DELAY_SECONDS,
        module.REACTION_OPERATION_DELAY_SECONDS,
    ]
    module._reaction_sessions.clear()


@pytest.mark.asyncio
async def test_new_message_supersedes_the_previous_session(auto_react_module) -> None:
    module = auto_react_module
    module._reaction_sessions.clear()

    first = module._ReactionSession(user_id="42", message_id=100)
    second = module._ReactionSession(user_id="42", message_id=200)
    module._reaction_sessions["42"] = first
    async with module._reaction_sessions_lock:
        previous = module._reaction_sessions.get("42")
        if previous is not None:
            previous.active = False
        module._reaction_sessions["42"] = second

    assert first.active is False
    assert second.active is True
    assert module._reaction_sessions["42"] is second
    module._reaction_sessions.clear()


@pytest.mark.asyncio
async def test_normal_and_loop_target_lists_are_isolated(
    auto_react_module, monkeypatch
) -> None:
    module = auto_react_module
    normal_user = SimpleNamespace(get_user_id=lambda: "normal")
    loop_user = SimpleNamespace(get_user_id=lambda: "loop")

    monkeypatch.setattr(
        module.user_storage,
        "has_user",
        lambda user_id: user_id == "normal",
    )
    monkeypatch.setattr(
        module.loop_user_storage,
        "has_user",
        lambda user_id: user_id == "loop",
    )

    assert await module.target_user(normal_user) is True
    assert await module.target_user(loop_user) is False
    assert await module.loop_target_user(normal_user) is False
    assert await module.loop_target_user(loop_user) is True


@pytest.mark.asyncio
async def test_session_loops_after_clearing_reactions(auto_react_module, monkeypatch) -> None:
    module = auto_react_module
    module._reaction_sessions.clear()
    session = module._ReactionSession(user_id="42", message_id=300)
    module._reaction_sessions["42"] = session
    cycles = 0
    cleared: list[list[str]] = []

    async def fake_fill(bot, current_session, added_reaction_ids) -> None:
        nonlocal cycles
        cycles += 1
        added_reaction_ids.append(str(cycles))
        if cycles == 2:
            current_session.active = False

    async def fake_clear(bot, message_id, reaction_ids) -> None:
        cleared.append(reaction_ids.copy())

    async def no_sleep(delay: float) -> None:
        return None

    monkeypatch.setattr(module, "_fill_message", fake_fill)
    monkeypatch.setattr(module, "_clear_message_reactions", fake_clear)
    monkeypatch.setattr(module.asyncio, "sleep", no_sleep)

    await module._run_reaction_session(object(), session)

    assert cycles == 2
    assert cleared == [["1"], ["2"]]
    assert "42" not in module._reaction_sessions
