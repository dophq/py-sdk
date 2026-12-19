"""``AsyncDopbaseSDK``: the same SDK for asyncio apps (FastAPI, Starlette, aiohttp).

State logic is shared with ``DopbaseSDK``. Blocking work (the HTTP exchange,
store files) runs in worker threads; single-flight, retry sleeps, polling and
listeners stay on the event loop.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any, Protocol, Self, TypeVar, overload

from dopbase._cache.record import StoredState
from dopbase._client.core import CoreSDK, FallbackOptions, HeldState, Logger, SnapshotInfo
from dopbase._client.schema import AdapterLike, ModelLike, call_schema
from dopbase._config.duration import Duration
from dopbase._environ.inject import InjectOptions
from dopbase._http.transport import (
    FetchResult,
    HttpRequest,
    HttpResponse,
    Transport,
    attempt,
    urllib_transport,
)
from dopbase.errors import DopbaseError, DopbaseValidationError, is_availability_error
from dopbase.stores import CacheStore

__all__ = ["AsyncDopbaseSDK", "AsyncTransport", "AsyncWaitUntil"]

T = TypeVar("T")

AsyncTransport = Callable[[HttpRequest], Awaitable[HttpResponse]]
AsyncWaitUntil = Callable[[Callable[[], Awaitable[None]]], object]
"""Takes an async function to run after the response, such as Starlette's
``background_tasks.add_task``."""


class AsyncDopbaseSDK(CoreSDK[T]):
    """``DopbaseSDK`` for asyncio. Create it once at module scope; ``await load()`` is cheap to repeat.

    It may be used from more than one event loop in turn (one
    ``asyncio.run`` per Lambda invocation, say), but not from two at once.
    """

    @overload
    def __init__(
        self: AsyncDopbaseSDK[Mapping[str, str]],
        *,
        host: str | None = ...,
        token: str | None = ...,
        env: str | None = ...,
        refresh: str = ...,
        interval: Duration | None = ...,
        ttl: Duration | None = ...,
        max_stale: Duration | None = ...,
        timeout: Duration | None = ...,
        retries: int | None = ...,
        schema: None = ...,
        defaults: Mapping[str, str] | None = ...,
        fallback: bool | CacheStore | FallbackOptions = ...,
        transport: Transport | AsyncTransport | None = ...,
        logger: Logger | None = ...,
    ) -> None: ...

    @overload
    def __init__(
        self: AsyncDopbaseSDK[T],
        *,
        host: str | None = ...,
        token: str | None = ...,
        env: str | None = ...,
        refresh: str = ...,
        interval: Duration | None = ...,
        ttl: Duration | None = ...,
        max_stale: Duration | None = ...,
        timeout: Duration | None = ...,
        retries: int | None = ...,
        schema: ModelLike[T] | AdapterLike[T] | Callable[[dict[str, str]], T | Awaitable[T]],
        defaults: Mapping[str, str] | None = ...,
        fallback: bool | CacheStore | FallbackOptions = ...,
        transport: Transport | AsyncTransport | None = ...,
        logger: Logger | None = ...,
    ) -> None: ...

    def __init__(self, **options: Any) -> None:
        transport = options.pop("transport", None)
        super().__init__(transport=transport or urllib_transport, **options)
        # Futures and timers belong to one loop; each is dropped when the loop it was made on isn't running.
        self._flights: dict[str, asyncio.Future[None]] = {}
        self._sleepers: set[asyncio.Future[None]] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._timer: _Cancellable | None = None
        self._timer_loop: asyncio.AbstractEventLoop | None = None
        self._call_later: Callable[[float, Callable[[], None]], _Cancellable] = _loop_call_later

    async def load(
        self, *, inject: bool | InjectOptions = False, wait_until: AsyncWaitUntil | None = None
    ) -> Self:
        """Fetches the secrets the first time, then keeps them fresh according to ``refresh``.

        See ``DopbaseSDK.load``; ``wait_until`` here takes an async function.
        """
        self._assert_open()
        options = self._inject_options(inject)
        if self._state is None:
            await self._flight("load", lambda: self._first_load(wait_until))
        elif self._config.refresh == "ttl":
            await self._revalidate_if_due(wait_until)
        elif self._config.refresh == "poll" and self._timer_loop is not asyncio.get_running_loop():
            # The loop the last poll was scheduled on has ended.
            self._schedule()
        if options is not None:
            self._inject(options)
        return self

    async def refresh(self) -> SnapshotInfo:
        """Checks with the server now, whatever ``refresh`` says. Raises if the check fails."""
        self._assert_open()
        if self._state is None:
            await self.load()
        else:
            if self._stopped is not None:
                raise self._stopped
            await self._revalidate()
            if self._rejected is not None:
                raise self._rejected
        snapshot = self.snapshot()
        assert snapshot is not None
        return snapshot

    def close(self) -> None:
        """Stops refreshing and drops listeners. Values stay readable."""
        if self._closed:
            return
        self._closed = True
        self._cancel_poll()
        for sleeper in list(self._sleepers):
            _cancel_threadsafe(sleeper)
        self._change_listeners.clear()
        self._error_listeners.clear()

    async def aclose(self) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.close()

    # The load flow

    async def _first_load(self, wait_until: AsyncWaitUntil | None) -> None:
        stored = await self._read_store()
        try:
            if self._use_stored_without_asking(stored):
                assert stored is not None
                refused = await self._try_apply(HeldState(stored, "store"))
                if refused is None:
                    self._debug("using the stored copy")
                    return
                self._debug(f"ignoring the stored copy: {refused}")
                stored = None

            failure: DopbaseError | None = None
            try:
                result = await self._fetch(stored.etag if stored else None)
            except DopbaseError as error:
                failure = error
            if failure is None:
                await self._apply_first(result, stored)
                await self._background(self._persist, wait_until)
                return

            if not is_availability_error(failure) or not self._may_fall_back(stored):
                raise failure
            assert stored is not None
            refused = await self._try_apply(HeldState(stored, "store"))
            if refused is not None:
                self._debug(f"ignoring the stored copy: {refused}")
                raise failure
            self._record_fallback(failure, stored)
        finally:
            if self._state is not None:
                self._schedule()

    async def _apply_first(self, result: FetchResult, stored: StoredState | None) -> None:
        now = self._clock()
        if result.status == "unchanged" and stored is not None:
            self._debug("the stored copy is current (304)")
            await self._apply(
                HeldState(replace(stored, etag=result.etag, fetched_at=now), "live"), True
            )
        elif result.status == "fetched" and result.snapshot is not None:
            await self._apply(
                HeldState(StoredState(result.snapshot, result.etag, now), "live"), True
            )
        else:
            raise DopbaseError(
                "Dopbase answered 304 to a request without an ETag.", code="RESPONSE_INVALID"
            )

    async def _revalidate_if_due(self, wait_until: AsyncWaitUntil | None) -> None:
        decision = self._decide_revalidation(wait_until is not None)
        if decision == "skip":
            return
        if decision == "background":
            assert wait_until is not None

            async def check() -> None:
                await self._revalidate_reporting(wait_until)

            wait_until(check)
            return
        await self._revalidate_reporting(wait_until)

    async def _revalidate_reporting(self, wait_until: AsyncWaitUntil | None = None) -> None:
        try:
            await self._revalidate(wait_until)
        except Exception as error:
            self._emit_error(error)

    async def _revalidate(self, wait_until: AsyncWaitUntil | None = None) -> None:
        await self._flight("check", lambda: self._fetch_and_apply(wait_until))

    async def _fetch_and_apply(self, wait_until: AsyncWaitUntil | None) -> None:
        failure: DopbaseError | None = None
        try:
            result = await self._fetch(self._etag)
        except DopbaseError as error:
            failure = error
        if self._closed:
            return
        if failure is not None:
            self._record_failure(failure)
            raise failure
        self._failures = 0
        persist = self._store is not None
        if result.status == "unchanged":
            write = self._record_unchanged()
            if write is None:
                return
            persist = persist and write
        else:
            assert result.snapshot is not None
            state = HeldState(StoredState(result.snapshot, result.etag, self._clock()), "live")
            refused = await self._try_apply(state, first=False)
            if refused is not None:
                self._record_refused()
                raise refused
        self._record_success()
        if persist:
            await self._background(self._persist, wait_until)

    async def _apply(self, state: HeldState, first: bool) -> None:
        raw = self._raw_for(state)
        output: Any = None
        failure: BaseException | None = None
        if self._schema is not None:
            try:
                output = call_schema(self._schema, raw)
                if inspect.isawaitable(output):
                    output = await output
            except Exception as error:
                failure = error
        changes = self._accept(state, raw, output, failure, first)
        if changes:
            self._notify(changes)

    async def _try_apply(
        self, state: HeldState, first: bool = True
    ) -> DopbaseValidationError | None:
        try:
            await self._apply(state, first)
        except DopbaseValidationError as error:
            return error
        return None

    async def _fetch(self, etag: str | None) -> FetchResult:
        for attempt_number in range(self._config.retries + 1):
            if self._closed:
                raise self._api.aborted()
            failure: DopbaseError | None = None
            try:
                return await self._attempt(etag)
            except DopbaseError as error:
                failure = error
            delay = self._api.retry_delay(failure, attempt_number)
            if delay is None or not await self._sleep(delay):
                raise failure
        raise AssertionError("unreachable")

    async def _attempt(self, etag: str | None) -> FetchResult:
        transport = self._transport
        if not inspect.iscoroutinefunction(transport):
            return await asyncio.to_thread(attempt, self._api, transport, etag)
        reason: BaseException | None = None
        try:
            response = await transport(self._api.request(etag))
        except DopbaseError:
            raise
        except Exception as exc:
            reason = exc
        if reason is not None:
            raise self._api.network_error(reason)
        return self._api.interpret(response, etag)

    async def _sleep(self, delay: float) -> bool:
        """``False`` when ``close()`` cut the wait short."""
        loop = asyncio.get_running_loop()
        sleeper: asyncio.Future[None] = loop.create_future()
        handle = loop.call_later(delay, _resolve, sleeper)
        self._sleepers.add(sleeper)
        try:
            await sleeper
        except asyncio.CancelledError:
            if not self._closed:
                raise
            return False
        finally:
            handle.cancel()
            self._sleepers.discard(sleeper)
        return not self._closed

    # Background work

    def _schedule(self) -> None:
        if self._config.refresh != "poll" or self._closed or self._stopped is not None:
            return
        self._cancel_poll()
        self._timer_loop = asyncio.get_running_loop()
        self._timer = self._call_later(self._poll_delay(), self._start_poll)

    def _start_poll(self) -> None:
        self._spawn(self._poll())

    async def _poll(self) -> None:
        try:
            await self._revalidate_reporting()
        finally:
            self._schedule()

    def _cancel_poll(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _spawn(self, coroutine: Awaitable[Any]) -> None:
        # A strong reference, or the loop may drop the task before it ends.
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _background(
        self, work: Callable[[], Awaitable[None]], wait_until: AsyncWaitUntil | None
    ) -> None:
        if wait_until is not None:
            wait_until(work)
        else:
            await work()

    async def _read_store(self) -> StoredState | None:
        store = self._store
        if store is None:
            return None
        try:
            blob = await asyncio.to_thread(store.get, self._keys().id)
            return self._decode_stored(blob)
        except Exception as error:
            self._debug(f"couldn't read the stored copy: {error!r}")
            return None

    async def _persist(self) -> None:
        try:
            encoded = self._encoded_state()
            store = self._store
            if encoded is None or store is None:
                return
            key, blob, fetched_at = encoded
            await asyncio.to_thread(store.set, key, blob)
            self._persisted_at = max(self._persisted_at, fetched_at)
        except Exception as error:
            self._debug(f"couldn't save the stored copy: {error!r}")

    async def _flight(self, name: str, work: Callable[[], Awaitable[None]]) -> None:
        """Runs ``work`` once for every caller waiting at the same time; all of them get its outcome."""
        loop = asyncio.get_running_loop()
        future = self._flights.get(name)
        if future is not None and future.get_loop() is loop and not future.done():
            await asyncio.shield(future)
            return
        future = loop.create_future()
        self._flights[name] = future
        try:
            await work()
        except asyncio.CancelledError:
            future.cancel()
            raise
        except BaseException as error:
            future.set_exception(error)
            # Read here so a failure nobody else waited for isn't logged as never retrieved.
            future.exception()
            raise
        else:
            future.set_result(None)
        finally:
            if self._flights.get(name) is future:
                del self._flights[name]

    def _listener_result(self, result: object) -> None:
        if inspect.isawaitable(result):
            self._spawn(self._await_listener(result))

    async def _await_listener(self, result: Awaitable[Any]) -> None:
        try:
            await result
        except Exception as error:
            self._warn(f"An async listener raised: {error!r}")


class _Cancellable(Protocol):
    def cancel(self) -> None: ...


def _loop_call_later(delay: float, callback: Callable[[], None]) -> _Cancellable:
    return asyncio.get_running_loop().call_later(delay, callback)


def _resolve(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


def _cancel_threadsafe(future: asyncio.Future[None]) -> None:
    loop = future.get_loop()
    if loop.is_closed():
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        future.cancel()
    else:
        loop.call_soon_threadsafe(future.cancel)
