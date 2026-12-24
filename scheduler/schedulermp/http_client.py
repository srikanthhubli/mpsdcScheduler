from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import ssl
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from schedulermp.dailylog import append_call_row

log = logging.getLogger("schedulermp.http")
_call_lock = threading.Lock()
_last_call_finished = 0.0
_DNS_PROBE_SEC = 8
_DNS_FAIL_WAIT_SEC = 0.2
_PROXY_ENV = ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")

_SECRET_QUERY = ("key", "token", "password", "secret")

def _ca_candidates() -> list[str]:
    configured = os.environ.get("SSL_CA_FILE", "")
    names = [configured] if configured else []
    names.extend(
        [
            "/etc/pki/tls/certs/ca-bundle.crt",
            "/etc/pki/tls/cert.pem",
            "/etc/ssl/certs/ca-certificates.crt",
            "/etc/ssl/cert.pem",
        ]
    )
    found = []
    for path in names:
        if path and path not in found and os.path.isfile(path):
            found.append(path)
    return found


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    # Curl on the SDC host trusts the system bundle. Python's default store on
    # that host does not include the same issuer, which fails as CERTIFICATE_VERIFY_FAILED.
    for path in _ca_candidates():
        try:
            context.load_verify_locations(cafile=path)
            log.info("using CA bundle %s", path)
            break
        except ssl.SSLError:
            log.warning("could not load CA bundle %s", path)
    # mpbsp-uat.mp.gov.in negotiates legacy TLS renegotiation. OpenSSL 3 rejects it
    # unless this option is set, which surfaces as a browser "Failed to fetch".
    legacy = getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
    if legacy:
        context.options |= legacy
    return context


def _proxy_in_use() -> bool:
    return any(os.environ.get(name) for name in _PROXY_ENV)


def _proxy_applies(url: str) -> bool:
    if not _proxy_in_use():
        return False
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return False
    no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    for item in no_proxy.split(","):
        token = item.strip().lower().lstrip(".")
        if token and (host == token or host.endswith("." + token)):
            return False
    return True


class ApiError(Exception):
    def __init__(self, status: int, message: str, body: Any = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.body = body
        self.retryable = retryable


def error_text(body: Any) -> str:
    if isinstance(body, dict):
        for key in ("error", "message", "error_code"):
            value = body.get(key)
            if isinstance(value, str) and value:
                return _plain_error(value)
        return _plain_error(json.dumps(body, ensure_ascii=False)[:500])
    if body is None:
        return ""
    return _plain_error(str(body)[:500])


def _plain_error(text: str) -> str:
    lowered = text.lower()
    if "<html" not in lowered and "<!doctype" not in lowered and "<title>" not in lowered:
        return text
    if "forbidden" in lowered or "403" in lowered:
        return "Forbidden. The gateway blocked this call before the blockchain API handled it."
    if "unauthorized" in lowered or "401" in lowered:
        return "Unauthorized"
    return "The gateway returned an HTML error page instead of JSON."


def is_missing(status: int, body: Any) -> bool:
    text = error_text(body).lower()
    if status == 404:
        return True
    return "not found" in text or "does not exist" in text or "record_not_found" in text


def is_duplicate(status: int, body: Any) -> bool:
    text = error_text(body).lower()
    code = ""
    if isinstance(body, dict):
        code = str(body.get("code") or "").upper()
    # An existing application is "already exists". An owner registered again on the
    # same application is "already registered" with code DUPLICATE_OWNER. Both are HTTP 400.
    return (
        "already exists" in text
        or "already exist" in text
        or "already registered" in text
        or code == "DUPLICATE_OWNER"
        or status == 409
    )


def safe_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    query = []
    for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        if any(word in key.lower() for word in _SECRET_QUERY):
            query.append((key, "***"))
        else:
            query.append((key, value))
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query), ""))


