from __future__ import annotations

import urllib.parse
import logging
from concurrent.futures import ThreadPoolExecutor

from schedulermp.config import Settings
from schedulermp.http_client import ApiError, HttpClient, error_text, is_duplicate, is_missing
from schedulermp.timing import submit_copied

log = logging.getLogger("schedulermp.chain")


class ChainClient:
    """MP-TDR legacy blockchain APIs. Writes are the four business endpoints."""

    def __init__(self, settings: Settings):
        headers = {}
        if settings.blockchain_api_key:
            headers["X-API-Key"] = settings.blockchain_api_key
        self.http = HttpClient(settings.blockchain_base_url, settings.http_timeout_sec, headers, name="Blockchain")
        self.settings = settings
        self.dry_run = settings.dry_run

    def _target(self) -> dict:
        return {
            "channel": self.settings.channel,
            "org": self.settings.org,
            "peer": self.settings.peer,
        }

    def get_drc(self, certificate_no: str) -> tuple[int, dict, str]:
        """Legacy GetDRCDetails keeps owner_from and owner_to. The v1.4 read omits them."""
        encoded = urllib.parse.quote(certificate_no, safe="/")
        legacy = "GET /Agency/GetDRCDetails"
        current = "GET /api/tdr/drcs/{certificateNo}"
        legacy_read, current_read = _read_together(
            self,
            ("/Agency/GetDRCDetails", {"certificateNumber": certificate_no}),
            (f"/api/tdr/drcs/{encoded}", {}),
        )
        if _usable(legacy_read):
            return legacy_read[0], legacy_read[1], legacy
        if _usable(current_read):
            return current_read[0], current_read[1], current
        status, body = _missing_or_error(legacy_read, current_read)
        return status, body, f"{legacy}, {current}"

    def get_owner(self, owner_id: str, application_id: str) -> tuple[int, dict, str]:
        """GET /api/tdr/owners/{ownerId}, then legacy GetOwnerDetails."""
        encoded = urllib.parse.quote(str(owner_id), safe="")
        current = "GET /api/tdr/owners/{ownerId}"
        legacy = "GET /Agency/GetOwnerDetails"
        current_read, legacy_read = _read_together(
            self,
            (f"/api/tdr/owners/{encoded}", {}),
            ("/Agency/GetOwnerDetails", {"owner_id": owner_id, "applicationid": application_id}),
        )
        if _usable(current_read):
            return current_read[0], current_read[1], current
        if _usable(legacy_read):
            return legacy_read[0], legacy_read[1], legacy
        status, body = _missing_or_error(current_read, legacy_read)
        return status, body, f"{current}, {legacy}"

    def get(self, path: str, params: dict | None = None) -> tuple[int, dict]:
        query = {**(params or {}), **self._target()}
        try:
            status, body = self.http.request("GET", path, query, retries=2)
            return status, body if isinstance(body, dict) else {"data": body}
        except ApiError as exc:
            if is_missing(exc.status, exc.body):
                return exc.status or 404, exc.body if isinstance(exc.body, dict) else {"error": exc.message}
            raise

    def post(self, path: str, body: dict) -> dict:
        payload = {**body, "changeMeta": self._change_meta()}
        if self.dry_run:
            return {"dry_run": True, "path": path, "transactionId": "dry-run"}
        try:
            _status, response = self.http.request("POST", path, self._target(), payload, retries=3)
            return response if isinstance(response, dict) else {"data": response}
        except ApiError as exc:
            if is_duplicate(exc.status, exc.body):
                stored = exc.body if isinstance(exc.body, dict) else {}
                log.info("blockchain %s already stored: %s", path, error_text(exc.body))
                return {**stored, "duplicate": True, "error": error_text(exc.body)}
            raise

    def put(self, path: str, body: dict) -> dict:
        payload = {**body, "changeMeta": self._change_meta()}
        _status, response = self.http.request("PUT", path, self._target(), payload, retries=3)
        return response if isinstance(response, dict) else {"data": response}

    def apply_correction(
        self,
        application_id: str,
        project_name: str = "",
        agency_name: str = "",
        owner_id: str = "",
        owner_name: str = "",
    ) -> dict:
        """Write TDR values onto an application the legacy insert refused to overwrite."""
        patch: dict = {"applicationID": application_id}
        if project_name:
            patch["project"] = {"projectName": project_name}
            patch["projectName"] = project_name
            patch["project_name"] = project_name
        if agency_name:
            patch["agency"] = {"agencyName": agency_name}
            patch["agencyName"] = agency_name
        if owner_id and owner_name:
            status, current = self.get(f"/tdr/applications/{urllib.parse.quote(application_id, safe='')}")
            app = _application_record(current)
            if not app:
                raise ApiError(status or 0, "application was not returned for the owner correction", current, False)
            _rename_owner(app, str(owner_id), owner_name)
            for key in ("owners", "landRecords", "plotRecords", "generatingAreaRequest", "form1"):
                if key in app:
                    patch[key] = app[key]
        log.info(
            "blockchain correction %s project=%s owner=%s name=%s",
            application_id,
            project_name or "-",
            owner_id or "-",
            owner_name or "-",
        )
        return self.put("/tdr/applications", {"application": patch})

    def _change_meta(self) -> dict:
        return {
            "changedBy": self.settings.changed_by,
            "changedByName": "TDR Scheduler",
            "changedByRole": "INTEGRATION",
            "deviceType": "server",
            "deviceName": "schedulerMP",
            "appVersion": "1.0.0",
            "remarks": "TDR phase sync",
        }


