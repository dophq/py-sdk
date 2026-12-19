from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from helpers import HOST, TOKEN, Clock, FakeRuntime, FakeScheduler, fake_runtime, store_with
from pydantic import BaseModel

from dopbase import (
    AsyncDopbaseSDK,
    DopbaseAuthError,
    DopbaseError,
    DopbaseNetworkError,
    DopbaseValidationError,
    HttpRequest,
    HttpResponse,
)


async def drain(env: AsyncDopbaseSDK[Any]) -> None:
    """Waits for the SDK's background tasks, including any they start."""
    while env._tasks:
        await asyncio.gather(*list(env._tasks))
        # Gathering tasks that are already done doesn't yield on 3.14, and the
        # SDK drops a finished task from _tasks in a done callback.
        await asyncio.sleep(0)


class Harness:
    def __init__(self) -> None:
        self.clock = Clock()
        self.scheduler = FakeScheduler(self.clock)

    def create(self, runtime: Any, **options: Any) -> AsyncDopbaseSDK[Any]:
        settings: dict[str, Any] = {
            "host": HOST,
            "token": TOKEN,
            "refresh": "once",
            "fallback": False,
            "retries": 0,
            "transport": runtime,
        }
        settings.update(options)
        env: AsyncDopbaseSDK[Any] = AsyncDopbaseSDK(**settings)
        env._clock = self.clock
        env._call_later = self.scheduler
        env._jitter = lambda: 0.5
        return env

    async def advance(self, env: AsyncDopbaseSDK[Any], seconds: float) -> None:
        """Moves the clock, firing each due poll and waiting for the check it starts."""
        end = self.clock.now + seconds
        while (due := self._next(end)) is not None:
            self.clock.now = max(self.clock.now, due.at)
            due.cancelled = True
            due.callback()
            await drain(env)
        self.clock.now = end

    def _next(self, end: float) -> Any:
        live = sorted((p for p in self.scheduler.pending if not p.cancelled), key=lambda p: p.at)
        return next((p for p in live if p.at <= end), None)


@pytest.fixture
def h() -> Harness:
    return Harness()


def as_async(runtime: FakeRuntime, delay: float = 0.0):
    calls = 0

    async def transport(request: HttpRequest) -> HttpResponse:
        nonlocal calls
        calls += 1
        await asyncio.sleep(delay)
        return runtime(request)

    return transport


async def test_loads_once_with_a_blocking_transport_in_a_thread(h: Harness) -> None:
    runtime = fake_runtime({"A": "1", "EMPTY": ""})
    env = await h.create(runtime).load()
    assert (env.get("A"), env.has("EMPTY"), env.has("MISSING")) == ("1", True, False)
    await env.load()
    assert len(runtime.calls) == 1


async def test_shares_one_request_between_concurrent_loads(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, transport=as_async(runtime, 0.01))
    await asyncio.gather(env.load(), env.load(), env.load())
    assert len(runtime.calls) == 1


async def test_gives_every_concurrent_load_the_same_failure(h: Harness) -> None:
    runtime = fake_runtime()
    runtime.unreachable()
    env = h.create(runtime, transport=as_async(runtime, 0.01))
    results = await asyncio.gather(env.load(), env.load(), return_exceptions=True)
    assert [type(r) for r in results] == [DopbaseNetworkError, DopbaseNetworkError]
    assert len(runtime.calls) == 1


async def test_maps_an_async_transport_failure_to_its_code(h: Harness) -> None:
    async def refused(request: HttpRequest) -> HttpResponse:
        raise ConnectionRefusedError(61, "refused")

    with pytest.raises(DopbaseNetworkError) as caught:
        await h.create(fake_runtime(), transport=refused).load()
    assert caught.value.code == "CONNECTION_REFUSED"


async def test_runs_an_async_schema(h: Harness) -> None:
    async def schema(raw: dict[str, str]) -> dict[str, int]:
        await asyncio.sleep(0)
        return {"PORT": int(raw["PORT"])}

    env = await h.create(fake_runtime({"PORT": "8080"}), schema=schema).load()
    assert env.get("PORT") == 8080


async def test_rejects_values_that_fail_the_schema_without_the_value(h: Harness) -> None:
    class Port(BaseModel):
        PORT: int

    with pytest.raises(DopbaseValidationError) as caught:
        await h.create(fake_runtime({"PORT": "secret-eighty"}), schema=Port).load()
    assert caught.value.code == "SCHEMA_INVALID"
    assert "secret-eighty" not in str(caught.value)
    assert caught.value.__context__ is None


