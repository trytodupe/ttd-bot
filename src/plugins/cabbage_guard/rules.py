"""Cabbage's public dev rules, checked 2026-11-15.

Source: Mother-Ship/cabbageWeb, SmokeUtil.java, MsgQueue.java and
constant/pattern/{RegularPattern,CQCodePattern}.java. Keep CQ codes intact:
the upstream comparison retains their letters and digits, including reply IDs.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

GROUP_ID = 136312506
CABBAGE_ID = 1335734629
WINDOW_SIZE = 300
COMMAND = re.compile(r"[!！]\s*([^#:： ]*)\s*(.*)", re.ASCII)
# This deliberately mirrors upstream's greedy, anchored expression.
SINGLE_IMAGE = re.compile(r"^\[CQ:image,file=.+]$")
FILTER = re.compile(r"[^\u4e00-\u9fa5a-zA-Z0-9]")


def cabbage_raw(raw: str) -> str:
    return raw.replace("&#91;", "[").replace("&#93;", "]").replace("&#44;", ",")


def fingerprint(raw: str) -> str:
    raw = cabbage_raw(raw)
    filtered = SINGLE_IMAGE.sub("", FILTER.sub("", raw))
    return filtered or raw


def is_exempt(raw: str) -> bool:
    raw = cabbage_raw(raw)
    return bool(COMMAND.search(raw) or SINGLE_IMAGE.search(raw)) or len(raw.encode("utf-16-le", errors="surrogatepass")) < 6


def penalty(count: int) -> tuple[float, int]:
    round_ = count - 5
    if round_ <= 0:
        return 0.0, 0
    probability = 1 - 0.5 ** round_
    hours = 2 ** (round_ - 1) if round_ <= 5 else 24 * max(1, round_ - 5)
    return probability, min(hours * 3600, 30 * 86400)


@dataclass(frozen=True, slots=True)
class Risk:
    raw: str
    count: int
    probability: float
    duration: int
    protect: bool


def format_probability(value: float) -> str:
    return f"{value * 100:.3f}".rstrip("0").rstrip(".") + "%"


def format_duration(seconds: int) -> str:
    if seconds >= 86400 and seconds % 86400 == 0:
        return f"{seconds // 86400}天"
    return f"{seconds // 3600}小时"
