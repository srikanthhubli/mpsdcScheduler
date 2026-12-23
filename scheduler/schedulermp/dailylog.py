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


CALL_HEADER = (
    f"{'time':<19}  {'service':<12}  {'method':<6}  {'host':<28}  {'path':<42}  "
    f"{'dns_ms':>7}  {'call_ms':>7}  {'gap_ms':>7}  {'status':<10}  detail"
)

VERIFY_HEADER = (
    f"{'time':<19}  {'application_id':<24}  {'kind':<8}  {'service':<12}  {'detail':<42}  "
    f"{'call_ms':>8}  {'tdr_ms':>8}  {'chain_ms':>8}  {'compare_ms':>10}  {'elapsed_ms':>10}"
)


def call_log_file(day: str | None = None) -> Path:
    stamp = day or datetime.now().strftime("%Y-%m-%d")
    return log_dir() / f"scheduler-{stamp}-calls.log"


def verify_log_file(day: str | None = None) -> Path:
    stamp = day or datetime.now().strftime("%Y-%m-%d")
    return log_dir() / f"scheduler-{stamp}-verify.log"


def append_call_row(row: str) -> None:
    """Append one aligned call row. The header is written once per day."""
    _append_table_row(call_log_file(), CALL_HEADER, row)


def format_verify_row(
    when: str,
    application_id: str,
    kind: str,
    service: str,
    detail: str,
    call_ms: int | str = "",
    tdr_ms: int | str = "",
    chain_ms: int | str = "",
    compare_ms: int | str = "",
    elapsed_ms: int | str = "",
) -> str:
    return (
        f"{when:<19}  {application_id:<24}  {kind:<8}  {service:<12}  {_clip_detail(detail):<42}  "
        f"{_num(call_ms):>8}  {_num(tdr_ms):>8}  {_num(chain_ms):>8}  {_num(compare_ms):>10}  {_num(elapsed_ms):>10}"
    )


def append_verify_timing(when: str, application_id: str, status: str, elapsed_ms: int, timings: dict | None) -> None:
    """Write one verify summary row, then one row for each TDR and blockchain call."""
    timings = timings or {}
    rows = [
        format_verify_row(
            when,
            application_id,
            "VERIFY",
            "",
            status,
            "",
            timings.get("tdr_ms", 0),
            timings.get("chain_ms", 0),
            timings.get("compare_ms", 0),
            elapsed_ms,
        )
    ]
    for call in timings.get("calls") or []:
        detail = f"{call.get('method') or ''} {call.get('path') or ''} {call.get('status') or ''}".strip()
        rows.append(
            format_verify_row(
                when,
                application_id,
                "CALL",
                str(call.get("service") or ""),
                detail,
                int(call.get("call_ms") or 0),
            )
        )
    with _write_lock:
        _prune()
        path = verify_log_file()
        new = not path.exists() or path.stat().st_size == 0
        with path.open("a", encoding="utf-8") as handle:
            if new:
                handle.write(VERIFY_HEADER + "\n")
            for row in rows:
                handle.write(row + "\n")


def _num(value: int | str) -> str:
    return "" if value == "" else str(value)


def _clip_detail(text: str) -> str:
    value = " ".join(str(text).split())
    return value if len(value) <= 42 else value[:39] + "..."


def _append_table_row(path: Path, header: str, row: str) -> None:
    with _write_lock:
        _prune()
        new = not path.exists() or path.stat().st_size == 0
        with path.open("a", encoding="utf-8") as handle:
            if new:
                handle.write(header + "\n")
            handle.write(row.rstrip("\n") + "\n")


def latest_log_file() -> Path:
    today = log_file()
    if today.exists():
        return today
    found = sorted(
        path
        for path in log_dir().glob("scheduler-*.log")
        if not path.name.endswith("-calls.log") and not path.name.endswith("-verify.log")
    )
    return found[-1] if found else today


def latest_call_log_file() -> Path:
    today = call_log_file()
    if today.exists():
        return today
    found = sorted(log_dir().glob("scheduler-*-calls.log"))
    return found[-1] if found else today


def latest_verify_log_file() -> Path:
    today = verify_log_file()
    if today.exists():
        return today
    found = sorted(log_dir().glob("scheduler-*-verify.log"))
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
        stamp = path.stem.replace("scheduler-", "", 1).replace("-calls", "", 1).replace("-verify", "", 1)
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
