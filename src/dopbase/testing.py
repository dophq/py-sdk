"""SDKs backed by an in-memory fake server, for app tests.

They go through the real response handling, schema checks and change events:

>>> env = TestDopbaseSDK(values={"DATABASE_URL": "postgres://test"}).load()
>>> env.set({"DATABASE_URL": "postgres://other"})  # runs on_change listeners
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, TypeVar

from dopbase._client.aio import AsyncDopbaseSDK
from dopbase._client.sync import DopbaseSDK
from dopbase._http.transport import HttpRequest, HttpResponse

__all__ = ["FakeServer", "TestAsyncDopbaseSDK", "TestDopbaseSDK"]

T = TypeVar("T")

_TEST_TOKEN = "dbs_" + "t" * 43


class FakeServer:
    """Answers ``GET /api/v1/runtime/secrets`` with ``values``, and 304 to the current ETag."""

    environment_id = "env_000000"

    def __init__(
        self,
        values: Mapping[str, str] | None = None,
        *,
        project: str = "test-project",
        environment: str = "test",
    ) -> None:
        self.values = dict(values or {})
        self.revision = 1
        self._project = project
        self._environment = environment

    def set(self, values: Mapping[str, str]) -> None:
        self.values = dict(values)
        self.revision += 1

    def __call__(self, request: HttpRequest) -> HttpResponse:
        etag = f'"test-{self.revision}"'
        sent = {k.lower(): v for k, v in request.headers.items()}.get("if-none-match")
        if sent == etag:
            return HttpResponse(304, {"etag": etag})
        body = {
            "success": True,
            "message": "RUNTIME_SECRETS_FETCHED",
            "data": {
                "projectId": "prj_test",
                "project": self._project,
                "environment": self._environment,
                "environmentId": self.environment_id,
                "revision": f"test-{self.revision}",
                "entries": [{"key": k, "value": v} for k, v in self.values.items()],
            },
        }
        return HttpResponse(
            200, {"content-type": "application/json", "etag": etag}, json.dumps(body).encode()
        )


def _options(server: FakeServer, schema: Any, defaults: Mapping[str, str] | None) -> dict[str, Any]:
    options: dict[str, Any] = {
        "host": "http://localhost",
        "token": _TEST_TOKEN,
        "env": server.environment_id,
        "refresh": "once",
        "fallback": False,
        "transport": server,
    }
    if schema is not None:
        options["schema"] = schema
    if defaults is not None:
        options["defaults"] = defaults
    return options


class TestDopbaseSDK(DopbaseSDK[T]):
    """A ``DopbaseSDK`` whose server is a ``FakeServer``."""

    __test__ = False  # not a pytest test class

    def __init__(
        self,
        *,
        values: Mapping[str, str] | None = None,
        schema: Any = None,
        defaults: Mapping[str, str] | None = None,
        project: str = "test-project",
        environment: str = "test",
    ) -> None:
        self.server = FakeServer(values, project=project, environment=environment)
        super().__init__(**_options(self.server, schema, defaults))

    def set(self, values: Mapping[str, str]) -> None:
        """Replaces every value. If loaded, refreshes so change listeners run before this returns."""
        self.server.set(values)
        if self.snapshot() is not None:
            self.refresh()


class TestAsyncDopbaseSDK(AsyncDopbaseSDK[T]):
    """An ``AsyncDopbaseSDK`` whose server is a ``FakeServer``."""

    __test__ = False

    def __init__(
        self,
        *,
        values: Mapping[str, str] | None = None,
        schema: Any = None,
        defaults: Mapping[str, str] | None = None,
        project: str = "test-project",
        environment: str = "test",
    ) -> None:
        self.server = FakeServer(values, project=project, environment=environment)
        super().__init__(**_options(self.server, schema, defaults))

    async def set(self, values: Mapping[str, str]) -> None:
        """Replaces every value. If loaded, refreshes so change listeners run before this returns."""
        self.server.set(values)
        if self.snapshot() is not None:
            await self.refresh()
