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


def approval_audit(case: dict) -> dict:
    """Active mismatch version plus every superseded version and its votes."""
    versions = []
    for item in case.get("versions") or []:
        if not isinstance(item, dict):
            continue
        versions.append(_public_version(item, superseded=True))
    active = _public_version(case, superseded=False)
    return {
        "applicationId": case.get("applicationId") or "",
        "activeVersion": int(case.get("version") or 1),
        "activeStatus": case.get("status") or "",
        "active": active,
        "audit": versions,
    }


def _public_version(case: dict, superseded: bool) -> dict:
    votes = {}
    for name, vote in (case.get("votes") or {}).items():
        if not isinstance(vote, dict):
            votes[str(name)] = {"decision": str(vote or "")}
            continue
        shown = {
            "decision": vote.get("decision") or "",
            "reason": vote.get("reason") or "",
            "at": vote.get("at") or "",
            "performedBy": vote.get("performedBy") or str(name),
        }
        document = public_document(vote.get("document"))
        if document:
            shown["document"] = document
        votes[str(name)] = shown
    row = {
        "version": int(case.get("version") or 1),
        "status": "SUPERSEDED" if superseded else (case.get("status") or ""),
        "openedAt": case.get("openedAt") or "",
        "updatedAt": case.get("updatedAt") or "",
        "message": case.get("message") or case.get("reason") or "",
        "mismatches": list(case.get("mismatches") or []),
        "votes": votes,
        "history": list(case.get("history") or []),
    }
    if superseded:
        row["supersededAt"] = case.get("supersededAt") or ""
        row["reason"] = case.get("reason") or ""
    return row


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


def stored_mismatches(rows: list) -> list:
    """Keep only fields that exist on the blockchain. Blank or never-stored values are not mismatches."""
    from schedulermp.compare import is_blank

    kept = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if is_blank(row.get("blockchainValue")):
            continue
        if row.get("field") == "record":
            continue
        kept.append(row)
    return kept


def open_case(existing: dict | None, verification: dict, checked_at: str) -> tuple[dict | None, list[dict]]:
    """Return the case to save, and callback bodies to send for a newly opened mismatch.

    The active queue holds one version. The same TDR snapshot does not open another version.
    A different snapshot replaces the active version and keeps the old votes in the audit trail.
    A blank blockchain value is left out of the queue.
    """
    application_id = verification.get("applicationId") or (existing or {}).get("applicationId") or ""
    mismatches = stored_mismatches(verification.get("mismatches") or [])
    status = verification.get("status")
    if status == "MATCH" or (status == "MISMATCH" and not mismatches):
        if existing and existing.get("status") in {"PENDING", "READY", "REJECTED", "COMMIT_FAILED"}:
            return _resolve_case(existing, checked_at)
        return existing, []
    if status != "MISMATCH":
        return existing, []
    verification = {**verification, "mismatches": mismatches}
    signature = _signature(mismatches)
    if existing and existing.get("status") == "COMMITTING":
        return existing, []
    if existing and existing.get("signature") == signature and existing.get("status") in {"PENDING", "READY", "REJECTED"}:
        return existing, []
    if existing and existing.get("signature") and existing.get("status") in {"PENDING", "READY", "REJECTED", "COMMITTED", "CLOSED", "CORRECTION", "COMMIT_FAILED", "RESOLVED"}:
        reason = "A later verification changed the unresolved mismatch set"
        return _replace_version(existing, verification, checked_at, reason)
    return _fresh_case(application_id, mismatches, verification.get("message") or "", checked_at, existing), callback_rows(application_id, mismatches, False)


def revalidate_before_commit(case: dict, latest: dict, at: str) -> tuple[dict, str, list[dict]]:
    """Compare the approved TDR snapshot with the latest TDR read.

    Returns the case, "commit" when the snapshot still matches, "superseded" when TDR
    changed, or "blocked" when the latest TDR data could not be read.
    """
    changed = _snapshot_changed(case.get("mismatches") or [], latest)
    if changed is None:
        return case, "blocked", []
    differs, rows = changed
    if not differs:
        return case, "commit", []
    verification = {
        "status": "MISMATCH",
        "applicationId": case.get("applicationId") or "",
        "message": "TDR data changed after this version was approved.",
        "mismatches": rows,
    }
    updated, callbacks = _replace_version(
        case,
        verification,
        at,
        "TDR data changed after approval and before the blockchain commit",
    )
    live = [row for row in rows if not _same(row.get("tdrDatabaseValue"), row.get("blockchainValue"))]
    return updated, "superseded", callbacks if live else []