class HttpClient:
    def __init__(self, base_url: str, timeout: int, headers: dict[str, str] | None = None, name: str = "API"):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.headers = headers or {}
        self.name = name
        self._ssl = _ssl_context()
        self._pool = _KeepAlivePool()

    def request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        body: dict | None = None,
        extra_headers: dict | None = None,
        retries: int = 2,
    ) -> tuple[int, Any]:
        url = self.base_url + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None and v != ""}
            if clean:
                url = url + "?" + urllib.parse.urlencode(clean, doseq=True)
        data = None
        headers = {"Accept": "application/json", "X-Request-ID": str(uuid.uuid4()), **self.headers}
        if extra_headers:
            headers.update(extra_headers)
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        attempt = 0
        target = safe_url(url)
        while True:
            log.info("%s %s %s waiting, timeout %ss", self.name, method, target, self.timeout)
            gap_ms = _gap_ms()
            dns_probe = _DnsProbe(url)
            call_started = time.monotonic()
            try:
                status, raw = self._open(method, url, data, headers)
                elapsed = int((time.monotonic() - call_started) * 1000)
                dns_ms, dns_error = dns_probe.result()
                if status >= 400:
                    parsed = _parse_body(raw)
                    retryable = status in {429, 500, 502, 503, 504}
                    detail = error_text(parsed) or str(status)
                    expected = is_duplicate(status, parsed) or is_missing(status, parsed)
                    if retryable and not expected and attempt < retries:
                        attempt += 1
                        _record_call(self.name, method, url, dns_ms, elapsed, gap_ms, str(status), f"retry {attempt}: {detail}")
                        log.info("%s %s %s HTTP %s, retry %s: %s", self.name, method, target, status, attempt, detail)
                        time.sleep(min(2 ** attempt, 8))
                        continue
                    _record_call(self.name, method, url, dns_ms, elapsed, gap_ms, str(status), detail)
                    if expected:
                        log.debug("%s %s %s HTTP %s: %s", self.name, method, target, status, detail)
                    else:
                        log.warning("%s %s %s HTTP %s: %s", self.name, method, target, status, detail)
                    raise ApiError(status, f"{self.name} HTTP {status}: {detail}", parsed, retryable)
                if dns_error:
                    log.warning("%s %s %s DNS %s: %s", self.name, method, target, _both_ms(dns_ms), dns_error)
                _record_call(self.name, method, url, dns_ms, elapsed, gap_ms, str(status), dns_error)
                if not raw:
                    log.info("%s %s %s %s %s", self.name, method, target, status, _both_ms(elapsed))
                    return status, {}
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    log.warning("%s %s %s returned a body that is not JSON", self.name, method, target)
                    raise ApiError(
                        status,
                        f"{self.name} returned a body that is not JSON",
                        {"error": raw[:500]},
                        False,
                    )
                log.info("%s %s %s %s %s dns %s", self.name, method, target, status, _both_ms(elapsed), _both_ms(dns_ms))
                return status, parsed
            except ApiError:
                raise
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                parsed = _parse_body(raw)
                retryable = exc.code in {429, 500, 502, 503, 504}
                detail = error_text(parsed) or str(exc.reason)
                expected = is_duplicate(exc.code, parsed) or is_missing(exc.code, parsed)
                elapsed = int((time.monotonic() - call_started) * 1000)
                dns_ms, dns_error = dns_probe.result()
                if retryable and not expected and attempt < retries:
                    attempt += 1
                    _record_call(self.name, method, url, dns_ms, elapsed, gap_ms, str(exc.code), f"retry {attempt}: {detail}")
                    log.info("%s %s %s HTTP %s, retry %s: %s", self.name, method, target, exc.code, attempt, detail)
                    time.sleep(min(2 ** attempt, 8))
                    continue
                _record_call(self.name, method, url, dns_ms, elapsed, gap_ms, str(exc.code), detail)
                if expected:
                    log.debug("%s %s %s HTTP %s: %s", self.name, method, target, exc.code, detail)
                else:
                    log.warning("%s %s %s HTTP %s: %s", self.name, method, target, exc.code, detail)
                raise ApiError(exc.code, f"{self.name} HTTP {exc.code}: {detail}", parsed, retryable) from exc
            except urllib.error.URLError as exc:
                elapsed = int((time.monotonic() - call_started) * 1000)
                dns_ms, dns_error = dns_probe.result(wait=True)
                fail = "DNS" if dns_error else _fail_status(exc.reason)
                _record_call(self.name, method, url, dns_ms, elapsed, gap_ms, fail, str(exc.reason))
                if attempt < retries:
                    attempt += 1
                    log.info("%s %s %s connection failed, retry %s: %s", self.name, method, target, attempt, exc.reason)
                    time.sleep(min(2 ** attempt, 8))
                    continue
                log.warning("%s %s %s connection failed: %s", self.name, method, target, exc.reason)
                raise ApiError(0, f"{self.name} connection failed: {exc.reason}", None, True) from exc
            except (TimeoutError, ConnectionError, OSError, http.client.HTTPException) as exc:
                # A reset while reading the status line is not an HTTPError or URLError.
                elapsed = int((time.monotonic() - call_started) * 1000)
                dns_ms, dns_error = dns_probe.result(wait=True)
                fail = "DNS" if dns_error else _fail_status(exc)
                _record_call(self.name, method, url, dns_ms, elapsed, gap_ms, fail, str(exc))
                if attempt < retries:
                    attempt += 1
                    log.info("%s %s %s connection failed, retry %s: %s", self.name, method, target, attempt, exc)
                    time.sleep(min(2 ** attempt, 8))
                    continue
                log.warning("%s %s %s connection failed: %s", self.name, method, target, exc)
                raise ApiError(0, f"{self.name} connection failed: {exc}", None, True) from exc

    def _open(self, method: str, url: str, data: bytes | None, headers: dict[str, str]) -> tuple[int, str]:
        if _proxy_applies(url):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl) as resp:
                return resp.status, resp.read().decode("utf-8")
        return self._pool.request(method, url, data, headers, self.timeout, self._ssl)


