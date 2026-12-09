from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Visibility = Literal["public", "admin", "background", "internal"]


@dataclass(frozen=True)
class FeatureDoc:
    key: str
    title: str
    description: str
    providers: tuple[str, ...]
    visibility: Visibility = "public"
    commands: tuple[str, ...] = ()
    more_info: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)
    aliases: tuple[str, ...] = field(default_factory=tuple)


FEATURE_DOCS: tuple[FeatureDoc, ...] = (
    FeatureDoc(
        key="boop",
        title="Boop",
        description="给群友发送一条私聊 Boop! 消息。",
        providers=("boop",),
        commands=("/boop @目标",),
    ),
    FeatureDoc(
        key="help",
        title="帮助索引",
        description="查看 ttd-bot 的功能列表和具体用法。",
        providers=("ttd_help",),
        commands=("ttd help", "ttd help <功能名>"),
    ),
    FeatureDoc(
        key="ping",
        title="自动提醒",
        description="提议关键词别名，通过群聊表情投票后自动 @ 对应用户。",
        providers=("auto_ping",),
        commands=(
            "ttd ping add <别名> @用户",
            "ttd ping remove <别名>",
            "ttd ping list",
        ),
        notes=("超级用户直接添加别名；普通用户只能 remove 自己的别名。",),
    ),
    FeatureDoc(
        key="cabbage_guard",
        title="白菜观察站",
        description="追踪白菜复读禁言风险，给危险出站消息补 !，并向聊天模型提供群内现场信息。",
        providers=("cabbage_guard",),
        visibility="background",
        commands=("白菜",),
        notes=("仅限群 136312506；直接发送纯文本“白菜”，无需 ttd 前缀或 @。",),
        aliases=("白菜",),
    ),
    FeatureDoc(
        key="react",
        title="自动回应",
        description="普通模式以 5% 概率回应；轮转模式持续轮换表情。",
        providers=("auto_react",),
        visibility="admin",
        commands=(
            "ttd react add <QQ号>",
            "ttd react remove <QQ号>",
            "ttd react set <QQ号> <表情或ID>",
            "ttd react unset <QQ号>",
            "ttd react loop add <QQ号>",
            "ttd react loop remove <QQ号>",
        ),
    ),
    FeatureDoc(
        key="chat",
        title="聊天统计",
        description="生成指定用户最近若干天的消息分布和活跃时间统计图。",
        providers=("chat_statistics",),
        commands=("ttd chat [天数]", "ttd chat [天数] @用户"),
    ),
    FeatureDoc(
        key="cite",
        title="引用计数",
        description="统计本群回复引用次数。",
        providers=("citation_counter",),
        commands=("ttd cite", "ttd cite today", "ttd cite yesterday", "ttd cite total"),
    ),
    FeatureDoc(
        key="coc_apk",
        title="部落冲突 APK 检查",
        description="定时检查 Clash of Clans APK 更新并上传到目标群。",
        providers=("coc_apk_checker",),
        visibility="background",
    ),
    FeatureDoc(
        key="coc_war",
        title="部落冲突部落战 / 联赛查询",
        description="只读查询部落战与部落战联赛状态、剩余时间及未出刀成员，支持绑定 QQ 并定时提醒。",
        providers=("coc_war_checker",),
        commands=(
            "ttd coc / ttd coc war / cocl",
            "吐刀乐",
            "ttd coc bind <#玩家标签> [@群友]",
            "ttd coc unbind <#玩家标签>",
            "ttd coc binds",
        ),
        notes=(
            "ttd coc / cocl 可在任意群查询；绑定、吐刀乐与定时播报仅限群 939830691。",
            "直接发送“吐刀乐”（无需 ttd 前缀）可立即查询并 @ 未出刀成员。",
        ),
        aliases=("coc", "cocl", "吐刀乐"),
    ),
    FeatureDoc(
        key="easy_trigger",
        title="轻量触发器",
        description="不告诉你。",
        providers=("easy_trigger",),
        visibility="background",
    ),
    FeatureDoc(
        key="mc",
        title="Minecraft 服务器状态",
        description="查询并监控群内配置的 Minecraft Java 服务器状态。",
        providers=("mc_server_checker",),
        commands=("ttd mc add <服务器地址>", "ttd mc remove <服务器地址>", "福"),
    ),
    FeatureDoc(
        key="release_note",
        title="版本更新提醒",
        description="启动时检查版本更新并发布更新日志。",
        providers=("release_note",),
        visibility="background",
        commands=("检查更新",),
    ),
    FeatureDoc(
        key="sticker_to_image",
        title="表情转图片",
        description="把表情包转换为普通图片。",
        providers=("sticker_to_image",),
        commands=("私聊发送表情", "群聊 @机器人 并发送表情"),
    ),
    FeatureDoc(
        key="tetr",
        title="TETR.IO 查询",
        description="绑定并查询 TETR.IO 玩家数据、最近排位赛与 Quick Play 记录、RD 衰减状态与 TR/RD 历史曲线。",
        providers=("tetr_chercher",),
        commands=(
            "ttd tetr bind <用户名>",
            "ttd tetr [用户名/@用户]",
            "tetr [用户名/@用户]",
            "tetl[#<序号>] [用户名/@用户]",
            "tetls[#<局数>] [用户名/@用户]",
            "tetq[#<序号>] [用户名/@用户]",
            "tetqs[#<局数>] [用户名/@用户]",
            "tetp [用户名/@用户/段位]",
            "tetrd [用户名/@用户]",
            "teth [rd] [用户名/@用户]",
            "teth [rd] [用户名/@用户] vs <用户名/@用户>",
        ),
    ),
    FeatureDoc(
        key="etx",
        title="Elitebotix 查询",
        description="查询 osu! 玩家 Elitebotix duel rating。",
        providers=("_etx_query",),
        commands=("etx <osu! 用户名>",),
    ),
    FeatureDoc(
        key="quickmatch",
        title="osu! Quickmatch 查询",
        description="查询 osu! 玩家 quickmatch 数据。",
        providers=("_quickmatch_query",),
        commands=("qm <osu! 用户名>", "quickmatch <osu! 用户名>"),
    ),
    FeatureDoc(
        key="sv2",
        title="osu! ScoreV2 查询",
        description="查询 osu! 玩家自 2022-11 起的 ScoreV2 playcount 和占比。",
        providers=("scorev2_query",),
        commands=("ttd sv2 <osu! 用户名>",),
    ),
    FeatureDoc(
        key="osu_replay_review",
        title="osu! 回放反馈排队",
        description="申请 osu! 回放反馈，丁一丁接单后录制并发布到申请群。",
        providers=("osu_replay_review",),
        visibility="admin",
        commands=(
            "丁丁 queue <osu用户名>",
            "丁丁 status",
            "丁丁 cancel",
            "丁一丁：丁丁老巢",
            "丁一丁：丁丁 review [#]",
            "丁一丁：丁丁 review cancel",
            "丁丁 reviewer add/remove @用户",
            "丁丁 reviewer",
            "丁丁 reset <QQ号>",
        ),
        aliases=("丁丁",),
    ),
    FeatureDoc(
        key="status",
        title="服务器状态",
        description="查看机器人所在服务器状态。",
        providers=("nonebot_plugin_status",),
        commands=("status", "状态", "戳一戳")
    ),
    FeatureDoc(
        key="wordcloud",
        title="词云",
        description="根据群消息生成词云。",
        providers=("nonebot_plugin_wordcloud",),
        commands=("今日词云", "昨日词云", "历史词云 [日期或时间段]", "我的今日词云"),
        more_info='更多用法见依赖插件内置帮助：发送 "词云"。',
    ),
    FeatureDoc(
        key="add_friends",
        title="好友与群邀请管理",
        description="处理好友申请和群邀请，支持查看、同意、拒绝和清空待处理申请。",
        providers=("nonebot_plugin_add_friends",),
        visibility="admin",
        commands=(
            "查看申请",
            "同意申请 <QQ号|群号>",
            "拒绝申请 <QQ号|群号>",
            "同意全部申请",
            "拒绝全部申请",
            "清空申请列表",
        ),
    ),
    FeatureDoc(
        key="access_request",
        title="私聊权限申请",
        description="管理插件能力申请，当前用于 moellmchat 私聊开通审批。",
        providers=("access_request",),
        visibility="admin",
        commands=(
            "查看权限申请",
            "同意权限申请 <request_id>",
            "拒绝权限申请 <request_id>",
        ),
    ),
    FeatureDoc(
        key="authrespond",
        title="插件响应权限",
        description="管理插件级和群级响应黑白名单。",
        providers=("nonebot_plugin_authrespond",),
        visibility="admin",
        commands=("#<插件>拉黑<用户>", "#<插件>加白<用户>", "#<插件>封禁群", "#<插件>加群白"),
    ),
    FeatureDoc(
        key="deer",
        title="鹿管签到",
        description="鹿管签到、排行和补签。",
        providers=("nonebot_plugin_deer_pipe",),
        commands=("🦌", "鹿", "🦌榜", "🦌历", "补🦌 <日期>", "🦌帮助"),
        more_info='更多用法见依赖插件内置帮助：发送 "🦌帮助" 或 "鹿帮助"。',
    ),
    FeatureDoc(
        key="groupmate_waifu",
        title="娶群友",
        description="随机娶一个群友做老婆。",
        providers=("nonebot_plugin_groupmate_waifu",),
        commands=("娶群友", "透群友"),
    ),
    FeatureDoc(
        key="steam",
        title="Steam 游戏状态",
        description="绑定 Steam 用户并播报群友游戏状态，也可解析 Steam 商店链接。",
        providers=("nonebot_plugin_steam_game_status",),
        commands=(
            "steam add <Steam ID>",
            "steam del <Steam ID>",
            "steam list",
        ),
        more_info='更多用法见依赖插件主页：https://github.com/nek0us/nonebot-plugin-steam-game-status',
    ),
    FeatureDoc(
        key="parser",
        title="链接解析",
        description="自动解析 B 站、抖音、快手、微博、小红书、YouTube、TikTok、Twitter、AcFun、NGA 等链接。",
        providers=("nonebot_plugin_parser",),
        commands=("发送支持平台的链接、BV号、小程序或卡片",),
        notes=("当前关闭私聊解析；X/Twitter 与 YouTube 群聊解析要求群内存在超级用户。",),
    ),
    FeatureDoc(
        key="sub",
        title="B站订阅",
        description="订阅 B 站 UP 主，在新动态或开播时推送到本群。",
        providers=("bilibili_subscription",),
        commands=(
            "ttd sub add <UID>",
            "ttd sub remove <UID>",
            "ttd sub list",
        ),
        notes=("添加和移除订阅需要群管理员或超级用户权限。",),
    ),
    FeatureDoc(
        key="moellmchats",
        title="群聊 LLM",
        description="在群聊中 @ 机器人进行多轮上下文对话。",
        providers=("nonebot_plugin_moellmchats",),
        commands=("@机器人 <消息>", "ttd llm status"),
    ),
    FeatureDoc(
        key="youmind",
        title="YouMind 项目代理",
        description="把合并转发中的聊天和素材导入独立 YouMind 项目，并继续 Agent 对话。",
        providers=("youmind_agent",),
        commands=("回复合并转发并 @机器人 <任务>", "ttd youmind status"),
        notes=("当前仅在指定群聊开放；同一条合并转发会复用同一个 YouMind 项目。",),
    ),
    FeatureDoc(
        key="counter_game",
        title="接龙游戏",
        description="群共享接龙游戏。任何人发送纯数字消息参与，群内从 1 开始递增接龙。",
        providers=("counter_game",),
        commands=("发送纯数字消息参与",),
    ),
)

