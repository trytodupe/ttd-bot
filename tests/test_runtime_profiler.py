"""Unit and integration tests for src.runtime_profiler and scripts.live_profile."""

from __future__ import annotations

import asyncio
import gc
import gzip
import json
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import nonebot
import pytest

from scripts.live_profile import build_markdown_report
from src.runtime_profiler import (
    LatencyAccumulator,
    ProfileSettings,
    RuntimeProfiler,
    configure_runtime_profiler,
    percentile_from_bins,
)


class DummyDriver:
    def __init__(self) -> None:
        self.startup_hooks: list[object] = []
        self.shutdown_hooks: list[object] = []

    def on_startup(self, fn: object) -> object:
        self.startup_hooks.append(fn)
        return fn

    def on_shutdown(self, fn: object) -> object:
        self.shutdown_hooks.append(fn)
        return fn


def test_disabled_profiler_is_strict_noop(tmp_path: Path) -> None:
    from nonebot.adapters import Bot as BaseBot
    from nonebot.internal.matcher import Matcher

    orig_call_api = BaseBot.call_api
    orig_matcher_run = Matcher.run
    orig_gc_len = len(gc.callbacks)

    driver = DummyDriver()
    settings = ProfileSettings(enabled=False, output_dir=tmp_path / "inproc")
    result = configure_runtime_profiler(driver, settings=settings)

    assert result is None
    assert driver.startup_hooks == []
    assert driver.shutdown_hooks == []
    assert BaseBot.call_api is orig_call_api
    assert Matcher.run is orig_matcher_run
    assert len(gc.callbacks) == orig_gc_len
    assert not (tmp_path / "inproc").exists()


def test_histogram_bins_and_merged_percentiles() -> None:
    win1 = LatencyAccumulator()
    win2 = LatencyAccumulator()

    for _ in range(45):
        win1.add(1_000_000)  # 1 ms
        win2.add(1_000_000)  # 1 ms
    for _ in range(4):
        win1.add(20_000_000)  # 20 ms
    for _ in range(5):
        win2.add(20_000_000)  # 20 ms
    win2.add(250_000_000, error=True)  # 250 ms

    d1 = win1.to_dict()
    d2 = win2.to_dict()
    merged_bins: Counter[int] = Counter()
    for d in (d1, d2):
        for k, v in d["bins"].items():
            merged_bins[int(k)] += v

    p50 = percentile_from_bins(merged_bins, 0.50)
    p95 = percentile_from_bins(merged_bins, 0.95)
    p99 = percentile_from_bins(merged_bins, 0.99)

    assert 0.8 <= p50 <= 1.5
    assert 15.0 <= p95 <= 26.0
    assert p99 >= 18.0
    assert d2["errors"] == 1
    assert d2["max_ms"] == 250.0


async def test_watchdog_captures_blocking_stack_and_ignores_async_sleep(
    tmp_path: Path,
) -> None:
    settings = ProfileSettings(
        enabled=True,
        output_dir=tmp_path / "inproc",
        flush_interval_seconds=60.0,
        loop_tick_ms=15.0,
        stall_threshold_ms=40.0,
    )
    profiler = RuntimeProfiler(settings)
    await profiler.start()
    try:
        # Non-blocking async sleep must NOT trigger false-positive stall events.
        await asyncio.sleep(0.08)
        idle_window = await profiler.flush_once()
        assert idle_window["loop_stalls"]["count"] == 0

        def deliberate_blocking_work() -> None:
            time.sleep(0.095)

        deliberate_blocking_work()
        await asyncio.sleep(0.04)
        stall_window = await profiler.flush_once()
    finally:
        await profiler.stop()

    assert stall_window["loop_stalls"]["count"] >= 1
    events = stall_window["loop_stalls"]["events"]
    assert events
    assert events[0]["lag_ms"] >= 40.0
    assert any(
        "deliberate_blocking_work" in frame
        for ev in events
        for frame in ev["leaf_first_frames"]
    )

    assert profiler.output_file is not None
    lines = [
        json.loads(line)
        for line in profiler.output_file.read_text(encoding="utf-8").splitlines()
    ]
    kinds = [row["kind"] for row in lines]
    assert kinds[0] == "startup"
    assert "window" in kinds
    assert kinds[-1] == "shutdown"


