#!/usr/bin/env python3
"""Long-running hybrid live profiler collector and report generator for ttd-bot."""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.runtime_profiler import percentile_from_bins  # noqa: E402

CLK_TCK = os.sysconf("SC_CLK_TCK")
DEFAULT_BASE_DIR = Path("/mnt/storage/ttd-bot/logs/profiles")
DEFAULT_INPROC_DIR = DEFAULT_BASE_DIR / "inproc"
CHATRECORDER_IMAGES_DIR = Path.home() / ".cache/nonebot2/nonebot_plugin_chatrecorder/images"
THREAD_REGEX = re.compile(r"^thread \([^)]*\)\s*")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rows.append(json.loads(raw))
            except json.JSONDecodeError:
                # Ignore any partial trailing line if reading concurrently during a flush.
                continue
    return rows


def find_bot_pid() -> int | None:
    target = str(REPO_ROOT / "bot.py")
    uid = os.getuid()
    candidates: list[int] = []
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            st = entry.stat(follow_symlinks=False)
            if st.st_uid != uid:
                continue
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        parts = [p for p in cmdline.split("\x00") if p]
        if len(parts) >= 2 and "python" in Path(parts[0]).name and parts[1] == target:
            candidates.append(pid)
    return min(candidates) if candidates else None


def read_proc_metrics(pid: int) -> dict[str, Any] | None:
    proc_dir = Path(f"/proc/{pid}")
    if not proc_dir.exists():
        return None
    out: dict[str, Any] = {"pid": pid}
    try:
        cmdline = (proc_dir / "cmdline").read_bytes().decode("utf-8", "replace")
        out["cmdline"] = " ".join(p for p in cmdline.split("\x00") if p)[:200]
        stat_raw = (proc_dir / "stat").read_text(encoding="utf-8")
        rparen = stat_raw.rfind(")")
        after = stat_raw[rparen + 2 :].split()
        out["ppid"] = int(after[1])
        utime_ticks = int(after[11])
        stime_ticks = int(after[12])
        out["cpu_total_s"] = round((utime_ticks + stime_ticks) / CLK_TCK, 4)
        out["cpu_user_s"] = round(utime_ticks / CLK_TCK, 4)
        out["cpu_sys_s"] = round(stime_ticks / CLK_TCK, 4)
        out["threads"] = int(after[17])
    except (OSError, IndexError, ValueError):
        return None

    try:
        for line in (proc_dir / "status").read_text(encoding="utf-8").splitlines():
            if line.startswith(
                (
                    "VmRSS:",
                    "VmHWM:",
                    "RssAnon:",
                    "RssFile:",
                    "voluntary_ctxt_switches:",
                    "nonvoluntary_ctxt_switches:",
                )
            ):
                k, v = line.split(":", 1)
                parts = v.strip().split()
                if parts and parts[0].isdigit():
                    suffix = "_kb" if len(parts) > 1 else ""
                    out[k.lower() + suffix] = int(parts[0])
    except OSError:
        pass

    try:
        for line in (proc_dir / "smaps_rollup").read_text(encoding="utf-8").splitlines():
            if line.startswith(("Pss:", "Pss_Anon:", "Pss_File:")):
                k, v = line.split(":", 1)
                parts = v.strip().split()
                if parts and parts[0].isdigit():
                    out[k.lower() + "_kb"] = int(parts[0])
    except OSError:
        pass

    try:
        for line in (proc_dir / "io").read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                v = v.strip()
                if v.isdigit() and k in (
                    "rchar",
                    "wchar",
                    "syscr",
                    "syscw",
                    "read_bytes",
                    "write_bytes",
                ):
                    out[k] = int(v)
    except OSError:
        pass

    try:
        out["open_fds"] = sum(1 for _ in os.scandir(proc_dir / "fd"))
    except OSError:
        pass
    return out


def collect_bot_tree(bot_pid: int) -> dict[str, Any]:
    """Collect metrics for bot.py and all descendant processes (e.g., agy acp, yt-dlp)."""
    children_map: dict[int, list[int]] = defaultdict(list)
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            rparen = stat_raw.rfind(")")
            ppid = int(stat_raw[rparen + 2 :].split()[1])
            children_map[ppid].append(pid)
        except (OSError, IndexError, ValueError):
            continue

    bot_info = read_proc_metrics(bot_pid)
    if bot_info is None:
        return {"bot": None, "children": [], "tree_rss_kb": 0}

    descendants: list[dict[str, Any]] = []
    queue = list(children_map.get(bot_pid, []))
    seen = {bot_pid}
    while queue:
        cid = queue.pop(0)
        if cid in seen:
            continue
        seen.add(cid)
        cinfo = read_proc_metrics(cid)
        if cinfo is not None:
            descendants.append(cinfo)
        queue.extend(children_map.get(cid, []))

    tree_rss_kb = int(bot_info.get("vmrss_kb", 0)) + sum(
        int(c.get("vmrss_kb", 0)) for c in descendants
    )
    return {
        "bot": bot_info,
        "children": descendants,
        "tree_rss_kb": tree_rss_kb,
    }


