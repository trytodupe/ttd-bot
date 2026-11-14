from datetime import datetime
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import nonebot
import pytest
from nonebot.adapters.onebot.v11 import Adapter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


_logic_spec = importlib.util.spec_from_file_location(
    "osu_replay_review_logic",
    Path(__file__).parents[1] / "src/plugins/osu_replay_review/logic.py",
)
assert _logic_spec and _logic_spec.loader
logic = importlib.util.module_from_spec(_logic_spec)
_logic_spec.loader.exec_module(logic)

def test_validate_osu_username_only_checks_format():
    assert logic.validate_osu_username("  player name  ") == "player name"
    with pytest.raises(ValueError):
        logic.validate_osu_username("bad\nname")
    with pytest.raises(ValueError):
        logic.validate_osu_username(" " * 2)


def test_add_natural_months_clamps_month_end():
    assert logic.add_natural_months(datetime(2026, 1, 31, 12), 3) == datetime(2026, 4, 30, 12)


def test_cooldown_starts_at_recording_end_and_can_be_reset():
    request = SimpleNamespace(
        recording_ended_at=datetime(2026, 1, 31, 12),
        cooldown_cleared_at=None,
    )
    assert logic.cooldown_until(request) == datetime(2026, 4, 30, 12)
    request.cooldown_cleared_at = datetime(2026, 2, 1)
    assert logic.cooldown_until(request) is None


def test_status_labels_are_chinese_but_unknown_values_are_preserved():
    assert logic.status_label("pending") == "正在排队"
    assert logic.status_label("queued") == "正在排队"
    assert logic.status_label("reviewing") == "丁一丁处理中"
    assert logic.status_label("completed") == "已完成"
    assert logic.status_label("cancelled") == "已取消"
    assert logic.status_label("future_status") == "future_status"


def test_serialize_message_blocks_uses_raw_segments_and_drops_blank_text():
    message = [
        {"type": "text", "data": {"text": "  "}},
        {"type": "at", "data": {"qq": "123"}},
        {"type": "reply", "data": {"id": "99"}},
    ]
    assert logic.serialize_message_blocks(message) == [
        {"type": "at", "data": {"qq": "123"}},
        {"type": "reply", "data": {"id": "99"}},
    ]


def test_videos_are_alone_in_delivery_batches():
    blocks = [
        {"type": "text", "data": {"text": "before"}},
        {"type": "video", "data": {"file": "v.mp4"}},
        {"type": "text", "data": {"text": "after"}},
    ]
    assert logic.split_video_blocks(blocks) == [
        [blocks[0]],
        [blocks[1]],
        [blocks[2]],
    ]


@pytest.fixture(scope="module")
def replay_service():
    try:
        nonebot.get_driver()
    except ValueError:
        nonebot.init(superusers={"12345"})
    try:
        nonebot.get_driver().register_adapter(Adapter)
    except ValueError:
        pass

    plugin_dir = Path(__file__).resolve().parents[1] / "src" / "plugins"
    if str(plugin_dir) not in sys.path:
        sys.path.insert(0, str(plugin_dir))
    for plugin_name in ("nonebot_plugin_localstore", "nonebot_plugin_orm"):
        if nonebot.get_plugin(plugin_name) is None:
            nonebot.load_plugin(plugin_name)
    plugin = nonebot.get_plugin("osu_replay_review")
    if plugin is None:
        plugin = nonebot.load_plugin("osu_replay_review")
    return plugin.module.service


@pytest.mark.asyncio
async def test_review_request_starts_recording_and_returns_readable_request_after_commit(
    replay_service, monkeypatch
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    request_model = replay_service.OsuReplayRequest
    async with engine.begin() as connection:
        await connection.run_sync(request_model.__table__.create)

    session_factory = async_sessionmaker(engine, expire_on_commit=True)
    async with session_factory() as session:
        session.add(
            request_model(
                user_qq="1",
                osu_username="player",
                status="pending",
                created_at=datetime(2026, 1, 1),
                origin_group_id="1",
            )
        )
        await session.commit()

    monkeypatch.setattr(replay_service, "get_session", session_factory)
    request = await replay_service.review_request("9", "1")
    assert request.id == 1
    assert request.status == "reviewing"
    assert request.recording_started_at is not None
    assert request.recording_group_id == "1"
    await engine.dispose()


@pytest.mark.asyncio
async def test_review_request_returns_readable_request_after_commit(
    replay_service, monkeypatch
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    request_model = replay_service.OsuReplayRequest
    async with engine.begin() as connection:
        await connection.run_sync(request_model.__table__.create)

    session_factory = async_sessionmaker(engine, expire_on_commit=True)
    async with session_factory() as session:
        session.add(
            request_model(
                user_qq="1",
                osu_username="player",
                status="pending",
                created_at=datetime(2026, 1, 1),
                origin_group_id="1",
            )
        )
        await session.commit()

    monkeypatch.setattr(replay_service, "get_session", session_factory)
    request = await replay_service.review_request("9", "1")
    assert request.id == 1
    assert request.status == "reviewing"
    await engine.dispose()


@pytest.mark.asyncio
async def test_one_recorded_message_can_finish_review(
    replay_service, monkeypatch
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    request_model = replay_service.OsuReplayRequest
    async with engine.begin() as connection:
        await connection.run_sync(request_model.__table__.create)
        await connection.run_sync(replay_service.OsuReplayReviewMessage.__table__.create)

    session_factory = async_sessionmaker(engine, expire_on_commit=True)
    async with session_factory() as session:
        session.add(
            request_model(
                user_qq="1",
                osu_username="player",
                status="pending",
                created_at=datetime(2026, 1, 1),
                origin_group_id="1",
            )
        )
        await session.commit()

    monkeypatch.setattr(replay_service, "get_session", session_factory)
    request = await replay_service.review_request("9", "1")
    assert await replay_service.append_recorded_message(
        request.id,
        "9",
        "1",
        "9",
        [{"type": "text", "data": {"text": "review result"}}],
    )
    completed = await replay_service.end_recording("9", "1")
    assert completed.id == request.id
    assert completed.status == "completed"
    assert completed.recording_ended_at is not None
    await engine.dispose()


@pytest.mark.asyncio
async def test_reviewer_can_submit_again_without_cooldown(
    replay_service, monkeypatch
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    request_model = replay_service.OsuReplayRequest
    async with engine.begin() as connection:
        await connection.run_sync(request_model.__table__.create)

    session_factory = async_sessionmaker(engine, expire_on_commit=True)
    async with session_factory() as session:
        session.add(
            request_model(
                user_qq="9",
                osu_username="old-player",
                status="completed",
                created_at=datetime(2026, 1, 1),
                recording_ended_at=datetime(2026, 9, 27),
                origin_group_id="1",
            )
        )
        await session.commit()

    monkeypatch.setattr(replay_service, "get_session", session_factory)
    with pytest.raises(replay_service.CooldownActive):
        await replay_service.submit_request("9", "new-player", "1")

    request = await replay_service.submit_request(
        "9", "new-player", "1", cooldown_exempt=True
    )
    assert request.osu_username == "new-player"
    await engine.dispose()
