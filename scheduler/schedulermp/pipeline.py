"""Phase 2 and phase 3 share one write sequence.

Generating area → verify → owners → verify → DRC upload → verify → transfer.
A mismatch blocks the next stage. An approved correction still writes every stage
and reports the values that differ after the write. An API failure is not a mismatch.
"""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar

from schedulermp.bundle import Bundle
from schedulermp.timing import submit_copied
from schedulermp.chain import tx_id
from schedulermp.compare import (
    align_transferee,
    chain_application_parts,
    chain_owner_parts,
    current_drc_rows,
    describe_diffs,
    drc_flg,
    drc_parts,
    diff_maps,
    is_blank,
    generating_parts,
    owner_parts,
    unwrap_chain_drc,
)
from schedulermp.http_client import ApiError, is_missing
from schedulermp.mapping import (
    _text,
    chain_action,
    drc_body,
    generating_body,
    lists_from_payload,
    owner_body,
    transfer_body,
    valid_flg,
)
from schedulermp.runs import StopRequested
from schedulermp.store import utc_now

log = logging.getLogger("schedulermp.sync")

STAGES = ("GENERATING_AREA", "OWNER_DETAIL", "DRC_UPLOAD", "TRANSFER")
_RUN = ContextVar("run_control", default=None)
_CORRECTION = ContextVar("approval_correction", default=False)


def job_key(mode: str, application_id: str) -> str:
    return f"{mode}:{application_id}"


def _blank_job(mode: str, application_id: str) -> dict:
    return {
        "application_id": application_id,
        "mode": mode,
        "status": "PENDING",
        "current_stage": "",
        "last_successful_stage": "",
        "retry_count": 0,
        "last_error": "",
        "last_attempt_at": "",
        "stages": {},
    }


