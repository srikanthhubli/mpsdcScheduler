"""One scheduler log file per day."""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path

RETAIN_DAYS = 14
_write_lock = threading.RLock()


def log_dir() -> Path:
    raw = os.environ.get("SCHEDULER_RUN_DIR", "")
    base = Path(raw) if raw else Path(__file__).resolve().parents[1] / "data"
    path = base / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_file(day: str | None = None) -> Path:
    stamp = day or datetime.now().strftime("%Y-%m-%d")
    return log_dir() / f"scheduler-{stamp}.log"


def latest_log_file() -> Path:
    today = log_file()
    if today.exists():
        return today
    found = sorted(log_dir().glob("scheduler-*.log"))
    return found[-1] if found else today


def append_log_line(line: str) -> None:
    text = line.rstrip("\n")
    with _write_lock:
        _prune()
        with log_file().open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def _prune(now: datetime | None = None) -> None:
    cutoff = ((now or datetime.now()) - timedelta(days=RETAIN_DAYS)).date()
    for path in log_dir().glob("scheduler-*.log"):
        stamp = path.stem.replace("scheduler-", "", 1)
        try:
            day = datetime.strptime(stamp, "%Y-%m-%d").date()
        except ValueError:
            continue
        if day < cutoff:
            path.unlink(missing_ok=True)


class DailyFileHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self._day = ""
        self._stream = None

    def emit(self, record: logging.LogRecord) -> None:
        with _write_lock:
            try:
                day = datetime.now().strftime("%Y-%m-%d")
                if self._stream is None or day != self._day:
                    if self._stream is not None:
                        self._stream.close()
                    _prune()
                    self._day = day
                    self._stream = log_file(day).open("a", encoding="utf-8", buffering=1)
                self._stream.write(self.format(record) + "\n")
            except Exception:
                self.handleError(record)

    def close(self) -> None:
        with _write_lock:
            if self._stream is not None:
                self._stream.close()
                self._stream = None
        super().close()
