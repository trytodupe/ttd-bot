"""Normalized SQLite storage for citation_counter with automatic legacy migration."""

from __future__ import annotations

import datetime
import re
import sqlite3
import threading
from pathlib import Path


_LEGACY_GROUP_TABLE_RE = re.compile(r"^group_(\d+)$")
_LEGACY_USER_COL_RE = re.compile(r"^user_(\d+)$")
_INIT_LOCK = threading.Lock()
_INITIALIZED_PATHS: set[Path] = set()


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _migrate_legacy_tables(conn: sqlite3.Connection) -> None:
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    ]
    legacy_tables = [t for t in tables if _LEGACY_GROUP_TABLE_RE.match(t)]
    if not legacy_tables and "groups" not in tables:
        return

    rows_to_upsert: list[tuple[int, str, int, int]] = []
    for table_name in legacy_tables:
        m = _LEGACY_GROUP_TABLE_RE.match(table_name)
        if not m:
            continue
        group_id = int(m.group(1))
        col_info = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        user_cols: list[tuple[int, int]] = []
        date_idx: int | None = None
        for idx, col in enumerate(col_info):
            col_name = str(col[1])
            if col_name == "date":
                date_idx = idx
            else:
                um = _LEGACY_USER_COL_RE.match(col_name)
                if um:
                    user_cols.append((idx, int(um.group(1))))
        if date_idx is None or not user_cols:
            continue

        for row in conn.execute(f'SELECT * FROM "{table_name}"'):
            date_val = str(row[date_idx] or "").strip()
            if not date_val:
                continue
            for col_idx, user_id in user_cols:
                cnt = row[col_idx]
                if isinstance(cnt, int) and cnt > 0:
                    rows_to_upsert.append((group_id, date_val, user_id, cnt))

    with conn:
        if rows_to_upsert:
            conn.executemany(
                """
                INSERT INTO citation_counts (group_id, date, user_id, count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(group_id, date, user_id)
                DO UPDATE SET count = MAX(citation_counts.count, excluded.count)
                """,
                rows_to_upsert,
            )
        for table_name in legacy_tables:
            conn.execute(f'DROP TABLE IF EXISTS "{table_name}"')
        conn.execute('DROP TABLE IF EXISTS "groups"')

    conn.execute("VACUUM")


def ensure_initialized(db_path: Path) -> Path:
    resolved = db_path.resolve()
    if resolved in _INITIALIZED_PATHS and resolved.exists():
        return resolved

    with _INIT_LOCK:
        if resolved in _INITIALIZED_PATHS and resolved.exists():
            return resolved
        with _connect(resolved) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS citation_counts (
                        group_id INTEGER NOT NULL,
                        date TEXT NOT NULL,
                        user_id INTEGER NOT NULL,
                        count INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (group_id, date, user_id)
                    )
                    """
                )
            _migrate_legacy_tables(conn)
        _INITIALIZED_PATHS.add(resolved)
    return resolved


def increment_citation_sync(
    db_path: Path, group_id: int, date: datetime.date, user_id: int
) -> None:
    resolved = ensure_initialized(db_path)
    with _connect(resolved) as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO citation_counts (group_id, date, user_id, count)
                VALUES (?, ?, ?, 1)
                ON CONFLICT(group_id, date, user_id)
                DO UPDATE SET count = citation_counts.count + 1
                """,
                (int(group_id), date.isoformat(), int(user_id)),
            )


def get_counts_by_date_sync(
    db_path: Path, group_id: int, date: datetime.date
) -> dict[int, int]:
    resolved = ensure_initialized(db_path)
    with _connect(resolved) as conn:
        rows = conn.execute(
            """
            SELECT user_id, count
            FROM citation_counts
            WHERE group_id = ? AND date = ? AND count > 0
            ORDER BY count DESC, user_id ASC
            """,
            (int(group_id), date.isoformat()),
        ).fetchall()
    return {int(uid): int(cnt) for uid, cnt in rows}


def get_total_counts_sync(db_path: Path, group_id: int) -> dict[int, int]:
    resolved = ensure_initialized(db_path)
    with _connect(resolved) as conn:
        rows = conn.execute(
            """
            SELECT user_id, SUM(count) AS total_count
            FROM citation_counts
            WHERE group_id = ?
            GROUP BY user_id
            HAVING total_count > 0
            ORDER BY total_count DESC, user_id ASC
            """,
            (int(group_id),),
        ).fetchall()
    return {int(uid): int(cnt) for uid, cnt in rows}
