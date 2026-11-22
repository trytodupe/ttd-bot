"""Low-overhead opt-in in-process runtime profiler for NoneBot2."""

from __future__ import annotations

import asyncio
import functools
import gc
import json
import math
import os
import random
import resource
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType
from typing import Any

from loguru import logger
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_REPO_ROOT_PREFIX = str(Path(__file__).resolve().parents[1]) + os.sep
_SITE_PACKAGES_MARKER = "site-packages" + os.sep
_MAX_BIN_INDEX = 128
_RESERVOIR_CAPACITY = 1024
_MAX_KEYS_PER_CATEGORY = 512
_MAX_STALL_EVENTS_PER_WINDOW = 64
_MAX_STACK_FRAMES = 25


class ProfileSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TTD_PROFILE_",
        env_file=(".env", f".env.{os.getenv('ENVIRONMENT', 'prod')}"),
        extra="ignore",
    )

    enabled: bool = False
    output_dir: Path = Path("data/profiles/inproc")
    flush_interval_seconds: float = Field(default=60.0, gt=0)
    loop_tick_ms: float = Field(default=25.0, gt=0)
    stall_threshold_ms: float = Field(default=50.0, gt=0)
    max_stall_stacks_per_second: int = Field(default=5, ge=1)


def duration_ns_to_bin(duration_ns: int) -> int:
    """Map duration into quarter-octave bins over microseconds for mergeable percentiles."""
    us = max(duration_ns / 1000.0, 1.0)
    return min(_MAX_BIN_INDEX, max(0, int(math.log2(us) * 4.0)))


def percentile_from_bins(bins: Mapping[int | str, int], quantile: float) -> float:
    """Estimate a latency percentile (in ms) from merged quarter-octave bins."""
    if not bins:
        return 0.0
    ordered = sorted(
        ((int(k), int(v)) for k, v in bins.items() if int(v) > 0),
        key=lambda item: item[0],
    )
    if not ordered:
        return 0.0
    total = sum(count for _, count in ordered)
    target = max(1, min(total, math.ceil(total * quantile)))
    cumulative = 0
    for bin_idx, count in ordered:
        next_cum = cumulative + count
        if next_cum >= target:
            low_us = 2.0 ** (bin_idx / 4.0)
            high_us = 2.0 ** ((bin_idx + 1) / 4.0)
            fraction = (target - cumulative) / count
            return round((low_us + (high_us - low_us) * fraction) / 1000.0, 3)
        cumulative = next_cum
    last_idx = ordered[-1][0]
    return round((2.0 ** ((last_idx + 1) / 4.0)) / 1000.0, 3)


def _exact_percentile_ms(sorted_ns: list[int], quantile: float) -> float:
    if not sorted_ns:
        return 0.0
    idx = max(0, min(len(sorted_ns) - 1, math.ceil(len(sorted_ns) * quantile) - 1))
    return round(sorted_ns[idx] / 1_000_000.0, 3)


@dataclass
class LatencyAccumulator:
    count: int = 0
    errors: int = 0
    extra_count: int = 0
    total_ns: int = 0
    max_ns: int = 0
    samples_ns: list[int] = field(default_factory=list)
    bins: dict[int, int] = field(default_factory=dict)

    def add(
        self,
        duration_ns: int,
        *,
        error: bool = False,
        extra: int = 0,
        rng: random.Random | None = None,
    ) -> None:
        dur = max(0, int(duration_ns))
        self.count += 1
        if error:
            self.errors += 1
        if extra:
            self.extra_count += extra
        self.total_ns += dur
        if dur > self.max_ns:
            self.max_ns = dur
        bin_idx = duration_ns_to_bin(dur)
        self.bins[bin_idx] = self.bins.get(bin_idx, 0) + 1

        if len(self.samples_ns) < _RESERVOIR_CAPACITY:
            self.samples_ns.append(dur)
        else:
            rand = rng.randrange(self.count) if rng is not None else random.randrange(self.count)
            if rand < _RESERVOIR_CAPACITY:
                self.samples_ns[rand] = dur

    def to_dict(self) -> dict[str, Any]:
        sorted_samples = sorted(self.samples_ns)
        total_ms = round(self.total_ns / 1_000_000.0, 3)
        mean_ms = round(total_ms / self.count, 3) if self.count else 0.0
        return {
            "count": self.count,
            "errors": self.errors,
            "extra_count": self.extra_count,
            "total_ms": total_ms,
            "mean_ms": mean_ms,
            "p50_ms": _exact_percentile_ms(sorted_samples, 0.50),
            "p95_ms": _exact_percentile_ms(sorted_samples, 0.95),
            "p99_ms": _exact_percentile_ms(sorted_samples, 0.99),
            "max_ms": round(self.max_ns / 1_000_000.0, 3),
            "bins": {str(k): v for k, v in sorted(self.bins.items())},
        }


