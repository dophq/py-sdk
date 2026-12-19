"""A programmable stand-in for GET /api/v1/runtime/secrets, used through the ``transport`` option."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from dopbase import HttpRequest, HttpResponse
from dopbase._cache.crypto import derive_cache_keys
from dopbase._cache.record import StoredState, encode_state
from dopbase._http.snapshot import RuntimeSnapshot, SecretEntry
from dopbase.stores import MemoryStore

TOKEN = "dbs_" + "a" * 43
HOST = "https://acme.dopbase.dev"

Step = Callable[[HttpRequest], HttpResponse | BaseException]


def ok(values: dict[str, str], revision: int = 1, etag: str | None = None) -> HttpResponse:
    body = {
        "success": True,
        "message": "RUNTIME_SECRETS_FETCHED",
        "data": {
            "projectId": "prj_1",
            "project": "payment-service",
            "environment": "production",
            "environmentId": "env_000123",
            "revision": f"rev-{revision}",
            "entries": [{"key": k, "value": v} for k, v in values.items()],
        },
    }
    headers = {
        "content-type": "application/json",
        "etag": etag or f'"etag-{revision}"',
        "x-request-id": "req-1",
    }
    return HttpResponse(200, headers, json.dumps(body).encode())


def error_response(status: int, code: str, headers: dict[str, str] | None = None) -> HttpResponse:
    body = {"success": False, "error": {code: f"server said {code}"}}
    return HttpResponse(
        status,
        {"content-type": "application/json", "x-request-id": "req-err", **(headers or {})},
        json.dumps(body).encode(),
    )


@dataclass
class FakeRuntime:
    values: dict[str, str] = field(default_factory=dict)
    revision: int = 1
    calls: list[HttpRequest] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)

    @property
    def etag(self) -> str:
        return f'"etag-{self.revision}"'

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request)
        if self.steps:
            result = self.steps.pop(0)(request)
            if isinstance(result, BaseException):
                raise result
            return result
        if request.headers.get("If-None-Match") == self.etag:
            return HttpResponse(304, {"etag": self.etag})
        return ok(self.values, self.revision, self.etag)

    def set(self, values: dict[str, str]) -> None:
        """Changes the values the server returns, with a new ETag."""
        self.values = dict(values)
        self.revision += 1

    def fail(self, status: int, code: str = "INTERNAL_ERROR", **headers: str) -> None:
        """Answers the next request with ``status`` and a Dopbase error body."""
        self.steps.append(lambda _: error_response(status, code, headers))

    def unreachable(self) -> None:
        """Makes the next request fail like an unreachable server."""
        self.steps.append(lambda _: ConnectionRefusedError(61, "Connection refused"))

    def sent_etag(self, index: int) -> str | None:
        return self.calls[index].headers.get("If-None-Match")


def fake_runtime(values: dict[str, str] | None = None) -> FakeRuntime:
    return FakeRuntime(values=dict(values or {}))


def snapshot_of(values: dict[str, str]) -> RuntimeSnapshot:
    return RuntimeSnapshot(
        project_id="prj_1",
        project="payment-service",
        environment="production",
        environment_id="env_000123",
        revision="rev-1",
        entries=tuple(SecretEntry(k, v) for k, v in values.items()),
    )


def store_with(
    values: dict[str, str], age: float, now: float, etag: str = '"etag-1"'
) -> MemoryStore:
    """A store holding a copy written ``age`` seconds before ``now``."""
    store = MemoryStore()
    keys = derive_cache_keys(HOST, TOKEN)
    store.set(keys.id, encode_state(keys.key, StoredState(snapshot_of(values), etag, now - age)))
    return store


class Clock:
    """A clock tests move by hand."""

    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeScheduler:
    """Stands in for the poll timer: records what was scheduled, runs it when time passes."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.pending: list[_Pending] = []

    def __call__(self, delay: float, callback: Callable[[], Any]) -> _Pending:
        pending = _Pending(self.clock.now + delay, callback)
        self.pending.append(pending)
        return pending

    def due(self) -> _Pending | None:
        live = [p for p in self.pending if not p.cancelled]
        self.pending = live
        ready = [p for p in live if p.at <= self.clock.now]
        return min(ready, key=lambda p: p.at) if ready else None

    def advance(self, seconds: float) -> None:
        """Moves the clock, firing each timer that comes due, in order (sync SDK)."""
        end = self.clock.now + seconds
        while True:
            live = sorted((p for p in self.pending if not p.cancelled), key=lambda p: p.at)
            nxt = next((p for p in live if p.at <= end), None)
            if nxt is None:
                break
            self.clock.now = max(self.clock.now, nxt.at)
            nxt.cancelled = True
            nxt.callback()
        self.clock.now = end


@dataclass
class _Pending:
    at: float
    callback: Callable[[], Any]
    cancelled: bool = False

    def cancel(self) -> None:
        self.cancelled = True
