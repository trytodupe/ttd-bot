from __future__ import annotations

import time
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any

from .rules import WINDOW_SIZE, Risk, fingerprint, is_exempt, penalty


@dataclass(frozen=True, slots=True)
class Entry:
    message_id: int
    raw: str
    user_id: int
    timestamp: float
    sequence: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> Entry:
        return cls(
            message_id=int(item["message_id"]),
            raw=str(item["raw"]),
            user_id=int(item["user_id"]),
            timestamp=float(item["timestamp"]),
            sequence=int(item.get("sequence") or 0),
        )


@dataclass(slots=True)
class Pending:
    raw: str
    user_id: int
    created_at: float
    echo_id: int | None = None


class RepeatTracker:
    """A bounded, conservative view of Cabbage's group-wide rolling window.

    Pending sends participate in predictions without evicting committed history.
    Upstream's ring-buffer boundary bug can omit an entry; counting the full
    window here deliberately errs towards adding an extra exclamation mark.
    """

    def __init__(self) -> None:
        self.entries: list[Entry] = []
        self.pending: dict[int, Pending] = {}
        self.complete = False
        self.notices: list[dict[str, Any]] = []
        self._seen: dict[int, None] = {}
        self._observed = 0
        self._token = 0

    def observe(
        self,
        message_id: int,
        raw: str,
        *,
        user_id: int,
        timestamp: float | None = None,
        sequence: int = 0,
    ) -> bool:
        entry = Entry(int(message_id), raw, int(user_id), timestamp or time.time(), sequence)
        if entry.message_id in self._seen:
            # Replace the predicted send representation with the actual wire echo.
            for i, previous in enumerate(self.entries):
                if previous.message_id == entry.message_id:
                    if not sequence:
                        entry = Entry(entry.message_id, raw, entry.user_id, previous.timestamp, previous.sequence)
                    self.entries[i] = entry
                    break
            return False
        self._seen[entry.message_id] = None
        if len(self._seen) > WINDOW_SIZE * 4:
            del self._seen[next(iter(self._seen))]
        self.entries.append(entry)
        self.entries = self.entries[-WINDOW_SIZE:]
        self._observed += 1
        self.complete |= self._observed >= WINDOW_SIZE
        for pending in self.pending.values():
            if pending.echo_id is None and pending.user_id == user_id and pending.raw == raw:
                pending.echo_id = entry.message_id
                break
        return True

    def _window(self) -> list[str]:
        # A cancelled API call may never reach its post-hook. Such a reservation
        # stays conservative for two minutes, then stops consuming window space.
        now = time.monotonic()
        for token, pending in list(self.pending.items()):
            if now - pending.created_at > 120:
                del self.pending[token]
                self.mark_incomplete()
        # Unconfirmed sends must not evict committed entries: they may fail.
        # Count them as extra possible matches until an echo/result confirms them.
        return [entry.raw for entry in self.entries[-(WINDOW_SIZE - 1):]] + [
            pending.raw for pending in self.pending.values() if pending.echo_id is None
        ]

    def assess(self, raw: str) -> Risk:
        key = fingerprint(raw)
        count = min(WINDOW_SIZE, 1 + sum(fingerprint(previous) == key for previous in self._window()))
        probability, duration = penalty(count)
        return Risk(raw, count, probability, duration, not is_exempt(raw) and (count >= 6 or not self.complete))

    def reserve(self, raw: str, *, user_id: int) -> int:
        self._token += 1
        self.pending[self._token] = Pending(raw, int(user_id), time.monotonic())
        return self._token

    def finish(self, token: int, message_id: int | None, *, failed: bool = False) -> None:
        pending = self.pending.pop(token, None)
        if pending is None or failed:
            return
        if message_id is not None and message_id not in self._seen:
            self.observe(message_id, pending.raw, user_id=pending.user_id)
        elif message_id is None and pending.echo_id is None:
            # A successful but unidentifiable send makes the window uncertain.
            self.complete = False
            self._observed = 0

    def risks(self, limit: int = 12) -> list[Risk]:
        window = self._window()
        counts = Counter(fingerprint(raw) for raw in window)
        samples = {fingerprint(raw): raw for raw in window}
        risks = []
        for key, count in counts.items():
            if count < 5:
                continue
            # The protected form is exempt now, but its unprotected counterpart
            # will still match the retained history on the next send.
            raw = samples[key].replace("!", "").replace("！", "")
            if is_exempt(raw):
                continue
            next_count = min(WINDOW_SIZE, count + 1)
            probability, duration = penalty(next_count)
            risks.append(Risk(raw, next_count, probability, duration, True))
        return sorted(risks, key=lambda risk: risk.count, reverse=True)[:limit]

    def mark_incomplete(self) -> None:
        self.complete = False
        self._observed = 0

    def record_notice(self, kind: str, **details: Any) -> None:
        self.notices.append({"kind": kind, "timestamp": time.time(), **details})
        self.notices = self.notices[-8:]

    def replace_history(self, history: list[dict[str, Any]]) -> None:
        entries: dict[int, Entry] = {}
        for item in history:
            try:
                entry = Entry.from_dict(item)
            except (TypeError, ValueError, KeyError):
                continue
            entries[entry.message_id] = entry
        history_count = len(entries)
        # Live events received while fetching history win over the snapshot.
        entries.update({entry.message_id: entry for entry in self.entries})
        self.entries = sorted(entries.values(), key=lambda entry: (entry.timestamp, entry.sequence))[-WINDOW_SIZE:]
        self._seen = dict.fromkeys(entry.message_id for entry in self.entries)
        self.complete = history_count >= WINDOW_SIZE or self._observed >= WINDOW_SIZE

    def to_payload(self) -> dict[str, Any]:
        return {"version": 1, "entries": [entry.to_dict() for entry in self.entries], "notices": list(self.notices)}

    @classmethod
    def from_payload(cls, payload: object) -> RepeatTracker:
        tracker = cls()
        if not isinstance(payload, dict):
            return tracker
        items = payload.get("entries", [])
        if not isinstance(items, list):
            return tracker
        tracker.replace_history([item for item in items if isinstance(item, dict)])
        # Offline traffic is unknown until history has been fetched again.
        tracker.complete = False
        notices = payload.get("notices", [])
        if isinstance(notices, list):
            tracker.notices = [item for item in notices[-8:] if isinstance(item, dict)]
        return tracker
