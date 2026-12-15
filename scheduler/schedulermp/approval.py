"""Five admin users accept or reject a mismatch. The chain is written only after all five accept.

The Super Admin can see every vote. That account does not accept, reject, or commit.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from pathlib import Path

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


def decide(case: dict, username: str, role: str, decision: str, reason: str, at: str, approvers: list[str] | None = None) -> dict:
    names = approvers if approvers is not None else approver_names()
    if role != "admin" or username not in names:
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
    if _all_accepted(updated, names):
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


def _all_accepted(case: dict, names: list[str] | None = None) -> bool:
    votes = case.get("votes") or {}
    names = approver_names() if names is None else names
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


def default_directory(operator_user: str, operator_password: str) -> dict:
    return {
        "operator": {"username": operator_user, "password": operator_password},
        "superadmin": {
            "username": os.environ.get("SUPERADMIN_USERNAME", "superadmin"),
            "password": os.environ.get("SUPERADMIN_PASSWORD", "admin"),
        },
        "admins": approval_accounts(),
    }


def directory_or_default(saved: dict | None, operator_user: str, operator_password: str) -> dict:
    admins = (saved or {}).get("admins") or []
    operator = (saved or {}).get("operator") or {}
    superadmin = (saved or {}).get("superadmin") or {}
    admin_rows = [dict(row) for row in admins if isinstance(row, dict) and row.get("username") and row.get("password")]
    if len(admin_rows) == 5 and operator.get("username") and operator.get("password") and superadmin.get("username") and superadmin.get("password"):
        return {"operator": dict(operator), "superadmin": dict(superadmin), "admins": admin_rows}
    return default_directory(operator_user, operator_password)


def reported_mismatches(rows: list) -> list:
    """A missing certificate or owner means that upload has not happened yet."""
    hidden = {"certificate_no", "owner_id"}
    return [
        row
        for row in rows or []
        if not (row.get("field") in hidden and row.get("blockchainValue") in (None, ""))
    ]


PROFILE_FIELDS = ("name", "department", "contactNumber", "designation", "email")
MAX_DOCUMENT_BYTES = 5 * 1024 * 1024


def ensure_profiles(directory: dict) -> dict:
    """Add empty profile fields without changing user ids or passwords."""
    if not isinstance(directory, dict):
        return directory
    admins = []
    for row in directory.get("admins") or []:
        if not isinstance(row, dict):
            continue
        for field in PROFILE_FIELDS:
            row.setdefault(field, "")
        row.setdefault("document", None)
        admins.append(row)
    directory["admins"] = admins
    return directory


def public_document(document: dict | None) -> dict | None:
    if not isinstance(document, dict) or not document.get("fileName"):
        return None
    return {
        "fileName": document.get("fileName") or "",
        "contentType": document.get("contentType") or "application/octet-stream",
        "uploadedAt": document.get("uploadedAt") or "",
        "uploadedBy": document.get("uploadedBy") or "",
    }


def public_accounts(directory: dict) -> list[dict]:
    """Account rows safe for the dashboard. Passwords are never included."""
    directory = directory if isinstance(directory, dict) else {}
    rows = []
    for role in ("operator", "superadmin"):
        account = directory.get(role)
        username = account.get("username") if isinstance(account, dict) else ""
        if username:
            rows.append({"role": role, "username": username})
    for row in directory.get("admins") or []:
        if not isinstance(row, dict) or not str(row.get("username") or "").strip():
            continue
        rows.append(
            {
                "role": "admin",
                "username": row["username"],
                "name": row.get("name") or "",
                "department": row.get("department") or "",
                "contactNumber": row.get("contactNumber") or "",
                "designation": row.get("designation") or "",
                "email": row.get("email") or "",
                "document": public_document(row.get("document")),
            }
        )
    return rows


def update_profile(directory: dict, username: str, fields: dict) -> tuple[dict, dict]:
    """Change profile text for one of the five admins. Login id and password stay as they are."""
    current = str(username or "").strip()
    if not current:
        raise ValueError("Choose an admin user")
    if not isinstance(fields, dict):
        fields = {}
    updated = {
        "operator": dict(directory["operator"]),
        "superadmin": dict(directory["superadmin"]),
        "admins": [dict(row) for row in directory.get("admins") or [] if isinstance(row, dict)],
    }
    ensure_profiles(updated)
    match = next((row for row in updated["admins"] if row["username"] == current), None)
    if match is None:
        raise ValueError(f"No admin account named {current}")
    changes = {}
    for field in PROFILE_FIELDS:
        if field not in fields:
            continue
        value = str(fields.get(field) or "").strip()
        if field == "email" and value and "@" not in value:
            raise ValueError("Email must contain @")
        if field == "contactNumber" and value and not re.fullmatch(r"[0-9+\-() ]{6,20}", value):
            raise ValueError("Contact number must be 6 to 20 digits, spaces, or + - ( )")
        previous = str(match.get(field) or "")
        if previous != value:
            changes[field] = {"from": previous, "to": value}
            match[field] = value
    return updated, changes


def save_upload(root: str, relative_dir: str, file_name: str, content_type: str, data_b64: str, actor: str, at: str) -> dict:
    """Store an optional PDF or other file. The returned record has no file bytes."""
    name = Path(str(file_name or "")).name.strip()
    if not name:
        raise ValueError("A document needs a file name")
    encoded = str(data_b64 or "").strip()
    if "," in encoded and encoded.lower().startswith("data:"):
        encoded = encoded.split(",", 1)[1]
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise ValueError("Document data is not valid base64") from exc
    if not raw:
        raise ValueError("The document is empty")
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise ValueError("A document must be 5 MB or smaller")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80] or "document"
    folder = Path(root) / relative_dir
    folder.mkdir(parents=True, exist_ok=True)
    stamp = re.sub(r"[^0-9]", "", at) or "file"
    stored = folder / f"{stamp}-{safe}"
    stored.write_bytes(raw)
    relative = stored.relative_to(Path(root)).as_posix()
    return {
        "fileName": name,
        "contentType": content_type.strip() or "application/octet-stream",
        "storedName": relative,
        "uploadedAt": at,
        "uploadedBy": actor,
    }


def read_upload(root: str, stored_name: str) -> bytes:
    root_path = Path(root).resolve()
    target = (root_path / str(stored_name or "")).resolve()
    if root_path not in target.parents or not target.is_file():
        raise ValueError("That document is not available")
    return target.read_bytes()


def authenticate_directory(directory: dict, username: str, password: str) -> dict | None:
    for role in ("operator", "superadmin"):
        account = directory[role]
        if account["username"] == username and account["password"] == password:
            return {"username": username, "role": role}
    for account in directory["admins"]:
        if account["username"] == username and account["password"] == password:
            return {"username": username, "role": "admin"}
    return None


def account_changes(directory: dict, role: str, username: str, new_username: str, password: str) -> dict:
    """Old and new login values for the audit log. The password text is never stored."""
    role = str(role or "").strip().lower()
    current = str(username or "").strip()
    renamed = str(new_username or username or "").strip()
    secret = str(password or "").strip()
    directory = directory if isinstance(directory, dict) else {}
    if role == "admin":
        match = next(
            (row for row in directory.get("admins") or [] if isinstance(row, dict) and row.get("username") == current),
            None,
        )
    else:
        account = directory.get(role)
        match = account if isinstance(account, dict) and account.get("username") == current else None
    if match is None:
        return {}
    changes = {}
    if renamed and renamed != current:
        changes["username"] = {"from": current, "to": renamed}
    if secret and secret != str(match.get("password") or ""):
        changes["password"] = {"from": "(hidden)", "to": "(updated)"}
    return changes


def history_entries(entries: list | None, admin: str = "") -> list[dict]:
    """Audit rows for the Super Admin dashboard: who, which admin, old value, new value."""
    wanted = str(admin or "").strip()
    rows = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        shown = present_history(entry)
        if wanted and wanted not in {shown["admin"], shown["target"]}:
            continue
        rows.append(shown)
    return rows


def present_history(entry: dict) -> dict:
    raw = entry.get("changes") if isinstance(entry.get("changes"), dict) else {}
    changes = {}
    details = []
    for field, value in raw.items():
        if field == "password":
            safe = {"from": "(hidden)", "to": "(updated)"}
        elif isinstance(value, dict) and ("from" in value or "to" in value):
            safe = {
                "from": "" if value.get("from") is None else str(value.get("from")),
                "to": "" if value.get("to") is None else str(value.get("to")),
            }
        else:
            safe = {"from": "", "to": "" if value is None else str(value)}
        changes[field] = safe
        details.append({"field": field, "oldValue": safe["from"], "newValue": safe["to"]})
    action = entry.get("action") or ""
    target = entry.get("target") or ""
    admin_name = entry.get("admin") or ""
    if not admin_name and action in {"PROFILE_UPDATE", "PROFILE_DOCUMENT", "ACCOUNT_UPDATE"}:
        admin_name = target
    if not admin_name and isinstance(raw.get("admin"), str):
        admin_name = raw["admin"]
    return {
        "at": entry.get("at") or "",
        "actor": entry.get("actor") or "",
        "admin": admin_name,
        "action": action,
        "target": target,
        "changes": changes,
        "details": details,
    }


def update_login(directory: dict, role: str, username: str, new_username: str, password: str) -> dict:
    role = role.strip().lower()
    if role not in {"operator", "superadmin", "admin"}:
        raise ValueError("role must be operator, admin, or superadmin")
    current = username.strip()
    renamed = (new_username or username).strip()
    secret = password.strip()
    if not current or not renamed or not secret:
        raise ValueError("username and password are required")
    updated = {
        "operator": dict(directory["operator"]),
        "superadmin": dict(directory["superadmin"]),
        "admins": [dict(row) for row in directory.get("admins") or [] if isinstance(row, dict)],
    }
    if role == "admin":
        match = next((row for row in updated["admins"] if row["username"] == current), None)
    else:
        match = updated[role] if updated[role]["username"] == current else None
    if match is None:
        raise ValueError(f"No {role} account named {current}")
    taken = [updated["operator"]["username"], updated["superadmin"]["username"]]
    taken.extend(row["username"] for row in updated["admins"])
    if renamed != current and renamed in taken:
        raise ValueError(f"{renamed} is already used")
    match["username"] = renamed
    match["password"] = secret
    return updated
