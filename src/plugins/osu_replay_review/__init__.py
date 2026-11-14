from nonebot import get_plugin_config
from nonebot.plugin import PluginMetadata

from .config import Config

config = get_plugin_config(Config)

__plugin_meta__ = PluginMetadata(
    name="osu! 回放反馈",
    description="排队申请 osu! 回放反馈，并录制后发布到申请群。",
    usage=(
        "丁丁 queue <osu用户名>\n"
        "丁丁 status\n"
        "丁丁 cancel\n"
        "丁一丁使用 丁丁老巢 / 丁丁 review [#] / 丁丁 review cancel"
    ),
    supported_adapters={"~onebot.v11"},
)

from . import model  # noqa: E402, F401
from . import __main__ as _main  # noqa: E402, F401