class _KeepAlivePool:
    """Reuse one HTTP connection per thread. urllib opens a new TLS session on every call."""

    def __init__(self):
        self._local = threading.local()

    def request(
        self,
        method: str,
        url: str,
        data: bytes | None,
        headers: dict[str, str],
        timeout: int,
        context: ssl.SSLContext,
    ) -> tuple[int, str]:
        try:
            return self._once(method, url, data, headers, timeout, context)
        except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected, http.client.CannotSendRequest):
            self.close()
            return self._once(method, url, data, headers, timeout, context)

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        self._local.conn = None
        self._local.key = None

    def _once(
        self,
        method: str,
        url: str,
        data: bytes | None,
        headers: dict[str, str],
        timeout: int,
        context: ssl.SSLContext,
    ) -> tuple[int, str]:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        scheme = parsed.scheme or "https"
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = path + "?" + parsed.query
        key = (scheme, host, port)
        conn = getattr(self._local, "conn", None)
        if conn is None or getattr(self._local, "key", None) != key:
            self.close()
            if scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            self._local.conn = conn
            self._local.key = key
        else:
            conn.timeout = timeout
        send_headers = dict(headers)
        send_headers["Connection"] = "keep-alive"
        conn.request(method, path, body=data, headers=send_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        status = resp.status
        if resp.will_close:
            self.close()
        return status, raw


def _parse_body(raw: str) -> Any:
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {"error": raw[:500]}


class _DnsProbe:
    """Time a name lookup beside the HTTP call. The addresses are not used to connect."""

    def __init__(self, url: str):
        self._url = url
        self._started = time.monotonic()
        self._result: dict[str, Any] = {}
        self._worker = threading.Thread(target=self._lookup, name="dns-probe", daemon=True)
        self._worker.start()

    def _lookup(self) -> None:
        parsed = urllib.parse.urlsplit(self._url)
        host = parsed.hostname or ""
        if not host:
            self._result["error"] = ""
            self._result["ms"] = int((time.monotonic() - self._started) * 1000)
            return
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            self._result["error"] = ""
        except OSError as exc:
            self._result["error"] = str(exc)
        finally:
            self._result["ms"] = int((time.monotonic() - self._started) * 1000)

    def result(self, wait: bool = False) -> tuple[int, str]:
        # A finished HTTP call must not wait on the probe. The old 8s join added
        # that wait to every request when the lookup was slow.
        if wait:
            self._worker.join(_DNS_FAIL_WAIT_SEC)
        if self._worker.is_alive():
            if wait:
                elapsed = int((time.monotonic() - self._started) * 1000)
                return elapsed, "DNS lookup timed out"
            return 0, ""
        return int(self._result.get("ms") or 0), str(self._result.get("error") or "")


def _dns_ms(url: str) -> tuple[int, str]:
    """Time a name lookup. The addresses are not used to open the connection."""
    return _DnsProbe(url).result(wait=True)


def _both_ms(ms: int) -> str:
    value = int(ms)
    return f"{value} ms ({value / 1000:.3f} s)"


def _fail_status(reason: Any) -> str:
    text = str(reason).lower()
    errno = getattr(reason, "errno", None)
    if errno in {-2, -3} or "name or service not known" in text or "temporary failure in name resolution" in text:
        return "DNS"
    if "nodename nor servname" in text or "no address associated" in text:
        return "DNS"
    if isinstance(reason, TimeoutError) or "timed out" in text or "timeout" in text:
        return "TIMEOUT"
    return "CONNECTION"


def _clip(text: str, width: int) -> str:
    value = " ".join(str(text).split())
    if len(value) <= width:
        return value
    if width <= 3:
        return value[:width]
    return value[: width - 3] + "..."


def format_call_row(
    when: str,
    service: str,
    method: str,
    host: str,
    path: str,
    dns_ms: int,
    call_ms: int,
    gap_ms: int,
    status: str,
    detail: str,
) -> str:
    from schedulermp.dailylog import format_call_table_row

    return format_call_table_row(when, service, method, host, path, dns_ms, call_ms, gap_ms, status, detail)


def _gap_ms() -> int:
    with _call_lock:
        if _last_call_finished <= 0:
            return 0
        gap = int((time.monotonic() - _last_call_finished) * 1000)
        return gap if gap > 0 else 0


def _record_call(
    service: str,
    method: str,
    url: str,
    dns_ms: int,
    call_ms: int,
    gap_ms: int,
    status: str,
    detail: str,
) -> None:
    global _last_call_finished
    with _call_lock:
        _last_call_finished = time.monotonic()
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    path = parsed.path or "/"
    if parsed.query:
        path = path + "?" + parsed.query
    from schedulermp.timing import note_call

    finished = time.monotonic()
    note_call(service, method, path, call_ms, status, finished - (call_ms / 1000), finished, dns_ms)
    shown = detail
    if dns_ms >= 1000 and not shown:
        shown = "slow DNS"
    row = format_call_row(
        time.strftime("%Y-%m-%d %H:%M:%S"),
        service,
        method,
        host,
        path,
        dns_ms,
        call_ms,
        gap_ms,
        status,
        shown,
    )
    append_call_row(row)
    log.info("call %s", row)