async def test_hooks_record_jobs_and_gc_and_restore_cleanly(tmp_path: Path) -> None:
    import apscheduler.executors.asyncio as aps_asyncio
    import nonebot.message as nb_msg
    from nonebot.adapters import Bot as BaseBot
    from nonebot.adapters.onebot.v11 import Adapter as OneBotV11Adapter
    from nonebot.adapters.onebot.v11 import Bot as OneBotV11Bot
    from nonebot.internal.matcher import Matcher

    orig = (
        BaseBot.call_api,
        OneBotV11Adapter._call_api,
        OneBotV11Bot.handle_event,
        Matcher.run,
        nb_msg._check_matcher,
        aps_asyncio.run_coroutine_job,
        aps_asyncio.run_job,
    )

    profiler = RuntimeProfiler(
        ProfileSettings(enabled=True, output_dir=tmp_path / "inproc")
    )
    profiler.install_hooks()
    try:
        async def sample_scheduled_task() -> str:
            await asyncio.sleep(0.005)
            return "ok"

        fake_job = SimpleNamespace(
            id="job-uuid-123",
            func_ref="sample_module:sample_scheduled_task",
            func=sample_scheduled_task,
            args=(),
            kwargs={},
            misfire_grace_time=60,
        )
        now_utc = datetime.now(timezone.utc)
        await aps_asyncio.run_coroutine_job(fake_job, "default", [now_utc], "apscheduler")
        gc.collect(0)

        from nonebot.adapters.onebot.v11 import Adapter as OneBotV11Adapter
        from nonebot.adapters.onebot.v11 import Bot as OneBotV11Bot

        driver = nonebot.get_driver()

        profiler.uninstall_hooks()
        monkeypatch_orig = OneBotV11Adapter._call_api

        async def fake_transport(
            adapter_self: object, bot: object, api: str, **data: object
        ) -> dict[str, str]:
            await asyncio.sleep(0.002)
            return {"app_name": "snowluma", "api": api}

        OneBotV11Adapter._call_api = fake_transport  # type: ignore[method-assign]
        try:
            profiler.install_hooks()
            bot = OneBotV11Bot(OneBotV11Adapter(driver), self_id="99999")
            res = await bot.call_api("get_version_info")
            assert res["app_name"] == "snowluma"

            from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message
            from nonebot.adapters.onebot.v11.event import Sender

            dummy_matcher = Matcher.new(
                "message",
                temp=True,
                priority=99,
            )
            fake_event = GroupMessageEvent(
                time=int(time.time()),
                self_id=99999,
                post_type="message",
                sub_type="normal",
                user_id=11111,
                message_type="group",
                group_id=22222,
                message_id=1,
                message=Message("hello"),
                raw_message="hello",
                font=0,
                sender=Sender(user_id=11111, nickname="tester"),
            )
            try:
                matched = await nb_msg._check_matcher(
                    Matcher=dummy_matcher,
                    bot=bot,
                    event=fake_event,
                    state={},
                )
                assert matched is True
            finally:
                dummy_matcher.destroy()

            await aps_asyncio.run_coroutine_job(fake_job, "default", [now_utc], "apscheduler")
            gc.collect(0)

            _, _, _, metrics, _ = profiler.swap_window()
            assert metrics["rpc"]["get_version_info"]["count"] == 1
            assert metrics["api_total"]["get_version_info"]["count"] == 1
            assert metrics["rules"]
            assert "sample_module:sample_scheduled_task" in metrics.get("jobs", {})
            assert "gen0" in metrics.get("gc", {})
        finally:
            profiler.uninstall_hooks()
            OneBotV11Adapter._call_api = monkeypatch_orig  # type: ignore[method-assign]
    finally:
        profiler.uninstall_hooks()

    after = (
        BaseBot.call_api,
        OneBotV11Adapter._call_api,
        OneBotV11Bot.handle_event,
        Matcher.run,
        nb_msg._check_matcher,
        aps_asyncio.run_coroutine_job,
        aps_asyncio.run_job,
    )
    assert after == orig
    assert profiler._gc_callback not in gc.callbacks


