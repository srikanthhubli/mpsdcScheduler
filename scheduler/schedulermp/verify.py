"""Read-only comparison of one TDR application with the blockchain.

A blank value on the blockchain is not a mismatch. A certificate or owner that has not
been sent through its upload API is not a mismatch. This call does not write to the chain.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from schedulermp.compare import (
    align_transferee,
    chain_application_canonical,
    chain_owner_canonical,
    drc_canonical,
    drc_owner,
    generating_canonical,
    is_blank,
    owner_canonical,
    select_tdr_drc,
)
from schedulermp.http_client import is_missing
from schedulermp.pipeline import SyncService, _chain_read
from schedulermp.timing import start_clock, stop_clock, submit_copied

log = logging.getLogger("schedulermp.verify")


def verify_application(service: SyncService, application_id: str) -> dict:
    application_id = _text(application_id)
    started = time.perf_counter()
    started_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    if not application_id:
        return _finish(started, started_at, _done(False, "", "FAILED", "applicationId is required", []))
    clock, token = start_clock(application_id)
    log.info("verify %s started at %s", application_id, started_at)
    log.info("verify %s loading TDR", application_id)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            bundle_future = submit_copied(pool, service.load_bundle, application_id, [], [], False)
            chain_future = submit_copied(
                pool,
                service.chain.get,
                "/Agency/GetApplicationDetails",
                {"applicationid": application_id},
            )
            bundle = bundle_future.result()
            chain_status, chain_body = chain_future.result()
    except Exception as exc:
        log.warning("verify %s could not read TDR: %s", application_id, exc)
        return _finish(started, started_at, _done(False, application_id, "FAILED", str(exc), []), clock, token)
    if not bundle.generating:
        log.info("verify %s NOT_FOUND: no generating area", application_id)
        return _finish(started, started_at, _done(False, application_id, "NOT_FOUND", "TDR has no generating area for this application.", []), clock, token)
    if is_missing(chain_status, chain_body):
        log.info("verify %s NOT_FOUND: application is not on the blockchain", application_id)
        return _finish(started, started_at, _done(True, application_id, "NOT_FOUND", "Application is not on the blockchain.", []), clock, token)
    if not bundle.drcs:
        certificates = _chain_certificates(chain_body)
        if certificates:
            log.info("verify %s loading %s certificate(s) named on the blockchain", application_id, len(certificates))
            service.fill_certificates(bundle, certificates)
        if not bundle.drcs:
            log.info("verify %s still has no DRC rows, scanning the certificate index", application_id)
            service.scan_certificates(bundle)
    log.info("verify %s loaded %s owner(s), %s DRC(s)", application_id, len(bundle.owners), len(bundle.drcs))

    mismatches: list[dict] = []
    compared: list[dict] = []
    log.info("verify %s comparing generating area", application_id)

    compare_ms = 0
    compare_started = time.perf_counter()
    mismatches.extend(
        _fields(
            "GENERATING_AREA",
            generating_canonical(bundle.generating),
            chain_application_canonical(chain_body),
            compared=compared,
        )
    )
    compare_ms += int((time.perf_counter() - compare_started) * 1000)
    by_certificate: dict[str, list] = {}
    for drc in bundle.drcs:
        number = _certificate(drc)
        if number:
            by_certificate.setdefault(number, []).append(drc)
    owner_reads, drc_reads = _chain_reads(service, application_id, bundle.owners, list(by_certificate))
    compare_started = time.perf_counter()
    for index, owner in enumerate(bundle.owners, 1):
        owner_id = _owner(owner)
        log.info("verify %s owner %s of %s (%s)", application_id, index, len(bundle.owners), owner_id)
        status, body, _api = owner_reads[index - 1]
        if is_missing(status, body):
            log.info("verify %s owner %s has not been sent to the blockchain", application_id, owner_id)
            continue
        mismatches.extend(
            _fields(
                "OWNER_DETAIL",
                owner_canonical(owner, application_id),
                chain_owner_canonical(body),
                owner_id,
                compared=compared,
            )
        )
    for index, (number, tdr_rows) in enumerate(by_certificate.items(), 1):
        log.info("verify %s DRC %s of %s (%s)", application_id, index, len(by_certificate), number)
        status, body, _api = drc_reads[number]
        if is_missing(status, body):
            log.info("verify %s certificate %s has not been sent to the blockchain", application_id, number)
            continue
        chain_rows = _drc_rows(body)
        chain_row = chain_rows[0] if chain_rows else {}
        chosen = select_tdr_drc(tdr_rows, chain_row)
        if chosen is None:
            log.info("verify %s certificate %s has no TDR row for blockchain flag %s", application_id, number, chain_row.get("flg"))
            continue
        wanted = drc_owner(chosen) or _owner(chain_row)
        aligned = align_transferee(chosen, chain_row)
        mismatches.extend(_fields("DRC", drc_canonical(aligned), drc_canonical(chain_row, stored=True), wanted, number, compared=compared))
    compare_ms += int((time.perf_counter() - compare_started) * 1000)
    clock.compare_ms = compare_ms
    if mismatches:
        log.info("verify %s MISMATCH %s field(s)", application_id, len(mismatches))
        payload = _done(True, application_id, "MISMATCH", "Blockchain data mismatch detected.", mismatches)
        payload["compared"] = compared
        return _finish(started, started_at, payload, clock, token)
    log.info("verify %s MATCH", application_id)
    payload = _done(True, application_id, "MATCH", "All blockchain-managed fields match.", [])
    payload["compared"] = compared
    return _finish(started, started_at, payload, clock, token)


def _chain_reads(service: SyncService, application_id: str, owners: list, certificates: list[str]) -> tuple[dict, dict]:
    """Read every owner and certificate from the chain together. The compare order stays the same."""
    owner_ids = [_owner(owner) for owner in owners]
    workers = max(1, min(8, len(owner_ids) + len(certificates)))
    owner_reads = []
    drc_reads = {}
    if not owner_ids and not certificates:
        return owner_reads, drc_reads
    with ThreadPoolExecutor(max_workers=workers) as pool:
        owner_futures = [
            submit_copied(
                pool,
                _chain_read,
                service.chain,
                "get_owner",
                (owner_id, application_id),
                "/Agency/GetOwnerDetails",
                {"owner_id": owner_id, "applicationid": application_id},
                "GET /api/tdr/owners/{ownerId}",
            )
            for owner_id in owner_ids
        ]
        drc_futures = {
            number: submit_copied(
                pool,
                _chain_read,
                service.chain,
                "get_drc",
                (number,),
                "/Agency/GetDRCDetails",
                {"certificateNumber": number},
                "GET /Agency/GetDRCDetails",
            )
            for number in certificates
        }
        owner_reads = [future.result() for future in owner_futures]
        for number, future in drc_futures.items():
            drc_reads[number] = future.result()
    return owner_reads, drc_reads


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _certificate(row: dict) -> str:
    return _text(row.get("drc_certificate_no") or row.get("certificate_no") or row.get("certificateNumber"))


def _chain_certificates(body: dict) -> list[str]:
    found = []

    def walk(item) -> None:
        if isinstance(item, dict):
            number = _certificate(item)
            if number and number not in found:
                found.append(number)
            for value in item.values():
                walk(value)
        elif isinstance(item, list):
            for value in item:
                walk(value)

    walk(body)
    return found


def _owner(row: dict) -> str:
    return _text(row.get("owner_id") or row.get("ownerID") or row.get("currentOwnerID"))


def _drc_rows(body: dict) -> list[dict]:
    data = body.get("data")
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        return [data]
    return [body]


def _fields(stage: str, expected: dict, actual: dict, owner_id: str = "", certificate_no: str = "", compared: list | None = None) -> list[dict]:
    found = []
    for field, tdr_value in expected.items():
        chain_value = actual.get(field, "")
        if is_blank(chain_value):
            continue
        if compared is not None:
            compared.append({"stage": stage, "field": field, "ownerId": owner_id, "certificateNo": certificate_no})
        if tdr_value != chain_value:
            found.append(_row(stage, field, chain_value, tdr_value, owner_id, certificate_no))
    return found


def _row(stage: str, field: str, blockchain_value, tdr_value, owner_id: str = "", certificate_no: str = "") -> dict:
    row = {"stage": stage}
    if owner_id:
        row["ownerId"] = owner_id
    if certificate_no:
        row["certificateNo"] = certificate_no
    row["field"] = field
    row["blockchainValue"] = None if is_blank(blockchain_value) else blockchain_value
    row["tdrDatabaseValue"] = None if is_blank(tdr_value) else tdr_value
    return row


def _done(success: bool, application_id: str, status: str, message: str, mismatches: list[dict]) -> dict:
    payload = {
        "success": success,
        "verified": success and status == "MATCH",
        "applicationId": application_id,
        "status": status,
        "message": message,
    }
    if mismatches:
        payload["mismatches"] = mismatches
    return payload


def _finish(started: float, started_at: str, payload: dict, clock=None, token=None) -> dict:
    finished_at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if clock is not None:
        payload["_timings"] = clock.snapshot()
    if token is not None:
        stop_clock(token)
    timings = payload.get("_timings") or {}
    log.info(
        "verify %s finished at %s status=%s elapsed=%s tdr=%s chain=%s compare=%s started_at=%s",
        payload.get("applicationId") or "",
        finished_at,
        payload.get("status") or "",
        _both_ms(elapsed_ms),
        _both_ms(timings.get("tdr_ms", 0)),
        _both_ms(timings.get("chain_ms", 0)),
        _both_ms(timings.get("compare_ms", 0)),
        started_at,
    )
    return payload


def _both_ms(ms: int) -> str:
    value = int(ms or 0)
    return f"{value} ms ({value / 1000:.3f} s)"
