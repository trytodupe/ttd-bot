from __future__ import annotations

import datetime
import importlib
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import nonebot
import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = PROJECT_ROOT / "src" / "plugins"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(superusers={"12345"})


def test_legacy_wide_tables_migrate_to_normalized_wal_table(tmp_path):
    db_mod = importlib.import_module("citation_counter.citation_counter_db")
    db_path = tmp_path / "citation_count.db"

    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE groups (id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL)")
        conn.execute("INSERT INTO groups (group_id) VALUES (861092553)")
        conn.execute(
            """
            CREATE TABLE group_861092553 (
                id INTEGER PRIMARY KEY,
                date DATE NOT NULL,
                user_1001 INTEGER DEFAULT 0,
                user_1002 INTEGER DEFAULT 0
            )
            """
        )
        conn.execute(
            "INSERT INTO group_861092553 (date, user_1001, user_1002) VALUES ('2026-11-17', 3, 0)"
        )
        conn.execute(
            "INSERT INTO group_861092553 (date, user_1001, user_1002) VALUES ('2026-11-18', 2, 5)"
        )
        conn.commit()

    db_mod._INITIALIZED_PATHS.discard(db_path.resolve())
    db_mod.ensure_initialized(db_path)

    today = datetime.date(2026, 11, 18)
    assert db_mod.get_counts_by_date_sync(db_path, 861092553, today) == {
        1002: 5,
        1001: 2,
    }
    assert db_mod.get_total_counts_sync(db_path, 861092553) == {
        1001: 5,
        1002: 5,
    }

    db_mod.increment_citation_sync(db_path, 861092553, today, 1001)
    assert db_mod.get_counts_by_date_sync(db_path, 861092553, today) == {
        1002: 5,
        1001: 3,
    }

    with sqlite3.connect(db_path) as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert tables == {"citation_counts"}
    assert journal_mode.lower() == "wal"


def test_is_reply_filters_ignored_users_and_zero_ids(monkeypatch):
    main_mod = importlib.import_module("citation_counter.__main__")
    monkeypatch.setattr(main_mod.config, "citation_counter_ignore_user_ids", {"999"})

    ignored_event = SimpleNamespace(
        user_id=999,
        original_message=Message([MessageSegment.reply(12345)]),
    )
    zero_event = SimpleNamespace(
        user_id=100,
        original_message=Message([MessageSegment.reply(0)]),
    )
    valid_event = SimpleNamespace(
        user_id=100,
        original_message=Message([MessageSegment.reply(12345)]),
    )

    assert main_mod.is_reply(ignored_event) is False
    assert main_mod.is_reply(zero_event) is False
    assert main_mod.is_reply(valid_event) is True


def test_alembic_index_filter_ignores_tuned_indexes_only(monkeypatch):
    from alembic import context as alembic_context
    from src.db_tuning import register_alembic_index_filter
    from nonebot_plugin_orm import plugin_config as orm_config

    monkeypatch.setattr(
        alembic_context,
        "config",
        SimpleNamespace(cmd_opts=SimpleNamespace(cmd=(None,))),
        raising=False,
    )
    register_alembic_index_filter()
    filt = orm_config.alembic_context["include_object"]
    assert filt(None, "ix_chatrecorder_msg_id", "index", True, None) is False
    assert filt(None, "ix_chatrecorder_session_time", "index", True, None) is False
    assert filt(None, "some_regular_index", "index", True, None) is True