async def test_poll_reports_changes_and_runs_async_listeners(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = await h.create(runtime, refresh="poll", interval="15s").load()
    heard: list[tuple[str, list[str]]] = []

    async def listener(values: Any, changes: Any) -> None:
        await asyncio.sleep(0)
        heard.append((values["A"], changes.changed))

    env.on_change(listener)
    await h.advance(env, 15)
    assert runtime.sent_etag(1) == '"etag-1"'
    runtime.set({"A": "2"})
    await h.advance(env, 15)
    await drain(env)
    assert heard == [("2", ["A"])]
    env.close()


async def test_poll_stops_once_the_token_is_revoked(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = await h.create(runtime, refresh="poll", interval="15s").load()
    errors: list[DopbaseError] = []
    env.on_error(errors.append)
    runtime.fail(401, "AUTHENTICATION_INVALID")
    await h.advance(env, 15)
    await h.advance(env, 60)
    assert [type(e) for e in errors] == [DopbaseAuthError]
    assert len(runtime.calls) == 2
    assert env.get("A") == "1"
    with pytest.raises(DopbaseAuthError):
        await env.refresh()


async def test_poll_backs_off_after_a_failure(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = await h.create(runtime, refresh="poll", interval="15s").load()
    env.on_error(lambda error: None)
    runtime.fail(503, "X")
    await h.advance(env, 15)
    await h.advance(env, 29)
    assert len(runtime.calls) == 2
    await h.advance(env, 1)
    assert len(runtime.calls) == 3
    env.close()


async def test_ttl_hands_the_check_to_wait_until_then_waits_past_max_stale(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = await h.create(runtime, refresh="ttl", ttl="1m", max_stale="10m").load()
    handed: list[Any] = []

    runtime.set({"A": "2"})
    h.clock.advance(61)
    await env.load(wait_until=handed.append)
    assert env.get("A") == "1"
    await handed[0]()
    assert env.get("A") == "2"

    runtime.set({"A": "3"})
    h.clock.advance(11 * 60)
    await env.load(wait_until=handed.append)
    assert env.get("A") == "3"
    assert len(handed) == 1


async def test_ttl_waits_for_the_check_without_wait_until(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = await h.create(runtime, refresh="ttl", ttl="1m").load()
    runtime.set({"A": "2"})
    h.clock.advance(61)
    await env.load()
    assert env.get("A") == "2"


async def test_falls_back_to_the_stored_copy_when_the_server_is_down(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="dopbase")
    runtime = fake_runtime()
    runtime.unreachable()
    store = store_with({"A": "stored"}, 3600, h.clock.now)
    env = await h.create(runtime, fallback=store).load()
    assert env.get("A") == "stored"
    assert env.snapshot().source == "store"  # type: ignore[union-attr]
    assert "Using the stored copy" in caplog.text


async def test_skips_the_server_inside_ttl(h: Harness) -> None:
    runtime = fake_runtime({"A": "live"})
    store = store_with({"A": "stored"}, 10, h.clock.now)
    env = await h.create(runtime, refresh="ttl", ttl="1m", fallback=store).load()
    assert runtime.calls == []
    assert env.get("A") == "stored"


async def test_close_interrupts_a_retry_wait(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    runtime.fail(503, "X", **{"retry-after": "4"})
    env = h.create(runtime, retries=1)
    asyncio.get_running_loop().call_later(0.05, env.close)
    with pytest.raises(DopbaseError):
        await asyncio.wait_for(env.load(), 2)
    assert len(runtime.calls) == 1


async def test_async_context_manager_closes(h: Harness) -> None:
    async with h.create(fake_runtime({"A": "1"})) as env:
        await env.load()
    with pytest.raises(DopbaseError) as caught:
        await env.load()
    assert caught.value.code == "CLOSED"


def test_works_across_event_loops(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="ttl", ttl="1m")
    asyncio.run(env.load())
    runtime.set({"A": "2"})
    h.clock.advance(61)
    asyncio.run(env.load())
    assert env.get("A") == "2"


def test_restarts_polling_on_a_new_event_loop(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="poll", interval="15s")
    asyncio.run(env.load())
    first = env._timer
    asyncio.run(env.load())
    assert env._timer is not None
    assert env._timer is not first


async def test_writes_an_encrypted_copy_and_sends_its_etag_on_the_next_cold_start(
    h: Harness,
) -> None:
    from dopbase import MemoryStore

    store = MemoryStore()
    await h.create(fake_runtime({"A": "secret-value"}), fallback=store).load()
    blob = next(iter(store._entries.values()))
    assert b"secret-value" not in blob

    runtime = fake_runtime({"A": "secret-value"})
    env = await h.create(runtime, fallback=store).load()
    assert runtime.sent_etag(0) == '"etag-1"'
    assert (env.get("A"), env.snapshot().source) == ("secret-value", "live")  # type: ignore[union-attr]


async def test_never_falls_back_on_an_auth_error(h: Harness) -> None:
    runtime = fake_runtime()
    runtime.fail(401, "AUTHENTICATION_INVALID")
    store = store_with({"A": "stored"}, 1, h.clock.now)
    with pytest.raises(DopbaseAuthError):
        await h.create(runtime, fallback=store).load()


async def test_refresh_keeps_old_values_and_raises_while_the_server_fails_the_schema(
    h: Harness,
) -> None:
    class Port(BaseModel):
        PORT: int

    runtime = fake_runtime({"PORT": "80"})
    env = await h.create(runtime, schema=Port).load()
    runtime.set({"PORT": "eighty"})
    with pytest.raises(DopbaseValidationError):
        await env.refresh()
    # The 304 that follows confirms the refused revision, so refresh still raises.
    with pytest.raises(DopbaseValidationError):
        await env.refresh()
    assert runtime.sent_etag(2) == runtime.etag
    assert env.snapshot().stale is True
    assert env.get("PORT") == 80
    runtime.set({"PORT": "81"})
    info = await env.refresh()
    assert (info.revision, info.stale, env.get("PORT")) == ("rev-3", False, 81)


async def test_refresh_moves_fetched_at_on_a_304(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = await h.create(runtime).load()
    h.clock.advance(30)
    info = await env.refresh()
    assert info.fetched_at.timestamp() == h.clock.now
    assert runtime.sent_etag(1) == '"etag-1"'