def test_live_profile_markdown_report_end_to_end(tmp_path: Path) -> None:
    run_dir = tmp_path / "run_24h"
    inproc_dir = tmp_path / "inproc"
    pyspy_dir = run_dir / "pyspy"
    pyspy_dir.mkdir(parents=True)
    inproc_dir.mkdir(parents=True)

    t0 = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(hours=2)

    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "run_id": "20261118T120000Z",
                "started_at": t0.isoformat(),
                "completed_at": t1.isoformat(),
                "status": "completed",
                "duration_seconds": 7200,
                "inproc_dir": str(inproc_dir),
            }
        ),
        encoding="utf-8",
    )

    host_rows = [
        {
            "ts": (t0 + timedelta(minutes=i * 30)).isoformat(),
            "elapsed_s": i * 1800,
            "bot_tree": {
                "bot": {
                    "pid": 12345,
                    "cpu_total_s": 10.0 + i * 18.0,
                    "rssanon_kb": 290_000 + i * 512,
                    "pss_kb": 320_000 + i * 512,
                    "write_bytes": i * 20 * 1024 * 1024,
                    "rchar": i * 30 * 1024 * 1024,
                    "open_fds": 64,
                },
                "children": [],
                "tree_rss_kb": 330_000 + i * 512,
            },
            "containers": {
                "ttd-bot-postgres-1": {"memory_current_bytes": 60 * 1024 * 1024},
                "snowluma": {"memory_current_bytes": 420 * 1024 * 1024},
            },
            "pg": {
                "db_stat": {
                    "xact_commit": 1000 + i * 500,
                    "blks_read": 100 + i * 10,
                    "blks_hit": 10_000 + i * 9990,
                    "blk_read_time": 1.5 * i,
                }
            },
        }
        for i in range(5)
    ]
    (run_dir / "host_metrics.jsonl").write_text(
        "\n".join(json.dumps(r) for r in host_rows) + "\n",
        encoding="utf-8",
    )

    deep_rows = [
        {
            "ts": t0.isoformat(),
            "elapsed_s": 0,
            "pg_deep": {
                "statements": [
                    {
                        "queryid": "111",
                        "calls": 100,
                        "total_exec_time_ms": 50.0,
                        "mean_exec_time_ms": 0.5,
                        "max_exec_time_ms": 4.0,
                        "shared_blks_hit": 400,
                        "shared_blks_read": 0,
                        "shared_blks_dirtied": 10,
                        "query": "INSERT INTO nonebot_plugin_chatrecorder_messagerecord_v2 VALUES ($1)",
                    }
                ],
                "tables": [
                    {
                        "relname": "nonebot_plugin_chatrecorder_messagerecord_v2",
                        "total_bytes": 1600 * 1024 * 1024,
                        "seq_scan": 5,
                        "idx_scan": 1000,
                        "n_tup_ins": 500,
                        "n_tup_upd": 0,
                        "n_tup_del": 0,
                        "n_tup_hot_upd": 0,
                        "n_live_tup": 6_450_000,
                        "n_dead_tup": 120,
                    }
                ],
            },
            "storage": {
                "data_logs": {"files": 3, "bytes": 20 * 1024 * 1024},
                "chatrecorder_images": {"files": 2500, "bytes": 950 * 1024 * 1024},
                "citation_db": {"files": 3, "bytes": 8 * 1024 * 1024},
            },
        },
        {
            "ts": t1.isoformat(),
            "elapsed_s": 7200,
            "pg_deep": {
                "statements": [
                    {
                        "queryid": "111",
                        "calls": 1100,
                        "total_exec_time_ms": 850.0,
                        "mean_exec_time_ms": 0.77,
                        "max_exec_time_ms": 19.5,
                        "shared_blks_hit": 4400,
                        "shared_blks_read": 2,
                        "shared_blks_dirtied": 310,
                        "query": "INSERT INTO nonebot_plugin_chatrecorder_messagerecord_v2 VALUES ($1)",
                    }
                ],
                "tables": [
                    {
                        "relname": "nonebot_plugin_chatrecorder_messagerecord_v2",
                        "total_bytes": 1602 * 1024 * 1024,
                        "seq_scan": 5,
                        "idx_scan": 2500,
                        "n_tup_ins": 1500,
                        "n_tup_upd": 0,
                        "n_tup_del": 0,
                        "n_tup_hot_upd": 0,
                        "n_live_tup": 6_451_000,
                        "n_dead_tup": 140,
                    }
                ],
            },
            "storage": {
                "data_logs": {"files": 3, "bytes": 25 * 1024 * 1024},
                "chatrecorder_images": {"files": 2510, "bytes": 955 * 1024 * 1024},
                "citation_db": {"files": 3, "bytes": 8 * 1024 * 1024},
            },
        },
    ]
    (run_dir / "pg_snapshots.jsonl").write_text(
        "\n".join(json.dumps(r) for r in deep_rows) + "\n",
        encoding="utf-8",
    )

    with gzip.open(pyspy_dir / "slice_0000.raw.gz", "wt", encoding="utf-8") as gz:
        gz.write(
            "thread (123);bot.py:17;./src/plugins/chat_statistics/visualization.py:88 42\n"
        )

    acc = LatencyAccumulator()
    acc.add(12_000_000)
    stall_acc = LatencyAccumulator()
    stall_acc.add(85_000_000)
    inproc_row = {
        "kind": "window",
        "window_start": (t0 + timedelta(minutes=10)).isoformat(),
        "window_end": (t0 + timedelta(minutes=11)).isoformat(),
        "duration_s": 60.0,
        "pid": 12345,
        "uptime_s": 660.0,
        "process": {"rssanon_kb": 291_000},
        "tasks": {"total": 14, "by_coro": {"auto_react:_run_reaction_session": 2}},
        "loop_stalls": {
            "count": 1,
            "summary": stall_acc.to_dict(),
            "events": [
                {
                    "ts": (t0 + timedelta(minutes=10, seconds=30)).isoformat(),
                    "lag_ms": 85.0,
                    "leaf_first_frames": [
                        "./src/plugins/chat_statistics/visualization.py:88:render"
                    ],
                }
            ],
        },
        "metrics": {
            "matchers": {"citation_counter.__main__:42(handle_reply)[p=50]": acc.to_dict()},
            "rpc": {"send_group_msg": acc.to_dict()},
            "api_total": {"send_group_msg": acc.to_dict()},
        },
    }
    (inproc_dir / "inproc_20261118T120000Z_pid12345.jsonl").write_text(
        json.dumps(inproc_row) + "\n",
        encoding="utf-8",
    )

    md = build_markdown_report(run_dir)
    assert "## 1. Host CPU, disk I/O, and process stability" in md
    assert "## 2. Memory, FD, and task drift (leak check)" in md
    assert "## 3. Event-loop blocking stalls (`>= 50ms`)" in md
    assert "./src/plugins/chat_statistics/visualization.py:88:render" in md
    assert "citation_counter.__main__:42(handle_reply)[p=50]" in md
    assert "INSERT INTO nonebot_plugin_chatrecorder_messagerecord_v2" in md
    assert "`800.0 ms`" in md
    assert "visualization.py:88" in md


