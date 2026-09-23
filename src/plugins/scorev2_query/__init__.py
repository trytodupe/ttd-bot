from nonebot.plugin import PluginMetadata


__plugin_meta__ = PluginMetadata(
    name="scorev2-query",
    description="查询 osu! 玩家自 2022-11 起的 ScoreV2 playcount 和占比。",
    usage="ttd sv2 <osu! 用户名>",
)

from . import __main__ as _main  # noqa: E402, F401
