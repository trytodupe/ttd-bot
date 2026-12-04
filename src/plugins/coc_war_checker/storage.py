from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .models import normalize_tag


class BindingError(Exception):
    """Base error for player binding operations."""


class BindingConflictError(BindingError):
    def __init__(self, tag: str, existing_qq: int) -> None:
        self.tag = tag
        self.existing_qq = existing_qq
        super().__init__(f"Tag {tag} is already bound to {existing_qq}")


class BindingNotFoundError(BindingError):
    def __init__(self, tag: str) -> None:
        self.tag = tag
        super().__init__(f"Tag {tag} is not bound")


class BindingPermissionError(BindingError):
    def __init__(self, tag: str, owner_qq: int) -> None:
        self.tag = tag
        self.owner_qq = owner_qq
        super().__init__(f"Tag {tag} belongs to {owner_qq}")


@dataclass(frozen=True)
class PlayerBinding:
    tag: str
    qq_id: int
    player_name: str = ""
    updated_at: str = ""


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


class BindingStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, PlayerBinding]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        entries = raw.get("bindings") if isinstance(raw, dict) else {}
        if not isinstance(entries, dict):
            return {}
        result: dict[str, PlayerBinding] = {}
        for raw_tag, item in entries.items():
            if not isinstance(item, dict) or "qq_id" not in item:
                continue
            try:
                tag = normalize_tag(str(raw_tag))
                qq_id = int(item["qq_id"])
            except (TypeError, ValueError):
                continue
            result[tag] = PlayerBinding(
                tag=tag,
                qq_id=qq_id,
                player_name=str(item.get("player_name") or ""),
                updated_at=str(item.get("updated_at") or ""),
            )
        return result

    def _save(self, bindings: dict[str, PlayerBinding]) -> None:
        payload = {
            "bindings": {tag: asdict(entry) for tag, entry in sorted(bindings.items())}
        }
        _atomic_write_json(self.path, payload)

    def all_bindings(self) -> dict[str, PlayerBinding]:
        return self._load()

    def bind(
        self,
        raw_tag: str,
        qq_id: int,
        *,
        player_name: str = "",
        force: bool = False,
    ) -> PlayerBinding:
        tag = normalize_tag(raw_tag)
        bindings = self._load()
        existing = bindings.get(tag)
        if existing is not None and existing.qq_id != qq_id and not force:
            raise BindingConflictError(tag, existing.qq_id)

        resolved_name = player_name.strip() or (existing.player_name if existing else "")
        entry = PlayerBinding(
            tag=tag,
            qq_id=qq_id,
            player_name=resolved_name,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        bindings[tag] = entry
        self._save(bindings)
        return entry

    def unbind(
        self,
        raw_tag: str,
        *,
        requester_qq: int,
        is_superuser: bool = False,
    ) -> PlayerBinding:
        tag = normalize_tag(raw_tag)
        bindings = self._load()
        existing = bindings.get(tag)
        if existing is None:
            raise BindingNotFoundError(tag)
        if existing.qq_id != requester_qq and not is_superuser:
            raise BindingPermissionError(tag, existing.qq_id)

        del bindings[tag]
        self._save(bindings)
        return existing


class PollStateStore:
    _MAX_HISTORY = 64

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, list[str]]:
        if not self.path.exists():
            return {"notified_preparation": [], "notified_all_attacked": []}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"notified_preparation": [], "notified_all_attacked": []}
        prep = raw.get("notified_preparation")
        done = raw.get("notified_all_attacked")
        return {
            "notified_preparation": [str(x) for x in prep] if isinstance(prep, list) else [],
            "notified_all_attacked": [str(x) for x in done] if isinstance(done, list) else [],
        }

    def _save(self, state: dict[str, list[str]]) -> None:
        _atomic_write_json(self.path, state)

    def has_notified_preparation(self, war_key: str) -> bool:
        return war_key in self._load()["notified_preparation"]

    def has_notified_all_attacked(self, war_key: str) -> bool:
        return war_key in self._load()["notified_all_attacked"]

    def mark_notified_preparation(self, war_key: str) -> None:
        state = self._load()
        keys = [k for k in state["notified_preparation"] if k != war_key]
        keys.append(war_key)
        state["notified_preparation"] = keys[-self._MAX_HISTORY :]
        self._save(state)

    def mark_notified_all_attacked(self, war_key: str) -> None:
        state = self._load()
        keys = [k for k in state["notified_all_attacked"] if k != war_key]
        keys.append(war_key)
        state["notified_all_attacked"] = keys[-self._MAX_HISTORY :]
        self._save(state)