def resolve_container_ids(names: tuple[str, ...]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for name in names:
        try:
            res = subprocess.run(
                ["docker", "inspect", "-f", "{{.Id}}", name],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            cid = res.stdout.strip()
            if res.returncode == 0 and len(cid) >= 12:
                mapping[name] = cid
        except (OSError, subprocess.SubprocessError):
            continue
    return mapping


def read_container_cgroup(container_id: str) -> dict[str, Any] | None:
    candidates = (
        Path(f"/sys/fs/cgroup/docker/{container_id}"),
        Path(f"/sys/fs/cgroup/system.slice/docker-{container_id}.scope"),
    )
    cg_dir = next((p for p in candidates if p.exists()), None)
    if cg_dir is None:
        return None

    data: dict[str, Any] = {}
    try:
        data["memory_current_bytes"] = int(
            (cg_dir / "memory.current").read_text(encoding="utf-8").strip()
        )
    except (OSError, ValueError):
        pass

    try:
        for line in (cg_dir / "memory.stat").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in ("anon", "file", "shmem", "slab"):
                data[f"mem_{parts[0]}_bytes"] = int(parts[1])
    except (OSError, ValueError):
        pass

    try:
        for line in (cg_dir / "cpu.stat").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in ("usage_usec", "user_usec", "system_usec"):
                data[f"cpu_{parts[0]}"] = int(parts[1])
    except (OSError, ValueError):
        pass

    return data


def run_psql_json(sql: str) -> Any:
    try:
        res = subprocess.run(
            [
                "docker",
                "exec",
                "ttd-bot-postgres-1",
                "psql",
                "-U",
                "ttd_bot",
                "-d",
                "ttd_bot",
                "-X",
                "-q",
                "-Atc",
                sql,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return json.loads(res.stdout.strip())
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None


def query_pg_light() -> dict[str, Any] | None:
    sql = """
    SELECT json_build_object(
      'db_size_bytes', pg_database_size(current_database()),
      'db_stat', (
        SELECT row_to_json(d) FROM (
          SELECT numbackends, xact_commit, xact_rollback, blks_read, blks_hit,
                 tup_returned, tup_fetched, tup_inserted, tup_updated, tup_deleted,
                 temp_files, temp_bytes, deadlocks, blk_read_time, blk_write_time
          FROM pg_stat_database WHERE datname = current_database()
        ) d
      ),
      'checkpointer', (SELECT row_to_json(c) FROM pg_stat_checkpointer c)
    );
    """
    return run_psql_json(sql)


def query_pg_deep() -> dict[str, Any]:
    tables_sql = """
    SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (
      SELECT s.relname,
             s.seq_scan, s.seq_tup_read, s.idx_scan, s.idx_tup_fetch,
             s.n_tup_ins, s.n_tup_upd, s.n_tup_del, s.n_tup_hot_upd,
             s.n_live_tup, s.n_dead_tup,
             io.heap_blks_read, io.heap_blks_hit, io.idx_blks_read, io.idx_blks_hit,
             pg_total_relation_size(s.relid) AS total_bytes
      FROM pg_stat_user_tables s
      JOIN pg_statio_user_tables io USING (relid)
      ORDER BY pg_total_relation_size(s.relid) DESC
    ) t;
    """
    stmts_sql = """
    SELECT coalesce(json_agg(row_to_json(q)), '[]'::json) FROM (
      SELECT s.queryid::text AS queryid,
             s.calls,
             round(s.total_exec_time::numeric, 3)::float8 AS total_exec_time_ms,
             round(s.mean_exec_time::numeric, 3)::float8 AS mean_exec_time_ms,
             round(s.max_exec_time::numeric, 3)::float8 AS max_exec_time_ms,
             s.rows,
             s.shared_blks_hit,
             s.shared_blks_read,
             s.shared_blks_dirtied,
             s.shared_blks_written,
             coalesce(
               (to_jsonb(s)->>'shared_blk_read_time')::float8,
               (to_jsonb(s)->>'blk_read_time')::float8,
               0.0
             ) AS blk_read_time_ms,
             coalesce(
               (to_jsonb(s)->>'shared_blk_write_time')::float8,
               (to_jsonb(s)->>'blk_write_time')::float8,
               0.0
             ) AS blk_write_time_ms,
             left(regexp_replace(s.query, '\\s+', ' ', 'g'), 320) AS query
      FROM pg_stat_statements s
      WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
        AND s.query NOT LIKE '%pg_stat_statements%'
        AND s.query NOT LIKE '%pg_stat_user_tables%'
        AND s.query NOT LIKE '%pg_stat_checkpointer%'
      ORDER BY s.total_exec_time DESC
      LIMIT 60
    ) q;
    """
    return {
        "tables": run_psql_json(tables_sql) or [],
        "statements": run_psql_json(stmts_sql) or [],
    }


def _shallow_dir_usage(directory: Path) -> dict[str, int]:
    if not directory.exists():
        return {"files": 0, "bytes": 0}
    files = 0
    total = 0
    try:
        for entry in os.scandir(directory):
            if entry.is_file(follow_symlinks=False):
                files += 1
                total += entry.stat(follow_symlinks=False).st_size
    except OSError:
        pass
    return {"files": files, "bytes": total}


def snapshot_storage() -> dict[str, Any]:
    out: dict[str, Any] = {
        "data_logs": _shallow_dir_usage(REPO_ROOT / "data/logs"),
        "chatrecorder_images": _shallow_dir_usage(CHATRECORDER_IMAGES_DIR),
        "citation_db": _shallow_dir_usage(REPO_ROOT / "db"),
    }
    for label, mount in (("root_fs", Path("/")), ("storage_fs", Path("/mnt/storage"))):
        if mount.exists():
            usage = shutil.disk_usage(mount)
            out[label] = {"used_bytes": usage.used, "free_bytes": usage.free}
    return out


class PyspySliceRunner:
    """Manages non-blocking segmented py-spy sampling slices and atomic gzip compression."""

    def __init__(self, slices_dir: Path, slice_seconds: int, rate_hz: int) -> None:
        self.slices_dir = slices_dir
        self.slice_seconds = slice_seconds
        self.rate_hz = rate_hz
        self.slices_dir.mkdir(parents=True, exist_ok=True)
        self.proc: subprocess.Popen[str] | None = None
        self.active_raw: Path | None = None
        self.active_started: datetime | None = None
        self.slice_idx = 0

    def poll_or_start(self, bot_pid: int | None) -> str | None:
        finished_gz: str | None = None
        if self.proc is not None:
            ret = self.proc.poll()
            if ret is None:
                return None
            finished_gz = self._finalize_active()

        if bot_pid is None:
            return finished_gz

        self.active_started = utc_now()
        tag = self.active_started.strftime("%Y%m%dT%H%M%SZ")
        self.active_raw = (
            self.slices_dir / f".slice_{self.slice_idx:04d}_{tag}_pid{bot_pid}.raw.tmp"
        )
        cmd = [
            "uvx",
            "--offline",
            "py-spy",
            "record",
            "--pid",
            str(bot_pid),
            "--rate",
            str(self.rate_hz),
            "--duration",
            str(self.slice_seconds),
            "--nonblocking",
            "--threads",
            "--full-filenames",
            "--format",
            "raw",
            "--output",
            str(self.active_raw),
        ]
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            self.slice_idx += 1
        except OSError:
            self.proc = None
            self.active_raw = None
        return finished_gz

    def stop(self) -> str | None:
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            try:
                # SIGINT triggers py-spy's ctrl-c handler so buffered samples flush cleanly.
                self.proc.send_signal(signal.SIGINT)
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        return self._finalize_active()

    def _finalize_active(self) -> str | None:
        raw_path = self.active_raw
        started = self.active_started
        self.proc = None
        self.active_raw = None
        self.active_started = None
        if raw_path is None or not raw_path.exists():
            return None
        if raw_path.stat().st_size == 0:
            raw_path.unlink(missing_ok=True)
            return None

        ended_tag = utc_now().strftime("%Y%m%dT%H%M%SZ")
        started_tag = started.strftime("%Y%m%dT%H%M%SZ") if started else "unknown"
        idx = max(0, self.slice_idx - 1)
        gz_path = self.slices_dir / f"slice_{idx:04d}_{started_tag}_{ended_tag}.raw.gz"
        with raw_path.open("rb") as src, gzip.open(gz_path, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst)
        raw_path.unlink(missing_ok=True)
        return gz_path.name


def run_collect(args: argparse.Namespace) -> int:
    run_id = args.run_id or utc_now().strftime("%Y%m%dT%H%M%SZ")
    run_dir = (args.base_dir / run_id).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)

    if args.daemon:
        log_path = run_dir / "collector.log"
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "collect",
            "--run-id",
            run_id,
            "--base-dir",
            str(args.base_dir),
            "--inproc-dir",
            str(args.inproc_dir),
            "--duration-seconds",
            str(args.duration_seconds),
            "--slice-seconds",
            str(args.slice_seconds),
            "--pyspy-rate",
            str(args.pyspy_rate),
            "--sample-interval",
            str(args.sample_interval),
            "--deep-interval",
            str(args.deep_interval),
        ]
        with log_path.open("a", encoding="utf-8") as log_file:
            child = subprocess.Popen(
                cmd,
                cwd=REPO_ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        (run_dir / "collector.pid").write_text(f"{child.pid}\n", encoding="utf-8")
        print(json.dumps({"run_dir": str(run_dir), "collector_pid": child.pid}))
        return 0

    pid_file = run_dir / "collector.pid"
    pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")

    started_at = utc_now()
    manifest_path = run_dir / "manifest.json"
    manifest: dict[str, Any] = {
        "run_id": run_id,
        "started_at": started_at.isoformat(),
        "completed_at": None,
        "status": "running",
        "collector_pid": os.getpid(),
        "duration_seconds": args.duration_seconds,
        "slice_seconds": args.slice_seconds,
        "pyspy_rate": args.pyspy_rate,
        "sample_interval": args.sample_interval,
        "deep_interval": args.deep_interval,
        "inproc_dir": str(args.inproc_dir.resolve()),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    stop_requested = False

    def _request_stop(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)

    host_jsonl = run_dir / "host_metrics.jsonl"
    pg_deep_jsonl = run_dir / "pg_snapshots.jsonl"
    pyspy_runner = PyspySliceRunner(
        run_dir / "pyspy",
        slice_seconds=args.slice_seconds,
        rate_hz=args.pyspy_rate,
    )

    container_names = ("ttd-bot-postgres-1", "snowluma", "flaresolverr")
    container_ids = resolve_container_ids(container_names)

    start_mono = time.monotonic()
    deadline_mono = start_mono + args.duration_seconds
    next_sample_mono = start_mono
    next_deep_mono = start_mono
    next_container_refresh_mono = start_mono + 300.0

    try:
        while not stop_requested and time.monotonic() < deadline_mono:
            now_mono = time.monotonic()
            bot_pid = find_bot_pid()
            remaining_s = max(1, int(deadline_mono - now_mono))
            if remaining_s < pyspy_runner.slice_seconds:
                pyspy_runner.slice_seconds = max(5, remaining_s)
            pyspy_runner.poll_or_start(bot_pid)

            if now_mono >= next_container_refresh_mono:
                container_ids = resolve_container_ids(container_names)
                next_container_refresh_mono = now_mono + 300.0

            if now_mono >= next_sample_mono:
                ts = utc_now().isoformat()
                tree = (
                    collect_bot_tree(bot_pid)
                    if bot_pid is not None
                    else {"bot": None, "children": [], "tree_rss_kb": 0}
                )
                containers = {
                    cname: read_container_cgroup(cid)
                    for cname, cid in container_ids.items()
                }
                append_jsonl(
                    host_jsonl,
                    {
                        "ts": ts,
                        "elapsed_s": round(now_mono - start_mono, 2),
                        "bot_tree": tree,
                        "containers": containers,
                        "pg": query_pg_light(),
                    },
                )
                next_sample_mono = now_mono + args.sample_interval

            if now_mono >= next_deep_mono:
                append_jsonl(
                    pg_deep_jsonl,
                    {
                        "ts": utc_now().isoformat(),
                        "elapsed_s": round(now_mono - start_mono, 2),
                        "pg_deep": query_pg_deep(),
                        "storage": snapshot_storage(),
                    },
                )
                next_deep_mono = now_mono + args.deep_interval

            sleep_s = min(1.0, max(0.1, deadline_mono - time.monotonic()))
            time.sleep(sleep_s)
    finally:
        pyspy_runner.stop()
        # Final snapshot so delta calculations always cover the exact end of the run.
        bot_pid = find_bot_pid()
        append_jsonl(
            host_jsonl,
            {
                "ts": utc_now().isoformat(),
                "elapsed_s": round(time.monotonic() - start_mono, 2),
                "bot_tree": (
                    collect_bot_tree(bot_pid)
                    if bot_pid is not None
                    else {"bot": None, "children": [], "tree_rss_kb": 0}
                ),
                "containers": {
                    cname: read_container_cgroup(cid)
                    for cname, cid in container_ids.items()
                },
                "pg": query_pg_light(),
            },
        )
        append_jsonl(
            pg_deep_jsonl,
            {
                "ts": utc_now().isoformat(),
                "elapsed_s": round(time.monotonic() - start_mono, 2),
                "pg_deep": query_pg_deep(),
                "storage": snapshot_storage(),
            },
        )
        manifest["completed_at"] = utc_now().isoformat()
        manifest["status"] = "stopped" if stop_requested else "completed"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        pid_file.unlink(missing_ok=True)

    return 0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def run_status(args: argparse.Namespace) -> int:
    run_dir = args.run_dir.resolve()
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        print(f"Manifest not found in {run_dir}", file=sys.stderr)
        return 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    pid_file = run_dir / "collector.pid"
    pid = int(pid_file.read_text().strip()) if pid_file.exists() else manifest.get("collector_pid")
    alive = bool(pid and _pid_alive(int(pid)))

    host_rows = read_jsonl(run_dir / "host_metrics.jsonl")
    deep_rows = read_jsonl(run_dir / "pg_snapshots.jsonl")
    slices = sorted((run_dir / "pyspy").glob("*.raw.gz")) if (run_dir / "pyspy").exists() else []
    inproc_dir = Path(manifest.get("inproc_dir", str(DEFAULT_INPROC_DIR)))
    inproc_files = sorted(inproc_dir.glob("inproc_*.jsonl")) if inproc_dir.exists() else []

    started_dt = datetime.fromisoformat(manifest["started_at"])
    end_dt = (
        datetime.fromisoformat(manifest["completed_at"])
        if manifest.get("completed_at")
        else utc_now()
    )
    elapsed_s = (end_dt - started_dt).total_seconds()
    summary = {
        "run_dir": str(run_dir),
        "status": "running" if alive else manifest.get("status", "unknown"),
        "collector_pid": pid,
        "alive": alive,
        "elapsed_seconds": round(elapsed_s, 1),
        "target_seconds": manifest.get("duration_seconds"),
        "host_samples": len(host_rows),
        "pg_deep_snapshots": len(deep_rows),
        "completed_pyspy_slices": len(slices),
        "inproc_files": len(inproc_files),
    }
    print(json.dumps(summary, indent=2))
    return 0


def run_stop(args: argparse.Namespace) -> int:
    run_dir = args.run_dir.resolve()
    pid_file = run_dir / "collector.pid"
    if not pid_file.exists():
        print("Collector is not running (no collector.pid).")
        return 0
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    if not _pid_alive(pid):
        pid_file.unlink(missing_ok=True)
        print(f"Stale collector.pid ({pid}) cleaned up.")
        return 0
    os.kill(pid, signal.SIGTERM)
    for _ in range(80):
        if not _pid_alive(pid):
            print(f"Collector {pid} stopped cleanly.")
            return 0
        time.sleep(0.1)
    print(f"Collector {pid} is still shutting down.", file=sys.stderr)
    return 1


def _linear_slope_per_hour(points: list[tuple[float, float]]) -> float | None:
    """Ordinary least squares slope in units/hour given (elapsed_s, value) pairs."""
    if len(points) < 3:
        return None
    xs = [p[0] / 3600.0 for p in points]
    ys = [p[1] for p in points]
    span_h = max(xs) - min(xs)
    if span_h < 0.02:
        return None
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 0:
        return None
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return numer / denom


def _load_overlapping_inproc_windows(
    inproc_dir: Path, start_dt: datetime, end_dt: datetime
) -> list[dict[str, Any]]:
    if not inproc_dir.exists():
        return []
    matched: list[dict[str, Any]] = []
    for path in sorted(inproc_dir.glob("inproc_*.jsonl")):
        for row in read_jsonl(path):
            if row.get("kind") not in ("window", "shutdown"):
                continue
            ws_raw = row.get("window_start")
            we_raw = row.get("window_end")
            if not ws_raw or not we_raw:
                continue
            ws = datetime.fromisoformat(ws_raw)
            we = datetime.fromisoformat(we_raw)
            if we >= start_dt and ws <= end_dt:
                matched.append(row)
    matched.sort(key=lambda item: item["window_start"])
    return matched


def _merge_category_metrics(
    windows: list[dict[str, Any]], category: str
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for win in windows:
        cat_data = win.get("metrics", {}).get(category, {})
        for key, item in cat_data.items():
            agg = merged.get(key)
            if agg is None:
                agg = {
                    "key": key,
                    "count": 0,
                    "errors": 0,
                    "extra_count": 0,
                    "total_ms": 0.0,
                    "max_ms": 0.0,
                    "bins": Counter(),
                }
                merged[key] = agg
            agg["count"] += int(item.get("count", 0))
            agg["errors"] += int(item.get("errors", 0))
            agg["extra_count"] += int(item.get("extra_count", 0))
            agg["total_ms"] += float(item.get("total_ms", 0.0))
            agg["max_ms"] = max(agg["max_ms"], float(item.get("max_ms", 0.0)))
            for bin_k, bin_v in item.get("bins", {}).items():
                agg["bins"][int(bin_k)] += int(bin_v)

    results: list[dict[str, Any]] = []
    for agg in merged.values():
        cnt = agg["count"]
        bins = agg["bins"]
        results.append(
            {
                "key": agg["key"],
                "count": cnt,
                "errors": agg["errors"],
                "extra_count": agg["extra_count"],
                "total_ms": round(agg["total_ms"], 2),
                "mean_ms": round(agg["total_ms"] / cnt, 3) if cnt else 0.0,
                "p50_ms": percentile_from_bins(bins, 0.50),
                "p95_ms": percentile_from_bins(bins, 0.95),
                "p99_ms": percentile_from_bins(bins, 0.99),
                "max_ms": round(agg["max_ms"], 2),
            }
        )
    results.sort(key=lambda r: r["total_ms"], reverse=True)
    return results


def _analyze_pyspy_slices(pyspy_dir: Path) -> dict[str, Any]:
    slices = sorted(pyspy_dir.glob("*.raw.gz")) if pyspy_dir.exists() else []
    leaf_counts: Counter[str] = Counter()
    inclusive_counts: Counter[str] = Counter()
    slice_summaries: list[dict[str, Any]] = []
    total_samples = 0

    for gz_path in slices:
        slice_samples = 0
        with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                rsplit = line.rsplit(" ", 1)
                if len(rsplit) != 2 or not rsplit[1].isdigit():
                    continue
                stack_str, count_str = rsplit
                count = int(count_str)
                frames = [f for f in stack_str.split(";") if f and not THREAD_REGEX.match(f)]
                if not frames:
                    continue
                slice_samples += count
                total_samples += count
                leaf = _shorten_pyspy_frame(frames[-1])
                leaf_counts[leaf] += count
                for distinct_frame in set(frames):
                    inclusive_counts[_shorten_pyspy_frame(distinct_frame)] += count
        slice_summaries.append({"file": gz_path.name, "samples": slice_samples})

    return {
        "slice_count": len(slices),
        "total_samples": total_samples,
        "slices": slice_summaries,
        "top_leaf": leaf_counts.most_common(20),
        "top_inclusive": inclusive_counts.most_common(20),
    }


def _shorten_pyspy_frame(frame: str) -> str:
    repo_prefix = str(REPO_ROOT) + os.sep
    frame = frame.replace(repo_prefix, "./")
    idx = frame.find("site-packages" + os.sep)
    if idx != -1:
        paren = frame.find("(")
        if paren != -1 and paren < idx:
            frame = frame[: paren + 1] + frame[idx:]
    return frame


def build_markdown_report(run_dir: Path) -> str:
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    host_rows = read_jsonl(run_dir / "host_metrics.jsonl")
    deep_rows = read_jsonl(run_dir / "pg_snapshots.jsonl")

    start_dt = datetime.fromisoformat(manifest["started_at"])
    end_dt = (
        datetime.fromisoformat(manifest["completed_at"])
        if manifest.get("completed_at")
        else utc_now()
    )
    if host_rows:
        end_dt = max(end_dt, datetime.fromisoformat(host_rows[-1]["ts"]))
    elapsed_s = max(1.0, (end_dt - start_dt).total_seconds())
    elapsed_h = elapsed_s / 3600.0

    inproc_dir = Path(manifest.get("inproc_dir", str(DEFAULT_INPROC_DIR)))
    inproc_windows = _load_overlapping_inproc_windows(inproc_dir, start_dt, end_dt)
    pyspy_info = _analyze_pyspy_slices(run_dir / "pyspy")

    lines: list[str] = []
    lines.append(f"# Long-running live performance profile — `{manifest['run_id']}`")
    lines.append("")
    lines.append(
        f"- **Window**: `{start_dt.isoformat()}` → `{end_dt.isoformat()}` "
        f"(`{elapsed_h:.2f} hours` / `{elapsed_s:.0f}s`, status: `{manifest.get('status')}`)"
    )
    lines.append(
        f"- **Samples collected**: `{len(host_rows)}` host/DB 60s ticks, "
        f"`{len(deep_rows)}` PG/storage deep snapshots, "
        f"`{len(inproc_windows)}` in-process 60s windows, "
        f"`{pyspy_info['slice_count']}` `py-spy` slices (`{pyspy_info['total_samples']}` active samples)"
    )
    lines.append("")

    # 1. Host CPU, I/O, and Process Stability
    lines.append("## 1. Host CPU, disk I/O, and process stability")
    lines.append("")
    bot_samples = [
        (float(r["elapsed_s"]), r["bot_tree"]["bot"], r["bot_tree"])
        for r in host_rows
        if r.get("bot_tree", {}).get("bot") is not None
    ]
    pids_seen = list(dict.fromkeys(b["pid"] for _, b, _ in bot_samples))
    cpu_pcts: list[float] = []
    write_mb_per_min: list[float] = []
    read_mb_per_min: list[float] = []
    for idx in range(1, len(bot_samples)):
        t0, b0, _ = bot_samples[idx - 1]
        t1, b1, _ = bot_samples[idx]
        dt = t1 - t0
        if b0["pid"] == b1["pid"] and dt >= 5.0:
            d_cpu = float(b1.get("cpu_total_s", 0.0)) - float(b0.get("cpu_total_s", 0.0))
            if d_cpu >= 0:
                cpu_pcts.append((d_cpu / dt) * 100.0)
            dw = int(b1.get("write_bytes", 0)) - int(b0.get("write_bytes", 0))
            dr = int(b1.get("rchar", 0)) - int(b0.get("rchar", 0))
            if dw >= 0:
                write_mb_per_min.append((dw / (1024 * 1024)) * (60.0 / dt))
            if dr >= 0:
                read_mb_per_min.append((dr / (1024 * 1024)) * (60.0 / dt))

    mean_cpu = sum(cpu_pcts) / len(cpu_pcts) if cpu_pcts else 0.0
    max_cpu = max(cpu_pcts) if cpu_pcts else 0.0
    mean_wr = sum(write_mb_per_min) / len(write_mb_per_min) if write_mb_per_min else 0.0
    mean_rd = sum(read_mb_per_min) / len(read_mb_per_min) if read_mb_per_min else 0.0

    child_cmds: Counter[str] = Counter()
    for _, _, tree in bot_samples:
        for ch in tree.get("children", []):
            child_cmds[ch.get("cmdline", "unknown")[:80]] += 1

    lines.append(f"- **`bot.py` PIDs observed**: `{pids_seen}` (`{max(0, len(pids_seen) - 1)}` restarts)")
    lines.append(
        f"- **`bot.py` CPU**: mean `{mean_cpu:.2f}%`, peak 1-min `{max_cpu:.2f}%`"
    )
    lines.append(
        f"- **`bot.py` I/O**: disk `write_bytes` mean `{mean_wr:.2f} MB/min` "
        f"(`~{mean_wr * 1440 / 1024:.2f} GB/day`), logical `rchar` mean `{mean_rd:.2f} MB/min`"
    )
    if child_cmds:
        top_children = ", ".join(f"`{cmd}` ({cnt} ticks)" for cmd, cnt in child_cmds.most_common(5))
        lines.append(f"- **Child processes observed**: {top_children}")
    else:
        lines.append("- **Child processes observed**: none during sampled ticks")
    lines.append("")

    # 2. Memory, FD, and Coroutine Drift
    lines.append("## 2. Memory, FD, and task drift (leak check)")
    lines.append("")
    lines.append("| Component / Metric | Start | End | Min | Max | Post-warmup Slope |")
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: |")

    warmup_cutoff_s = 1800.0 if elapsed_s >= 5400.0 else 0.0

    def _add_series_row(label: str, pts: list[tuple[float, float]], unit: str) -> None:
        if not pts:
            return
        vals = [v for _, v in pts]
        post_pts = [p for p in pts if p[0] >= warmup_cutoff_s]
        slope = _linear_slope_per_hour(post_pts if len(post_pts) >= 3 else pts)
        slope_str = f"`{slope:+.2f} {unit}/h`" if slope is not None else "`n/a`"
        lines.append(
            f"| {label} | `{vals[0]:.1f} {unit}` | `{vals[-1]:.1f} {unit}` | "
            f"`{min(vals):.1f} {unit}` | `{max(vals):.1f} {unit}` | {slope_str} |"
        )

    _add_series_row(
        "`bot.py` `RssAnon`",
        [(t, b.get("rssanon_kb", 0) / 1024.0) for t, b, _ in bot_samples if "rssanon_kb" in b],
        "MiB",
    )
    _add_series_row(
        "`bot.py` `Pss`",
        [(t, b.get("pss_kb", 0) / 1024.0) for t, b, _ in bot_samples if "pss_kb" in b],
        "MiB",
    )
    _add_series_row(
        "Bot process tree `VmRSS`",
        [(t, tree.get("tree_rss_kb", 0) / 1024.0) for t, _, tree in bot_samples],
        "MiB",
    )
    _add_series_row(
        "`bot.py` open FDs",
        [(t, float(b.get("open_fds", 0))) for t, b, _ in bot_samples if "open_fds" in b],
        "fds",
    )
    for cname in ("ttd-bot-postgres-1", "snowluma"):
        c_pts = [
            (float(r["elapsed_s"]), r["containers"][cname]["memory_current_bytes"] / (1024 * 1024))
            for r in host_rows
            if (r.get("containers", {}).get(cname) or {}).get("memory_current_bytes") is not None
        ]
        _add_series_row(f"Container `{cname}` memory", c_pts, "MiB")

    if inproc_windows:
        t0_inproc = datetime.fromisoformat(inproc_windows[0]["window_end"])
        task_pts = [
            (
                (datetime.fromisoformat(w["window_end"]) - t0_inproc).total_seconds(),
                float(w.get("tasks", {}).get("total", 0)),
            )
            for w in inproc_windows
        ]
        _add_series_row("`asyncio.all_tasks()` count", task_pts, "tasks")
    lines.append("")

    if inproc_windows:
        last_coros = inproc_windows[-1].get("tasks", {}).get("by_coro", {})
        if last_coros:
            top_coro_str = ", ".join(
                f"`{k}` ({v})" for k, v in list(last_coros.items())[:8]
            )
            lines.append(f"- **Latest active coroutines**: {top_coro_str}")
            lines.append("")

    # 3. Event-loop stalls
    lines.append("## 3. Event-loop blocking stalls (`>= 50ms`)")
    lines.append("")
    total_stalls = sum(int(w.get("loop_stalls", {}).get("count", 0)) for w in inproc_windows)
    all_stall_events: list[dict[str, Any]] = []
    stall_bins: Counter[int] = Counter()
    max_stall_ms = 0.0
    for w in inproc_windows:
        ls = w.get("loop_stalls", {})
        summary = ls.get("summary") or {}
        max_stall_ms = max(max_stall_ms, float(summary.get("max_ms", 0.0)))
        for bk, bv in summary.get("bins", {}).items():
            stall_bins[int(bk)] += int(bv)
        all_stall_events.extend(ls.get("events", []))

    if total_stalls == 0:
        lines.append("- Zero main-thread event-loop stalls `>= 50ms` detected across all windows.")
    else:
        lines.append(
            f"- **Total stalls**: `{total_stalls}` | **P50**: `{percentile_from_bins(stall_bins, 0.50):.1f} ms` "
            f"| **P95**: `{percentile_from_bins(stall_bins, 0.95):.1f} ms` "
            f"| **P99**: `{percentile_from_bins(stall_bins, 0.99):.1f} ms` "
            f"| **Max**: `{max_stall_ms:.1f} ms`"
        )
        sig_groups: dict[str, dict[str, Any]] = {}
        for ev in all_stall_events:
            frames = ev.get("leaf_first_frames") or ["<stack unavailable>"]
            sig = " <= ".join(frames[:4])
            grp = sig_groups.setdefault(
                sig, {"count": 0, "max_ms": 0.0, "total_ms": 0.0, "sample_ts": ev.get("ts", "")}
            )
            lag = float(ev.get("lag_ms", 0.0))
            grp["count"] += 1
            grp["total_ms"] += lag
            if lag > grp["max_ms"]:
                grp["max_ms"] = lag
                grp["sample_ts"] = ev.get("ts", "")
        lines.append("")
        lines.append("| Captures | Max Stall | Sum Stall | Leaf-First Blocking Call Chain |")
        lines.append("| ---: | ---: | ---: | :--- |")
        for sig, grp in sorted(
            sig_groups.items(), key=lambda kv: kv[1]["total_ms"], reverse=True
        )[:15]:
            lines.append(
                f"| `{grp['count']}` | `{grp['max_ms']:.1f} ms` | `{grp['total_ms']:.1f} ms` | `{sig}` |"
            )
    lines.append("")

    # 4. In-process pipeline, matchers, RPC, jobs, GC
    lines.append("## 4. In-process latency & throughput breakdown")
    lines.append("")

    def _render_metric_table(
        title: str,
        rows: list[dict[str, Any]],
        *,
        limit: int = 15,
        extra_header: str | None = None,
    ) -> None:
        lines.append(f"### {title}")
        if not rows:
            lines.append("_No invocations recorded in window._")
            lines.append("")
            return
        extra_col = f" {extra_header} |" if extra_header else ""
        extra_sep = " ---: |" if extra_header else ""
        lines.append(
            f"| Name | Calls | Errors |{extra_col} Total | P50 | P95 | P99 | Max |"
        )
        lines.append(
            f"| :--- | ---: | ---: |{extra_sep} ---: | ---: | ---: | ---: | ---: |"
        )
        for r in rows[:limit]:
            extra_val = f" `{r['extra_count']}` |" if extra_header else ""
            lines.append(
                f"| `{r['key']}` | `{r['count']}` | `{r['errors']}` |{extra_val} "
                f"`{r['total_ms']:.1f} ms` | `{r['p50_ms']:.2f} ms` | "
                f"`{r['p95_ms']:.2f} ms` | `{r['p99_ms']:.2f} ms` | `{r['max_ms']:.1f} ms` |"
            )
        lines.append("")

    _render_metric_table(
        "4.1 Events & pipeline stages",
        _merge_category_metrics(inproc_windows, "events")
        + _merge_category_metrics(inproc_windows, "pipeline"),
    )
    _render_metric_table(
        "4.2 Matcher handlers (by total wall time)",
        _merge_category_metrics(inproc_windows, "matchers"),
        limit=20,
    )
    _render_metric_table(
        "4.3 Matcher rule/permission checks (top cost)",
        _merge_category_metrics(inproc_windows, "rules"),
        limit=15,
        extra_header="Matched",
    )
    _render_metric_table(
        "4.4 OneBot WebSocket RPC (`Adapter._call_api`)",
        _merge_category_metrics(inproc_windows, "rpc"),
    )
    _render_metric_table(
        "4.5 Total `Bot.call_api` (RPC + `on_called_api` hooks like `chatrecorder`)",
        _merge_category_metrics(inproc_windows, "api_total"),
    )
    _render_metric_table(
        "4.6 APScheduler jobs",
        _merge_category_metrics(inproc_windows, "jobs"),
        extra_header="Missed",
    )
    _render_metric_table(
        "4.7 Garbage collection pauses",
        _merge_category_metrics(inproc_windows, "gc"),
        extra_header="Collected",
    )

    # 5. PostgreSQL delta
    lines.append("## 5. PostgreSQL 17 query & table deltas")
    lines.append("")
    pg_ticks = [r["pg"]["db_stat"] for r in host_rows if (r.get("pg") or {}).get("db_stat")]
    if len(pg_ticks) >= 2:
        p0, p1 = pg_ticks[0], pg_ticks[-1]
        d_commit = int(p1["xact_commit"]) - int(p0["xact_commit"])
        d_read = int(p1["blks_read"]) - int(p0["blks_read"])
        d_hit = int(p1["blks_hit"]) - int(p0["blks_hit"])
        hit_pct = (d_hit * 100.0 / (d_hit + d_read)) if (d_hit + d_read) > 0 else 100.0
        d_rd_ms = float(p1.get("blk_read_time", 0.0)) - float(p0.get("blk_read_time", 0.0))
        lines.append(
            f"- **Database delta**: `{d_commit}` commits (`{d_commit / elapsed_s:.2f}/s`), "
            f"`blks_hit={d_hit}`, `blks_read={d_read}` (**hit ratio `{hit_pct:.2f}%`**), "
            f"I/O read wait `{d_rd_ms:.1f} ms`"
        )
        lines.append("")

    if len(deep_rows) >= 2:
        s0_map = {
            s["queryid"]: s for s in deep_rows[0].get("pg_deep", {}).get("statements", [])
        }
        s1_list = deep_rows[-1].get("pg_deep", {}).get("statements", [])
        stmt_deltas: list[dict[str, Any]] = []
        for s1 in s1_list:
            qid = s1["queryid"]
            s0 = s0_map.get(qid)
            d_calls = int(s1["calls"]) - (int(s0["calls"]) if s0 else 0)
            d_time = float(s1["total_exec_time_ms"]) - (
                float(s0["total_exec_time_ms"]) if s0 else 0.0
            )
            d_hit = int(s1["shared_blks_hit"]) - (int(s0["shared_blks_hit"]) if s0 else 0)
            d_read = int(s1["shared_blks_read"]) - (int(s0["shared_blks_read"]) if s0 else 0)
            d_dirt = int(s1["shared_blks_dirtied"]) - (
                int(s0["shared_blks_dirtied"]) if s0 else 0
            )
            if d_calls > 0 and d_time >= 0:
                stmt_deltas.append(
                    {
                        "calls": d_calls,
                        "total_ms": d_time,
                        "mean_ms": d_time / d_calls,
                        "max_ms": float(s1.get("max_exec_time_ms", 0.0)),
                        "hit": d_hit,
                        "read": d_read,
                        "dirtied": d_dirt,
                        "query": s1["query"],
                    }
                )
        stmt_deltas.sort(key=lambda item: item["total_ms"], reverse=True)
        if stmt_deltas:
            lines.append("### 5.1 Top SQL statements by window `total_exec_time` (`pg_stat_statements` delta)")
            lines.append("| Calls | Total Time | Mean | Max | Blks Hit/Read/Dirt | Normalized SQL |")
            lines.append("| ---: | ---: | ---: | ---: | ---: | :--- |")
            for st in stmt_deltas[:20]:
                q_clean = st["query"].replace("|", "\\|")[:140]
                lines.append(
                    f"| `{st['calls']}` | `{st['total_ms']:.1f} ms` | `{st['mean_ms']:.3f} ms` | "
                    f"`{st['max_ms']:.1f} ms` | `{st['hit']}/{st['read']}/{st['dirtied']}` | `{q_clean}` |"
                )
            lines.append("")

        t0_map = {t["relname"]: t for t in deep_rows[0].get("pg_deep", {}).get("tables", [])}
        t1_list = deep_rows[-1].get("pg_deep", {}).get("tables", [])
        lines.append("### 5.2 Table scan & DML deltas")
        lines.append("| Table | Size | Seq Scans | Idx Scans | Ins / Upd / Del (HOT) | Live / Dead |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: |")
        for t1 in t1_list[:15]:
            t0 = t0_map.get(t1["relname"], {})
            d_seq = int(t1["seq_scan"]) - int(t0.get("seq_scan", t1["seq_scan"]))
            d_idx = int(t1["idx_scan"]) - int(t0.get("idx_scan", t1["idx_scan"]))
            d_ins = int(t1["n_tup_ins"]) - int(t0.get("n_tup_ins", t1["n_tup_ins"]))
            d_upd = int(t1["n_tup_upd"]) - int(t0.get("n_tup_upd", t1["n_tup_upd"]))
            d_del = int(t1["n_tup_del"]) - int(t0.get("n_tup_del", t1["n_tup_del"]))
            d_hot = int(t1["n_tup_hot_upd"]) - int(t0.get("n_tup_hot_upd", t1["n_tup_hot_upd"]))
            if any(x > 0 for x in (d_seq, d_idx, d_ins, d_upd, d_del)) or int(t1["total_bytes"]) >= 10 * 1024 * 1024:
                mb = int(t1["total_bytes"]) / (1024 * 1024)
                lines.append(
                    f"| `{t1['relname']}` | `{mb:.1f} MB` | `{d_seq}` | `{d_idx}` | "
                    f"`{d_ins}/{d_upd}/{d_del} ({d_hot})` | `{t1['n_live_tup']}/{t1['n_dead_tup']}` |"
                )
        lines.append("")

    # 6. py-spy hotspots
    lines.append("## 6. Segmented `py-spy` CPU hotspots")
    lines.append("")
    if pyspy_info["total_samples"] == 0:
        lines.append("_No completed `py-spy` slices yet (first slice writes on completion or collector stop)._")
        lines.append("")
    else:
        tot_s = pyspy_info["total_samples"]
        lines.append("### 6.1 Top active leaf frames (self CPU)")
        lines.append("| Samples | Share | Frame |")
        lines.append("| ---: | ---: | :--- |")
        for frame, cnt in pyspy_info["top_leaf"][:15]:
            lines.append(f"| `{cnt}` | `{cnt * 100.0 / tot_s:.1f}%` | `{frame}` |")
        lines.append("")

        lines.append("### 6.2 Top inclusive frames (on-stack CPU)")
        lines.append("| Samples | Share | Frame |")
        lines.append("| ---: | ---: | :--- |")
        for frame, cnt in pyspy_info["top_inclusive"][:15]:
            lines.append(f"| `{cnt}` | `{cnt * 100.0 / tot_s:.1f}%` | `{frame}` |")
        lines.append("")

        lines.append("### 6.3 Slice activity timeline")
        lines.append("| Slice Archive | Active Samples |")
        lines.append("| :--- | ---: |")
        for sl in pyspy_info["slices"]:
            lines.append(f"| `{sl['file']}` | `{sl['samples']}` |")
        lines.append("")

    # 7. Storage delta
    if len(deep_rows) >= 2:
        st0 = deep_rows[0].get("storage", {})
        st1 = deep_rows[-1].get("storage", {})
        lines.append("## 7. Storage footprint delta")
        lines.append("")
        for key in ("data_logs", "chatrecorder_images", "citation_db"):
            if key in st0 and key in st1:
                b0, b1 = int(st0[key]["bytes"]), int(st1[key]["bytes"])
                f0, f1 = int(st0[key]["files"]), int(st1[key]["files"])
                d_mb = (b1 - b0) / (1024 * 1024)
                lines.append(
                    f"- **`{key}`**: `{b1 / (1024 * 1024):.1f} MiB` (`{f1}` files), "
                    f"delta `{d_mb:+.2f} MiB` (`{f1 - f0:+d}` files)"
                )
        lines.append("")

    return "\n".join(lines)


def run_report(args: argparse.Namespace) -> int:
    run_dir = args.run_dir.resolve()
    report_md = build_markdown_report(run_dir)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report_md + "\n", encoding="utf-8")
        print(f"Wrote report to {args.output}")
    else:
        print(report_md)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="Run continuous external profiler slices")
    p_collect.add_argument("--run-id", default=None)
    p_collect.add_argument("--base-dir", type=Path, default=DEFAULT_BASE_DIR)
    p_collect.add_argument("--inproc-dir", type=Path, default=DEFAULT_INPROC_DIR)
    p_collect.add_argument("--duration-seconds", type=int, default=86400)
    p_collect.add_argument("--slice-seconds", type=int, default=1800)
    p_collect.add_argument("--pyspy-rate", type=int, default=20)
    p_collect.add_argument("--sample-interval", type=int, default=60)
    p_collect.add_argument("--deep-interval", type=int, default=900)
    p_collect.add_argument("--daemon", action="store_true")
    p_collect.set_defaults(func=run_collect)

    p_status = sub.add_parser("status", help="Check collector status for a run directory")
    p_status.add_argument("run_dir", type=Path)
    p_status.set_defaults(func=run_status)

    p_stop = sub.add_parser("stop", help="Gracefully stop a running collector")
    p_stop.add_argument("run_dir", type=Path)
    p_stop.set_defaults(func=run_stop)

    p_report = sub.add_parser("report", help="Generate Markdown report (mid-run or post-run)")
    p_report.add_argument("run_dir", type=Path)
    p_report.add_argument("--output", type=Path, default=None)
    p_report.set_defaults(func=run_report)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
