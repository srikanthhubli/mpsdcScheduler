from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"
STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/app.js": "app.js",
    "/styles.css": "styles.css",
}

from schedulermp.clock import (
    active_window,
    default_schedule,
    legacy_finished,
    legacy_open_count,
    normalize_schedule,
)
from schedulermp.http_client import ApiError
from schedulermp.phase1 import run_phase1, verifications_csv
from schedulermp.pipeline import SyncService
from schedulermp.runs import RunBoard, RunBusy

log = logging.getLogger("schedulermp.server")


def _retryable_job(job: dict) -> bool:
    for stage in (job.get("stages") or {}).values():
        if isinstance(stage, dict) and stage.get("status") == "API_FAILURE" and stage.get("retryable"):
            return True
    return False


def _commit_error(job: dict) -> str:
    written = []
    for name in ("GENERATING_AREA", "OWNER_DETAIL", "DRC_UPLOAD", "TRANSFER"):
        stage = (job.get("stages") or {}).get(name) or {}
        if stage.get("status") in {"MATCH", "UPDATED"}:
            written.append(name)
    error = job.get("last_error") or job.get("status") or "commit failed"
    if written:
        return f"{', '.join(written)} were written. {error}"
    return error


class SchedulerApp:
    def __init__(self, settings, tdr, chain, store):
        self.settings = settings
        self.tdr = tdr
        self.chain = chain
        self.store = store
        self.sync = SyncService(settings, tdr, chain, store)
        self.stop = threading.Event()
        self.locks = {name: threading.Lock() for name in ("phase1", "phase2", "phase3")}
        self.sessions: dict[str, dict] = {}
        self.runs = RunBoard()
        self._threads = []

    def start_loops(self) -> None:
        if not self.settings.phase1_enabled:
            return
        thread = threading.Thread(
            target=self._loop,
            args=("phase1_interval_sec", self._auto_phase1),
            name="phase1",
            daemon=True,
        )
        thread.start()
        self._threads.append(thread)

    def start_clock(self) -> None:
        thread = threading.Thread(target=self._clock, name="clock", daemon=True)
        thread.start()
        self._threads.append(thread)

    def _loop(self, interval_attr: str, action) -> None:
        interval = max(1, getattr(self.settings, interval_attr))
        while not self.stop.wait(interval):
            try:
                action()
            except Exception:
                log.exception("scheduled run failed")

    def _auto_phase1(self) -> None:
        self.run_phase1()

    def current_schedule(self) -> dict:
        stored = self.store.schedule()
        schedule = normalize_schedule(stored or default_schedule())
        if not stored:
            self.store.save_schedule(schedule)
        return schedule

    def update_schedule(self, payload: dict) -> dict:
        merged = normalize_schedule({**self.current_schedule(), **(payload or {})})
        if "legacy" in (payload or {}):
            merged["legacy"] = normalize_schedule({"legacy": payload["legacy"]})["legacy"]
            merged["legacy"]["lastWindow"] = self.current_schedule()["legacy"].get("lastWindow", "")
            merged["legacy"]["automatic"] = self.current_schedule()["legacy"].get("automatic", False)
            merged["legacy"]["message"] = (
                f"On. Each day at {merged['legacy']['start']} for {merged['legacy']['hours']} hour(s)."
                if merged["legacy"]["enabled"]
                else "Legacy daily schedule is off."
            )
        saved = self.store.save_schedule(merged)
        return self.schedule_view(saved)

    def schedule_view(self, schedule: dict | None = None) -> dict:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        schedule = schedule or self.current_schedule()
        now = datetime.now(ZoneInfo(schedule["timezone"]))
        window = None
        if schedule["legacy"]["enabled"]:
            window = active_window(now, schedule["legacy"]["start"], schedule["legacy"]["hours"])
        return {
            "schedule": schedule,
            "now": now.isoformat(),
            "legacyWindowOpen": window is not None,
            "legacyWindow": [window[0].isoformat(), window[1].isoformat()] if window else None,
        }

    def _clock(self) -> None:
        while not self.stop.wait(20):
            try:
                self._tick()
            except Exception:
                log.exception("schedule tick failed")

    def _nightly(self, now) -> None:
        """Read-only pass. It records mismatches and does not write to the blockchain."""
        import os

        raw = os.environ.get("NIGHTLY_VERIFY_HOUR", "").strip()
        if not raw:
            return
        try:
            hour = int(raw)
        except ValueError:
            return
        if now.hour != hour:
            return
        stamp = now.date().isoformat()
        if self.store.checks().get("_nightly", {}).get("checked_at", "").startswith(stamp):
            return
        self.store.save_check("_nightly", {"applicationId": "_nightly", "status": "RUNNING", "checked_at": stamp})
        threading.Thread(target=self._nightly_run, args=(stamp,), name="nightly-verify", daemon=True).start()

    def _nightly_run(self, stamp: str) -> None:
        from schedulermp.verify import verify_application

        try:
            rows = self.tdr.application_list()
        except Exception:
            log.exception("nightly verify could not read the TDR application list")
            return
        mismatches = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            application_id = str(row.get("application_id") or row.get("applicationid") or "")
            if not application_id:
                continue
            started = time.perf_counter()
            result = verify_application(self.sync, application_id)
            compared = result.pop("compared", None)
            timings = result.pop("_timings", None)
            self.store.save_check(application_id, result)
            queued = dict(result)
            if compared is not None:
                queued["compared"] = compared
            self.record_mismatch(queued)
            self._write_verify_timing(application_id, result, int((time.perf_counter() - started) * 1000), timings)
            if result.get("status") == "MISMATCH":
                mismatches += 1
        self.store.save_check("_nightly", {"applicationId": "_nightly", "status": "DONE", "checked_at": stamp, "mismatches": mismatches})
        log.info("nightly verify finished, %s mismatch(es)", mismatches)

    def _tick(self) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        schedule = self.current_schedule()
        now = datetime.now(ZoneInfo(schedule["timezone"]))
        self._nightly(now)
        legacy = schedule["legacy"]
        if legacy["enabled"]:
            window = active_window(now, legacy["start"], legacy["hours"])
            if window:
                key = window[0].date().isoformat()
                if legacy.get("lastWindow") != key and self.store.claim_field("legacy", "lastWindow", key):
                    log.info("legacy window %s claimed for %s hour(s) from %s", key, legacy["hours"], legacy["start"])
                    threading.Thread(
                        target=self._scheduled_legacy,
                        args=(key,),
                        name="legacy-window",
                        daemon=True,
                    ).start()
            else:
                self._stop_scheduled(2, "legacy")

    def _release_claim(self, group: str, field: str, value: str) -> None:
        self.store.release_field(group, field, value)

    def _scheduled_legacy(self, window_key: str) -> None:
        self._mark_automatic(True)
        try:
            result = self.run_phase2()
        except RunBusy:
            log.info("legacy window %s left unclaimed because phase 2 is already running", window_key)
            self._release_claim("legacy", "lastWindow", window_key)
            return
        except Exception as exc:
            log.exception("legacy window %s failed", window_key)
            self._note("legacy", f"Legacy window failed: {exc}")
            return
        finally:
            self._mark_automatic(False)
        self._after_legacy(result, one_shot=False)

    def _mark_automatic(self, value: bool) -> None:
        schedule = self.current_schedule()
        schedule["legacy"]["automatic"] = value
        self.store.save_schedule(schedule)

    def _stop_scheduled(self, phase: int, group: str) -> None:
        control = self.runs.control(phase)
        if control is None:
            return
        status = control.snapshot().get("status")
        if status not in {"RUNNING", "EXTRACTING", "PAUSED"}:
            return
        if not self.current_schedule()["legacy"].get("automatic"):
            return
        control.request_stop()
        self._note(group, "The daily window ended. Work stops after the current step and continues next day.")

    def _after_legacy(self, result: dict, one_shot: bool) -> None:
        items = (result.get("run") or {}).get("items") or []
        if one_shot:
            self._disable_legacy(
                f"One-shot legacy run finished {result.get('count', 0)} application(s). Daily legacy schedule is off."
            )
            return
        schedule = self.current_schedule()
        if schedule["legacy"].get("stopWhenComplete") and legacy_finished(items):
            self._disable_legacy("Every legacy application is on the blockchain. Daily legacy schedule is off.")
            return
        open_count = legacy_open_count(items)
        if items:
            self._note("legacy", f"{open_count} application(s) still open. The next daily window continues them.")

    def _disable_legacy(self, message: str) -> None:
        schedule = self.current_schedule()
        schedule["legacy"]["enabled"] = False
        schedule["legacy"]["message"] = message
        self.store.save_schedule(schedule)

    def _note(self, group: str, message: str) -> None:
        schedule = self.current_schedule()
        schedule[group]["message"] = message
        self.store.save_schedule(schedule)

    def _launch(self, phase: int, worker) -> dict:
        lock = self.locks[f"phase{phase}"]
        if not lock.acquire(blocking=False):
            raise RunBusy(f"Phase {phase} is already running")
        control = self.runs.attach(phase)

        def wrapped() -> None:
            try:
                worker(control)
            except Exception as exc:
                log.exception("phase %s failed", phase)
                control.fail(str(exc))
            finally:
                lock.release()

        threading.Thread(target=wrapped, name=f"phase{phase}", daemon=True).start()
        log.info("phase %s started in the background", phase)
        return {
            "status": "STARTED",
            "message": f"Phase {phase} started. Progress stays on the Run screen and in the scheduler log.",
            "run": control.snapshot(),
        }

    def _finish_phase1(self, control, certificate_no: str, limit: int) -> dict:
        result = run_phase1(
            self.tdr,
            self.chain,
            self.store,
            certificate_no=certificate_no,
            limit=limit,
            concurrency=self.settings.phase1_concurrency,
            control=control,
        )
        summary = result["summary"]
        if result.get("stopped"):
            message = (
                f"Phase 1 stopped. {summary['MATCH']} match, {summary['MISMATCH']} mismatch, "
                f"{summary['NOT_FOUND']} not found, {summary['API_FAILURE']} API failure."
            )
        else:
            message = (
                f"Phase 1 finished. {summary['MATCH']} match, {summary['MISMATCH']} mismatch, "
                f"{summary['NOT_FOUND']} not found, {summary['API_FAILURE']} API failure."
            )
        control.complete(message)
        log.info(message)
        self._phase1_callbacks(result)
        result["run"] = control.snapshot()
        return result

    def _phase1_callbacks(self, result: dict) -> None:
        from schedulermp.phase1 import phase1_callback_rows, phase1_case_results

        results = result.get("results") or []
        for verification in phase1_case_results(results):
            self.record_observed(verification)
        self._send_callbacks(phase1_callback_rows(results))

    def verify(self, application_id: str) -> dict:
        from schedulermp.verify import verify_application

        started = time.perf_counter()
        result = verify_application(self.sync, application_id)
        compared = result.pop("compared", None)
        timings = result.pop("_timings", None)
        if result.get("applicationId"):
            self.store.save_check(result["applicationId"], result)
            queued = dict(result)
            if compared is not None:
                queued["compared"] = compared
            case = self.record_mismatch(queued)
            result = self._verify_queue_view(result, case)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        application = result.get("applicationId") or application_id
        self._write_verify_timing(application, result, elapsed_ms, timings)
        log.info(
            "verify response %s status=%s elapsed=%s tdr=%s chain=%s compare=%s",
            application,
            result.get("status") or "",
            _both_ms(elapsed_ms),
            _both_ms((timings or {}).get("tdr_ms", 0)),
            _both_ms((timings or {}).get("chain_ms", 0)),
            _both_ms((timings or {}).get("compare_ms", 0)),
        )
        return result

    def _write_verify_timing(self, application_id: str, result: dict, elapsed_ms: int, timings: dict | None) -> None:
        from datetime import datetime
        from schedulermp.dailylog import append_verify_timing

        append_verify_timing(
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            application_id,
            result.get("status") or "",
            elapsed_ms,
            timings,
        )

    def _verify_queue_view(self, result: dict, case: dict | None) -> dict:
        """The verify response lists the same outstanding stored mismatches as the active queue."""
        from schedulermp.approval import reported_mismatches

        if not case or case.get("status") not in {"PENDING", "READY", "REJECTED"}:
            return result
        rows = reported_mismatches(case.get("mismatches") or [])
        if not rows:
            return result
        shown = dict(result)
        shown["success"] = True
        shown["verified"] = False
        shown["status"] = "MISMATCH"
        shown["message"] = "Blockchain data mismatch detected."
        shown["mismatches"] = rows
        return shown

    def record_observed(self, result: dict) -> dict | None:
        """Phase 1 sees one certificate. Fold a changed TDR value into the active version."""
        from schedulermp.approval import merge_detected

        application_id = result.get("applicationId") or ""
        existing = self.store.cases().get(application_id) if application_id else None
        if existing and existing.get("signature"):
            merged = merge_detected(existing, result.get("mismatches") or [])
            if not merged:
                return existing
            result = {**result, "status": "MISMATCH", "mismatches": merged}
        return self.record_mismatch(result, notify=False)

    def record_mismatch(self, result: dict, notify: bool = True) -> dict | None:
        from schedulermp.approval import open_case
        from schedulermp.store import utc_now

        application_id = result.get("applicationId") or ""
        if not application_id:
            return None
        existing = self.store.cases().get(application_id)
        compared = result.pop("compared", None)
        if existing and result.get("status") == "MISMATCH":
            from schedulermp.approval import cumulative_mismatches

            merged = cumulative_mismatches(existing, result.get("mismatches") or [], compared)
            if merged:
                result = {**result, "mismatches": merged}
            elif compared is not None:
                result = {**result, "status": "MATCH", "mismatches": []}
        case, rows = open_case(existing, result, utc_now())
        if case is None or case is existing:
            return case
        self.store.save_case(application_id, case)
        if notify:
            threading.Thread(target=self._send_callbacks, args=(rows,), name="mismatch-callback", daemon=True).start()
        return case

    def _send_callbacks(self, rows: list) -> None:
        from schedulermp.approval import deliver

        if not rows:
            return
        pending = deliver(self.settings, rows)
        if pending:
            self.store.save_callbacks(self.store.callbacks() + pending)

    def retry_callbacks(self) -> dict:
        from schedulermp.approval import deliver

        waiting = self.store.callbacks()
        still = deliver(self.settings, waiting)
        self.store.save_callbacks(still)
        return {"status": "SUCCESS", "pending": len(still), "retried": len(waiting)}

    def document_dir(self) -> str:
        folder = os.path.join(os.path.dirname(self.store.path), "documents")
        os.makedirs(folder, exist_ok=True)
        return folder

    def login_directory(self) -> dict:
        from schedulermp.approval import directory_or_default, ensure_profiles, repair_admin_cases

        current = self.store.accounts()
        directory = ensure_profiles(directory_or_default(current, self.settings.admin_username, self.settings.admin_password))
        saved_admins = (current or {}).get("admins") or []
        missing_id = any(isinstance(row, dict) and not str(row.get("id") or "").strip() for row in saved_admins)
        if not current or len(saved_admins) != 5 or missing_id:
            self.store.save_accounts(directory)
        cases = self.store.cases()
        repaired = repair_admin_cases(cases, directory)
        for application_id, case in repaired.items():
            if case != cases.get(application_id):
                self.store.save_case(application_id, case)
        return directory

    def update_admin_profile(self, actor: str, username: str, fields: dict, document: dict | None = None) -> dict:
        from schedulermp.approval import public_accounts, save_upload, update_profile
        from schedulermp.store import utc_now

        directory, changes = update_profile(self.login_directory(), username, fields or {})
        at = utc_now()
        if document and (document.get("data") or document.get("fileName")):
            meta = save_upload(
                self.document_dir(),
                f"profiles/{username}",
                str(document.get("fileName") or ""),
                str(document.get("contentType") or ""),
                str(document.get("data") or ""),
                actor,
                at,
            )
            from schedulermp.approval import find_admin

            match = find_admin(directory, username)
            if match is None:
                raise ValueError(f"No admin account named {username.strip()}")
            previous = (match.get("document") or {}).get("fileName") or ""
            match["document"] = meta
            changes["document"] = {"from": previous, "to": meta["fileName"]}
        if changes:
            self.store.save_accounts(directory)
            only_document = set(changes) == {"document"}
            self.store.append_audit(
                {
                    "at": at,
                    "actor": actor,
                    "action": "PROFILE_DOCUMENT" if only_document else "PROFILE_UPDATE",
                    "target": username.strip(),
                    "changes": changes,
                }
            )
        return public_accounts(directory)

    def decide_case(self, application_id: str, actor: dict, decision: str, reason: str, document: dict | None = None) -> dict:
        from schedulermp.approval import callback_rows, decide, save_upload
        from schedulermp.store import utc_now

        directory = self.login_directory()
        case = self.store.cases().get(application_id)
        if not case:
            raise ValueError("No mismatch is open for that application")
        at = utc_now()
        updated = decide(
            case,
            actor["username"],
            actor["role"],
            decision,
            reason,
            at,
            [row["username"] for row in directory["admins"]],
        )
        if document and (document.get("data") or document.get("fileName")):
            meta = save_upload(
                self.document_dir(),
                "approvals/" + re.sub(r"[^A-Za-z0-9._-]+", "_", application_id),
                str(document.get("fileName") or ""),
                str(document.get("contentType") or ""),
                str(document.get("data") or ""),
                actor["username"],
                at,
            )
            updated["votes"][actor["username"]]["document"] = meta
            self.store.append_audit(
                {
                    "at": at,
                    "actor": actor["username"],
                    "action": "APPROVAL_DOCUMENT",
                    "target": application_id,
                    "changes": {"fileName": meta["fileName"], "admin": actor["username"]},
                }
            )
        self.store.save_case(application_id, updated)
        if updated.get("status") == "READY":
            threading.Thread(
                target=self._commit_case,
                args=(application_id,),
                name=f"commit-{application_id}",
                daemon=True,
            ).start()
        return updated

    def review_case(self, application_id: str, actor: dict, action: str, reason: str) -> dict:
        from schedulermp.approval import review
        from schedulermp.store import utc_now

        case = self.store.cases().get(application_id)
        if not case:
            raise ValueError("No mismatch is open for that application")
        updated = review(case, actor["username"], actor["role"], action, reason, utc_now())
        self.store.save_case(application_id, updated)
        return updated

    def _commit_case(self, application_id: str) -> None:
        from schedulermp.approval import callback_rows
        from schedulermp.store import utc_now

        case = self.store.cases().get(application_id)
        if not case or case.get("status") != "READY":
            return
        try:
            from schedulermp.verify import verify_application

            latest = verify_application(self.sync, application_id)
            latest.pop("compared", None)
            latest.pop("_timings", None)
        except Exception as exc:
            log.exception("approved correction %s could not re-read TDR", application_id)
            case["status"] = "COMMIT_FAILED"
            case["commitError"] = f"Could not read the latest TDR data before commit: {exc}"
            case["updatedAt"] = utc_now()
            self.store.save_case(application_id, case)
            return
        from schedulermp.approval import revalidate_before_commit

        updated, action, callbacks = revalidate_before_commit(case, latest, utc_now())
        if action == "blocked":
            case["status"] = "COMMIT_FAILED"
            case["commitError"] = "Could not read the latest TDR data before commit."
            case["updatedAt"] = utc_now()
            self.store.save_case(application_id, case)
            return
        if action == "superseded":
            self.store.save_case(application_id, updated)
            self._send_callbacks(callbacks)
            log.info(
                "approved correction %s stopped: version %s replaced the approved snapshot",
                application_id,
                updated.get("version"),
            )
            return
        case = {**case, "status": "COMMITTING", "updatedAt": utc_now()}
        self.store.save_case(application_id, case)
        job = None
        try:
            for attempt in range(1, 4):
                job = self.sync.run_application("live", application_id, force=True, correction=True)
                if job.get("status") == "SUCCESS" or not _retryable_job(job) or attempt == 3:
                    break
                log.warning(
                    "approved correction %s attempt %s did not finish (%s), retrying",
                    application_id,
                    attempt,
                    job.get("last_error"),
                )
                time.sleep(5 * attempt)
        except Exception as exc:
            log.exception("approved correction failed for %s", application_id)
            case["status"] = "COMMIT_FAILED"
            case["commitError"] = str(exc)
            case["updatedAt"] = utc_now()
            self.store.save_case(application_id, case)
            return
        if job.get("status") != "SUCCESS":
            case["status"] = "COMMIT_FAILED"
            case["commitError"] = _commit_error(job)
            case["updatedAt"] = utc_now()
            self.store.save_case(application_id, case)
            return
        remaining = job.get("remaining_mismatches") or []
        case["status"] = "COMMITTED"
        case["commitError"] = ""
        case["remainingMismatches"] = remaining
        case["message"] = (
            f"Updated on the blockchain. {len(remaining)} field(s) still differ after the write."
            if remaining
            else "Updated on the blockchain."
        )
        case["updatedAt"] = utc_now()
        case["history"] = list(case.get("history") or []) + [
            {"at": case["updatedAt"], "action": "COMMITTED", "by": "scheduler", "cycle": case.get("cycle")}
        ]
        self.store.save_case(application_id, case)
        if remaining:
            self._send_callbacks(callback_rows(application_id, remaining, False))
        else:
            self._send_callbacks(callback_rows(application_id, case.get("mismatches") or [], True))

    def run_phase1(self, certificate_no: str = "", limit: int = 0, background: bool = False) -> dict:
        if background:
            return self._launch(1, lambda control: self._finish_phase1(control, certificate_no, limit))
        with self.locks["phase1"]:
            control = self.runs.attach(1)
            try:
                return self._finish_phase1(control, certificate_no, limit)
            except Exception as exc:
                control.fail(str(exc))
                raise

    def run_phase2(self, application_id: str = "", limit: int = 0, force: bool = False, one_shot: bool = False, background: bool = False) -> dict:
        if background:
            return self._launch(
                2,
                lambda control: self._finish_phase2(control, application_id, limit, force, one_shot),
            )
        if not self.locks["phase2"].acquire(blocking=False):
            raise RunBusy("Phase 2 is already running")
        control = self.runs.attach(2)
        try:
            return self._finish_phase2(control, application_id, limit, force, one_shot)
        except Exception as exc:
            control.fail(str(exc))
            raise
        finally:
            self.locks["phase2"].release()

    def _finish_phase2(self, control, application_id: str, limit: int, force: bool, one_shot: bool) -> dict:
        results = self.sync.run_legacy_batch(application_id, limit, force, control=control)
        stopped = control._stop.is_set()
        control.complete("Phase 2 stopped" if stopped else "Phase 2 finished")
        counts = control.snapshot()["counts"]
        message = (
            f"{'Phase 2 stopped' if stopped else 'Phase 2 finished'}. "
            f"{counts.get('SUCCESS', 0)} succeeded, {counts.get('FAILED', 0)} failed, "
            f"{counts.get('SKIPPED', 0)} skipped, {counts.get('NOT_STARTED', 0)} not started."
        )
        with control._lock:
            control.state["message"] = message
            control._log(message)
        log.info(message)
        result = {"count": len(results), "jobs": results, "run": control.snapshot()}
        self._after_legacy(result, one_shot=one_shot)
        return result

    def run_phase3(
        self,
        application_id: str = "",
        owner_ids: list[str] | None = None,
        certificate_nos: list[str] | None = None,
        force: bool = False,
        limit: int = 0,
        background: bool = False,
    ) -> dict:
        if background:
            return self._launch(
                3,
                lambda control: self._finish_phase3(control, application_id, owner_ids, certificate_nos, force, limit),
            )
        if not self.locks["phase3"].acquire(blocking=False):
            raise RunBusy("Phase 3 is already running")
        control = self.runs.attach(3)
        try:
            return self._finish_phase3(control, application_id, owner_ids, certificate_nos, force, limit)
        except Exception as exc:
            control.fail(str(exc))
            raise
        finally:
            self.locks["phase3"].release()

    def _finish_phase3(self, control, application_id, owner_ids, certificate_nos, force, limit) -> dict:
        if application_id:
            control.note(f"Using application {application_id}")
            control.extracted([application_id])
            if control.should_continue():
                control.begin(application_id, 1)
                job = self.sync.run_application(
                    "live",
                    application_id,
                    owner_ids or [],
                    certificate_nos or [],
                    force=force,
                    control=control,
                )
                results = [job]
            else:
                results = []
        else:
            results = self.sync.run_live_batch(limit, control=control)
        stopped = control._stop.is_set()
        control.complete("Phase 3 stopped" if stopped else "Phase 3 finished")
        counts = control.snapshot()["counts"]
        message = (
            f"{'Phase 3 stopped' if stopped else 'Phase 3 finished'}. "
            f"{counts.get('SUCCESS', 0)} succeeded, {counts.get('FAILED', 0)} failed, "
            f"{counts.get('SKIPPED', 0)} skipped, {counts.get('NOT_STARTED', 0)} not started."
        )
        with control._lock:
            control.state["message"] = message
            control._log(message)
        log.info(message)
        return {"count": len(results), "jobs": results, "run": control.snapshot()}

    def run_command(self, phase: int, action: str) -> dict:
        control = self.runs.control(phase)
        if control is None:
            raise RunBusy(f"Phase {phase} has no run to {action}")
        changed = getattr(control, action)()
        log.info("phase %s %s accepted=%s", phase, action, changed)
        snapshot = control.snapshot()
        if not changed:
            snapshot["accepted"] = False
        return snapshot

    def status(self) -> dict:
        snap = self.store.snapshot()
        verifications = list(snap["verifications"].values())
        counts = {}
        for row in verifications:
            counts[row.get("status", "UNKNOWN")] = counts.get(row.get("status", "UNKNOWN"), 0) + 1
        jobs = {}
        for row in snap["jobs"].values():
            jobs[row.get("status", "UNKNOWN")] = jobs.get(row.get("status", "UNKNOWN"), 0) + 1
        return {
            "phase1_enabled": self.settings.phase1_enabled,
            "phase2_enabled": self.current_schedule()["legacy"]["enabled"],
            "phase3_enabled": self.settings.phase3_enabled,
            "schedule": self.schedule_view(),
            "dry_run": self.settings.dry_run,
            "verifications": counts,
            "jobs": jobs,
        }


