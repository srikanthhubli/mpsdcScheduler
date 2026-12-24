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


CALL_COLUMNS = (
    ("time", 19, "left"),
    ("service", 12, "left"),
    ("method", 6, "left"),
    ("host", 28, "left"),
    ("path", 56, "left"),
    ("dns_ms", 7, "right"),
    ("dns_s", 7, "right"),
    ("call_ms", 7, "right"),
    ("call_s", 7, "right"),
    ("gap_ms", 7, "right"),
    ("gap_s", 7, "right"),
    ("status", 10, "left"),
    ("detail", 24, "left"),
)

VERIFY_COLUMNS = (
    ("seq", 3, "right"),
    ("service", 12, "left"),
    ("method", 6, "left"),
    ("status", 10, "left"),
    ("path", 78, "left"),
    ("dns_ms", 7, "right"),
    ("dns_s", 7, "right"),
    ("call_ms", 7, "right"),
    ("call_s", 7, "right"),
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


def format_call_table_row(
    when: str,
    service: str,
    method: str,
    host: str,
    path: str,
    dns_ms: int,
    call_ms: int,
    gap_ms: int,
    status: str,
    detail: str,
) -> str:
    return _table_row(
        CALL_COLUMNS,
        (
            when,
            service,
            method,
            host,
            path,
            dns_ms,
            _sec(dns_ms),
            call_ms,
            _sec(call_ms),
            gap_ms,
            _sec(gap_ms),
            status,
            detail,
        ),
    )


def format_verify_table(
    when: str,
    application_id: str,
    status: str,
    elapsed_ms: int,
    timings: dict | None,
) -> str:
    """One verify, with every TDR and blockchain call in the same lined table."""
    timings = timings or {}
    calls = sorted(timings.get("calls") or [], key=lambda row: float(row.get("started") or 0))
    width = _table_width(VERIFY_COLUMNS)
    title = f"VERIFY  {when}  {application_id}  {status or '-'}"
    tdr_ms = int(timings.get("tdr_ms") or 0)
    chain_ms = int(timings.get("chain_ms") or 0)
    compare_ms = int(timings.get("compare_ms") or 0)
    summary = (
        f"elapsed {_both(elapsed_ms)}    TDR wall {_both(tdr_ms)}    "
        f"Blockchain wall {_both(chain_ms)}    compare {_both(compare_ms)}    "
        f"calls {len(calls)}"
    )
    delay = _delay_line(calls, elapsed_ms)
    lines = [
        "+" + "-" * (width - 2) + "+",
        _span(title, width),
        _span(summary, width),
        _span(delay, width),
        _table_rule(VERIFY_COLUMNS),
        _table_header_row(VERIFY_COLUMNS),
        _table_rule(VERIFY_COLUMNS),
    ]
    if not calls:
        lines.append(_span("no TDR or blockchain call was recorded", width))
    for index, call in enumerate(calls, 1):
        lines.append(
            _table_row(
                VERIFY_COLUMNS,
                (
                    index,
                    call.get("service") or "",
                    call.get("method") or "",
                    call.get("status") or "",
                    call.get("path") or "",
                    int(call.get("dns_ms") or 0),
                    _sec(int(call.get("dns_ms") or 0)),
                    int(call.get("call_ms") or 0),
                    _sec(int(call.get("call_ms") or 0)),
                ),
            )
        )
    lines.append(_table_rule(VERIFY_COLUMNS))
    lines.append("")
    lines.append("")
    lines.append("")
    return "\n".join(lines)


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
    """Kept for tests that still check the verify timing fields."""
    return (
        f"{when} {application_id} {kind} {service} {detail} "
        f"{call_ms} {tdr_ms} {chain_ms} {compare_ms} {elapsed_ms}"
    ).strip()


_last_verify_table = ""


def last_verify_table() -> str:
    return _last_verify_table


def append_verify_timing(when: str, application_id: str, status: str, elapsed_ms: int, timings: dict | None) -> str:
    """Write one lined table for this verify, then two blank lines."""
    global _last_verify_table
    table = format_verify_table(when, application_id, status, elapsed_ms, timings)
    _last_verify_table = table
    with _write_lock:
        _prune()
        path = verify_log_file()
        with path.open("a", encoding="utf-8") as handle:
            handle.write(table)
            if not table.endswith("\n"):
                handle.write("\n")
    return table


def _delay_line(calls: list, elapsed_ms: int) -> str:
    if not calls:
        return f"delay: no remote call, elapsed {_both(elapsed_ms)}"
    slowest = max(calls, key=lambda row: int(row.get("call_ms") or 0))
    service = slowest.get("service") or ""
    method = slowest.get("method") or ""
    path = slowest.get("path") or ""
    call_ms = int(slowest.get("call_ms") or 0)
    dns_ms = int(slowest.get("dns_ms") or 0)
    return f"delay: slowest call {_both(call_ms)}  dns {_both(dns_ms)}  {service} {method} {path}"


def _sec(ms: int) -> str:
    return f"{int(ms) / 1000:.3f}"


def _both(ms: int) -> str:
    value = int(ms)
    return f"{value} ms ({_sec(value)} s)"


def _table_width(columns: tuple) -> int:
    return 1 + sum(width + 3 for _name, width, _align in columns)


def _table_rule(columns: tuple) -> str:
    return "+" + "+".join("-" * (width + 2) for _name, width, _align in columns) + "+"


def _table_header(columns: tuple) -> str:
    return "\n".join(
        [
            _table_rule(columns),
            _table_header_row(columns),
            _table_rule(columns),
        ]
    )


def _table_header_row(columns: tuple) -> str:
    return _table_row(columns, tuple(name for name, _width, _align in columns))


def _table_row(columns: tuple, values: tuple) -> str:
    cells = []
    for value, (_name, width, align) in zip(values, columns):
        text = _clip(str(value), width)
        cells.append(f" {text:>{width}} " if align == "right" else f" {text:<{width}} ")
    return "|" + "|".join(cells) + "|"


def _span(text: str, width: int) -> str:
    inner = width - 4
    value = str(text).strip()
    if len(value) > inner:
        value = value[: inner - 3] + "..."
    return "| " + value.ljust(inner) + " |"


def _clip(text: str, width: int) -> str:
    value = " ".join(str(text).split())
    if len(value) <= width:
        return value
    if width <= 3:
        return value[:width]
    return value[: width - 3] + "..."


def _append_table_row(path: Path, header: str, row: str) -> None:
    with _write_lock:
        _prune()
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        with path.open("a", encoding="utf-8") as handle:
            if header not in existing:
                if existing and not existing.endswith("\n"):
                    handle.write("\n")
                if existing:
                    handle.write("\n")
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


CALL_HEADER = _table_header(CALL_COLUMNS)
VERIFY_HEADER = "VERIFY"