IGNORED_PROVIDERS: frozenset[str] = frozenset(
    {
        "_counter_game",  # Disabled plugin directory; not loaded by NoneBot.
        "nonebot-plugin-auto-sendlike",
        "nonebot_plugin_chatrecorder",
        "nonebot_plugin_clovers",
        "dev_agent_gateway",
        "group_superuser_gate",
        "keep_alive",
        "nonebot_plugin_localstore",
        "nonebot_plugin_orm",
        "nonebot_plugin_uninfo",
    }
)

_DOCS_BY_KEY = {doc.key: doc for doc in FEATURE_DOCS}
_PROVIDER_TO_DOC_KEYS: dict[str, list[str]] = {}
for _doc in FEATURE_DOCS:
    for _provider in _doc.providers:
        _PROVIDER_TO_DOC_KEYS.setdefault(_provider, []).append(_doc.key)


def get_feature_doc(key: str) -> FeatureDoc | None:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _DOCS_BY_KEY:
        return _DOCS_BY_KEY[normalized]
    doc_keys = _PROVIDER_TO_DOC_KEYS.get(normalized)
    if doc_keys:
        return _DOCS_BY_KEY[doc_keys[0]]
    for doc in FEATURE_DOCS:
        if normalized == doc.title.lower():
            return doc
        if normalized in {alias.lower() for alias in doc.aliases}:
            return doc
    return None


def iter_visible_docs(*, include_admin: bool = False, include_background: bool = False) -> list[FeatureDoc]:
    docs: list[FeatureDoc] = []
    for doc in FEATURE_DOCS:
        if doc.visibility == "internal":
            continue
        if doc.visibility == "admin" and not include_admin:
            continue
        if doc.visibility == "background" and not include_background:
            continue
        docs.append(doc)
    return docs


def documented_providers() -> set[str]:
    return {provider for doc in FEATURE_DOCS for provider in doc.providers}
