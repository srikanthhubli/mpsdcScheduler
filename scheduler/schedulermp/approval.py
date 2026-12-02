"""Five admin users accept or reject a mismatch. The chain is written only after all five accept.

The Super Admin can see every vote. That account does not accept, reject, or commit.
"""

from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("schedulermp.approval")

DECISIONS = {"ACCEPT", "REJECT"}
REVIEW_ACTIONS = {"REOPEN", "CORRECTION", "CLOSE"}


def approval_accounts() -> list[dict]:
    raw = os.environ.get("APPROVAL_USERS", "admin1:admin,admin2:admin,admin3:admin,admin4:admin,admin5:admin")
    accounts = []
    for part in raw.split(","):
        name, _, password = part.strip().partition(":")
        if name and password:
            accounts.append({"username": name, "password": password, "role": "admin"})
    return accounts[:5]


def approver_names() -> list[str]:
    return [row["username"] for row in approval_accounts()]


def authenticate(username: str, password: str, operator_user: str, operator_password: str) -> dict | None:
    for account in approval_accounts():
        if account["username"] == username and account["password"] == password:
            return {"username": username, "role": "admin"}
    super_user = os.environ.get("SUPERADMIN_USERNAME", "superadmin")
    super_password = os.environ.get("SUPERADMIN_PASSWORD", "admin")
    if username == super_user and password == super_password:
        return {"username": username, "role": "superadmin"}
    if username == operator_user and password == operator_password:
        return {"username": username, "role": "operator"}
    return None


def callback_rows(application_id: str, mismatches: list, committed: bool) -> list[dict]:
    from schedulermp.callback import mismatch_body

    seen = set()
    rows = []
    for item in mismatches or []:
        stage = str(item.get("stage") or "GENERATING_AREA")
        owner = item.get("ownerId") or None
        key = (stage, owner or "")
        if key in seen:
            continue
        seen.add(key)
        rows.append(mismatch_body(application_id, stage, owner, not committed))
    if not rows:
        rows.append(mismatch_body(application_id, "GENERATING_AREA", None, not committed))
    return rows


def _signature(mismatches: list) -> str:
    compact = [
        {
            "stage": row.get("stage"),
            "field": row.get("field"),
            "ownerId": row.get("ownerId"),
            "certificateNo": row.get("certificateNo"),
            "blockchainValue": row.get("blockchainValue"),
            "tdrDatabaseValue": row.get("tdrDatabaseValue"),
        }
        for row in mismatches or []
    ]
    return json.dumps(compact, sort_keys=True, ensure_ascii=False)


def open_case(existing: dict | None, verification: dict, checked_at: str) -> tuple[dict | None, list[dict]]:
    """Return the case to save, and callback bodies to send for a newly opened mismatch."""
    if verification.get("status") != "MISMATCH":
        return existing, []
    application_id = verification.get("applicationId") or ""
    mismatches = verification.get("mismatches") or []
    signature = _signature(mismatches)
    if existing and existing.get("status") == "PENDING" and existing.get("signature") == signature:
        return existing, []
    if existing and existing.get("status") == "REJECTED":
        return existing, []
    cycle = (existing or {}).get("cycle", 0) + 1
    history = list((existing or {}).get("history") or [])
    history.append({"at": checked_at, "action": "OPENED", "by": "scheduler", "cycle": cycle})
    case = {
        "applicationId": application_id,
        "status": "PENDING",
        "cycle": cycle,
        "signature": signature,
        "mismatches": mismatches,
        "message": verification.get("message") or "",
        "votes": {},
        "history": history,
        "openedAt": checked_at,
        "updatedAt": checked_at,
        "commitError": "",
    }
    return case, callback_rows(application_id, mismatches, False)


def decide(case: dict, username: str, role: str, decision: str, reason: str, at: str) -> dict:
    if role != "admin" or username not in approver_names():
        raise PermissionError("Only the five admin users can accept or reject a mismatch")
    if case.get("status") != "PENDING":
        raise ValueError(f"This mismatch is {case.get('status')}")
    decision = decision.upper()
    if decision not in DECISIONS:
        raise ValueError("decision must be ACCEPT or REJECT")
    if decision == "REJECT" and not reason.strip():
        raise ValueError("A rejection needs a reason")
    votes = dict(case.get("votes") or {})
    if username in votes:
        raise ValueError(f"{username} has already decided in this cycle")
    votes[username] = {"decision": decision, "reason": reason.strip(), "at": at}
    history = list(case.get("history") or [])
    history.append({"at": at, "action": decision, "by": username, "reason": reason.strip(), "cycle": case.get("cycle")})
    updated = {**case, "votes": votes, "history": history, "updatedAt": at}
    if decision == "REJECT":
        updated["status"] = "REJECTED"
        return updated
    if _all_accepted(updated):
        updated["status"] = "READY"
    return updated


def review(case: dict, username: str, role: str, action: str, reason: str, at: str) -> dict:
    if role != "superadmin":
        raise PermissionError("Only the Super Admin can review a rejected mismatch")
    action = action.upper()
    if action not in REVIEW_ACTIONS:
        raise ValueError("action must be REOPEN, CORRECTION, or CLOSE")
    history = list(case.get("history") or [])
    history.append({"at": at, "action": action, "by": username, "reason": reason.strip(), "cycle": case.get("cycle")})
    updated = {**case, "history": history, "updatedAt": at}
    if action == "REOPEN":
        updated["status"] = "PENDING"
        updated["cycle"] = int(case.get("cycle") or 1) + 1
        updated["votes"] = {}
        updated["commitError"] = ""
        return updated
    if action == "CORRECTION":
        updated["status"] = "CORRECTION"
        return updated
    updated["status"] = "CLOSED"
    return updated


def _all_accepted(case: dict) -> bool:
    votes = case.get("votes") or {}
    names = approver_names()
    return len(names) == 5 and all(votes.get(name, {}).get("decision") == "ACCEPT" for name in names)


def deliver(settings, rows: list[dict]) -> list[dict]:
    """Verification callback. Failed rows stay pending and are not written to the chain again."""
    from schedulermp.callback import post_mismatch

    pending = []
    for row in rows:
        body = {
            "application_id": row.get("application_id") or row.get("applicationId"),
            "owner_id": row.get("owner_id", row.get("ownerId")),
            "misMatchStage": row.get("misMatchStage") or row.get("stage") or "GENERATING_AREA",
            "flag": row["flag"] if "flag" in row else not bool(row.get("status")),
        }
        try:
            post_mismatch(settings, body)
            log.info("verification callback %s %s flag=%s", body["application_id"], body["misMatchStage"], body["flag"])
        except Exception as exc:
            log.warning("verification callback failed for %s: %s", body.get("application_id"), exc)
            pending.append({**body, "delivery": "PENDING", "error": str(exc)})
    return pending
