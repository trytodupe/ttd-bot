"""Exercise the fork's 赞我 matcher without a local handler override."""

import nonebot
import pytest
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebug import App


@pytest.fixture
async def reactions(after_nonebot_init):
    return nonebot.require("nonebot-plugin-auto-sendlike")


def make_event():
    message = Message("赞我")
    return GroupMessageEvent(
        time=1000, self_id=999, post_type="message", sub_type="normal",
        user_id=111, message_type="group", message_id=123,
        message=message, original_message=message, raw_message="赞我",
        font=0, sender={"user_id": 111, "nickname": "test"},
        group_id=717891018, to_me=False,
    )


@pytest.mark.parametrize("count,emoji_id", [(50, "478"), (10, "478"), (0, "479")])
async def test_result_reacts_without_group_reply(reactions, monkeypatch, app: App, count, emoji_id):
    async def like(bot, user_id):
        assert user_id == 111
        return count

    monkeypatch.setattr(reactions, "dian_zan", like)
    async with app.test_matcher(reactions.zan) as ctx:
        bot = ctx.create_bot(base=Bot, self_id="999")
        ctx.receive_event(bot, make_event())
        ctx.should_call_api("set_msg_emoji_like", {
            "message_id": 123, "emoji_id": emoji_id, "set": True,
        })
        await ctx.run()


async def test_reaction_failure_has_no_text_fallback(reactions, monkeypatch):
    async def like(bot, user_id):
        return 50

    monkeypatch.setattr(reactions, "dian_zan", like)
    calls = []

    class FakeBot:
        async def call_api(self, api, **data):
            calls.append(api)
            raise RuntimeError("reaction rejected")

    await reactions.handle_like(FakeBot(), make_event())
    assert calls == ["set_msg_emoji_like"]