def _read_together(chain: "ChainClient", first: tuple, second: tuple) -> tuple:
    """Read the primary and fallback endpoints together so a miss does not add another wait."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = submit_copied(pool, _safe_get, chain, first[0], first[1])
        second_future = submit_copied(pool, _safe_get, chain, second[0], second[1])
        return first_future.result(), second_future.result()


def _safe_get(chain: "ChainClient", path: str, params: dict) -> tuple:
    try:
        status, body = chain.get(path, params)
        return status, body, None
    except ApiError as exc:
        return exc.status or 0, exc.body if isinstance(exc.body, dict) else {"error": exc.message}, exc


def _usable(read: tuple) -> bool:
    status, body, error = read
    return error is None and status < 400 and not is_missing(status, body)


def _missing_or_error(first: tuple, second: tuple) -> tuple[int, dict]:
    for status, body, error in (first, second):
        if error is None and is_missing(status, body):
            return status, body
    for _status, _body, error in (first, second):
        if error is not None:
            raise error
    return first[0], first[1]


def _application_record(body: dict) -> dict:
    if not isinstance(body, dict):
        return {}
    data = body.get("data")
    if isinstance(data, dict):
        nested = data.get("application")
        if isinstance(nested, dict):
            return nested
        if data.get("applicationID") or data.get("owners") or data.get("project"):
            return data
    nested = body.get("application")
    if isinstance(nested, dict):
        return nested
    if body.get("applicationID") or body.get("owners") or body.get("project"):
        return body
    return {}


def _rename_owner(node, owner_id: str, owner_name: str) -> None:
    if isinstance(node, dict):
        ident = str(node.get("owner_id") or node.get("ownerID") or "").strip()
        if ident == owner_id:
            node["name"] = owner_name
            node["owner_name"] = owner_name
            node["ownernm"] = owner_name
        for value in node.values():
            _rename_owner(value, owner_id, owner_name)
    elif isinstance(node, list):
        for item in node:
            _rename_owner(item, owner_id, owner_name)


def tx_id(response: dict | None) -> str:
    if not isinstance(response, dict):
        return ""
    for key in ("transactionId", "txId", "blockchain_tx_id", "blockchainTxID"):
        value = response.get(key)
        if isinstance(value, str) and value:
            return value
    data = response.get("data")
    if isinstance(data, dict):
        return tx_id(data)
    return ""
