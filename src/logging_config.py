"""Application-owned log files, including OpenRC's raw stdout/stderr streams."""

import argparse
import gzip
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import TextIO
from uuid import uuid4

from loguru import logger
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

MIB = 1024 * 1024
LOG_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS Z} [{level}] "
    "{name}:{function}:{line} | {message}"
)


class LoggingSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TTD_LOG_",
        env_file=(".env", f".env.{os.getenv('ENVIRONMENT', 'prod')}"),
        extra="ignore",
    )

    dir: Path = Path("data/logs")
    archive_dir: Path | None = None
    rotation_mb: int = Field(default=100, gt=0)
    console: bool = True


class DailySizeRotation:
    """Rotate at the first write after midnight, or before exceeding the size."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.day = None

    def __call__(self, message, file: TextIO) -> bool:
        day = message.record["time"].date()
        if self.day is None:
            self.day = datetime.fromtimestamp(os.fstat(file.fileno()).st_mtime).date()
        new_day = day > self.day
        too_large = file.tell() + len(message.encode("utf-8")) > self.max_bytes
        self.day = day
        return new_day or too_large


class ArchiveCompressor:
    """Publish complete gzip archives on the destination filesystem; never prune."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)

    def __call__(self, name: str) -> None:
        source = Path(name)
        stat = source.stat()
        destination = self.directory / f"{source.name}.gz"
        temporary = None
        try:
            # Compress directly onto storage, avoiding cross-filesystem renames
            # and preventing incomplete gzip files from appearing as archives.
            with tempfile.NamedTemporaryFile(
                dir=self.directory, prefix=".archive-", suffix=".tmp", delete=False
            ) as output:
                temporary = Path(output.name)
                with source.open("rb") as input_file:
                    with gzip.GzipFile(
                        filename=source.name, mode="wb", fileobj=output, compresslevel=6
                    ) as compressed:
                        shutil.copyfileobj(input_file, compressed, length=MIB)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary, stat.st_mode & 0o777)
            os.utime(temporary, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            # Linking within the archive filesystem publishes atomically without
            # overwriting an archive if an identical filename already exists.
            while True:
                try:
                    os.link(temporary, destination)
                    break
                except FileExistsError:
                    destination = self.directory / f"{source.stem}.{uuid4().hex}.log.gz"
            directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            source.unlink()
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def add_file_sink(
    settings: LoggingSettings, name: str, *, fallback: bool = False, log_filter=None
):
    path = settings.dir / f"{name}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    compressor = ArchiveCompressor(settings.archive_dir or settings.dir)
    return logger.add(
        path,
        level=0,
        format=LOG_FORMAT,
        filter=log_filter,
        rotation=DailySizeRotation((10 if fallback else settings.rotation_mb) * MIB),
        retention=None,
        compression=compressor,
        encoding="utf-8",
        colorize=False,
        enqueue=not fallback,
        backtrace=True,
        diagnose=False,
    )


def configure_logging() -> None:
    """Call before NoneBot initialization so startup and plugin logs are included."""
    from nonebot.log import default_filter

    settings = LoggingSettings()
    logger.remove()
    add_file_sink(settings, "bot", log_filter=default_filter)
    if settings.console:
        logger.add(
            sys.stdout,
            level=0,
            filter=default_filter,
            format=LOG_FORMAT,
            diagnose=False,
        )


def capture_stream(name: str) -> None:
    """OpenRC pipes raw output here; each stream has exactly one file writer."""
    logger.remove()
    add_file_sink(LoggingSettings(), name, fallback=True)
    try:
        # Bound each read even when a dependency emits a very long line.
        while chunk := sys.stdin.readline(64 * 1024):
            logger.bind(stream=name).log(
                "WARNING" if name == "stderr" else "INFO", chunk.rstrip("\n")
            )
    finally:
        logger.remove()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stream", choices=("stdout", "stderr"))
    capture_stream(parser.parse_args().stream)
