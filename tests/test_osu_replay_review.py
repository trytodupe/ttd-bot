from datetime import datetime
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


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