class SyncService:
    def __init__(self, settings, tdr, chain, store):
        self.settings = settings
        self.tdr = tdr
        self.chain = chain
        self.store = store
        self._index = None
        self._index_lock = threading.Lock()

    def certificate_index(self) -> dict[str, dict]:
        if self._index is not None:
            return self._index
        with self._index_lock:
            if self._index is not None:
                return self._index
            log.info("loading certificate number list")
            numbers = self.tdr.certificate_numbers()
            index: dict[str, dict] = {}
            log.info("building certificate index for %s certificate(s)", len(numbers))

            def fetch(number: str):
                return number, self.tdr.drc_by_certificate(number)

            workers = max(1, self.settings.phase1_concurrency)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [submit_copied(pool, fetch, number) for number in numbers]
                for future in as_completed(futures):
                    try:
                        number, payload = future.result()
                    except ApiError as exc:
                        log.warning("certificate index skip: %s", exc.message)
                        continue
                    index[number] = payload
            self._index = index
            log.info("certificate index ready: %s of %s", len(index), len(numbers))
            return index

    def load_bundle(self, application_id: str, owner_ids: list[str], certificate_nos: list[str], scan_certs: bool) -> Bundle:
        bundle = Bundle(application_id)
        # These two TDR reads do not depend on each other. Waiting for them one after the other doubles the verify time.
        with ThreadPoolExecutor(max_workers=2) as pool:
            generating = submit_copied(pool, self._fetch, "generating", application_id, lambda: self.tdr.generating_by_application(application_id))
            application = submit_copied(pool, self._fetch, "application", application_id, lambda: self.tdr.application_detail(application_id))
            for payload in (generating.result(), application.result()):
                if payload is not None:
                    bundle.absorb(payload)
        self._absorb_many(
            bundle,
            [(f"owner {owner_id}", lambda owner_id=owner_id: self.tdr.owner_by_id(owner_id)) for owner_id in owner_ids if owner_id],
        )
        known_certs = list(certificate_nos) or ([] if bundle.drcs else _certificate_numbers(bundle))
        jobs = []
        for certificate_no in known_certs:
            if not certificate_no:
                continue
            jobs.append((f"certificate {certificate_no}", lambda certificate_no=certificate_no: self.tdr.drc_by_certificate(certificate_no)))
            jobs.append((f"owner certificate {certificate_no}", lambda certificate_no=certificate_no: self.tdr.owner_by_certificate(certificate_no)))
        self._absorb_many(bundle, jobs)
        if scan_certs and not bundle.drcs:
            self.scan_certificates(bundle)
        bundle.application_id = bundle.resolved_application_id() or application_id
        return bundle

    def scan_certificates(self, bundle: Bundle) -> Bundle:
        """Find DRC rows by certificate number. Reuse the bundle already loaded for this application."""
        if bundle.drcs:
            return bundle
        application_id = bundle.application_id
        log.info("application %s has no DRC rows, scanning the certificate index", application_id)
        for payload in self.certificate_index().values():
            if application_id in _application_ids(payload):
                bundle.absorb(payload)
        bundle.application_id = bundle.resolved_application_id() or application_id
        return bundle

    def fill_certificates(self, bundle: Bundle, certificate_nos: list[str]) -> Bundle:
        jobs = []
        need_owners = not bundle.owners
        for certificate_no in certificate_nos:
            if not certificate_no:
                continue
            jobs.append((f"certificate {certificate_no}", lambda certificate_no=certificate_no: self.tdr.drc_by_certificate(certificate_no)))
            if need_owners:
                jobs.append((f"owner certificate {certificate_no}", lambda certificate_no=certificate_no: self.tdr.owner_by_certificate(certificate_no)))
        self._absorb_many(bundle, jobs)
        return bundle

    def _absorb_many(self, bundle: Bundle, jobs: list) -> None:
        if not jobs:
            return
        workers = max(1, min(8, len(jobs)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [submit_copied(pool, self._fetch, label, bundle.application_id, fetch) for label, fetch in jobs]
            for future in futures:
                payload = future.result()
                if payload is not None:
                    bundle.absorb(payload)

    def _fetch(self, label: str, application_id: str, fetch):
        log.info("loading %s for %s", label, application_id)
        try:
            return fetch()
        except ApiError as exc:
            log.info("TDR %s unavailable for %s: %s", label, application_id, exc.message)
            return None

    def _safe_absorb(self, bundle: Bundle, label: str, fetch) -> None:
        log.info("loading %s for %s", label, bundle.application_id)
        try:
            bundle.absorb(fetch())
        except ApiError as exc:
            log.info("TDR %s unavailable for %s: %s", label, bundle.application_id, exc.message)

    def run_application(
        self,
        mode: str,
        application_id: str,
        owner_ids: list[str] | None = None,
        certificate_nos: list[str] | None = None,
        force: bool = False,
        scan_certs: bool | None = None,
        control=None,
        correction: bool = False,
    ) -> dict:
        owner_ids = owner_ids or []
        certificate_nos = certificate_nos or []
        if scan_certs is None:
            scan_certs = self.settings.phase2_scan_certs if mode == "legacy" else self.settings.phase3_scan_certs
        token = _RUN.set(control)
        flag = _CORRECTION.set(correction)
        try:
            return self._run_application(mode, application_id, owner_ids, certificate_nos, force, scan_certs, control)
        finally:
            _CORRECTION.reset(flag)
            _RUN.reset(token)

    def _run_application(
        self,
        mode: str,
        application_id: str,
        owner_ids: list[str],
        certificate_nos: list[str],
        force: bool,
        scan_certs: bool,
        control,
    ) -> dict:
        key = job_key(mode, application_id)
        existing = self.store.job(key) or _blank_job(mode, application_id)
        if existing.get("status") == "SUCCESS" and not force:
            log.info("%s %s skipped: already completed", mode, application_id)
            return self._report(control, application_id, existing, "SKIPPED", "Already completed")
        if existing.get("retry_count", 0) >= self.settings.max_retries and existing.get("status") == "FAILED" and not force:
            log.info("%s %s skipped: retry limit %s", mode, application_id, existing.get("retry_count"))
            return self._report(control, application_id, existing, "SKIPPED", "Retry limit reached")

        job = _blank_job(mode, application_id)
        job["retry_count"] = 0 if force else existing.get("retry_count", 0)
        job["last_successful_stage"] = "" if force else existing.get("last_successful_stage", "")
        job["stages"] = {} if force else existing.get("stages") or {}
        job["status"] = "IN_PROGRESS"
        job["last_attempt_at"] = utc_now()
        self.store.save_job(key, job)
        log.info("%s %s started", mode, application_id)

        try:
            _gate()
            _detail("LOAD", "Reading generating area, application, owners, and certificates")
            bundle = self.load_bundle(application_id, owner_ids, certificate_nos, scan_certs)
            loaded = (
                f"{len(bundle.owners)} owners, {len(bundle.drcs)} DRCs, "
                f"{len(bundle.plots)} plots, {len(bundle.transfers)} transfers"
            )
            _detail("LOAD", loaded, log=True)
            log.info("%s %s loaded %s", mode, application_id, loaded)
        except StopRequested:
            log.info("%s %s stopped during load", mode, application_id)
            return self._stopped(key, job, control, application_id)
        except ApiError as exc:
            log.warning("%s %s load failed: %s", mode, application_id, exc.message)
            return self._report(control, application_id, self._fail(key, job, "LOAD", exc.message, exc.retryable))

        start = 0
        if job["last_successful_stage"] in STAGES:
            start = STAGES.index(job["last_successful_stage"]) + 1
        if start:
            log.info("%s %s resumes after %s", mode, application_id, job["last_successful_stage"])

        runners = (
            self._stage_generating,
            self._stage_owners,
            self._stage_drcs,
            self._stage_transfers,
        )
        try:
            for stage, runner in zip(STAGES[start:], runners[start:]):
                _gate()
                job["current_stage"] = stage
                self.store.save_job(key, job)
                _detail(stage, "Started")
                outcome = runner(bundle)
                job["stages"][stage] = outcome
                if mode == "legacy":
                    self._callback(application_id, stage, outcome)
                _detail(stage, f"{outcome['status']}: {outcome.get('message') or ''}", log=True)
                _log_stage(mode, application_id, stage, outcome)
                if outcome["status"] in {"MATCH", "SKIPPED", "DRY_RUN", "UPDATED"}:
                    job["last_successful_stage"] = stage
                    job["last_error"] = ""
                    if outcome["status"] == "UPDATED":
                        job.setdefault("remaining_mismatches", []).extend(outcome.get("remaining") or [])
                    self.store.save_job(key, job)
                    continue
                if outcome["status"] == "MISMATCH":
                    job["status"] = "FAILED"
                    job["last_error"] = outcome.get("message") or "MISMATCH"
                    self.store.save_job(key, job)
                    return self._report(control, application_id, job)
                job["retry_count"] = job.get("retry_count", 0) + 1
                job["status"] = "FAILED"
                job["last_error"] = outcome.get("message") or outcome["status"]
                self.store.save_job(key, job)
                return self._report(control, application_id, job)
        except StopRequested:
            log.info("%s %s stopped during %s", mode, application_id, job.get("current_stage") or "")
            return self._stopped(key, job, control, application_id)

        job["status"] = "SUCCESS"
        job["current_stage"] = job["last_successful_stage"]
        job["retry_count"] = 0
        job["last_error"] = ""
        self.store.save_job(key, job)
        log.info("%s %s finished SUCCESS", mode, application_id)
        return self._report(control, application_id, job)

    def run_legacy_batch(self, application_id: str = "", limit: int = 0, force: bool = False, control=None) -> list[dict]:
        if control:
            control.note(
                f"Using application {application_id}" if application_id else "Reading the TDR application list"
            )
        if application_id:
            apps = [{"application_id": application_id}]
        else:
            apps = self.tdr.application_list()
        if limit:
            apps = apps[:limit]
        ids = [app_id for row in apps if (app_id := _text(row.get("application_id")))]
        log.info("legacy batch %s application(s)%s", len(ids), " force" if force else "")
        for app_id in ids:
            log.info("legacy queued %s", app_id)
        if control:
            control.extracted(ids)
        results = []
        for index, app_id in enumerate(ids, 1):
            if control and not control.should_continue():
                log.info("legacy batch stopped after %s application(s)", index - 1)
                break
            if control:
                control.begin(app_id, index)
            results.append(self.run_application("legacy", app_id, force=force, control=control))
        log.info("legacy batch finished %s job(s)", len(results))
        return results

    def run_live_batch(self, limit: int = 0, control=None) -> list[dict]:
        if control:
            control.note("Reading the TDR application list")
        apps = self.tdr.application_list()
        if limit:
            apps = apps[:limit]
        ids = [app_id for row in apps if (app_id := _text(row.get("application_id")))]
        log.info("live batch %s application(s)", len(ids))
        for app_id in ids:
            log.info("live queued %s", app_id)
        if control:
            control.extracted(ids)
        results = []
        for index, app_id in enumerate(ids, 1):
            if control and not control.should_continue():
                log.info("live batch stopped after %s application(s)", index - 1)
                break
            legacy = self.store.job(job_key("legacy", app_id))
            live = self.store.job(job_key("live", app_id))
            if control:
                control.begin(app_id, index)
            if legacy and legacy.get("status") == "SUCCESS":
                log.info("live %s skipped: phase 2 already completed it", app_id)
                if control:
                    control.finish(app_id, "SKIPPED", "Phase 2 already completed this application", "")
                continue
            if live and live.get("status") == "SUCCESS":
                log.info("live %s skipped: already completed", app_id)
                if control:
                    control.finish(app_id, "SKIPPED", "Already completed", "")
                continue
            results.append(self.run_application("live", app_id, force=False, control=control))
        log.info("live batch finished %s job(s)", len(results))
        return results

    def _stage_generating(self, bundle: Bundle) -> dict:
        if not bundle.generating:
            return _stage("FAILED", "TDR generating area was not returned", retryable=True)
        body = generating_body(bundle.generating, bundle.plots, bundle.lands)
        if not body.get("p_application_id"):
            return _stage("FAILED", "p_application_id is missing from TDR generating area", retryable=False)
        missing_plot = next((row for row in body.get("plotRecords") or [] if not _text(row.get("plot_id"))), None)
        if missing_plot:
            return _stage("FAILED", "A plot record is missing plot_id", retryable=False)
        missing_land = next((row for row in body.get("landRecords") or [] if not _text(row.get("land_id"))), None)
        if missing_land:
            return _stage("FAILED", "A land record is missing land_id", retryable=False)
        if self.settings.dry_run:
            return _stage("DRY_RUN", "InsertGeneratingArea not sent", payload_keys=list(body.keys()))
        if _correction():
            body["correction"] = True
        try:
            response = self.chain.post("/Agency/InsertGeneratingArea", body)
            if _correction() and isinstance(response, dict) and response.get("duplicate"):
                response = self.chain.apply_correction(
                    body["p_application_id"],
                    project_name=_text(body.get("p_project_name")),
                    agency_name=_text(body.get("p_implementation_agency")),
                )
        except ApiError as exc:
            return _stage("API_FAILURE", exc.message, retryable=exc.retryable)
        api = "GET /Agency/GetApplicationDetails"
        tdr_api = "GET /GetGeneratingApplicationByApplicationID"
        status, readback = self.chain.get(
            "/Agency/GetApplicationDetails",
            {"applicationid": body["p_application_id"]},
        )
        if is_missing(status, readback):
            outcome = _stage("MISMATCH", "generating area missing on blockchain", blockchain_api=api, tdr_api=tdr_api, tx=tx_id(response))
            return _keep_writing(outcome, "GENERATING_AREA")
        diffs = _compared(generating_parts(body), chain_application_parts(readback), api, tdr_api)
        if diffs:
            outcome = _stage("MISMATCH", _mismatch_text("generating area differs", diffs), diffs=diffs, blockchain_api=api, tx=tx_id(response))
            return _keep_writing(outcome, "GENERATING_AREA")
        return _stage("MATCH", "generating area verified", tx=tx_id(response))

    def _stage_owners(self, bundle: Bundle) -> dict:
        if not bundle.owners:
            return _stage("SKIPPED", "no owners on the TDR payload")
        checked = []
        held = []
        total = len(bundle.owners)
        for index, owner in enumerate(bundle.owners, 1):
            _gate()
            body = owner_body(owner, bundle.application_id, bundle.docs, bundle.multi_owners)
            if _correction():
                body["correction"] = True
            if not body.get("owner_id") or not body.get("land_plot_id"):
                return _stage("FAILED", "owner is missing owner_id or land_plot_id", retryable=False)
            if not _text(body.get("ownernm")):
                return _stage("FAILED", f"owner {body['owner_id']} is missing ownernm", retryable=False)
            _detail("OWNER_DETAIL", f"Owner {index} of {total} ({body['owner_id']})")
            if self.settings.dry_run:
                checked.append(str(body["owner_id"]))
                continue
            try:
                response = self.chain.post("/Agency/InsertOwnerDetail", body)
                if _correction() and isinstance(response, dict) and response.get("duplicate"):
                    response = self.chain.apply_correction(
                        body["applicationid"],
                        owner_id=str(body["owner_id"]),
                        owner_name=_text(body.get("ownernm")),
                    )
            except ApiError as exc:
                return _stage("API_FAILURE", f"owner {body['owner_id']}: {exc.message}", retryable=exc.retryable)
            status, readback, api = _chain_read(
                self.chain,
                "get_owner",
                (str(body["owner_id"]), body["applicationid"]),
                "/Agency/GetOwnerDetails",
                {"owner_id": body["owner_id"], "applicationid": body["applicationid"]},
                "GET /Agency/GetOwnerDetails",
            )
            owner_id = str(body["owner_id"])
            if is_missing(status, readback):
                outcome = _stage(
                    "MISMATCH",
                    f"owner {owner_id} missing on blockchain",
                    blockchain_api=api,
                    tx=tx_id(response),
                    owner_id=owner_id,
                )
                if _hold(held, "OWNER_DETAIL", outcome):
                    continue
                return outcome
            tdr_api = "GET /GetApplicationDetailByApplicationID"
            diffs = _compared(owner_parts(body, bundle.application_id), chain_owner_parts(readback), api, tdr_api)
            if diffs:
                outcome = _stage(
                    "MISMATCH",
                    _mismatch_text(f"owner {owner_id} differs", diffs),
                    diffs=diffs,
                    blockchain_api=api,
                    tx=tx_id(response),
                    owner_id=owner_id,
                )
                if _hold(held, "OWNER_DETAIL", outcome):
                    checked.append(owner_id)
                    continue
                return outcome
            checked.append(owner_id)
        if self.settings.dry_run:
            return _stage("DRY_RUN", "InsertOwnerDetail not sent", owners=checked)
        if held:
            return _updated_stage(held, f"updated {len(checked)} owner(s); {len(held)} still differ", owners=checked)
        return _stage("MATCH", f"verified {len(checked)} owner(s)", owners=checked)

    def _stage_drcs(self, bundle: Bundle) -> dict:
        if not bundle.drcs:
            return _stage("SKIPPED", "no DRC rows on the TDR payload")
        checked = []
        held = []
        rows = current_drc_rows(bundle.drcs)
        total = len(rows)
        for index, row in enumerate(rows, 1):
            _gate()
            body = drc_body(row, bundle.application_id)
            if _correction():
                body["correction"] = True
            if not valid_flg(body["flg"]):
                return _stage("FAILED", f"flg {body['flg']} is not a blockchain DRC flag", retryable=False)
            if not body["certificate_no"]:
                return _stage("FAILED", "DRC row has no certificate number", retryable=False)
            _detail("DRC_UPLOAD", f"DRC {index} of {total} ({body['certificate_no']}) {chain_action(body['flg'])}")
            log.info(
                "DRC upload %s of %s certificate %s flg %s bytes %s",
                index,
                total,
                body["certificate_no"],
                body["flg"],
                len(json.dumps(body)),
            )
            if self.settings.dry_run:
                checked.append(body["certificate_no"])
                continue
            if body["flg"] == "FIRST_OWNER":
                kept = _keep_transferee(self.chain, row, body, bundle.application_id)
                if kept is not None:
                    if kept.get("status") == "MATCH":
                        checked.append(body["certificate_no"])
                        continue
                    if _hold(held, "DRC", kept):
                        continue
                    return kept
            try:
                response = self.chain.post("/Department/DRCUpload", body)
            except ApiError as exc:
                return _stage("API_FAILURE", f"{body['certificate_no']}: {exc.message}", retryable=exc.retryable)
            status, readback, api = _chain_read(
                self.chain,
                "get_drc",
                (body["certificate_no"],),
                "/Agency/GetDRCDetails",
                {"certificateNumber": body["certificate_no"]},
                "GET /Agency/GetDRCDetails",
            )
            number = body["certificate_no"]
            owner_id = str(body.get("owner_id") or "")
            if is_missing(status, readback):
                outcome = _stage(
                    "MISMATCH",
                    f"{number} missing on blockchain",
                    blockchain_api=api,
                    tx=tx_id(response),
                    certificate_no=number,
                    owner_id=owner_id,
                )
                if _hold(held, "DRC", outcome):
                    continue
                return outcome
            tdr_api = "GET /GetDetailByCertificateNo"
            diffs = _compared(drc_parts(body), drc_parts(unwrap_chain_drc(readback, body["certificate_no"]), stored=True), api, tdr_api)
            if diffs:
                outcome = _stage(
                    "MISMATCH",
                    _mismatch_text(f"{number} differs", diffs),
                    diffs=diffs,
                    blockchain_api=api,
                    tx=tx_id(response),
                    certificate_no=number,
                    owner_id=owner_id,
                )
                if _hold(held, "DRC", outcome):
                    checked.append(number)
                    continue
                return outcome
            checked.append(number)
        if self.settings.dry_run:
            return _stage("DRY_RUN", _drc_message("DRCUpload not sent", bundle.drcs), certificates=checked)
        if held:
            return _updated_stage(held, _drc_message(f"updated {len(checked)} DRC(s); {len(held)} still differ", bundle.drcs), certificates=checked)
        return _stage("MATCH", _drc_message(f"verified {len(checked)} DRC(s)", bundle.drcs), certificates=checked)

    def _stage_transfers(self, bundle: Bundle) -> dict:
        built = []
        for row in bundle.transfers:
            certificate = _text(row.get("certificate_no") or row.get("drc_certificate_no"))
            transferor = row.get("transferor_owner_id") or row.get("owner_from")
            if not certificate and bundle.drcs:
                certificate = _text(
                    bundle.drcs[0].get("certificate_no") or bundle.drcs[0].get("drc_certificate_no")
                )
            if not transferor and bundle.drcs:
                transferor = bundle.drcs[0].get("owner_id")
            body = transfer_body(row, bundle.application_id, certificate, transferor)
            if body and body.get("transfer_id"):
                params = body.get("param_array") or [{}]
                first = params[0] if params and isinstance(params[0], dict) else {}
                requested = _number(first.get("trn_value_tdr"))
                if requested <= 0:
                    continue
                remaining = _remaining_for(bundle, body.get("certificate_no"))
                if remaining is not None and requested > remaining:
                    return _stage(
                        "FAILED",
                        f"Transfer amount {requested} exceeds available TDR amount {remaining}",
                        retryable=False,
                    )
                built.append(body)
        if not built:
            return _stage("SKIPPED", "no transferable rows")
        sent = []
        total = len(built)
        for index, body in enumerate(built, 1):
            _gate()
            _detail("TRANSFER", f"Transfer {index} of {total} ({body['transfer_id']})")
            if self.settings.dry_run:
                sent.append(body["transfer_id"])
                continue
            try:
                response = self.chain.post("/User/InsertTransferRequest", body)
            except ApiError as exc:
                return _stage("API_FAILURE", f"{body['transfer_id']}: {exc.message}", retryable=exc.retryable)
            sent.append(tx_id(response) or body["transfer_id"])
        if self.settings.dry_run:
            return _stage("DRY_RUN", "InsertTransferRequest not sent", transfers=sent)
        return _stage("MATCH", f"submitted {len(sent)} transfer(s)", transfers=sent)

    def _stopped(self, key: str, job: dict, control, application_id: str) -> dict:
        job["status"] = "STOPPED"
        job["last_error"] = "Stopped by operator"
        self.store.save_job(key, job)
        return self._report(control, application_id, job)

    def _report(self, control, application_id: str, job: dict, status: str = "", message: str = "") -> dict:
        if control:
            control.finish(
                application_id,
                status or job.get("status") or "",
                message or _job_message(job),
                job.get("current_stage") or job.get("last_successful_stage") or "",
                _run_records(job),
            )
        return job

    def _fail(self, key: str, job: dict, stage: str, message: str, retryable: bool) -> dict:
        job["current_stage"] = stage
        job["status"] = "FAILED"
        job["retry_count"] = job.get("retry_count", 0) + 1
        job["last_error"] = message
        job["stages"][stage] = _stage("API_FAILURE", message, retryable=retryable)
        self.store.save_job(key, job)
        return job

    def _callback(self, application_id: str, stage: str, outcome: dict) -> None:
        from schedulermp.callback import legacy_migration_callback

        try:
            legacy_migration_callback(self.settings, application_id, stage, outcome)
        except Exception as exc:  # callback must not hide the blockchain result
            log.warning("legacy migration callback failed: %s", exc)
            outcome["callback_error"] = str(exc)


def _chain_read(chain, method: str, args: tuple, path: str, params: dict, default_api: str) -> tuple[int, dict, str]:
    if hasattr(chain, method):
        result = getattr(chain, method)(*args)
        if isinstance(result, tuple) and len(result) >= 3:
            return result[0], result[1], result[2] or default_api
        status, body = result
        return status, body, default_api
    status, body = chain.get(path, params)
    return status, body, default_api


def _correction() -> bool:
    return bool(_CORRECTION.get())


def _keep_writing(outcome: dict, stage: str) -> dict:
    if not _correction() or outcome.get("status") != "MISMATCH":
        return outcome
    return _updated_stage([outcome | {"remaining": _remaining_rows(stage, outcome)}], outcome.get("message") or "updated")


def _hold(held: list, stage: str, outcome: dict) -> bool:
    if not _correction() or outcome.get("status") != "MISMATCH":
        return False
    held.append({**outcome, "remaining": _remaining_rows(stage, outcome)})
    return True


def _updated_stage(held: list, message: str, **extra) -> dict:
    diffs = []
    remaining = []
    for item in held:
        diffs.extend(item.get("diffs") or [])
        remaining.extend(item.get("remaining") or [])
    return _stage("UPDATED", message, diffs=diffs, remaining=remaining, **extra)


def _remaining_rows(stage: str, outcome: dict) -> list:
    owner = str(outcome.get("owner_id") or "")
    certificate = str(outcome.get("certificate_no") or "")
    diffs = outcome.get("diffs") or []
    if not diffs:
        return []
    rows = []
    for diff in diffs:
        if not isinstance(diff, dict):
            continue
        chain_value = diff.get("blockchain_received", diff.get("blockchain"))
        if is_blank(chain_value):
            continue
        rows.append(
            {
                "stage": stage,
                "field": diff.get("field"),
                "ownerId": owner,
                "certificateNo": certificate,
                "tdrDatabaseValue": diff.get("tdr_received", diff.get("tdr")),
                "blockchainValue": diff.get("blockchain_received", diff.get("blockchain")),
            }
        )
    return rows


def _keep_transferee(chain, row: dict, body: dict, application_id: str) -> dict | None:
    """A transferred certificate stays TRANSFEREE_OWNER. TDR lists that same certificate as FIRST_OWNER."""
    status, readback, api = _chain_read(
        chain,
        "get_drc",
        (body["certificate_no"],),
        "/Agency/GetDRCDetails",
        {"certificateNumber": body["certificate_no"]},
        "GET /Agency/GetDRCDetails",
    )
    if is_missing(status, readback):
        return None
    chain_row = unwrap_chain_drc(readback, body["certificate_no"])
    if drc_flg(chain_row) != "TRANSFEREE_OWNER":
        return None
    chain_owner = str(chain_row.get("owner_id") or chain_row.get("currentOwnerID") or "")
    if chain_owner and chain_owner != str(body.get("owner_id") or ""):
        return None
    aligned = drc_body(align_transferee(row, chain_row), application_id)
    diffs = _compared(drc_parts(aligned), drc_parts(chain_row, stored=True), api, "GET /GetDetailByCertificateNo")
    number = body["certificate_no"]
    owner_id = str(body.get("owner_id") or "")
    if not diffs:
        log.info("DRC %s left as TRANSFEREE_OWNER; the TDR FIRST_OWNER row is the same transfer", number)
        return _stage("MATCH", "transferee certificate already matches", certificate_no=number, owner_id=owner_id)
    log.info("DRC %s not overwritten; the blockchain flag is TRANSFEREE_OWNER", number)
    return _stage(
        "MISMATCH",
        _mismatch_text(f"{number} differs", diffs),
        diffs=diffs,
        blockchain_api=api,
        certificate_no=number,
        owner_id=owner_id,
    )


def _compared(tdr_part: tuple, chain_part: tuple, blockchain_api: str, tdr_api: str) -> list:
    tdr_values, tdr_sources = tdr_part
    chain_values, chain_sources = chain_part
    return diff_maps(tdr_values, chain_values, blockchain_api, tdr_api, tdr_sources, chain_sources)


def _mismatch_text(message: str, diffs: list) -> str:
    detail = describe_diffs(diffs)
    return f"{message}. {detail}" if detail else message


def _log_stage(mode: str, application_id: str, stage: str, outcome: dict) -> None:
    message = outcome.get("message") or ""
    status = outcome.get("status") or ""
    fields = [item.get("field") for item in outcome.get("diffs") or [] if isinstance(item, dict) and item.get("field")]
    suffix = f" fields={','.join(str(field) for field in fields[:12])}" if fields else ""
    line = "%s %s %s %s: %s%s"
    if status in {"FAILED", "API_FAILURE", "MISMATCH"}:
        log.warning(line, mode, application_id, stage, status, message, suffix)
        return
    log.info(line, mode, application_id, stage, status, message, suffix)


def _drc_message(prefix: str, rows: list) -> str:
    updates = 0
    generates = 0
    for row in rows:
        action = chain_action(_text(row.get("flg")))
        if action == "update":
            updates += 1
        elif action == "generate":
            generates += 1
    return f"{prefix} ({generates} generate, {updates} update)"


def _gate() -> None:
    control = _RUN.get()
    if control is not None and not control.should_continue():
        raise StopRequested()


def _detail(stage: str, message: str, log: bool = False) -> None:
    control = _RUN.get()
    if control is None:
        return
    control.detail(control.state.get("current") or "", stage, message, log=log)


def _run_records(job: dict) -> list:
    records = []
    for name, stage in (job.get("stages") or {}).items():
        if not isinstance(stage, dict):
            continue
        records.append(
            {
                "kind": name,
                "label": name,
                "status": stage.get("status") or "",
                "message": stage.get("message") or "",
                "diffs": stage.get("diffs") or [],
            }
        )
    return records


def _job_message(job: dict) -> str:
    if job.get("last_error"):
        return job["last_error"]
    stages = job.get("stages") or {}
    parts = [f"{name} {row.get('status')}" for name, row in stages.items()]
    return ", ".join(parts) or job.get("status") or ""


def _number(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _remaining_for(bundle: Bundle, certificate_no: str) -> float | None:
    wanted = _text(certificate_no)
    for row in bundle.drcs:
        cert = _text(row.get("certificate_no") or row.get("drc_certificate_no"))
        if cert != wanted:
            continue
        raw = row.get("remaining_value_tdr")
        if raw is None or raw == "":
            return None
        return _number(raw)
    return None


def _stage(status: str, message: str, **extra) -> dict:
    record = {"status": status, "message": message, "at": utc_now()}
    record.update(extra)
    if "tx" in record:
        record["tx_id"] = record.pop("tx")
    return record


def _certificate_numbers(bundle: Bundle) -> list[str]:
    found = []
    for row in list(bundle.drcs) + list(bundle.owners):
        number = _text(row.get("drc_certificate_no") or row.get("certificate_no") or row.get("certificateNumber"))
        if number and number not in found:
            found.append(number)
    return found


def _application_ids(payload: dict) -> set[str]:
    ids = set()
    for row in lists_from_payload(
        payload,
        (
            "certificate_details",
            "drc_upload",
            "drcs",
            "generatingarea",
            "generating_area",
            "project_details",
            "owner_details",
            "owners",
            "owner",
        ),
    ):
        for key in ("application_id", "applicationid", "p_application_id", "applicationID"):
            if row.get(key):
                ids.add(_text(row[key]))
    return ids
