"""Collect TDR, blockchain, and compare times for one verify."""

from __future__ import annotations

import threading
import time
from contextvars import ContextVar, copy_context

_clock: ContextVar["VerifyClock | None"] = ContextVar("verify_clock", default=None)


class VerifyClock:
    def __init__(self, application_id: str):
        self.application_id = application_id
        self.calls: list[dict] = []
        self.compare_ms = 0
        self._lock = threading.Lock()

    def add_call(
        self,
        service: str,
        method: str,
        path: str,
        call_ms: int,
        status: str,
        started: float,
        finished: float,
        dns_ms: int = 0,
    ) -> None:
        with self._lock:
            self.calls.append({
                "service": service,
                "method": method,
                "path": path,
                "call_ms": call_ms,
                "dns_ms": dns_ms,
                "status": status,
                "started": started,
                "finished": finished,
            })

    def snapshot(self) -> dict:
        with self._lock:
            calls = [dict(row) for row in self.calls]
            compare_ms = self.compare_ms
        return {
            "applicationId": self.application_id,
            "tdr_ms": _wall_ms(calls, "TDR"),
            "chain_ms": _wall_ms(calls, "Blockchain"),
            "compare_ms": compare_ms,
            "calls": calls,
        }


def start_clock(application_id: str) -> tuple[VerifyClock, object]:
    clock = VerifyClock(application_id)
    return clock, _clock.set(clock)


def stop_clock(token: object) -> None:
    _clock.reset(token)


def note_call(
    service: str,
    method: str,
    path: str,
    call_ms: int,
    status: str,
    started: float,
    finished: float,
    dns_ms: int = 0,
) -> None:
    clock = _clock.get()
    if clock is not None:
        clock.add_call(service, method, path, call_ms, status, started, finished, dns_ms)


def submit_copied(pool, fn, *args, **kwargs):
    """Run a worker with the current verify clock. Thread pools do not copy context on their own."""
    context = copy_context()
    return pool.submit(context.run, lambda: fn(*args, **kwargs))


def _wall_ms(calls: list[dict], service: str) -> int:
    rows = [row for row in calls if row.get("service") == service]
    if not rows:
        return 0
    started = min(row["started"] for row in rows)
    finished = max(row["finished"] for row in rows)
    return max(0, int((finished - started) * 1000))
