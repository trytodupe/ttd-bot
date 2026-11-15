"""Exercise real archive files and isolate global logger state in subprocesses."""

import gzip
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from src.logging_config import ArchiveCompressor, DailySizeRotation

ROOT = Path(__file__).resolve().parents[1]


def run_python(code, log_dir, **env):
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env={
            **os.environ,
            "TTD_LOG_DIR": str(log_dir),
            "TTD_LOG_ARCHIVE_DIR": str(log_dir / "archives"),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )


def test_size_rotation_compresses_utf8_and_flushes_queue(tmp_path):
    result = run_python(
        """
from loguru import logger
from src.logging_config import configure_logging
configure_logging()
logger.debug('hidden-debug-marker')
for i in range(6):
    logger.info('marker-{} ' + '中' * 100_000, i)
logger.complete()
logger.remove()
""",
        tmp_path,
        TTD_LOG_ROTATION_MB="1",
        TTD_LOG_CONSOLE="false",
    )
    assert result.stdout == ""
    archives = list((tmp_path / "archives").glob("bot.*.log.gz"))
    assert archives
    assert not list(tmp_path.glob("*.gz"))
    contents = (tmp_path / "bot.log").read_text()
    contents += "".join(gzip.open(path, "rt").read() for path in archives)
    for i in range(6):
        assert contents.count(f"marker-{i}") == 1
    assert "hidden-debug-marker" not in contents
    assert "\x1b[" not in contents
    assert (tmp_path / "bot.log").stat().st_size < 1024 * 1024


def test_midnight_rotation_also_handles_restart(tmp_path):
    path = tmp_path / "bot.log"
    path.write_text("yesterday\n")
    yesterday = datetime.now() - timedelta(days=1)
    os.utime(path, (yesterday.timestamp(), yesterday.timestamp()))

    class Message(str):
        record = {"time": datetime.now().astimezone()}

    rotation = DailySizeRotation(1024)
    with path.open("a") as file:
        assert rotation(Message("today\n"), file)
        assert not rotation(Message("today again\n"), file)
        Message.record = {"time": datetime.now().astimezone() + timedelta(days=1)}
        assert rotation(Message("tomorrow\n"), file)


def test_archives_are_preserved_on_startup_and_rotation(tmp_path):
    archive_dir = tmp_path / "archives"
    archive_dir.mkdir()
    stale = archive_dir / "bot.old.log.gz"
    original = os.urandom(2 * 1024 * 1024)
    stale.write_bytes(original)
    old = time.time() - 365 * 86400
    os.utime(stale, (old, old))
    run_python(
        """
from loguru import logger
from src.logging_config import configure_logging
configure_logging()
for i in range(3):
    logger.info('x' * 600_000)
logger.complete()
logger.remove()
""",
        tmp_path,
        TTD_LOG_ROTATION_MB="1",
        TTD_LOG_CONSOLE="false",
        # Old settings must no longer cause any cleanup.
        TTD_LOG_RETENTION_DAYS="1",
        TTD_LOG_ARCHIVE_MB="1",
    )
    assert stale.read_bytes() == original
    assert len(list(archive_dir.glob("bot.*.log.gz"))) > 1


def test_archive_name_collision_preserves_both_files(tmp_path):
    source = tmp_path / "bot.old.log"
    source.write_text("new archive 中")
    directory = tmp_path / "archives"
    directory.mkdir()
    existing = directory / f"{source.name}.gz"
    with gzip.open(existing, "wt") as output:
        output.write("existing archive")
    ArchiveCompressor(directory)(str(source))
    assert not source.exists()
    archives = list(directory.glob("*.gz"))
    assert len(archives) == 2
    assert {gzip.open(path, "rt").read() for path in archives} == {
        "existing archive", "new archive 中"
    }


def test_compression_failure_preserves_source_and_removes_partial_archive(
    tmp_path, monkeypatch
):
    source = tmp_path / "bot.old.log"
    source.write_bytes(b"original log")
    directory = tmp_path / "archives"

    def fail_copy(input_file, output_file, **kwargs):
        output_file.write(b"partial")
        raise OSError("storage write failed")

    monkeypatch.setattr("src.logging_config.shutil.copyfileobj", fail_copy)
    with pytest.raises(OSError, match="storage write failed"):
        ArchiveCompressor(directory)(str(source))
    assert source.read_bytes() == b"original log"
    assert not list(directory.iterdir())


def test_openrc_stream_collector_preserves_raw_output(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "src.logging_config", "stderr"],
        cwd=ROOT,
        env={
            **os.environ,
            "TTD_LOG_DIR": str(tmp_path),
            "TTD_LOG_ARCHIVE_DIR": str(tmp_path / "archives"),
        },
        input="Traceback: 原生错误\nsecond line\n",
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    assert result.stdout == ""
    contents = (tmp_path / "stderr.log").read_text()
    assert "Traceback: 原生错误" in contents
    assert "second line" in contents
