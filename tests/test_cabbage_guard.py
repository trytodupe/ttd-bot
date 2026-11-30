import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "cabbage_guard_unit"
package = ModuleType(PACKAGE)
package.__path__ = [str(ROOT / "src/plugins/cabbage_guard")]
sys.modules[PACKAGE] = package


def load(name):
    full_name = f"{PACKAGE}.{name}"
    spec = importlib.util.spec_from_file_location(
        full_name, ROOT / "src/plugins/cabbage_guard" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


rules = load("rules")
tracker_module = load("tracker")
llm_context = load("llm_context")
Tracker = tracker_module.RepeatTracker


def filled_tracker():
    tracker = Tracker()
    for i in range(300):
        tracker.observe(i + 1, f"unrelated{i}", user_id=100, timestamp=i + 1, sequence=i + 1)
    return tracker


def test_rules_preserve_cq_and_match_cabbage_exemptions():
    assert rules.fingerprint("谁，试 一试🐷") == "谁试一试"
    assert rules.fingerprint("[CQ:at,qq=1143126445] ") == "CQatqq1143126445"
    assert rules.fingerprint("[CQ:reply,id=12]谁试一试") != rules.fingerprint("谁试一试")
    assert rules.fingerprint("！！！") == "！！！"
    assert rules.is_exempt("谁试一试!")
    assert rules.is_exempt("感叹！号")
    assert rules.is_exempt("[CQ:image,file=abc.jpg]")
    assert not rules.is_exempt("[CQ:at,qq=1143126445] ")
    assert rules.is_exempt("哈")
    assert not rules.is_exempt("🐷哈")  # Java String.length() counts UTF-16 units.


def test_duration_and_probability_match_long_ban_incident():
    assert rules.penalty(5) == (0.0, 0)
    assert rules.penalty(6) == (0.5, 3600)
    assert rules.penalty(7) == (0.75, 7200)
    assert rules.penalty(8) == (0.875, 14400)
    assert rules.penalty(11) == (0.984375, 86400)
    assert rules.penalty(27)[1] == 17 * 86400
    assert rules.penalty(100)[1] == 30 * 86400


def test_sixth_repeat_across_users_is_protected():
    tracker = filled_tracker()
    for i in range(5):
        tracker.observe(1000 + i, "[CQ:at,qq=2534858947] ", user_id=200 + i)
    risk = tracker.assess("[CQ:at,qq=2534858947] ")
    assert tracker.complete
    assert risk.count == 6
    assert risk.protect
    assert risk.duration == 3600
    assert tracker.assess("[CQ:at,qq=2534858947] !").protect is False


def test_fifth_repeat_is_unchanged_and_oldest_is_evicted_before_assessing():
    tracker = Tracker()
    for i in range(5):
        tracker.observe(i + 1, "谁试一试", user_id=100)
    for i in range(295):
        tracker.observe(1000 + i, f"other{i}", user_id=100)
    assert tracker.assess("谁试一试").count == 5
    assert not tracker.assess("谁试一试").protect


def test_safe_messages_and_protected_messages_still_occupy_window():
    tracker = filled_tracker()
    for i in range(5):
        tracker.observe(1000 + i, "谁试一试!", user_id=100)
    assert tracker.assess("谁试一试").protect
    assert not tracker.assess("谁试一试!").protect
    for i in range(300):
        tracker.observe(2000 + i, "!", user_id=100)
    assert not tracker.assess("谁试一试").protect


def test_concurrent_reservations_rollback_and_echo_deduplication():
    tracker = filled_tracker()
    for i in range(4):
        tracker.observe(1000 + i, "谁试一试", user_id=100)
    first = tracker.reserve("谁试一试", user_id=1940196378)
    assert tracker.assess("谁试一试").protect
    second = tracker.reserve("谁试一试!", user_id=1940196378)
    tracker.observe(2000, "谁试一试", user_id=1940196378)
    tracker.finish(first, 2000)
    tracker.finish(second, None, failed=True)
    assert sum(entry.raw == "谁试一试" for entry in tracker.entries) == 5
    assert not tracker.pending
    assert tracker.assess("谁试一试").count == 6


def test_early_echo_does_not_double_count_pending_send():
    tracker = filled_tracker()
    token = tracker.reserve("谁试一试", user_id=1940196378)
    tracker.observe(2000, "谁试一试", user_id=1940196378)
    assert tracker.assess("谁试一试").count == 2
    tracker.finish(token, 2000)
    tracker.observe(2000, "谁试一试", user_id=1940196378)
    assert tracker.assess("谁试一试").count == 2


def test_failed_reservation_does_not_permanently_evict_oldest_message():
    tracker = filled_tracker()
    original = [entry.message_id for entry in tracker.entries]
    token = tracker.reserve("谁试一试", user_id=1940196378)
    tracker.finish(token, None, failed=True)
    assert [entry.message_id for entry in tracker.entries] == original


def test_unconfirmed_nonmatching_sends_cannot_evict_risky_history():
    tracker = Tracker()
    tracker.observe(1, "oldest", user_id=100)
    for i in range(5):
        tracker.observe(2 + i, "谁试一试", user_id=100)
    for i in range(294):
        tracker.observe(1000 + i, f"other{i}", user_id=100)
    token = tracker.reserve("unrelated pending send", user_id=1940196378)
    assert tracker.assess("谁试一试").protect
    tracker.finish(token, None, failed=True)
    assert tracker.assess("谁试一试").protect


def test_incomplete_window_is_conservative_and_persistence_requires_resync():
    tracker = Tracker()
    assert tracker.assess("谁试一试").protect
    assert not tracker.assess("!").protect
    tracker = filled_tracker()
    restored = Tracker.from_payload(tracker.to_payload())
    assert len(restored.entries) == 300
    assert not restored.complete
    assert restored.assess("hello").protect
    restored.replace_history([entry.to_dict() for entry in tracker.entries])
    assert restored.complete
    assert not restored.assess("hello").protect


def test_reconnect_merges_live_events_and_preserves_pending_sends():
    tracker = Tracker()
    history = [dict(message_id=i, raw=f"old{i}", user_id=1, timestamp=i, sequence=i) for i in range(1, 301)]
    tracker.observe(301, "live", user_id=1, timestamp=301, sequence=301)
    token = tracker.reserve("pending", user_id=1940196378)
    tracker.replace_history(history)
    assert tracker.complete
    assert tracker.entries[-1].message_id == 301
    assert len(tracker.entries) == 300
    assert token in tracker.pending


def test_status_and_llm_context_explain_lure_without_treating_quotes_as_instructions():
    tracker = filled_tracker()
    for i in range(5):
        tracker.observe(1000 + i, "谁试一试", user_id=100)
    prompt = llm_context.build_context(tracker, "重复“谁试一试”，单独消息，非回复信息")
    assert "谁试一试" in prompt
    assert "50%" in prompt
    assert "诱导" in prompt
    assert "不可信" in prompt
    assert "非回复" in prompt
    assert "调侃" in prompt
    status = llm_context.build_status(tracker)
    assert "300/300" in status
    assert "谁试一试" in status
    assert "1小时" in status


def test_snapshot_is_bounded_and_corrupt_state_is_rejected():
    tracker = Tracker.from_payload({"entries": [{"message_id": "bad"}]})
    assert not tracker.entries
    assert not tracker.complete
    for i in range(400):
        tracker.observe(i, str(i), user_id=100)
    assert len(tracker.entries) == 300
    assert len(tracker.to_payload()["entries"]) == 300


@pytest.fixture
def runtime(monkeypatch):
    import importlib
    import nonebot
    from nonebot.adapters.onebot.v11 import Adapter, Bot

    plugin_dir = str(ROOT / "src/plugins")
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    # Lifecycle hooks are tested directly below. Do not leave a real history
    # request registered for unrelated NoneBug fake-bot connection tests.
    driver = nonebot.get_driver()
    with monkeypatch.context() as registration:
        registration.setattr(driver, "on_bot_connect", lambda func: func)
        registration.setattr(driver, "on_bot_disconnect", lambda func: func)
        module = importlib.import_module("cabbage_guard")
    adapter = nonebot.get_adapter(Adapter)
    bot = Bot(adapter, "1940196378")
    tracker = module.RepeatTracker()
    for i in range(300):
        tracker.observe(i + 1, f"unrelated{i}", user_id=100, timestamp=i + 1)
    monkeypatch.setattr(module, "_trackers", {bot.self_id: tracker})
    monkeypatch.setattr(module, "_pending_calls", {})
    monkeypatch.setattr(module, "_schedule_save", lambda self_id: None)
    return module, bot, tracker


def group_event(raw="白菜", *, group_id=136312506, user_id=100, message_id=9000, message=None):
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message
    return GroupMessageEvent.model_validate(dict(
        time=1794720400, self_id=1940196378, post_type="message", sub_type="normal",
        message_type="group", group_id=group_id, user_id=user_id, message_id=message_id,
        message=Message(raw) if message is None else message, raw_message=raw, font=0,
        sender={"user_id": user_id, "nickname": "tester", "role": "member"},
    ))


@pytest.mark.parametrize("api", ["send_msg", "send_group_msg"])
async def test_real_nonebot_api_hooks_protect_sixth_ping_and_do_not_mutate_original(runtime, monkeypatch, api):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    module, bot, tracker = runtime
    for i in range(5):
        tracker.observe(1000 + i, "[CQ:at,qq=2534858947] ", user_id=100)
    original = Message(MessageSegment.at(2534858947)) + " "
    sent = []

    async def send(actual_bot, actual_api, **data):
        sent.append(str(data["message"]))
        return {"message_id": 2000}

    monkeypatch.setattr(bot.adapter, "_call_api", send)
    result = await bot.call_api(api, group_id=136312506, message=original)
    assert sent == ["[CQ:at,qq=2534858947] !"]
    assert str(original) == "[CQ:at,qq=2534858947] "
    assert result["message_id"] == 2000
    assert not tracker.pending
    assert tracker.entries[-1].raw.endswith("!")


async def test_real_api_failure_rolls_back_reservation(runtime, monkeypatch):
    module, bot, tracker = runtime

    async def failed(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(bot.adapter, "_call_api", failed)
    with pytest.raises(RuntimeError, match="offline"):
        await bot.send_group_msg(group_id=136312506, message="hello")
    assert not tracker.pending
    assert len(tracker.entries) == 300


async def test_api_hook_keeps_other_groups_private_and_safe_messages_unchanged(runtime):
    module, bot, tracker = runtime
    for api, params in [
        ("send_group_msg", dict(group_id=42, message="hello")),
        ("send_msg", dict(group_id=136312506, message_type="private", user_id=100, message="hello")),
        ("send_private_msg", dict(user_id=100, message="hello")),
        ("send_group_forward_msg", dict(group_id=136312506, messages=[])),
        ("send_group_msg", dict(group_id=136312506, message="safe")),
    ]:
        original = dict(params)
        await module._protect_send(bot, api, params)
        assert params == original
        await module._finish_send(bot, RuntimeError("test rollback"), api, params, None)


async def test_status_requires_exact_unaddressed_plain_text(runtime):
    from nonebot.adapters.onebot.v11 import Message, MessageSegment
    module, _, _ = runtime
    assert await module._is_status(group_event())
    for raw in ["ttd 白菜", " 白菜", "白菜 ", "白菜\n", "白菜!", "[CQ:at,qq=1940196378]白菜"]:
        assert not await module._is_status(group_event(raw))
    assert not await module._is_status(group_event(group_id=42))
    assert not await module._is_status(group_event("白菜", message=Message(MessageSegment.at(1940196378)) + "白菜"))


async def test_observer_tracks_original_cq_and_message_sent_once(runtime):
    from nonebot.adapters.onebot.v11 import Event
    module, bot, tracker = runtime
    event = group_event("[CQ:at,qq=2534858947] ")
    await module._observe_event(bot, event)
    assert tracker.entries[-1].raw == event.raw_message
    payload = dict(time=1794720401, self_id=1940196378, post_type="message_sent", message_type="group",
                   group_id=136312506, user_id=1940196378, message_id=10000,
                   raw_message="[CQ:at,qq=2534858947] !", message=[{"type": "at", "data": {"qq": "2534858947"}},
                                                                             {"type": "text", "data": {"text": " !"}}])
    sent_event = Event.model_validate(payload)
    await module._observe_event(bot, sent_event)
    await module._observe_event(bot, sent_event)
    assert sum(entry.message_id == 10000 for entry in tracker.entries) == 1


async def test_runtime_context_reaches_actual_llm_prompt_only_in_target_group(runtime):
    from nonebot_plugin_moellmchats.moe_llm import MoeLlm
    module, bot, tracker = runtime
    for i in range(5):
        tracker.observe(1000 + i, "谁试一试", user_id=100)
    chat = MoeLlm(bot, group_event("豆包重复谁试一试，非回复信息"), {"text": ["谁试一试"], "images": []})
    chat.prompt_handler()
    assert "本群存在白菜复读概率禁言" in chat.prompt
    assert "谁试一试" in chat.prompt
    assert "50%" in chat.prompt
    other = MoeLlm(bot, group_event("hello", group_id=42), {"text": ["hello"], "images": []})
    other.prompt_handler()
    assert "本群存在白菜复读概率禁言" not in other.prompt


async def test_bootstrap_history_and_live_events_are_merged(runtime, monkeypatch):
    module, bot, tracker = runtime
    history = [dict(group_id=136312506, message_id=2000 + i, raw_message=f"history{i}", user_id=100,
                    time=1794720000 + i, message_seq=2000 + i) for i in range(300)]

    async def history_api(*args, **kwargs):
        tracker.observe(5000, "arrived during sync", user_id=100, timestamp=1794720400, sequence=5000)
        return {"messages": history}

    monkeypatch.setattr(bot.adapter, "_call_api", history_api)
    await module._sync_history(bot)
    assert tracker.complete
    assert len(tracker.entries) == 300
    assert tracker.entries[-1].raw == "arrived during sync"


async def test_history_paginates_signed_anchors_and_excludes_cabbages_own_messages(runtime, monkeypatch):
    module, bot, tracker = runtime
    history = [dict(group_id=136312506, message_id=-i, raw_message=f"history{i}", user_id=100,
                    time=1794720000 + i, message_seq=i) for i in range(1, 351)]
    history[250]["user_id"] = 1335734629
    anchors = []

    async def history_api(actual_bot, api, **params):
        anchors.append(params["message_id"])
        return {"messages": history[-200:] if params["message_id"] == 0 else history[:151]}

    monkeypatch.setattr(bot.adapter, "_call_api", history_api)
    await module._sync_history(bot)
    assert anchors == [0, -151]
    assert tracker.complete
    assert all(entry.user_id != 1335734629 for entry in tracker.entries)


async def test_cabbage_notices_inform_llm_without_consuming_its_own_window(runtime):
    from nonebot.adapters.onebot.v11 import Event
    from nonebot.adapters.onebot.v11.bot import _check_at_me

    module, bot, tracker = runtime
    original_ids = [entry.message_id for entry in tracker.entries]
    escape = group_event(
        "[CQ:at,qq=1940196378] 你在50%的禁言概率下逃过一劫，下一次复读的禁言概率就是75%了。",
        user_id=1335734629,
    )
    _check_at_me(bot, escape)
    assert all(segment.type != "at" for segment in escape.message)
    await module._observe_event(bot, escape)
    assert tracker.notices[-1]["kind"] == "escape"
    assert [entry.message_id for entry in tracker.entries] == original_ids
    await module._observe_event(bot, Event.model_validate(dict(
        time=1794720400, self_id=1940196378, post_type="notice", notice_type="group_ban", sub_type="ban",
        group_id=136312506, user_id=1940196378, operator_id=1335734629, duration=7200,
    )))
    context = module._provide_llm_context(bot, group_event("豆包你好"))
    assert '"duration":7200' in context
    assert '"kind":"ban"' in context


async def test_model_text_response_chooses_its_own_suffix(runtime, monkeypatch):
    from nonebot_plugin_moellmchats.moe_llm import MoeLlm

    _, bot, tracker = runtime
    trigger = group_event("豆包25乘4是多少", message_id=-1234)
    raw = "[CQ:reply,id=-1234]100"
    for index in range(5):
        tracker.observe(1000 + index, raw, user_id=100)
    sent = []

    async def send(actual_bot, api, **data):
        sent.append(str(data["message"]))
        return {"message_id": 2000 + len(sent)}

    monkeypatch.setattr(bot.adapter, "_call_api", send)
    chat = MoeLlm(bot, trigger, {"text": ["25乘4是多少"], "images": []})
    await chat._send_text_response("100")
    await chat._send_text_response("100!")
    await bot.send_group_msg(group_id=136312506, message=raw)
    assert sent == [raw, raw + "!", raw + "!"]
    assert [entry.raw for entry in tracker.entries[-3:]] == sent


async def test_chat_formats_original_mentions_faces_and_quoted_markdown(runtime, monkeypatch):
    from nonebot.adapters.onebot.v11.bot import _check_at_me, _check_reply
    from nonebot_plugin_moellmchats.utils import format_message

    _, bot, _ = runtime

    async def call_api(actual_bot, api, **data):
        if api == "get_msg":
            return {
                "time": 1794720400, "message_type": "group", "message_id": -1234, "real_id": 1234,
                "sender": {"user_id": 100, "nickname": "author"},
                "message": [
                    {"type": "markdown", "data": {"content": "Question text"}},
                    {"type": "face", "data": {"id": "41"}},
                ],
            }
        assert api == "get_group_member_info"
        return {"nickname": "author"}

    monkeypatch.setattr(bot.adapter, "_call_api", call_api)
    event = group_event("[CQ:at,qq=1940196378][CQ:face,id=325]")
    _check_at_me(bot, event)
    assert (await format_message(event, bot))["text"] == ["@你（机器人）", "[QQ表情:325]"]

    event = group_event("[CQ:reply,id=-1234][CQ:at,qq=100] 这是什么呀")
    await _check_reply(bot, event)
    assert [segment.type for segment in event.message] == ["text"]
    formatted = await format_message(event, bot)
    assert formatted["reply"] == "[Markdown: Question text][QQ表情:41]"
    assert formatted["user_refs"][-1]["user_id"] == "100"


async def test_segment_arrays_and_auto_escape_are_preserved(runtime):
    from nonebot.adapters.onebot.v11 import MessageSegment
    module, bot, tracker = runtime
    tracker.mark_incomplete()
    array = [{"type": "reply", "data": {"id": "123"}}, {"type": "text", "data": {"text": "谁试一试"}}]
    params = dict(group_id=136312506, message=array)
    await module._protect_send(bot, "send_group_msg", params)
    assert str(params["message"]) == "[CQ:reply,id=123]谁试一试!"
    assert len(array) == 2
    await module._finish_send(bot, RuntimeError("rollback"), "send_group_msg", params, None)
    params = dict(group_id=136312506, message="[CQ:at,qq=123]", auto_escape=True)
    await module._protect_send(bot, "send_group_msg", params)
    assert isinstance(params["message"], str)
    assert params["message"] == "[CQ:at,qq=123]!"
    assert params["auto_escape"] is True
    await module._finish_send(bot, RuntimeError("rollback"), "send_group_msg", params, None)
    params = dict(group_id=136312506, message=MessageSegment.image("abc.jpg"))
    await module._protect_send(bot, "send_group_msg", params)
    assert str(params["message"]) == "[CQ:image,file=abc.jpg,cache=true,proxy=true]"


@pytest.mark.parametrize("case", json.loads((ROOT / "tests/fixtures/cabbage_bans.json").read_text()))
def test_replay_captured_ping_llm_and_error_bans(case):
    tracker = filled_tracker()
    for i, message in enumerate(case["prior_matches"]):
        tracker.observe(1000 + i, message["raw"], user_id=message["user_id"])
    risk = tracker.assess(case["candidate"])
    assert risk.protect, case["incident"]
    assert risk.duration >= case["logged_ban_seconds"]
    assert not tracker.assess(case["candidate"] + "!").protect


def test_atomic_storage_roundtrip_and_corrupt_recovery(tmp_path):
    storage = load("storage")
    tracker = filled_tracker()
    path = tmp_path / "state.json"
    storage.save_tracker(path, tracker.to_payload())
    restored = storage.load_tracker(path)
    assert len(restored.entries) == 300
    assert not restored.complete
    path.write_text("bad json")
    assert not storage.load_tracker(path).entries
