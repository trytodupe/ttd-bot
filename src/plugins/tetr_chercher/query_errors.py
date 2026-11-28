from __future__ import annotations


TETR_IO_COPY_PASTA = (
    "TETR.IO 是一款由 osk 开发的免费在线多人俄罗斯方块游戏，于 2020 年 3 月发布。"
    "它以现代美术风格、流畅的操作手感和高竞技性著称，核心特色是拥有名为 "
    "TETRA LEAGUE 的排位匹配系统，让全球玩家能实时对战。\n"
    "游戏支持 Windows、macOS 和 Linux，可直接在浏览器游玩或下载桌面客户端。"
    "模式涵盖排位 1v1、爬楼“QUICK PLAY”，以及 40 行、两分钟闪电战等单机挑战。"
)

MISSING_BINDING_NOTE = (
    "❌ 请先绑定账号：ttd tetr bind <id>.\n\n"
    f"你说得对，{TETR_IO_COPY_PASTA}"
)

PLAYER_NOT_FOUND_NOTE = f"玩家不存在或未注册。\n{TETR_IO_COPY_PASTA}"


class TetrQueryError(Exception):
    """A query failure with a stable kind and a user-facing reason."""

    def __init__(self, kind: str, reason: str):
        self.kind = kind
        self.reason = reason
        super().__init__(reason)


def format_query_failure(error: TetrQueryError) -> str:
    if error.kind == "user_not_found":
        return PLAYER_NOT_FOUND_NOTE
    return f"❌ 查询失败：{error.reason}"