def _fresh_case(application_id: str, mismatches: list, message: str, checked_at: str, existing: dict | None) -> dict:
    cycle = int((existing or {}).get("cycle") or 0) + 1
    history = [{"at": checked_at, "action": "OPENED", "by": "scheduler", "cycle": cycle, "version": 1}]
    return {
        "applicationId": application_id,
        "status": "PENDING",
        "cycle": cycle,
        "version": 1,
        "signature": _signature(mismatches),
        "mismatches": mismatches,
        "message": message,
        "votes": {},
        "history": history,
        "versions": [],
        "openedAt": checked_at,
        "updatedAt": checked_at,
        "commitError": "",
    }


def _replace_version(existing: dict, verification: dict, checked_at: str, reason: str) -> tuple[dict, list[dict]]:
    mismatches = verification.get("mismatches") or []
    archived = {
        "version": int(existing.get("version") or 1),
        "status": "SUPERSEDED",
        "signature": existing.get("signature") or "",
        "mismatches": existing.get("mismatches") or [],
        "votes": existing.get("votes") or {},
        "history": list(existing.get("history") or []),
        "openedAt": existing.get("openedAt") or "",
        "supersededAt": checked_at,
        "reason": reason,
    }
    version = archived["version"] + 1
    cycle = int(existing.get("cycle") or 1) + 1
    note = _value_note(archived["mismatches"], mismatches)
    history = [{
        "at": checked_at,
        "action": "SUPERSEDED",
        "by": "scheduler",
        "cycle": cycle,
        "version": archived["version"],
        "reason": f"{reason}. {note}",
    }, {
        "at": checked_at,
        "action": "OPENED",
        "by": "scheduler",
        "cycle": cycle,
        "version": version,
    }]
    case = {
        "applicationId": existing.get("applicationId") or verification.get("applicationId") or "",
        "status": "PENDING",
        "cycle": cycle,
        "version": version,
        "signature": _signature(mismatches),
        "mismatches": mismatches,
        "message": note,
        "votes": {},
        "history": history,
        "versions": list(existing.get("versions") or []) + [archived],
        "openedAt": checked_at,
        "updatedAt": checked_at,
        "commitError": "",
    }
    return case, callback_rows(case["applicationId"], mismatches, False)


def _resolve_case(existing: dict, checked_at: str) -> tuple[dict, list[dict]]:
    history = list(existing.get("history") or [])
    history.append({
        "at": checked_at,
        "action": "RESOLVED",
        "by": "scheduler",
        "cycle": existing.get("cycle"),
        "version": existing.get("version") or 1,
        "reason": "The latest verification found no stored blockchain mismatch",
    })
    case = {
        **existing,
        "status": "RESOLVED",
        "updatedAt": checked_at,
        "history": history,
        "message": "The latest verification found no stored blockchain mismatch.",
    }
    return case, callback_rows(existing.get("applicationId") or "", existing.get("mismatches") or [], True)


def cumulative_mismatches(existing: dict | None, latest: list, compared: list | None = None) -> list:
    """Keep unresolved stored mismatches and add newly detected ones.

    A field drops out only when this verification compared it and the stored values now match.
    """
    latest_rows = stored_mismatches(latest)
    if not existing:
        return latest_rows
    latest_map = {_field_key(row): dict(row) for row in latest_rows}
    compared_keys = {_field_key(row) for row in compared or []}
    merged = []
    seen = set()
    for row in stored_mismatches(existing.get("mismatches") or []):
        key = _field_key(row)
        if key in latest_map:
            merged.append(latest_map[key])
            seen.add(key)
            continue
        if compared_keys and key in compared_keys:
            continue
        merged.append(dict(row))
        seen.add(key)
    for key, row in latest_map.items():
        if key not in seen:
            merged.append(row)
    return merged


def merge_detected(existing: dict, detected: list) -> list | None:
    """Updated snapshot when a partial check sees a new TDR value. None when nothing changed."""
    if existing.get("status") not in {"PENDING", "READY", "REJECTED"}:
        return None
    current = {_field_key(row): dict(row) for row in stored_mismatches(existing.get("mismatches") or [])}
    changed = False
    for row in stored_mismatches(detected):
        key = _field_key(row)
        previous = current.get(key)
        if previous is None or not _same(previous.get("tdrDatabaseValue"), row.get("tdrDatabaseValue")):
            changed = True
            current[key] = dict(row)
    if not changed:
        return None
    return list(current.values())


