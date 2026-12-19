"""``GET /api/v1/runtime/secrets``, conditional on the last ETag.

``RuntimeApi`` builds requests and reads responses without doing I/O, so the
sync and async SDKs share it and drive their own retries. A ``Transport``
does one HTTP exchange; the default one uses urllib.
"""

from __future__ import annotations

import errno
import http.client
import json
import random
import socket
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Literal
from urllib.parse import urlsplit

from dopbase._http.snapshot import RuntimeSnapshot, validate_snapshot
from dopbase.errors import (
    DopbaseAuthError,
    DopbaseError,
    DopbaseIssue,
    DopbaseNetworkError,
    DopbaseScopeError,
    DopbaseServerError,
    DopbaseUnsupportedServerError,
    DopbaseValidationError,
    is_availability_error,
)

# The CLI caps runtime responses at the same size.
MAX_BODY_BYTES = 4 * 1024 * 1024
_MAX_ERROR_BODY_BYTES = 64 * 1024
_MAX_RETRY_AFTER = 5.0
_CHUNK = 64 * 1024
_LOCAL_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True, slots=True)
class HttpRequest:
    url: str
    headers: Mapping[str, str]
    timeout: float
    """Seconds for the whole exchange, body included."""
    max_body: int
    """Read at most one byte past this; a longer body is refused anyway."""


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    """Lowercase names."""
    body: bytes = b""


Transport = Callable[[HttpRequest], HttpResponse]
"""One HTTP exchange. Raise ``OSError`` (or anything else) when the server can't be reached."""


@dataclass(frozen=True, slots=True)
class FetchResult:
    status: Literal["fetched", "unchanged"]
    etag: str | None
    snapshot: RuntimeSnapshot | None = None
    request_id: str | None = None


class RuntimeApi:
    def __init__(
        self,
        *,
        endpoint: str,
        base_url: str,
        token: str,
        timeout: float,
        retries: int,
        user_agent: str,
    ) -> None:
        self._endpoint = endpoint
        self._base_url = base_url
        self._token = token
        self._timeout = timeout
        self._user_agent = user_agent
        self.retries = retries

    def __repr__(self) -> str:
        return f"RuntimeApi({self._base_url!r})"

    def request(self, etag: str | None) -> HttpRequest:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": self._user_agent,
        }
        if etag:
            headers["If-None-Match"] = etag
        return HttpRequest(self._endpoint, headers, self._timeout, MAX_BODY_BYTES)

    def retry_delay(self, error: DopbaseError, attempt: int) -> float | None:
        """Seconds to wait before the next attempt, or ``None`` to give up."""
        if attempt >= self.retries or not is_availability_error(error):
            return None
        retry_after = getattr(error, "retry_after", None)
        if retry_after is not None:
            return None if retry_after > _MAX_RETRY_AFTER else retry_after
        return _backoff(attempt)

    def aborted(self) -> DopbaseNetworkError:
        return DopbaseNetworkError(
            f"The request to Dopbase at {self._base_url} was cancelled.", code="ABORTED"
        )

    def network_error(self, reason: BaseException) -> DopbaseNetworkError:
        reason = _unwrap(reason)
        code = _network_code(reason)
        if code == "TIMEOUT":
            message = (
                f"Dopbase at {self._base_url} didn't answer within "
                f"{round(self._timeout * 1000)} ms.\n"
                "Check that DOPBASE_SERVER is right, or raise `timeout`."
            )
        else:
            message = _describe_failure(code, reason, self._base_url)
        error = DopbaseNetworkError(message, code=code)
        # The runtime's reason without its frames, which only point into urllib.
        error.__cause__ = reason.with_traceback(None)
        error.__suppress_context__ = True
        return error

    def interpret(self, response: HttpResponse, etag: str | None) -> FetchResult:
        headers = response.headers
        request_id = headers.get("x-request-id") or None
        response_etag = headers.get("etag")
        status = response.status
        if status == 304:
            return FetchResult("unchanged", response_etag or etag, request_id=request_id)
        if 300 <= status < 400:
            raise DopbaseError(
                f"Dopbase at {self._base_url} answered with a redirect, which the SDK refuses. "
                "Check DOPBASE_SERVER.",
                code="REDIRECT_REFUSED",
                status=status,
                request_id=request_id,
            )
        if not 200 <= status < 300:
            raise self._error_for(response, request_id)

        if _declared_length(headers) > MAX_BODY_BYTES or len(response.body) > MAX_BODY_BYTES:
            raise _too_large(MAX_BODY_BYTES, request_id)
        try:
            envelope = json.loads(response.body)
        except ValueError:
            envelope = _NOT_JSON
        if envelope is _NOT_JSON:
            # Usually a web page: a base path in DOPBASE_SERVER that the server's console answers.
            raise _invalid(
                f"the body is not JSON. Check that DOPBASE_SERVER ({self._base_url}) "
                "points at the Dopbase server.",
                request_id,
            )
        if not isinstance(envelope, dict) or envelope.get("success") is not True:
            raise _invalid("success is not true.", request_id)
        return FetchResult(
            "fetched",
            response_etag,
            validate_snapshot(envelope.get("data"), request_id),
            request_id,
        )

    def _error_for(self, response: HttpResponse, request_id: str | None) -> DopbaseError:
        status = response.status
        pairs: list[tuple[str, str]] = []
        try:
            body = json.loads(response.body[:_MAX_ERROR_BODY_BYTES])
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            pairs = [(k, v) for k, v in error.items() if isinstance(v, str)]
        code = pairs[0][0] if pairs else f"HTTP_{status}"
        server_message = "; ".join(f"{key}: {message}" for key, message in pairs)
        said = f" ({server_message})" if server_message else ""

        def make(kind: type[DopbaseError], message: str) -> DopbaseError:
            return kind(message, code=code, status=status, request_id=request_id)

        if status == 401:
            return make(
                DopbaseAuthError,
                f"Dopbase refused the runner token: it's missing, revoked or expired{said}.",
            )
        if status == 403 and code == "TOKEN_SCOPE_INVALID":
            return make(
                DopbaseScopeError,
                f"The runner token doesn't belong to the environment in DOPBASE_ENV{said}.",
            )
        if status == 403 and code == "RUNNER_TOKEN_REQUIRED":
            return make(
                DopbaseAuthError,
                f"Dopbase refused the token: it needs a runner token{said}.",
            )
        if status == 403:
            return make(
                DopbaseAuthError,
                f"Dopbase refused the runner token access to its environment{said}.",
            )
        if status == 404:
            return make(
                DopbaseUnsupportedServerError,
                f"Dopbase at {self._base_url} has no /api/v1/runtime/secrets. Upgrade the server "
                "to a release with the runtime gate, or check DOPBASE_SERVER.",
            )
        if status in (408, 429) or status >= 500:
            server_error = DopbaseServerError(
                f"Dopbase at {self._base_url} returned {status}{said}.",
                code=code,
                status=status,
                request_id=request_id,
            )
            server_error.retry_after = _parse_retry_after(response.headers.get("retry-after"))
            return server_error
        return make(DopbaseError, f"Dopbase at {self._base_url} returned {status}{said}.")


