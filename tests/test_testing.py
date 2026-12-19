from typing import Any

import pytest
from pydantic import BaseModel

from dopbase import DopbaseValidationError
from dopbase.testing import TestAsyncDopbaseSDK, TestDopbaseSDK


class Port(BaseModel):
    PORT: int


def test_serves_the_given_values_and_fires_change_events_on_set() -> None:
    env = TestDopbaseSDK(values={"FLAG": "off"}).load()
    heard: list[tuple[dict[str, str], list[str]]] = []
    env.on_change(lambda values, changes: heard.append((dict(values), changes.changed)))
    env.set({"FLAG": "on"})
    assert env.get("FLAG") == "on"
    assert heard == [({"FLAG": "on"}, ["FLAG"])]


def test_runs_the_schema_like_the_real_sdk() -> None:
    env: TestDopbaseSDK[Any] = TestDopbaseSDK(values={"PORT": "8080"}, schema=Port).load()
    assert env.get("PORT") == 8080
    with pytest.raises(DopbaseValidationError) as caught:
        env.set({"PORT": "eighty"})
    assert caught.value.code == "SCHEMA_INVALID"
    assert env.get("PORT") == 8080


async def test_async_version_fires_change_events_on_set() -> None:
    env = await TestAsyncDopbaseSDK(values={"FLAG": "off"}).load()
    heard: list[list[str]] = []
    env.on_change(lambda values, changes: heard.append(changes.changed))
    await env.set({"FLAG": "on"})
    assert (env.get("FLAG"), heard) == ("on", [["FLAG"]])