def _compact_path(filename: str) -> str:
    if filename.startswith(_REPO_ROOT_PREFIX):
        return "./" + filename[len(_REPO_ROOT_PREFIX) :]
    marker_idx = filename.find(_SITE_PACKAGES_MARKER)
    if marker_idx != -1:
        return filename[marker_idx:]
    return filename


def format_frame_stack(frame: FrameType | None, limit: int = _MAX_STACK_FRAMES) -> list[str]:
    """Return innermost-first stack frames so index 0 points directly at the blocking call."""
    frames: list[str] = []
    cur = frame
    while cur is not None and len(frames) < limit:
        code = cur.f_code
        qualname = getattr(code, "co_qualname", code.co_name)
        frames.append(f"{_compact_path(code.co_filename)}:{cur.f_lineno}:{qualname}")
        cur = cur.f_back
    return frames


@dataclass
class StallEvent:
    ts: str
    lag_ms: float
    leaf_first_frames: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "lag_ms": round(self.lag_ms, 3),
            "leaf_first_frames": self.leaf_first_frames,
        }


class EventLoopWatchdog:
    """Detects main-thread event-loop stalls and snapshots the offending stack mid-stall."""

    def __init__(
        self,
        *,
        tick_ms: float,
        stall_threshold_ms: float,
        max_stacks_per_second: int,
        on_stall: Callable[[StallEvent, int], None],
    ) -> None:
        self._tick_s = tick_ms / 1000.0
        self._tick_ns = int(tick_ms * 1_000_000)
        self._threshold_ns = int(stall_threshold_ms * 1_000_000)
        self._poll_s = max(0.005, min(self._tick_s / 2.0, (stall_threshold_ms / 1000.0) / 2.0))
        self._max_stacks_per_sec = max_stacks_per_second
        self._on_stall = on_stall

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._main_tid: int | None = None
        self._timer_handle: asyncio.TimerHandle | None = None
        self._thread: threading.Thread | None = None

        self._epoch = 0
        self._expected_next_ns = 0
        self._captured_epoch = -1
        self._captured_frames: list[str] = []
        self._rate_window_sec = 0
        self._rate_count = 0

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._thread is not None:
            return
        self._loop = loop
        self._main_tid = threading.get_ident()
        self._stop_event.clear()
        now_ns = time.perf_counter_ns()
        with self._lock:
            self._epoch = 1
            self._expected_next_ns = now_ns + self._tick_ns
            self._captured_epoch = -1
            self._captured_frames = []
        self._timer_handle = loop.call_later(self._tick_s, self._on_loop_tick)
        self._thread = threading.Thread(
            target=self._watchdog_run,
            name="ttd-profile-watchdog",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._timer_handle is not None:
            self._timer_handle.cancel()
            self._timer_handle = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._loop = None

    def _on_loop_tick(self) -> None:
        if self._stop_event.is_set() or self._loop is None:
            return
        now_ns = time.perf_counter_ns()
        frames: list[str] = []
        overdue_ns = 0
        with self._lock:
            overdue_ns = now_ns - self._expected_next_ns
            if overdue_ns >= self._threshold_ns and self._captured_epoch == self._epoch:
                frames = self._captured_frames
            self._epoch += 1
            self._expected_next_ns = now_ns + self._tick_ns
            self._captured_epoch = -1
            self._captured_frames = []

        if overdue_ns >= self._threshold_ns:
            self._on_stall(
                StallEvent(
                    ts=datetime.now(timezone.utc).isoformat(),
                    lag_ms=overdue_ns / 1_000_000.0,
                    leaf_first_frames=frames,
                ),
                overdue_ns,
            )

        if not self._stop_event.is_set() and self._loop is not None:
            self._timer_handle = self._loop.call_later(self._tick_s, self._on_loop_tick)

    def _watchdog_run(self) -> None:
        while not self._stop_event.wait(self._poll_s):
            now_ns = time.perf_counter_ns()
            should_capture = False
            epoch_snapshot = -1
            with self._lock:
                if (
                    self._epoch > 0
                    and self._captured_epoch != self._epoch
                    and (now_ns - self._expected_next_ns) >= self._threshold_ns
                ):
                    sec_bucket = now_ns // 1_000_000_000
                    if sec_bucket != self._rate_window_sec:
                        self._rate_window_sec = sec_bucket
                        self._rate_count = 0
                    if self._rate_count < self._max_stacks_per_sec:
                        self._rate_count += 1
                        self._captured_epoch = self._epoch
                        epoch_snapshot = self._epoch
                        should_capture = True

            if should_capture and self._main_tid is not None:
                frame = sys._current_frames().get(self._main_tid)
                extracted = format_frame_stack(frame)
                with self._lock:
                    if self._epoch == epoch_snapshot:
                        self._captured_frames = extracted


def _matcher_metric_key(matcher_cls: type[Any]) -> str:
    cached = matcher_cls.__dict__.get("_ttd_profile_key")
    if cached is not None:
        return cached

    source = getattr(matcher_cls, "_source", None)
    mod = (
        getattr(source, "module_name", None)
        or getattr(matcher_cls, "module_name", None)
        or getattr(matcher_cls, "plugin_name", None)
        or matcher_cls.__name__
    )
    if mod.startswith("src.plugins."):
        mod = mod[len("src.plugins.") :]
    lineno = getattr(source, "lineno", None)
    handlers = getattr(matcher_cls, "handlers", None) or []
    handler_name = ""
    if handlers:
        call = getattr(handlers[0], "call", None)
        handler_name = getattr(call, "__name__", "")
    loc = f"{mod}:{lineno}" if lineno else mod
    suffix = "[temp]" if getattr(matcher_cls, "temp", False) else f"[p={getattr(matcher_cls, 'priority', '?')}]"
    key = f"{loc}({handler_name}){suffix}" if handler_name else f"{loc}{suffix}"
    if not getattr(matcher_cls, "temp", False):
        try:
            setattr(matcher_cls, "_ttd_profile_key", key)
        except Exception:
            pass
    return key


def _job_metric_key(job: Any) -> str:
    func_ref = getattr(job, "func_ref", None)
    if isinstance(func_ref, str) and func_ref:
        return func_ref
    func = getattr(job, "func", None)
    if func is not None:
        mod = getattr(func, "__module__", "") or ""
        qual = getattr(func, "__qualname__", getattr(func, "__name__", "job"))
        return f"{mod}:{qual}" if mod else qual
    return str(getattr(job, "name", None) or getattr(job, "id", "unknown_job"))


def _read_proc_self_snapshot() -> dict[str, Any]:
    """Read Linux /proc/self metrics off the event loop thread."""
    info: dict[str, Any] = {}
    try:
        status_text = Path("/proc/self/status").read_text(encoding="utf-8")
        for line in status_text.splitlines():
            if line.startswith(("VmRSS:", "VmHWM:", "RssAnon:", "Threads:")):
                key, raw = line.split(":", 1)
                parts = raw.strip().split()
                if parts and parts[0].isdigit():
                    val = int(parts[0])
                    info[key.lower() + ("_kb" if len(parts) > 1 else "")] = val
    except OSError:
        pass

    try:
        rollup_text = Path("/proc/self/smaps_rollup").read_text(encoding="utf-8")
        for line in rollup_text.splitlines():
            if line.startswith(("Pss:", "Pss_Anon:", "Pss_File:")):
                key, raw = line.split(":", 1)
                parts = raw.strip().split()
                if parts and parts[0].isdigit():
                    info[key.lower() + "_kb"] = int(parts[0])
    except OSError:
        pass

    try:
        io_text = Path("/proc/self/io").read_text(encoding="utf-8")
        for line in io_text.splitlines():
            if ":" in line:
                key, raw = line.split(":", 1)
                raw = raw.strip()
                if raw.isdigit() and key in ("rchar", "wchar", "read_bytes", "write_bytes"):
                    info[key] = int(raw)
    except OSError:
        pass

    try:
        info["open_fds"] = len(os.listdir("/proc/self/fd"))
    except OSError:
        pass

    ru = resource.getrusage(resource.RUSAGE_SELF)
    info["cpu_user_s"] = round(ru.ru_utime, 4)
    info["cpu_sys_s"] = round(ru.ru_stime, 4)
    info["gc_counts"] = list(gc.get_count())
    return info


def _snapshot_loop_tasks(loop: asyncio.AbstractEventLoop) -> dict[str, Any]:
    tasks = asyncio.all_tasks(loop)
    counts: Counter[str] = Counter()
    for task in tasks:
        coro = task.get_coro()
        mod = getattr(coro, "__module__", None) or ""
        qual = getattr(coro, "__qualname__", None)
        if not qual:
            cr_code = getattr(coro, "cr_code", None)
            if cr_code is not None:
                qual = f"{_compact_path(cr_code.co_filename)}:{cr_code.co_name}"
            else:
                qual = type(coro).__name__
        label = f"{mod}:{qual}" if mod else qual
        counts[label] += 1
    return {
        "total": len(tasks),
        "by_coro": dict(counts.most_common(20)),
    }


def _append_jsonl_line(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)


class RuntimeProfiler:
    """Manages hook installation, bounded window aggregation, and periodic background flushes."""

    _CATEGORIES = (
        "events",
        "pipeline",
        "rules",
        "matchers",
        "rpc",
        "api_total",
        "jobs",
        "gc",
        "loop_stall",
    )

    @staticmethod
    def _new_gc_buckets() -> dict[str, LatencyAccumulator]:
        return {f"gen{gen}": LatencyAccumulator() for gen in (0, 1, 2)}

    def __init__(self, settings: ProfileSettings) -> None:
        self.settings = settings
        # RLock prevents same-thread re-entrant deadlock as defense-in-depth,
        # while GC telemetry is additionally isolated under its own lock.
        self._lock = threading.RLock()
        self._gc_lock = threading.Lock()
        self._rng = random.Random(os.getpid() ^ time.time_ns())
        self._gc_rng = random.Random(os.getpid() ^ time.time_ns() ^ 0x9E3779B9)
        self._boot_monotonic = time.monotonic()
        self._window_started_at = datetime.now(timezone.utc)
        self._window_started_mono = time.monotonic()
        self._buckets: dict[str, dict[str, LatencyAccumulator]] = {
            cat: {} for cat in self._CATEGORIES
        }
        self._gc_buckets: dict[str, LatencyAccumulator] = self._new_gc_buckets()
        self._stalls: list[StallEvent] = []
        self._stall_total_count = 0

        self._patches: list[tuple[Any, str, Any]] = []
        self._gc_callback_registered = False
        self._gc_start_ns: dict[int, int] = {}
        self._watchdog: EventLoopWatchdog | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._stop_async = asyncio.Event()
        self._output_file: Path | None = None
        self._installed = False

    @property
    def output_file(self) -> Path | None:
        return self._output_file

    def record(
        self,
        category: str,
        key: str,
        duration_ns: int,
        *,
        error: bool = False,
        extra: int = 0,
    ) -> None:
        with self._lock:
            cat_map = self._buckets[category]
            acc = cat_map.get(key)
            if acc is None:
                if len(cat_map) >= _MAX_KEYS_PER_CATEGORY:
                    key = "__other__"
                    acc = cat_map.get(key)
                if acc is None:
                    acc = LatencyAccumulator()
                    cat_map[key] = acc
            acc.add(duration_ns, error=error, extra=extra, rng=self._rng)

    def _handle_stall(self, event: StallEvent, overdue_ns: int) -> None:
        with self._lock:
            self._stall_total_count += 1
            stall_map = self._buckets["loop_stall"]
            acc = stall_map.get("stall")
            if acc is None:
                acc = LatencyAccumulator()
                stall_map["stall"] = acc
            acc.add(overdue_ns, rng=self._rng)
            if len(self._stalls) < _MAX_STALL_EVENTS_PER_WINDOW:
                self._stalls.append(event)
            else:
                # Keep the worst stalls in the window if the buffer is full.
                min_idx = min(
                    range(len(self._stalls)),
                    key=lambda idx: self._stalls[idx].lag_ms,
                )
                if event.lag_ms > self._stalls[min_idx].lag_ms:
                    self._stalls[min_idx] = event

    def install_hooks(self) -> None:
        if self._installed:
            return
        self._installed = True

        try:
            import nonebot.message as nb_msg
            from nonebot.adapters import Bot as BaseBot
            from nonebot.adapters.onebot.v11 import Adapter as OneBotV11Adapter
            from nonebot.adapters.onebot.v11 import Bot as OneBotV11Bot
            from nonebot.internal.matcher import Matcher

            self._patch_event(OneBotV11Bot)
            self._patch_pipeline(nb_msg)
            self._patch_matcher(nb_msg, Matcher)
            self._patch_api(BaseBot, OneBotV11Adapter)
        except Exception as exc:
            logger.warning(f"Partial NoneBot profiler hook installation: {exc}")

        try:
            import apscheduler.events as aps_events
            import apscheduler.executors.asyncio as aps_asyncio

            self._patch_apscheduler(aps_asyncio, aps_events)
        except Exception as exc:
            logger.debug(f"Skipped APScheduler profiler hooks: {exc}")

        if self._gc_callback not in gc.callbacks:
            gc.callbacks.append(self._gc_callback)
            self._gc_callback_registered = True

    def uninstall_hooks(self) -> None:
        if self._gc_callback_registered:
            try:
                gc.callbacks.remove(self._gc_callback)
            except ValueError:
                pass
            self._gc_callback_registered = False

        while self._patches:
            target, attr, original = self._patches.pop()
            setattr(target, attr, original)

        self._installed = False

    def _save_patch(self, target: Any, attr: str, wrapper: Any) -> None:
        original = getattr(target, attr)
        self._patches.append((target, attr, original))
        setattr(target, attr, wrapper)

    def _patch_event(self, onebot_bot_cls: type[Any]) -> None:
        orig_handle_event = onebot_bot_cls.handle_event
        profiler = self

        @functools.wraps(orig_handle_event)
        async def wrapped_handle_event(self: Any, event: Any, *args: Any, **kwargs: Any) -> Any:
            start_ns = time.perf_counter_ns()
            err = False
            try:
                return await orig_handle_event(self, event, *args, **kwargs)
            except Exception:
                err = True
                raise
            finally:
                profiler.record(
                    "events",
                    type(event).__name__,
                    time.perf_counter_ns() - start_ns,
                    error=err,
                )

        self._save_patch(onebot_bot_cls, "handle_event", wrapped_handle_event)

    def _patch_pipeline(self, nb_msg: Any) -> None:
        profiler = self
        for fn_name, label in (
            ("_apply_event_preprocessors", "event_preprocessors"),
            ("_apply_event_postprocessors", "event_postprocessors"),
        ):
            orig = getattr(nb_msg, fn_name)

            def _make_wrapper(orig_fn: Any, metric_key: str) -> Any:
                @functools.wraps(orig_fn)
                async def wrapped(*args: Any, **kwargs: Any) -> Any:
                    start_ns = time.perf_counter_ns()
                    err = False
                    try:
                        return await orig_fn(*args, **kwargs)
                    except Exception:
                        err = True
                        raise
                    finally:
                        profiler.record(
                            "pipeline",
                            metric_key,
                            time.perf_counter_ns() - start_ns,
                            error=err,
                        )

                return wrapped

            self._save_patch(nb_msg, fn_name, _make_wrapper(orig, label))

    def _patch_matcher(self, nb_msg: Any, matcher_base_cls: type[Any]) -> None:
        profiler = self
        orig_check = nb_msg._check_matcher

        @functools.wraps(orig_check)
        async def wrapped_check_matcher(*args: Any, **kwargs: Any) -> bool:
            matcher_cls = args[0] if args else kwargs.get("Matcher")
            start_ns = time.perf_counter_ns()
            err = False
            matched = False
            try:
                matched = await orig_check(*args, **kwargs)
                return matched
            except Exception:
                err = True
                raise
            finally:
                label = _matcher_metric_key(matcher_cls) if matcher_cls is not None else "unknown"
                profiler.record(
                    "rules",
                    label,
                    time.perf_counter_ns() - start_ns,
                    error=err,
                    extra=1 if matched else 0,
                )

        self._save_patch(nb_msg, "_check_matcher", wrapped_check_matcher)

        orig_run = matcher_base_cls.run

        @functools.wraps(orig_run)
        async def wrapped_matcher_run(self: Any, *args: Any, **kwargs: Any) -> Any:
            start_ns = time.perf_counter_ns()
            err = False
            try:
                return await orig_run(self, *args, **kwargs)
            except Exception:
                err = True
                raise
            finally:
                profiler.record(
                    "matchers",
                    _matcher_metric_key(self.__class__),
                    time.perf_counter_ns() - start_ns,
                    error=err,
                )

        self._save_patch(matcher_base_cls, "run", wrapped_matcher_run)

    def _patch_api(self, base_bot_cls: type[Any], onebot_adapter_cls: type[Any]) -> None:
        profiler = self
        orig_call_api = base_bot_cls.call_api

        @functools.wraps(orig_call_api)
        async def wrapped_call_api(self: Any, api: str, **data: Any) -> Any:
            start_ns = time.perf_counter_ns()
            err = False
            try:
                return await orig_call_api(self, api, **data)
            except Exception:
                err = True
                raise
            finally:
                profiler.record(
                    "api_total",
                    api,
                    time.perf_counter_ns() - start_ns,
                    error=err,
                )

        self._save_patch(base_bot_cls, "call_api", wrapped_call_api)

        orig_adapter_call = onebot_adapter_cls._call_api

        @functools.wraps(orig_adapter_call)
        async def wrapped_adapter_call(
            self: Any, bot: Any, api: str, **data: Any
        ) -> Any:
            start_ns = time.perf_counter_ns()
            err = False
            try:
                return await orig_adapter_call(self, bot, api, **data)
            except Exception:
                err = True
                raise
            finally:
                profiler.record(
                    "rpc",
                    api,
                    time.perf_counter_ns() - start_ns,
                    error=err,
                )

        self._save_patch(onebot_adapter_cls, "_call_api", wrapped_adapter_call)

    def _patch_apscheduler(self, aps_asyncio: Any, aps_events: Any) -> None:
        profiler = self
        orig_coro_job = aps_asyncio.run_coroutine_job
        orig_sync_job = aps_asyncio.run_job
        err_code = aps_events.EVENT_JOB_ERROR
        missed_code = aps_events.EVENT_JOB_MISSED

        @functools.wraps(orig_coro_job)
        async def wrapped_coro_job(job: Any, *args: Any, **kwargs: Any) -> Any:
            start_ns = time.perf_counter_ns()
            events: list[Any] = []
            raised = False
            try:
                events = await orig_coro_job(job, *args, **kwargs)
                return events
            except Exception:
                raised = True
                raise
            finally:
                has_err = raised or any(getattr(ev, "code", 0) == err_code for ev in events)
                missed = sum(1 for ev in events if getattr(ev, "code", 0) == missed_code)
                profiler.record(
                    "jobs",
                    _job_metric_key(job),
                    time.perf_counter_ns() - start_ns,
                    error=has_err,
                    extra=missed,
                )

        @functools.wraps(orig_sync_job)
        def wrapped_sync_job(job: Any, *args: Any, **kwargs: Any) -> Any:
            start_ns = time.perf_counter_ns()
            events: list[Any] = []
            raised = False
            try:
                events = orig_sync_job(job, *args, **kwargs)
                return events
            except Exception:
                raised = True
                raise
            finally:
                has_err = raised or any(getattr(ev, "code", 0) == err_code for ev in events)
                missed = sum(1 for ev in events if getattr(ev, "code", 0) == missed_code)
                profiler.record(
                    "jobs",
                    _job_metric_key(job),
                    time.perf_counter_ns() - start_ns,
                    error=has_err,
                    extra=missed,
                )

        self._save_patch(aps_asyncio, "run_coroutine_job", wrapped_coro_job)
        self._save_patch(aps_asyncio, "run_job", wrapped_sync_job)

    def _gc_callback(self, phase: str, info: Mapping[str, int]) -> None:
        tid = threading.get_ident()
        if phase == "start":
            self._gc_start_ns[tid] = time.perf_counter_ns()
            return
        start_ns = self._gc_start_ns.pop(tid, None)
        if start_ns is None:
            return
        gen = info.get("generation", -1)
        collected = info.get("collected", 0)
        duration_ns = time.perf_counter_ns() - start_ns
        key = f"gen{gen}"
        # Never acquire self._lock from a GC callback: cyclic GC can fire
        # synchronously while the same thread holds self._lock. Non-blocking
        # acquisition on _gc_lock also guarantees we can never deadlock on
        # nested callbacks or concurrent window swaps.
        if not self._gc_lock.acquire(blocking=False):
            return
        try:
            acc = self._gc_buckets.get(key)
            if acc is None:
                acc = LatencyAccumulator()
                self._gc_buckets[key] = acc
            acc.add(duration_ns, extra=collected, rng=self._gc_rng)
        finally:
            self._gc_lock.release()

    def swap_window(self) -> tuple[datetime, datetime, float, dict[str, Any], dict[str, Any]]:
        now_dt = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        # Allocate replacement containers outside locks to avoid triggering GC
        # inside critical sections.
        new_buckets: dict[str, dict[str, LatencyAccumulator]] = {
            cat: {} for cat in self._CATEGORIES
        }
        new_stalls: list[StallEvent] = []
        new_gc_buckets = self._new_gc_buckets()

        with self._lock:
            start_dt = self._window_started_at
            duration_s = max(0.001, now_mono - self._window_started_mono)
            self._window_started_at = now_dt
            self._window_started_mono = now_mono

            raw_buckets = self._buckets
            self._buckets = new_buckets
            stalls = self._stalls
            stall_total_count = self._stall_total_count
            self._stalls = new_stalls
            self._stall_total_count = 0

        with self._gc_lock:
            raw_gc_buckets = self._gc_buckets
            self._gc_buckets = new_gc_buckets

        serialized_metrics = {
            cat: {key: acc.to_dict() for key, acc in entries.items()}
            for cat, entries in raw_buckets.items()
            if entries
        }
        gc_entries = {
            key: acc.to_dict()
            for key, acc in raw_gc_buckets.items()
            if acc.count > 0
        }
        if gc_entries:
            serialized_metrics.setdefault("gc", {}).update(gc_entries)
        stall_acc = serialized_metrics.pop("loop_stall", {}).get("stall")
        stalls_sorted = sorted(stalls, key=lambda item: item.lag_ms, reverse=True)
        stall_payload = {
            "count": stall_total_count,
            "summary": stall_acc,
            "events": [item.to_dict() for item in stalls_sorted],
        }
        return start_dt, now_dt, round(duration_s, 3), serialized_metrics, stall_payload

    async def start(self) -> None:
        self.install_hooks()
        loop = asyncio.get_running_loop()
        boot_tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self._output_file = (
            self.settings.output_dir / f"inproc_{boot_tag}_pid{os.getpid()}.jsonl"
        )
        self._window_started_at = datetime.now(timezone.utc)
        self._window_started_mono = time.monotonic()
        self._stop_async = asyncio.Event()

        startup_proc = await asyncio.to_thread(_read_proc_self_snapshot)
        await asyncio.to_thread(
            _append_jsonl_line,
            self._output_file,
            {
                "kind": "startup",
                "ts": datetime.now(timezone.utc).isoformat(),
                "pid": os.getpid(),
                "settings": {
                    "flush_interval_seconds": self.settings.flush_interval_seconds,
                    "loop_tick_ms": self.settings.loop_tick_ms,
                    "stall_threshold_ms": self.settings.stall_threshold_ms,
                    "max_stall_stacks_per_second": self.settings.max_stall_stacks_per_second,
                },
                "process": startup_proc,
                "tasks": _snapshot_loop_tasks(loop),
            },
        )

        self._watchdog = EventLoopWatchdog(
            tick_ms=self.settings.loop_tick_ms,
            stall_threshold_ms=self.settings.stall_threshold_ms,
            max_stacks_per_second=self.settings.max_stall_stacks_per_second,
            on_stall=self._handle_stall,
        )
        self._watchdog.start(loop)
        self._flush_task = asyncio.create_task(
            self._flush_loop(), name="ttd-runtime-profiler-flush"
        )
        logger.info(f"Runtime profiler started; writing telemetry to {self._output_file}")

    async def flush_once(self, *, kind: str = "window") -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        tasks_snapshot = _snapshot_loop_tasks(loop)
        start_dt, end_dt, duration_s, metrics, stalls = self.swap_window()
        proc_snapshot = await asyncio.to_thread(_read_proc_self_snapshot)
        payload = {
            "kind": kind,
            "window_start": start_dt.isoformat(),
            "window_end": end_dt.isoformat(),
            "duration_s": duration_s,
            "pid": os.getpid(),
            "uptime_s": round(time.monotonic() - self._boot_monotonic, 2),
            "process": proc_snapshot,
            "tasks": tasks_snapshot,
            "loop_stalls": stalls,
            "metrics": metrics,
        }
        if self._output_file is not None:
            await asyncio.to_thread(_append_jsonl_line, self._output_file, payload)
        return payload

    async def _flush_loop(self) -> None:
        interval = self.settings.flush_interval_seconds
        while not self._stop_async.is_set():
            try:
                await asyncio.wait_for(self._stop_async.wait(), timeout=interval)
                break
            except TimeoutError:
                pass
            try:
                await self.flush_once(kind="window")
            except Exception as exc:
                logger.warning(f"Runtime profiler flush failed: {exc}")

    async def stop(self) -> None:
        self._stop_async.set()
        if self._watchdog is not None:
            self._watchdog.stop()
            self._watchdog = None
        if self._flush_task is not None:
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
            self._flush_task = None
        try:
            await self.flush_once(kind="shutdown")
        except Exception as exc:
            logger.warning(f"Runtime profiler final flush failed: {exc}")
        self.uninstall_hooks()


_ACTIVE_PROFILER: RuntimeProfiler | None = None


def configure_runtime_profiler(driver: Any, settings: ProfileSettings | None = None) -> RuntimeProfiler | None:
    """Register opt-in startup/shutdown profiler hooks when TTD_PROFILE_ENABLED is true."""
    global _ACTIVE_PROFILER

    cfg = settings or ProfileSettings()
    if not cfg.enabled:
        return None

    profiler = RuntimeProfiler(cfg)
    profiler.install_hooks()
    _ACTIVE_PROFILER = profiler
    driver.on_startup(profiler.start)
    driver.on_shutdown(profiler.stop)
    return profiler
