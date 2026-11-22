"""Startup garbage-collector tuning to reduce stop-the-world gen2 stalls."""

from __future__ import annotations

import gc
import os
from typing import Any

from loguru import logger

DEFAULT_GC_THRESHOLD: tuple[int, int, int] = (2000, 20, 20)


def _env_enabled(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def configure_gc_tuning(
    *,
    threshold: tuple[int, int, int] = DEFAULT_GC_THRESHOLD,
    freeze: bool = True,
) -> dict[str, Any]:
    """Freeze static startup objects and raise cyclic GC thresholds.

    Called once after plugins are loaded and before the event loop starts so
    long-lived module/class/ORM/matcher objects are excluded from gen2 scans
    and transient anyio/NoneBot containers are reclaimed by refcount before
    triggering full collections.
    """
    if not _env_enabled("TTD_GC_TUNE_ENABLED", default=True):
        return {
            "enabled": False,
            "threshold": gc.get_threshold(),
            "frozen_count": gc.get_freeze_count(),
        }

    gc.collect()
    if freeze:
        gc.freeze()
    gc.set_threshold(*threshold)
    frozen_count = gc.get_freeze_count()
    logger.info(
        f"Configured GC tuning: threshold={threshold}, frozen_objects={frozen_count}"
    )
    return {
        "enabled": True,
        "threshold": gc.get_threshold(),
        "frozen_count": frozen_count,
    }
