"""Read-only comparison of one TDR application with the blockchain.

A blank value on the blockchain is not a mismatch. A record that is not on the
blockchain is not reported as a match. This call does not write to the chain.
"""

from __future__ import annotations

import logging

from schedulermp.compare import chain_application_canonical, chain_owner_canonical, drc_canonical, generating_canonical, owner_canonical
from schedulermp.http_client import is_missing
from schedulermp.pipeline import SyncService, _chain_read

log = logging.getLogger("schedulermp.verify")


def verify_application(service: SyncService, application_id: str) -> dict:
    application_id = _text(application_id)
    if not application_id:
        return _done(False, "", "FAILED", "applicationId is required", [])
    log.info("verify %s loading TDR", application_id)
    try:
        bundle = service.load_bundle(application_id, [], [], scan_certs=True)
    except Exception as exc:
        log.warning("verify %s could not read TDR: %s", application_id, exc)
        return _done(False, application_id, "FAILED", str(exc), [])
    if not bundle.generating:
        log.info("verify %s NOT_FOUND: no generating area", application_id)
        return _done(False, application_id, "NOT_FOUND", "TDR has no generating area for this application.", [])
    log.info("verify %s loaded %s owner(s), %s DRC(s)", application_id, len(bundle.owners), len(bundle.drcs))

    mismatches: list[dict] = []
    chain_api = "GET /Agency/GetApplicationDetails"
    log.info("verify %s comparing generating area", application_id)
    chain_status, chain_body = service.chain.get(
        "/Agency/GetApplicationDetails",
        {"applicationid": application_id},
    )
    if is_missing(chain_status, chain_body):
        log.info("verify %s NOT_FOUND: application is not on the blockchain", application_id)
        return _done(True, application_id, "NOT_FOUND", "Application is not on the blockchain.", [])

    mismatches.extend(
        _fields(
            "GENERATING_AREA",
            generating_canonical(bundle.generating),
            chain_application_canonical(chain_body),
            blockchain_api=chain_api,
        )
    )
    for index, owner in enumerate(bundle.owners, 1):
        owner_id = _owner(owner)
        log.info("verify %s owner %s of %s (%s)", application_id, index, len(bundle.owners), owner_id)
        status, body, api = _chain_read(
            service.chain,
            "get_owner",
            (owner_id, application_id),
            "/Agency/GetOwnerDetails",
            {"owner_id": owner_id, "applicationid": application_id},
            "GET /api/tdr/owners/{ownerId}",
        )
        if is_missing(status, body):
            mismatches.append(_row("OWNER_DETAIL", "owner_id", None, owner_id, api, owner_id))
            continue
        mismatches.extend(
            _fields(
                "OWNER_DETAIL",
                owner_canonical(owner, application_id),
                chain_owner_canonical(body),
                blockchain_api=api,
                owner_id=owner_id,
            )
        )
    for index, drc in enumerate(bundle.drcs, 1):
        number = _certificate(drc)
        log.info("verify %s DRC %s of %s (%s)", application_id, index, len(bundle.drcs), number)
        status, body, api = _chain_read(
            service.chain,
            "get_drc",
            (number,),
            "/Agency/GetDRCDetails",
            {"certificateNumber": number},
            "GET /Agency/GetDRCDetails",
        )
        if is_missing(status, body):
            mismatches.append(_row("DRC", "certificate_no", None, number, api))
            continue
        rows = _drc_rows(body)
        wanted = _owner(drc)
        match = next((row for row in rows if _owner(row) == wanted), None)
        if match is None and len(rows) == 1:
            match = rows[0]
        if match is None:
            mismatches.append(_row("DRC", "certificate_no", None, number, api, wanted))
            continue
        mismatches.extend(_fields("DRC", drc_canonical(drc), drc_canonical(match), blockchain_api=api))
    if mismatches:
        log.info("verify %s MISMATCH %s field(s)", application_id, len(mismatches))
        return _done(True, application_id, "MISMATCH", f"{len(mismatches)} field(s) differ.", mismatches)
    log.info("verify %s MATCH", application_id)
    return _done(True, application_id, "MATCH", "Application matches the blockchain.", [])


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _certificate(row: dict) -> str:
    return _text(row.get("drc_certificate_no") or row.get("certificate_no") or row.get("certificateNumber"))


def _owner(row: dict) -> str:
    return _text(row.get("owner_id") or row.get("ownerID") or row.get("currentOwnerID"))


def _drc_rows(body: dict) -> list[dict]:
    data = body.get("data")
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        return [data]
    return [body]


def _fields(stage: str, expected: dict, actual: dict, blockchain_api: str = "", owner_id: str = "") -> list[dict]:
    found = []
    for field, tdr_value in expected.items():
        chain_value = actual.get(field, "")
        if chain_value in ("", None):
            continue
        if tdr_value != chain_value:
            found.append(_row(stage, field, chain_value, tdr_value, blockchain_api, owner_id))
    return found


def _row(stage: str, field: str, blockchain_value, tdr_value, blockchain_api: str = "", owner_id: str = "") -> dict:
    row = {
        "stage": stage,
        "field": field,
        "blockchainValue": blockchain_value if blockchain_value != "" else None,
        "tdrDatabaseValue": tdr_value if tdr_value != "" else None,
        "blockchainApi": blockchain_api,
    }
    if owner_id:
        row["ownerId"] = owner_id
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
