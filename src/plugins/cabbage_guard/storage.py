from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .tracker import RepeatTracker


def load_tracker(path: Path) -> RepeatTracker:
    try:
        return RepeatTracker.from_payload(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return RepeatTracker()


def save_tracker(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = handle.name
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