_NOT_JSON = object()


def attempt(api: RuntimeApi, transport: Transport, etag: str | None) -> FetchResult:
    """One blocking request. Shared by the sync SDK and, in a thread, the async one."""
    request = api.request(etag)
    reason: BaseException | None = None
    try:
        response = transport(request)
    except DopbaseError:
        raise
    except Exception as exc:
        reason = exc
    # Raised here, not in the except block, so the error carries no __context__.
    if reason is not None:
        raise api.network_error(reason)
    return api.interpret(response, etag)


def urllib_transport(request: HttpRequest) -> HttpResponse:
    """The default transport. Refuses redirects, honours ``*_PROXY``, caps the body."""
    deadline = time.monotonic() + request.timeout
    # The URL is the endpoint built from a checked DOPBASE_SERVER: https, or http on localhost.
    http_request = urllib.request.Request(request.url, headers=dict(request.headers))  # noqa: S310
    try:
        response = _OPENER.open(http_request, timeout=request.timeout)
    except urllib.error.HTTPError as error:
        # 304, 3xx (redirects are refused below) and every error status land here.
        try:
            body = _read(error, request.max_body, deadline) if error.fp is not None else b""
            return HttpResponse(error.code, _lower(error.headers), body)
        finally:
            error.close()
    with response:
        headers = _lower(response.headers)
        if _declared_length(headers) > request.max_body:
            return HttpResponse(response.status, headers, b"")
        return HttpResponse(response.status, headers, _read(response, request.max_body, deadline))


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    # urllib would follow a redirect and send the Authorization header along.
    # Returning None leaves the 3xx to the default handler, which raises it.
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


# Private, never installed globally, so the app's own urllib calls are unaffected.
_OPENER = urllib.request.build_opener(_RefuseRedirects)


