from __future__ import annotations

import errno
import json
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from helpers import TOKEN, error_response, ok

from dopbase._http import transport as _transport
from dopbase._http.transport import (
    MAX_BODY_BYTES,
    HttpRequest,
    HttpResponse,
    RuntimeApi,
    _read,
    attempt,
    urllib_transport,
)
from dopbase.errors import (
    DopbaseAuthError,
    DopbaseError,
    DopbaseNetworkError,
    DopbaseScopeError,
    DopbaseServerError,
    DopbaseUnsupportedServerError,
    DopbaseValidationError,
    is_availability_error,
)

Handler = Callable[[BaseHTTPRequestHandler], None]


class _Server:
    def __init__(self, handler: Handler) -> None:
        self.requests: list[dict[str, str]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.requests.append({k.lower(): v for k, v in self.headers.items()})
                handler(self)

            def log_message(self, *args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def serve() -> Iterator[Callable[[Handler], _Server]]:
    servers: list[_Server] = []

    def start(handler: Handler) -> _Server:
        server = _Server(handler)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


def send(handler: BaseHTTPRequestHandler, response: HttpResponse) -> None:
    handler.send_response(response.status)
    for name, value in response.headers.items():
        handler.send_header(name, value)
    handler.send_header("content-length", str(len(response.body)))
    handler.end_headers()
    handler.wfile.write(response.body)


def api(base_url: str, *, timeout: float = 2.0, retries: int = 0) -> RuntimeApi:
    return RuntimeApi(
        endpoint=base_url + "/api/v1/runtime/secrets",
        base_url=base_url,
        token=TOKEN,
        timeout=timeout,
        retries=retries,
        user_agent="dopbase-python/test cpython/test",
    )


def fetch(runtime: RuntimeApi, transport=urllib_transport, etag: str | None = None):
    """The sync SDK's retry loop, without the SDK."""
    for number in range(runtime.retries + 1):
        try:
            return attempt(runtime, transport, etag)
        except DopbaseError as error:
            delay = runtime.retry_delay(error, number)
            if delay is None:
                raise
            time.sleep(delay)
    raise AssertionError


def failing(error: BaseException) -> Callable[[HttpRequest], HttpResponse]:
    def transport(_: HttpRequest) -> HttpResponse:
        raise error

    return transport


# Over a real socket


def test_sends_the_token_and_parses_a_200_with_its_etag(serve) -> None:
    server = serve(lambda h: send(h, ok({"A": "1"}, etag='"tag-1"')))
    result = fetch(api(server.url))
    assert (result.status, result.etag, result.request_id) == ("fetched", '"tag-1"', "req-1")
    assert result.snapshot is not None
    assert result.snapshot.entries[0].value == "1"
    sent = server.requests[0]
    assert sent["authorization"] == f"Bearer {TOKEN}"
    assert sent["user-agent"] == "dopbase-python/test cpython/test"
    assert "if-none-match" not in sent


def test_sends_if_none_match_and_reads_a_304(serve) -> None:
    server = serve(lambda h: send(h, HttpResponse(304, {})))
    result = fetch(api(server.url), etag='"tag-1"')
    assert (result.status, result.etag) == ("unchanged", '"tag-1"')
    assert server.requests[0]["if-none-match"] == '"tag-1"'


def test_refuses_redirects_without_following_them(serve) -> None:
    target = serve(lambda h: send(h, ok({"A": "1"})))
    server = serve(lambda h: send(h, HttpResponse(302, {"location": target.url + "/steal"})))
    with pytest.raises(DopbaseError) as caught:
        fetch(api(server.url))
    assert (caught.value.code, caught.value.status) == ("REDIRECT_REFUSED", 302)
    assert target.requests == []


def test_refuses_a_body_over_4_mib(serve) -> None:
    server = serve(lambda h: send(h, HttpResponse(200, {}, b"x" * (MAX_BODY_BYTES + 1))))
    with pytest.raises(DopbaseValidationError, match="larger than 4 MiB"):
        fetch(api(server.url))


def test_stops_reading_an_endless_body_one_byte_past_the_limit() -> None:
    class Endless:
        def read(self, size: int) -> bytes:
            return b"x" * size

    assert len(_read(Endless(), 10, time.monotonic() + 5)) == 11


def test_refuses_a_body_over_4_mib_without_a_content_length(serve) -> None:
    def chunked(h: BaseHTTPRequestHandler) -> None:
        h.send_response(200)
        h.send_header("connection", "close")
        h.end_headers()
        h.wfile.write(b"x" * (MAX_BODY_BYTES + 10))

    server = serve(chunked)
    with pytest.raises(DopbaseValidationError, match="larger than 4 MiB"):
        fetch(api(server.url))


def test_times_out(serve) -> None:
    release = threading.Event()

    def slow(h: BaseHTTPRequestHandler) -> None:
        release.wait(2)

    server = serve(slow)
    try:
        with pytest.raises(DopbaseNetworkError) as caught:
            fetch(api(server.url, timeout=0.1))
    finally:
        release.set()
    assert caught.value.code == "TIMEOUT"
    assert "didn't answer within 100 ms" in str(caught.value)
    assert isinstance(caught.value.__cause__, TimeoutError)


def test_reports_nothing_listening_as_connection_refused() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Windows retries a refused connection for about 2 s before giving up.
    with pytest.raises(DopbaseNetworkError) as caught:
        fetch(api(f"http://127.0.0.1:{port}", timeout=10.0))
    assert caught.value.code == "CONNECTION_REFUSED"
    assert str(caught.value).startswith(f"Nothing is answering at http://127.0.0.1:{port}.")


# Status codes


@pytest.mark.parametrize(
    ("status", "code", "kind"),
    [
        (401, "AUTHENTICATION_INVALID", DopbaseAuthError),
        (403, "RUNNER_TOKEN_REQUIRED", DopbaseAuthError),
        (403, "TOKEN_SCOPE_INVALID", DopbaseScopeError),
        (403, "AUTHORIZATION_DENIED", DopbaseAuthError),
        (404, "NOT_FOUND", DopbaseUnsupportedServerError),
        (429, "RATE_LIMITED", DopbaseServerError),
        (503, "INSTANCE_RESETTING", DopbaseServerError),
        (418, "TEAPOT", DopbaseError),
    ],
)
def test_maps_each_status_to_its_error(status: int, code: str, kind: type) -> None:
    runtime = api("https://acme.dopbase.dev")
    with pytest.raises(kind) as caught:
        runtime.interpret(error_response(status, code), None)
    assert type(caught.value) is kind
    assert (caught.value.code, caught.value.status, caught.value.request_id) == (
        code,
        status,
        "req-err",
    )
    assert TOKEN not in str(caught.value)


def test_uses_the_status_as_the_code_when_the_body_isnt_dopbase() -> None:
    with pytest.raises(DopbaseServerError) as caught:
        api("https://acme.dopbase.dev").interpret(HttpResponse(502, {}, b"<html>"), None)
    assert caught.value.code == "HTTP_502"


def test_says_the_token_must_be_a_runner_token_only_when_the_server_says_so() -> None:
    runtime = api("https://acme.dopbase.dev")

    def message(code: str) -> str:
        try:
            runtime.interpret(error_response(403, code), None)
        except DopbaseError as error:
            return str(error)
        raise AssertionError

    assert "needs a runner token" in message("RUNNER_TOKEN_REQUIRED")
    assert "needs a runner token" not in message("AUTHORIZATION_DENIED")


def test_refuses_a_body_that_is_not_json() -> None:
    with pytest.raises(DopbaseValidationError) as caught:
        api("https://acme.dopbase.dev").interpret(HttpResponse(200, {}, b"<!doctype html>"), None)
    assert caught.value.code == "RESPONSE_INVALID"
    assert "DOPBASE_SERVER (https://acme.dopbase.dev)" in str(caught.value)


def test_refuses_an_envelope_without_success() -> None:
    body = json.dumps({"success": False, "data": {}}).encode()
    with pytest.raises(DopbaseValidationError, match="success is not true"):
        api("https://acme.dopbase.dev").interpret(HttpResponse(200, {}, body), None)


# Retries


def counting(*responses: HttpResponse | BaseException):
    calls: list[HttpRequest] = []
    queue = list(responses)

    def transport(request: HttpRequest) -> HttpResponse:
        calls.append(request)
        item = queue.pop(0) if queue else ok({"A": "1"})
        if isinstance(item, BaseException):
            raise item
        return item

    return transport, calls


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_transport.random, "random", lambda: 0.0)


@pytest.mark.usefixtures("no_backoff")
def test_retries_a_5xx_then_succeeds() -> None:
    transport, calls = counting(error_response(503, "X"), error_response(503, "X"))
    assert fetch(api("https://h.dev", retries=2), transport).status == "fetched"
    assert len(calls) == 3


@pytest.mark.usefixtures("no_backoff")
def test_retries_a_network_error() -> None:
    transport, calls = counting(ConnectionResetError(errno.ECONNRESET, "reset"))
    assert fetch(api("https://h.dev", retries=1), transport).status == "fetched"
    assert len(calls) == 2


@pytest.mark.usefixtures("no_backoff")
def test_stops_retrying_after_retries() -> None:
    transport, calls = counting(*[error_response(503, "X")] * 3)
    with pytest.raises(DopbaseServerError):
        fetch(api("https://h.dev", retries=2), transport)
    assert len(calls) == 3


def test_never_retries_an_auth_error() -> None:
    transport, calls = counting(error_response(401, "AUTHENTICATION_INVALID"))
    with pytest.raises(DopbaseAuthError):
        fetch(api("https://h.dev", retries=2), transport)
    assert len(calls) == 1


def test_gives_up_at_once_when_retry_after_is_long() -> None:
    transport, calls = counting(error_response(503, "X", {"retry-after": "60"}))
    with pytest.raises(DopbaseServerError):
        fetch(api("https://h.dev", retries=2), transport)
    assert len(calls) == 1


def test_waits_a_short_retry_after() -> None:
    runtime = api("https://h.dev", retries=2)
    with pytest.raises(DopbaseServerError) as caught:
        runtime.interpret(error_response(429, "X", {"retry-after": "1.5"}), None)
    assert runtime.retry_delay(caught.value, 0) == 1.5


def test_reads_retry_after_as_an_http_date() -> None:
    later = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(time.time() + 3))
    with pytest.raises(DopbaseServerError) as caught:
        api("https://h.dev").interpret(error_response(503, "X", {"retry-after": later}), None)
    assert caught.value.retry_after is not None
    assert 1.5 < caught.value.retry_after <= 3