def _snapshot_changed(approved: list, latest: dict) -> tuple[bool, list] | None:
    """None when the latest TDR read cannot be compared. Otherwise whether its values differ."""
    status = latest.get("status")
    latest_rows = latest.get("mismatches") or []
    if status == "MATCH":
        shifted = []
        for row in approved:
            if _same(row.get("tdrDatabaseValue"), row.get("blockchainValue")):
                continue
            shifted.append({
                **row,
                "previousTdrValue": row.get("tdrDatabaseValue"),
                "tdrDatabaseValue": row.get("blockchainValue"),
            })
        return bool(shifted), shifted
    if status != "MISMATCH":
        return None
    approved_map = {_field_key(row): row.get("tdrDatabaseValue") for row in approved}
    latest_map = {_field_key(row): row.get("tdrDatabaseValue") for row in latest_rows}
    if set(approved_map) != set(latest_map):
        return True, latest_rows
    for key, value in approved_map.items():
        if not _same(value, latest_map[key]):
            return True, latest_rows
    return False, latest_rows


def _field_key(row: dict) -> tuple:
    return (
        str(row.get("stage") or ""),
        str(row.get("field") or ""),
        str(row.get("ownerId") or ""),
        str(row.get("certificateNo") or ""),
    )


def _same(left, right) -> bool:
    return str(left if left is not None else "").strip() == str(right if right is not None else "").strip()


def _value_note(previous: list, latest: list) -> str:
    def shown(rows: list) -> str:
        parts = [f"{row.get('field')}={row.get('tdrDatabaseValue')}" for row in rows]
        return ", ".join(parts) or "none"
    return f"Previous detected TDR value {shown(previous)}. Latest TDR value {shown(latest)}."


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
    votes[username] = {"decision": decision, "reason": reason.strip(), "at": at, "performedBy": username}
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
    """A blank or never-stored blockchain value is not shown as a mismatch."""
    return stored_mismatches(rows)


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
        row.setdefault("previousUsernames", [])
        if not isinstance(row.get("previousUsernames"), list):
            row["previousUsernames"] = []
        admins.append(row)
    used = {str(row.get("id") or "") for row in admins if row.get("id")}
    for index, row in enumerate(admins, 1):
        if str(row.get("id") or "").strip():
            continue
        candidate = f"admin-{index}"
        while candidate in used:
            index += 1
            candidate = f"admin-{index}"
        row["id"] = candidate
        used.add(candidate)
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
                "id": row.get("id") or "",
                "username": row["username"],
                "name": row.get("name") or "",
                "department": row.get("department") or "",
                "contactNumber": row.get("contactNumber") or "",
                "designation": row.get("designation") or "",
                "email": row.get("email") or "",
                "previousUsernames": list(row.get("previousUsernames") or []),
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
    match = find_admin(updated, current)
    if match is None:
        raise ValueError(f"No admin account named {current}")
    match = next(row for row in updated["admins"] if row.get("id") == match.get("id") or row.get("username") == match.get("username"))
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


def account_changes(directory: dict, role: str, username: str, new_username: str, password: str, name: str | None = None) -> dict:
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
    if role == "admin" and name is not None and str(name).strip():
        previous = str(match.get("name") or "")
        updated_name = str(name).strip()
        if previous != updated_name:
            changes["name"] = {"from": previous, "to": updated_name}
    return changes