def make_handler(app: SchedulerApp):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            path = urlparse(self.path).path
            status = args[1] if len(args) > 1 else ""
            if path in STATIC_FILES or path in {"/runs", "/health", "/status"}:
                log.debug("%s %s %s", self.command, path, status)
                return
            log.info("%s %s %s", self.command, path, status)

        def _session(self) -> dict:
            header = self.headers.get("Authorization", "")
            token = header[7:].strip() if header.lower().startswith("bearer ") else ""
            token = token or self.headers.get("X-Scheduler-Token", "")
            account = app.sessions.get(token)
            if isinstance(account, dict):
                return account
            if app.settings.scheduler_api_key and self.headers.get("X-API-Key", "") == app.settings.scheduler_api_key:
                return {"username": "api", "role": "operator"}
            return {"username": "", "role": ""}

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            token = header[7:].strip() if header.lower().startswith("bearer ") else ""
            token = token or self.headers.get("X-Scheduler-Token", "")
            if token and token in app.sessions:
                return True
            expected = app.settings.scheduler_api_key
            if expected and self.headers.get("X-API-Key", "") == expected:
                return True
            self._json(401, {"status": "FAILED", "message": "Login required"})
            return False

        def _json(self, status: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key, X-Scheduler-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key, X-Scheduler-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _query(self) -> dict:
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            return {key: values[-1] for key, values in query.items()}

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            loaded = json.loads(raw.decode("utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("Request body must be a JSON object")
            return loaded

        def _file(self, path: str) -> bool:
            name = STATIC_FILES.get(path)
            if not name:
                return False
            file_path = FRONTEND_DIR / name
            if not file_path.is_file():
                self._json(404, {"status": "NOT_FOUND", "message": f"dashboard file {name} is missing"})
                return True
            raw = file_path.read_bytes()
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(raw)
            return True

        def _send_document(self, path: str, query: dict) -> None:
            from schedulermp.approval import read_upload

            account = self._session()
            if path == "/accounts/document":
                if account.get("role") != "superadmin":
                    raise PermissionError("Only the Super Admin can view profile documents")
                username = str(query.get("username") or "").strip()
                from schedulermp.approval import find_admin

                row = find_admin(app.login_directory(), username)
                document = (row or {}).get("document") if isinstance(row, dict) else None
            else:
                application_id = str(query.get("applicationId") or "").strip()
                username = str(query.get("username") or "").strip()
                case = app.store.cases().get(application_id) or {}
                vote = (case.get("votes") or {}).get(username) or {}
                document = vote.get("document")
                if account.get("role") != "superadmin" and account.get("username") != username:
                    raise PermissionError("Only the Super Admin can view another admin's approval document")
            if not isinstance(document, dict) or not document.get("storedName"):
                raise ValueError("No document is stored for that record")
            raw = read_upload(app.document_dir(), document["storedName"])
            self.send_response(200)
            self.send_header("Content-Type", document.get("contentType") or "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{document.get("fileName") or "document"}"')
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urlparse(self.path)
            if self._file(parsed.path):
                return
            if not self._authorized():
                return
            try:
                self._get(parsed)
            except PermissionError as exc:
                self._json(403, {"status": "FAILED", "message": str(exc)})
            except ValueError as exc:
                self._json(400, {"status": "FAILED", "message": str(exc)})
            except Exception as exc:
                self._fail(exc)

        def _get(self, parsed):
            query = self._query()
            if parsed.path == "/health":
                self._json(200, {"status": "ok"})
                return
            if parsed.path == "/status":
                self._json(200, app.status())
                return
            if parsed.path == "/verify":
                application_id = query.get("applicationId") or query.get("application_id") or ""
                self._json(200, app.verify(application_id))
                return
            if parsed.path == "/checks":
                self._json(200, {"checks": app.store.checks()})
                return
            if parsed.path == "/approvals":
                from schedulermp.approval import public_document, reported_mismatches, votes_for_current_admins

                directory = app.login_directory()
                approvals = []
                for case in app.store.cases().values():
                    row = dict(case)
                    row["mismatches"] = reported_mismatches(case.get("mismatches"))
                    votes = {}
                    for name, vote in votes_for_current_admins(case.get("votes") or {}, directory).items():
                        if not isinstance(vote, dict):
                            votes[str(name)] = {"decision": str(vote or "")}
                            continue
                        shown = dict(vote)
                        if isinstance(shown.get("document"), dict):
                            shown["document"] = public_document(shown["document"])
                        votes[name] = shown
                    row["votes"] = votes
                    approvals.append(row)
                admins = directory.get("admins") or []
                self._json(200, {
                    "approvals": approvals,
                    "approvers": [
                        row.get("username")
                        for row in admins
                        if isinstance(row, dict) and row.get("username")
                    ],
                    "callbacksPending": len(app.store.callbacks()),
                })
                return
            if parsed.path == "/approvals/audit":
                from schedulermp.approval import approval_audit

                application_id = query.get("applicationId") or query.get("application_id") or ""
                cases = app.store.cases()
                if application_id:
                    case = cases.get(application_id)
                    if not case:
                        self._json(404, {"status": "NOT_FOUND", "message": "No mismatch version is stored for that application"})
                        return
                    selected = [approval_audit(case)]
                else:
                    selected = [approval_audit(case) for case in cases.values() if isinstance(case, dict)]
                self._json(200, {"status": "SUCCESS", "count": len(selected), "applications": selected})
                return
            if parsed.path == "/accounts":
                from schedulermp.approval import admin_counts, public_accounts

                account = self._session()
                if account.get("role") != "superadmin":
                    raise PermissionError("Only the Super Admin can view accounts")
                directory = app.login_directory()
                accounts = public_accounts(directory)
                counts = {row["username"]: row for row in admin_counts(app.store.cases(), directory)}
                for row in accounts:
                    extra = counts.get(row.get("username"))
                    if extra:
                        row["accepted"] = extra["accepted"]
                        row["rejected"] = extra["rejected"]
                        row["pending"] = extra["pending"]
                self._json(200, {"accounts": accounts})
                return
            if parsed.path == "/accounts/actions":
                from schedulermp.approval import admin_actions, find_admin

                account = self._session()
                if account.get("role") != "superadmin":
                    raise PermissionError("Only the Super Admin can view admin action details")
                username = str(query.get("username") or query.get("admin") or "").strip()
                kind = str(query.get("kind") or "").strip().lower()
                directory = app.login_directory()
                rows = admin_actions(app.store.cases(), directory, username, kind)
                admin = find_admin(directory, username)
                current = str((admin or {}).get("username") or username)
                self._json(200, {"status": "SUCCESS", "username": current, "kind": kind, "count": len(rows), "actions": rows})
                return
            if parsed.path in {"/audit", "/accounts/history"}:
                from schedulermp.approval import admin_aliases, find_admin, history_entries

                account = self._session()
                if account.get("role") != "superadmin":
                    raise PermissionError("Only the Super Admin can view admin edit history")
                wanted = query.get("admin") or query.get("username") or ""
                aliases = []
                match = find_admin(app.login_directory(), wanted) if wanted else None
                if match:
                    aliases = admin_aliases(match)
                history = history_entries(app.store.audit(), wanted, aliases)
                self._json(200, {"status": "SUCCESS", "count": len(history), "history": history, "audit": history})
                return
            if parsed.path in {"/accounts/document", "/approvals/document"}:
                self._send_document(parsed.path, query)
                return
            if parsed.path == "/verifications":
                snap = app.store.snapshot()["verifications"]
                if query.get("certificate"):
                    row = snap.get(query["certificate"])
                    self._json(200 if row else 404, row or {"status": "NOT_FOUND", "message": "No stored verification for that certificate"})
                    return
                self._json(200, {"count": len(snap), "verifications": snap})
                return
            if parsed.path == "/verifications.csv":
                snap = app.store.snapshot()["verifications"]
                if str(query.get("onChain") or "").lower() in {"1", "true", "yes"}:
                    snap = {
                        key: row
                        for key, row in snap.items()
                        if row.get("on_chain") or row.get("status") == "MATCH"
                    }
                raw = verifications_csv(snap).encode("utf-8")
                name = "phase1-on-chain.csv" if query.get("onChain") else "phase1-verifications.csv"
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(raw)
                return
            if parsed.path == "/jobs":
                snap = app.store.snapshot()["jobs"]
                if query.get("applicationId"):
                    mode = query.get("mode", "live")
                    if mode not in {"live", "legacy"}:
                        raise ValueError("mode must be live or legacy")
                    row = snap.get(f"{mode}:{query['applicationId']}")
                    self._json(200 if row else 404, row or {"status": "NOT_FOUND", "message": "No stored job for that application"})
                    return
                self._json(200, {"count": len(snap), "jobs": snap})
                return
            if parsed.path == "/runs":
                self._json(200, {"runs": app.runs.snapshot()})
                return
            if parsed.path == "/schedule":
                self._json(200, app.schedule_view())
                return
            self._json(404, {"status": "NOT_FOUND", "message": "unknown path"})

        def do_POST(self):
            parsed = urlparse(self.path)
            try:
                body = self._body()
            except json.JSONDecodeError:
                self._json(400, {"status": "FAILED", "message": "Request body is not valid JSON"})
                return
            except ValueError as exc:
                self._json(400, {"status": "FAILED", "message": str(exc)})
                return
            if parsed.path == "/login":
                username = str(body.get("username") or "")
                password = str(body.get("password") or "")
                from schedulermp.approval import authenticate_directory

                account = authenticate_directory(app.login_directory(), username, password)
                if account is None:
                    log.warning("login failed for %s", username or "(blank)")
                    self._json(401, {"status": "FAILED", "message": "Invalid username or password"})
                    return
                token = secrets.token_urlsafe(32)
                app.sessions[token] = account
                log.info("login succeeded for %s as %s", username, account["role"])
                self._json(200, {"status": "SUCCESS", "username": username, "role": account["role"], "token": token})
                return
            if not self._authorized():
                return
            if parsed.path == "/logout":
                header = self.headers.get("Authorization", "")
                token = header[7:].strip() if header.lower().startswith("bearer ") else ""
                app.sessions.pop(token, None)
                self._json(200, {"status": "SUCCESS", "message": "Signed out"})
                return
            try:
                query = self._query()
                limit = _limit(body, query)
                force = _flag(body.get("force") if "force" in body else query.get("force"))
                background = _flag(body.get("background") or query.get("background"))
                if parsed.path == "/approvals/decision":
                    account = self._session()
                    updated = app.decide_case(
                        str(body.get("applicationId") or ""),
                        account,
                        str(body.get("decision") or ""),
                        str(body.get("reason") or ""),
                        body.get("document") if isinstance(body.get("document"), dict) else None,
                    )
                    self._json(200, updated)
                    return
                if parsed.path == "/approvals/review":
                    account = self._session()
                    updated = app.review_case(
                        str(body.get("applicationId") or ""),
                        account,
                        str(body.get("action") or ""),
                        str(body.get("reason") or ""),
                    )
                    self._json(200, updated)
                    return
                if parsed.path == "/approvals/retry":
                    self._json(200, app.retry_callbacks())
                    return
                if parsed.path == "/accounts":
                    from schedulermp.approval import account_changes, admin_counts, public_accounts, rekey_admin_cases, update_login
                    from schedulermp.store import utc_now

import utils.transport
import utils.session
                    account = self._session()
                    if account.get("role") != "superadmin":
                        raise PermissionError("Only the Super Admin can change a user id or password")

                    role = str(body.get("role") or "")
                    current_name = str(body.get("username") or "")
                    before = app.login_directory()
                    new_name = body.get("name") if "name" in body else None
                    changes = account_changes(
                        before,
                        role,
                        current_name,
                        str(body.get("newUsername") or ""),
                        str(body.get("password") or ""),
                        None if new_name is None else str(new_name),
                    )
                    directory = update_login(
                        before,
                        role,
                        current_name,
                        str(body.get("newUsername") or ""),
                        str(body.get("password") or ""),
                        None if new_name is None else str(new_name),
                    )
                    app.store.save_accounts(directory)
                    renamed = str(body.get("newUsername") or body.get("username") or "").strip()
                    if role.strip().lower() == "admin" and renamed and renamed != current_name.strip():
                        moved = rekey_admin_cases(app.store.cases(), current_name.strip(), renamed)
                        for application_id, case in moved.items():
                            app.store.save_case(application_id, case)
                        for session in app.sessions.values():
                            if session.get("username") == current_name.strip() and session.get("role") == "admin":
                                session["username"] = renamed
                    if changes:
                        app.store.append_audit(
                            {
                                "at": utc_now(),
                                "actor": account.get("username") or "",
                                "action": "ACCOUNT_UPDATE",
                                "target": current_name.strip(),
                                "admin": renamed if role.strip().lower() == "admin" else "",
                                "changes": changes,
                            }
                        )
                    if account.get("username") == str(body.get("username") or "").strip() and renamed:
                        account["username"] = renamed
                    log.info("account updated %s %s", body.get("role"), renamed)
                    accounts = public_accounts(directory)
                    counts = {row["username"]: row for row in admin_counts(app.store.cases(), directory)}
                    for row in accounts:
                        extra = counts.get(row.get("username"))
                        if extra:
                            row["accepted"] = extra["accepted"]
                            row["rejected"] = extra["rejected"]
                            row["pending"] = extra["pending"]
                    self._json(200, {"status": "SUCCESS", "accounts": accounts})
                    return
                if parsed.path == "/accounts/profile":
                    account = self._session()
                    if account.get("role") != "superadmin":
                        raise PermissionError("Only the Super Admin can edit admin profiles")
                    accounts = app.update_admin_profile(
                        account["username"],
                        str(body.get("username") or ""),
                        body.get("profile") if isinstance(body.get("profile"), dict) else {},
                        body.get("document") if isinstance(body.get("document"), dict) else None,
                    )
                    self._json(200, {"status": "SUCCESS", "accounts": accounts})
                    return
                if parsed.path == "/verify":
                    application_id = str(body.get("applicationId") or body.get("application_id") or "")
                    self._json(200, app.verify(application_id))
                    return
                if parsed.path == "/run/phase1":
                    result = app.run_phase1(
                        _text(body.get("certificate") or query.get("certificate")),
                        limit,
                        background=background,
                    )
                    self._json(200, result)
                    return
                if parsed.path == "/run/phase2":
                    result = app.run_phase2(
                        _text(body.get("applicationId") or query.get("applicationId")),
                        limit,
                        force,
                        one_shot=_flag(body.get("oneShot") or query.get("oneShot")),
                        background=background,
                    )
                    self._json(200, result)
                    return
                if parsed.path == "/schedule":
                    self._json(200, app.update_schedule(body))
                    return
                if parsed.path == "/run/phase3":
                    result = app.run_phase3(
                        _text(body.get("applicationId") or query.get("applicationId")),
                        _id_list(body.get("ownerIds"), "ownerIds"),
                        _id_list(body.get("certificateNos"), "certificateNos"),
                        force,
                        limit,
                        background=background,
                    )
                    self._json(200, result)
                    return
                action = _run_action(parsed.path)
                if action:
                    phase, name = action
                    self._json(200, app.run_command(phase, name))
                    return
            except PermissionError as exc:
                self._json(403, {"status": "FAILED", "message": str(exc)})
                return
            except RunBusy as exc:
                log.info("%s busy: %s", parsed.path, exc)
                self._json(409, {"status": "FAILED", "message": str(exc)})
                return
            except ValueError as exc:
                self._json(400, {"status": "FAILED", "message": str(exc)})
                return
            except ApiError as exc:
                log.warning("upstream call failed: %s", exc.message)
                self._json(502, {"status": "FAILED", "message": exc.message, "retryable": exc.retryable})
                return
            except Exception as exc:
                self._fail(exc)
                return
            self._json(404, {"status": "NOT_FOUND", "message": "unknown path"})

        def _fail(self, exc: Exception) -> None:
            log.exception("request failed")
            try:
                self._json(500, {"status": "FAILED", "message": str(exc) or "The scheduler could not complete the request"})
            except Exception:
                log.exception("could not write the error response")

    return Handler


def _text(value) -> str:
    return str(value or "").strip()


def _flag(value) -> bool:
    return value is True or str(value or "").lower() in {"1", "true", "yes"}


def _limit(body: dict, query: dict) -> int:
    raw = body.get("limit")
    if raw in (None, ""):
        raw = query.get("limit") or 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError("limit must be a whole number") from None
    if value < 0:
        raise ValueError("limit must be 0 or greater")
    return value


def _id_list(value, name: str) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    raise ValueError(f"{name} must be a list or a comma-separated string")


def _run_action(path: str) -> tuple[int, str] | None:
    parts = path.strip("/").split("/")
    if len(parts) != 3 or parts[0] != "runs":
        return None
    phase = {"phase1": 1, "phase2": 2, "phase3": 3}.get(parts[1])
    action = {"pause": "pause", "resume": "resume", "stop": "request_stop"}.get(parts[2])
    if phase and action:
        return phase, action
    return None


def serve(app: SchedulerApp) -> None:
    try:
        server = ThreadingHTTPServer((app.settings.http_host, app.settings.http_port), make_handler(app))
    except OSError as exc:
        if getattr(exc, "errno", None) == 98:
            log.error(
                "port %s is already in use. Stop the scheduler that is already listening, then start one process.",
                app.settings.http_port,
            )
            raise SystemExit(1) from exc
        raise
    app.start_loops()
    app.start_clock()
    log.info(
        "scheduler listening on %s:%s dry_run=%s phase1=%s",
        app.settings.http_host,
        app.settings.http_port,
        app.settings.dry_run,
        app.settings.phase1_enabled,
    )
    try:
        server.serve_forever()
    finally:
        app.stop.set()
        server.server_close()


def _both_ms(ms: int) -> str:
    value = int(ms or 0)
    return f"{value} ms ({value / 1000:.3f} s)"