def test_backs_off_with_full_jitter_capped_at_2s(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_transport.random, "random", lambda: 1.0)
    runtime = api("https://h.dev", retries=5)
    error = DopbaseServerError("x", code="X")
    assert [runtime.retry_delay(error, n) for n in range(5)] == [0.25, 0.5, 1.0, 2.0, 2.0]


# Why fetch failed


def _cert_error() -> ssl.SSLCertVerificationError:
    error = ssl.SSLCertVerificationError(1, "certificate verify failed: certificate has expired")
    error.reason = "CERTIFICATE_VERIFY_FAILED"
    return error


@pytest.mark.parametrize(
    ("reason", "code", "lines"),
    [
        (
            _cert_error(),
            "TLS_ERROR",
            [
                "Couldn't verify the TLS certificate of https://acme.dopbase.dev (CERTIFICATE_VERIFY_FAILED).",
                "Check the server's certificate, or trust its CA with SSL_CERT_FILE.",
            ],
        ),
        (
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
            "CONNECTION_REFUSED",
            [
                "Nothing is answering at https://acme.dopbase.dev.",
                "Check that the Dopbase server is running and that DOPBASE_SERVER is right.",
            ],
        ),
        (
            socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided"),
            "DNS_ERROR",
            ["Couldn't find the host acme.dopbase.dev (EAI_NONAME).", "Check DOPBASE_SERVER."],
        ),
        (
            ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
            "CONNECTION_RESET",
            [
                "Dopbase at https://acme.dopbase.dev closed the connection before answering (ECONNRESET)."
            ],
        ),
        (
            OSError("weird failure"),
            "NETWORK_ERROR",
            ["Couldn't reach Dopbase at https://acme.dopbase.dev: weird failure"],
        ),
    ],
)
def test_says_why_the_request_failed(reason: BaseException, code: str, lines: list[str]) -> None:
    import urllib.error

    wrapped = urllib.error.URLError(reason)
    with pytest.raises(DopbaseNetworkError) as caught:
        attempt(api("https://acme.dopbase.dev"), failing(wrapped), None)
    error = caught.value
    assert error.code == code
    assert str(error).split("\n") == lines
    assert is_availability_error(error)
    assert error.__cause__ is reason
    assert error.__cause__.__traceback__ is None
    assert error.__context__ is None


def test_names_windows_socket_errors_as_node_does(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error

    monkeypatch.setitem(errno.errorcode, 10054, "WSAECONNRESET")
    wrapped = urllib.error.URLError(ConnectionResetError(10054, "reset"))
    with pytest.raises(DopbaseNetworkError) as caught:
        attempt(api("https://acme.dopbase.dev"), failing(wrapped), None)
    assert str(caught.value).endswith("closed the connection before answering (ECONNRESET).")


def test_suggests_plain_http_for_a_local_tls_failure() -> None:
    with pytest.raises(DopbaseNetworkError) as caught:
        attempt(api("https://localhost:8443"), failing(_cert_error()), None)
    assert "use http://localhost:8443" in str(caught.value)


def test_counts_a_connection_dropped_mid_body_as_a_reset() -> None:
    import http.client

    with pytest.raises(DopbaseNetworkError) as caught:
        attempt(api("https://h.dev"), failing(http.client.IncompleteRead(b"par", 100)), None)
    assert caught.value.code == "CONNECTION_RESET"