def admin_aliases(row: dict) -> list[str]:
    names = []
    current = str((row or {}).get("username") or "").strip()
    if current:
        names.append(current)
    for item in (row or {}).get("previousUsernames") or []:
        name = str(item or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def find_admin(directory: dict, username: str) -> dict | None:
    wanted = str(username or "").strip()
    if not wanted:
        return None
    for row in (directory or {}).get("admins") or []:
        if isinstance(row, dict) and wanted in admin_aliases(row):
            return row
    return None


def _vote_for(votes: dict, aliases: list[str]) -> tuple[str, dict] | tuple[None, None]:
    for name in aliases:
        vote = (votes or {}).get(name)
        if isinstance(vote, dict):
            return name, vote
    return None, None


def _history_actions(case: dict) -> list[dict]:
    rows = []
    for event in case.get("history") or []:
        if isinstance(event, dict):
            rows.append(event)
    for version in case.get("versions") or []:
        if not isinstance(version, dict):
            continue
        for event in version.get("history") or []:
            if isinstance(event, dict):
                rows.append(event)
    return rows


def _account_owner(directory: dict | None, username: str) -> str:
    admin = find_admin(directory or {}, username)
    if admin and admin.get("username"):
        return str(admin.get("username"))
    return str(username or "")


def approval_history(case: dict, directory: dict | None = None) -> list[dict]:
    """Every accept and reject on this application, including earlier versions and the original actor."""
    rows = []
    seen = set()

    def add(event: dict, version=None) -> None:
        action = str(event.get("action") or event.get("decision") or "")
        if action not in {"ACCEPT", "REJECT"}:
            return
        by = str(event.get("by") or event.get("performedBy") or "")
        at = str(event.get("at") or "")
        cycle = event.get("cycle") or ""
        stamp = (cycle, action, at, by, version or event.get("version") or "")
        if stamp in seen:
            return
        seen.add(stamp)
        rows.append(
            {
                "at": at,
                "action": action,
                "by": by,
                "performedBy": by,
                "currentOwner": _account_owner(directory, by),
                "reason": event.get("reason") or "",
                "cycle": cycle,
                "version": version or event.get("version") or "",
            }
        )

    for event in case.get("history") or []:
        if isinstance(event, dict):
            add(event, case.get("version"))
    for version in case.get("versions") or []:
        if not isinstance(version, dict):
            continue
        for event in version.get("history") or []:
            if isinstance(event, dict):
                add(event, version.get("version"))
        for name, vote in (version.get("votes") or {}).items():
            if isinstance(vote, dict):
                add(
                    {
                        "action": vote.get("decision"),
                        "by": vote.get("performedBy") or name,
                        "at": vote.get("at"),
                        "reason": vote.get("reason"),
                        "cycle": version.get("cycle"),
                    },
                    version.get("version"),
                )
    for name, vote in (case.get("votes") or {}).items():
        if isinstance(vote, dict):
            add(
                {
                    "action": vote.get("decision"),
                    "by": vote.get("performedBy") or name,
                    "at": vote.get("at"),
                    "reason": vote.get("reason"),
                    "cycle": case.get("cycle"),
                },
                case.get("version"),
            )
    rows.sort(key=lambda row: (str(row.get("at") or ""), str(row.get("by") or "")))
    return rows


def admin_actions(cases: dict, directory: dict, username: str, kind: str) -> list[dict]:
    """Application rows for one admin. Accepted and rejected counts stay with the same account after a rename."""
    admin = find_admin(directory, username)
    if admin is None:
        raise ValueError(f"No admin account named {username}")
    aliases = admin_aliases(admin)
    current = str(admin.get("username") or "")
    current_name = str(admin.get("name") or current)
    wanted = str(kind or "").strip().lower()
    if wanted not in {"accepted", "rejected", "pending"}:
        raise ValueError("kind must be accepted, rejected, or pending")
    rows = []
    seen = set()

    def detail(case: dict, performed_by: str, at: str, decision: str) -> dict:
        return {
            "applicationId": case.get("applicationId") or case.get("application_id") or "",
            "status": case.get("status") or "",
            "performedBy": performed_by,
            "originallyPerformedBy": performed_by,
            "currentAdmin": current,
            "currentAdminName": current_name,
            "accountOwner": current,
            "at": at,
            "decision": decision,
            "history": approval_history(case, directory),
        }

    for case in (cases or {}).values():
        if not isinstance(case, dict):
            continue
        application_id = case.get("applicationId") or case.get("application_id") or ""
        status = case.get("status") or ""
        if wanted == "pending":
            if status != "PENDING":
                continue
            _key, vote = _vote_for(case.get("votes") or {}, aliases)
            if vote:
                continue
            rows.append(detail(case, "", case.get("updatedAt") or case.get("openedAt") or "", "PENDING"))
            continue
        decision = "ACCEPT" if wanted == "accepted" else "REJECT"
        found_history = False
        for event in _history_actions(case):
            if event.get("action") != decision or str(event.get("by") or "") not in aliases:
                continue
            found_history = True
            stamp = (application_id, event.get("cycle") or case.get("cycle") or 1, decision)
            if stamp in seen:
                continue
            seen.add(stamp)
            rows.append(detail(case, event.get("by") or "", event.get("at") or "", decision))
        if found_history:
            continue
        vote_groups = [(case.get("cycle") or 1, case.get("votes") or {})]
        for version in case.get("versions") or []:
            if isinstance(version, dict):
                vote_groups.append((version.get("cycle") or version.get("version") or 1, version.get("votes") or {}))
        for cycle, votes in vote_groups:
            _key, vote = _vote_for(votes, aliases)
            if not vote or vote.get("decision") != decision:
                continue
            stamp = (application_id, cycle, decision)
            if stamp in seen:
                continue
            seen.add(stamp)
            rows.append(detail(case, vote.get("performedBy") or _key or "", vote.get("at") or "", decision))
    rows.sort(key=lambda row: (row.get("at") or "", row.get("applicationId") or ""))
    return rows


def admin_counts(cases: dict, directory: dict) -> list[dict]:
    shown = []
    for row in public_accounts(directory):
        if row.get("role") != "admin":
            continue
        item = dict(row)
        item["accepted"] = len(admin_actions(cases, directory, row["username"], "accepted"))
        item["rejected"] = len(admin_actions(cases, directory, row["username"], "rejected"))
        item["pending"] = len(admin_actions(cases, directory, row["username"], "pending"))
        shown.append(item)
    return shown


def rekey_admin_cases(cases: dict, old_username: str, new_username: str) -> dict:
    """Move current vote keys to the new login. History keeps the original performer."""
    old = str(old_username or "").strip()
    new = str(new_username or "").strip()
    if not old or not new or old == new:
        return cases
    updated = {}
    for application_id, case in (cases or {}).items():
        if not isinstance(case, dict):
            updated[application_id] = case
            continue
        updated[application_id] = _rekey_case(case, old, new)
    return updated


def repair_admin_cases(cases: dict, directory: dict) -> dict:
    """Move leftover votes from earlier user ids onto the current admin login."""
    updated = dict(cases or {})
    for admin in (directory or {}).get("admins") or []:
        if not isinstance(admin, dict):
            continue
        current = str(admin.get("username") or "").strip()
        for previous in admin_aliases(admin):
            if previous and current and previous != current:
                updated = rekey_admin_cases(updated, previous, current)
    return updated


def votes_for_current_admins(votes: dict, directory: dict) -> dict:
    """Show each vote under the admin's current user id. performedBy stays the original actor."""
    shown = {}
    claimed = set()
    for admin in (directory or {}).get("admins") or []:
        if not isinstance(admin, dict):
            continue
        current = str(admin.get("username") or "").strip()
        if not current:
            continue
        key, vote = _vote_for(votes or {}, admin_aliases(admin))
        if not vote:
            continue
        item = dict(vote)
        item.setdefault("performedBy", key or current)
        shown[current] = item
        claimed.update(admin_aliases(admin))
    for name, vote in (votes or {}).items():
        if name not in claimed and name not in shown:
            shown[name] = vote
    return shown


def _rekey_case(case: dict, old: str, new: str) -> dict:
    changed = dict(case)
    changed["votes"] = _rekey_votes(case.get("votes") or {}, old, new)
    versions = []
    for version in case.get("versions") or []:
        if isinstance(version, dict):
            item = dict(version)
            item["votes"] = _rekey_votes(version.get("votes") or {}, old, new)
            versions.append(item)
        else:
            versions.append(version)
    if "versions" in case:
        changed["versions"] = versions
    return changed


def _rekey_votes(votes: dict, old: str, new: str) -> dict:
    moved = dict(votes or {})
    vote = moved.pop(old, None)
    if isinstance(vote, dict):
        kept = dict(vote)
        kept.setdefault("performedBy", old)
        if new in moved and isinstance(moved[new], dict):
            return moved
        moved[new] = kept
    return moved


def history_entries(entries: list | None, admin: str = "", aliases: list[str] | None = None) -> list[dict]:
    """Audit rows for the Super Admin dashboard: who, which admin, old value, new value."""
    wanted = str(admin or "").strip()
    names = {wanted} if wanted else set()
    for item in aliases or []:
        name = str(item or "").strip()
        if name:
            names.add(name)
    rows = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        shown = present_history(entry)
        if names and shown["admin"] not in names and shown["target"] not in names:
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


def update_login(directory: dict, role: str, username: str, new_username: str, password: str, name: str | None = None) -> dict:
    role = role.strip().lower()
    if role not in {"operator", "superadmin", "admin"}:
        raise ValueError("role must be operator, admin, or superadmin")
    current = username.strip()
    renamed = (new_username or username).strip()
    secret = password.strip()
    if not current or not renamed:
        raise ValueError("username is required")
    updated = {
        "operator": dict(directory["operator"]),
        "superadmin": dict(directory["superadmin"]),
        "admins": [dict(row) for row in directory.get("admins") or [] if isinstance(row, dict)],
    }
    ensure_profiles(updated)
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
    if role == "admin" and renamed != current:
        previous = [str(item) for item in match.get("previousUsernames") or [] if str(item).strip()]
        if current not in previous:
            previous.append(current)
        match["previousUsernames"] = previous
    match["username"] = renamed
    if secret:
        match["password"] = secret
    elif not str(match.get("password") or "").strip():
        raise ValueError("password is required")
    if role == "admin" and name is not None and str(name).strip():
        match["name"] = str(name).strip()
    return updated