def _read(source: object, limit: int, deadline: float) -> bytes:
    read = getattr(source, "read", None)
    if read is None:
        return b""
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        # The socket timeout covers each read; this covers the whole body.
        if time.monotonic() > deadline:
            raise TimeoutError("timed out reading the response")
        chunk = read(min(_CHUNK, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _lower(headers: object) -> dict[str, str]:
    items = getattr(headers, "items", None)
    return {str(k).lower(): str(v) for k, v in items()} if items else {}


def _declared_length(headers: Mapping[str, str]) -> int:
    try:
        return int(headers.get("content-length", ""))
    except ValueError:
        return 0


def _too_large(limit: int, request_id: str | None) -> DopbaseValidationError:
    return _invalid(f"the body is larger than {limit // 1024 // 1024} MiB.", request_id)


def _invalid(message: str, request_id: str | None) -> DopbaseValidationError:
    return DopbaseValidationError(
        f"The runtime response was invalid: {message}",
        [DopbaseIssue(message)],
        code="RESPONSE_INVALID",
        request_id=request_id,
    )


def _parse_retry_after(header: str | None) -> float | None:
    if not header:
        return None
    try:
        return max(0.0, float(header))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(header)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - time.time())


def _backoff(attempt: int) -> float:
    """Full jitter on 250 ms, 500 ms, 1 s, ... capped at 2 s."""
    return random.random() * min(2.0, 0.25 * 2**attempt)  # noqa: S311 - jitter, not crypto


def _unwrap(reason: BaseException) -> BaseException:
    """urllib wraps the socket error in URLError.reason."""
    for _ in range(5):
        inner = getattr(reason, "reason", None)
        if isinstance(reason, urllib.error.URLError) and isinstance(inner, BaseException):
            reason = inner
        else:
            break
    return reason


def _network_code(reason: BaseException) -> str:
    if isinstance(reason, TimeoutError):
        return "TIMEOUT"
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "TLS_ERROR"
    if isinstance(reason, ConnectionRefusedError):
        return "CONNECTION_REFUSED"
    if isinstance(reason, socket.gaierror):
        return "DNS_ERROR"
    if isinstance(
        reason,
        ConnectionResetError
        | ConnectionAbortedError
        | BrokenPipeError
        | http.client.IncompleteRead
        | ssl.SSLEOFError,
    ):
        return "CONNECTION_RESET"
    if isinstance(reason, ssl.SSLError):
        return "TLS_ERROR"
    return "NETWORK_ERROR"


_GAI_NAMES: dict[int, str] = {}
# Windows gives EAI_NODATA the same number as EAI_NONAME, so the first name wins.
for _name in ("EAI_NONAME", "EAI_AGAIN", "EAI_FAIL", "EAI_NODATA"):
    if hasattr(socket, _name):
        _GAI_NAMES.setdefault(getattr(socket, _name), _name)


def _detail(reason: BaseException) -> str:
    """``ECONNRESET``, ``EAI_NONAME``, ``CERTIFICATE_VERIFY_FAILED``: the runtime's own code."""
    if isinstance(reason, ssl.SSLError) and isinstance(reason.reason, str):
        return reason.reason
    number = getattr(reason, "errno", None)
    if isinstance(reason, socket.gaierror):
        return _GAI_NAMES.get(number, "") if isinstance(number, int) else ""
    if isinstance(number, int):
        # Windows names socket errors WSAECONNRESET; Node says ECONNRESET everywhere.
        return errno.errorcode.get(number, "").removeprefix("WSA")
    return ""


def _describe_failure(code: str, reason: BaseException, base_url: str) -> str:
    """First line: what happened. Second line, when there's one: what to do about it."""
    url = urlsplit(base_url)
    host = url.netloc
    hostname = url.hostname or host
    found = _detail(reason)
    detail = f" ({found})" if found else ""
    if code == "TLS_ERROR":
        if hostname in _LOCAL_HOSTNAMES:
            return (
                f"Couldn't verify the TLS certificate of {base_url}{detail}.\n"
                f"For local development, use http://{host}, or trust the certificate with "
                "SSL_CERT_FILE."
            )
        return (
            f"Couldn't verify the TLS certificate of {base_url}{detail}.\n"
            "Check the server's certificate, or trust its CA with SSL_CERT_FILE."
        )
    if code == "CONNECTION_REFUSED":
        return (
            f"Nothing is answering at {base_url}.\n"
            "Check that the Dopbase server is running and that DOPBASE_SERVER is right."
        )
    if code == "DNS_ERROR":
        return f"Couldn't find the host {hostname}{detail}.\nCheck DOPBASE_SERVER."
    if code == "CONNECTION_RESET":
        return f"Dopbase at {base_url} closed the connection before answering{detail}."
    text = str(reason) or type(reason).__name__
    return f"Couldn't reach Dopbase at {base_url}: {text}"
