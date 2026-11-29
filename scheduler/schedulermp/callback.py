"""Two TDR callbacks. Both POST UpdateMisMatchStatus.

Legacy migration runs while phase 2 writes each stage.
Verification runs when a compare finds a mismatch, and again after the five
admin users accept and the correction is committed.

flag true means the stage is a mismatch. flag false means that mismatch is cleared.
"""

from __future__ import annotations

import json
import logging
import urllib.request

log = logging.getLogger("schedulermp.callback")


def callback_url(settings) -> str:
    return (getattr(settings, "callback_url", "") or "").strip()


def mismatch_body(application_id: str, stage: str, owner_id, flag: bool) -> dict:
    return {
        "application_id": application_id,
        "owner_id": _owner(owner_id),
        "misMatchStage": stage,
        "flag": bool(flag),
    }


def legacy_migration_callback(settings, application_id: str, stage: str, outcome: dict) -> None:
    """Phase 2 only. A matched stage clears the flag. A mismatch raises it."""
    status = outcome.get("status")
    if status not in {"MATCH", "MISMATCH"}:
        return
    post_mismatch(
        settings,
        mismatch_body(application_id, stage, outcome.get("owner_id"), status == "MISMATCH"),
    )


def verification_callback(settings, application_id: str, stage: str, owner_id, mismatch: bool) -> None:
    """Verification and the approval commit. mismatch true sets flag true."""
    post_mismatch(settings, mismatch_body(application_id, stage, owner_id, mismatch))


def post_mismatch(settings, body: dict) -> None:
    url = callback_url(settings)
    if not url:
        return
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    key = getattr(settings, "tdr_api_key", "") or ""
    if key:
        header = getattr(settings, "tdr_auth_header", "Authorization") or "Authorization"
        value = key
        if header.lower() == "authorization" and not value.lower().startswith("bearer "):
            value = f"Bearer {value}"
        headers[header] = value
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    timeout = getattr(settings, "http_timeout_sec", 30)
    with urllib.request.urlopen(request, timeout=timeout):
        log.info(
            "callback %s %s flag=%s",
            body.get("application_id"),
            body.get("misMatchStage"),
            body.get("flag"),
        )


def _owner(owner_id):
    if owner_id is None:
        return None
    text = str(owner_id).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    return text