def test_gc_callback_during_handle_stall_does_not_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduces the 2026-11-19 production deadlock: cyclic GC firing while
    _handle_stall holds _lock and instantiates LatencyAccumulator."""
    import src.runtime_profiler as rp
    from src.runtime_profiler import StallEvent

    profiler = RuntimeProfiler(
        ProfileSettings(enabled=True, output_dir=tmp_path / "inproc")
    )
    gc.callbacks.append(profiler._gc_callback)
    profiler._gc_callback_registered = True

    instantiations = 0
    orig_cls = rp.LatencyAccumulator

    class GCTriggeringAccumulator(orig_cls):
        def __init__(self, *args: object, **kwargs: object) -> None:
            nonlocal instantiations
            instantiations += 1
            super().__init__(*args, **kwargs)
            # Trigger synchronous GC while caller holds profiler._lock.
            gc.collect(0)

    try:
        monkeypatch.setattr(rp, "LatencyAccumulator", GCTriggeringAccumulator)

        stall_1 = StallEvent(
            ts=datetime.now(timezone.utc).isoformat(),
            lag_ms=105.0,
            leaf_first_frames=["frame:1"],
        )
        stall_2 = StallEvent(
            ts=datetime.now(timezone.utc).isoformat(),
            lag_ms=112.0,
            leaf_first_frames=["frame:2"],
        )
        profiler._handle_stall(stall_1, 105_000_000)
        profiler._handle_stall(stall_2, 112_000_000)

        # Second stall reuses the existing accumulator without allocating a new one.
        assert instantiations == 1

        # Even if _gc_lock is held (e.g. during swap_window), GC must not deadlock.
        with profiler._gc_lock:
            gc.collect(0)

        _, _, _, metrics, stalls = profiler.swap_window()
        assert stalls["count"] == 2
        assert metrics["gc"]["gen0"]["count"] >= 1
    finally:
        if profiler._gc_callback in gc.callbacks:
            gc.callbacks.remove(profiler._gc_callback)
        profiler._gc_callback_registered = False


def test_configure_gc_tuning_sets_threshold_and_freezes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.gc_tuning import configure_gc_tuning

    orig_threshold = gc.get_threshold()
    try:
        monkeypatch.setenv("TTD_GC_TUNE_ENABLED", "false")
        disabled = configure_gc_tuning(threshold=(1500, 15, 15), freeze=True)
        assert disabled["enabled"] is False
        assert gc.get_threshold() == orig_threshold

        monkeypatch.setenv("TTD_GC_TUNE_ENABLED", "true")
        enabled = configure_gc_tuning(threshold=(2000, 20, 20), freeze=True)
        assert enabled["enabled"] is True
        assert gc.get_threshold() == (2000, 20, 20)
        assert enabled["frozen_count"] > 0
    finally:
        gc.unfreeze()
        gc.set_threshold(*orig_threshold)
