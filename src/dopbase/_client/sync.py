from __future__ import annotations

import os
import threading
import weakref
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import replace
from typing import Any, Protocol, Self, TypeVar, overload

from dopbase._cache.record import StoredState
from dopbase._client.core import CoreSDK, FallbackOptions, HeldState, Logger, SnapshotInfo
from dopbase._client.schema import AdapterLike, ModelLike, call_schema
from dopbase._config.duration import Duration
from dopbase._environ.inject import InjectOptions
from dopbase._http.transport import FetchResult, Transport, attempt, urllib_transport
from dopbase.errors import DopbaseError, DopbaseIssue, DopbaseValidationError, is_availability_error
from dopbase.stores import CacheStore

__all__ = ["DopbaseSDK", "WaitUntil"]

T = TypeVar("T")

WaitUntil = Callable[[Callable[[], None]], object]
"""Takes a function to run after the response, such as ``executor.submit`` or
Starlette's ``background_tasks.add_task``."""


class _Cancellable(Protocol):
    def cancel(self) -> None: ...


def _thread_call_later(delay: float, callback: Callable[[], None]) -> _Cancellable:
    # A daemon thread, so a pending poll never keeps the process alive.
    timer = threading.Timer(delay, callback)
    timer.daemon = True
    timer.start()
    return timer


class DopbaseSDK(CoreSDK[T]):
    """Loads the secrets of one Dopbase environment with a runner token and keeps them fresh.

    Create it once at module scope. ``load()`` does the network work and is
    cheap to call again. Safe to share between threads.
    """

    @overload
    def __init__(
        self: DopbaseSDK[Mapping[str, str]],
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
        transport: Transport | None = ...,
        logger: Logger | None = ...,
    ) -> None: ...

    @overload
    def __init__(
        self: DopbaseSDK[T],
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
        schema: ModelLike[T] | AdapterLike[T] | Callable[[dict[str, str]], T],
        defaults: Mapping[str, str] | None = ...,
        fallback: bool | CacheStore | FallbackOptions = ...,
        transport: Transport | None = ...,
        logger: Logger | None = ...,
    ) -> None: ...

    def __init__(self, **options: Any) -> None:
        transport = options.pop("transport", None)
        super().__init__(transport=transport or urllib_transport, **options)
        self._lock = threading.Lock()
        self._flights: dict[str, Future[None]] = {}
        self._closing = threading.Event()
        self._timer: _Cancellable | None = None
        self._call_later: Callable[[float, Callable[[], None]], _Cancellable] = _thread_call_later
        _instances.add(self)

    def load(
        self, *, inject: bool | InjectOptions = False, wait_until: WaitUntil | None = None
    ) -> Self:
        """Fetches the secrets the first time, then keeps them fresh according to ``refresh``.

        Later calls return at once unless ``'ttl'`` says the values are due
        for a check. Without ``wait_until`` that check runs before returning;
        with it, values younger than ``max_stale`` are returned at once and
        the check is handed to ``wait_until``. Returns the SDK itself.
        """
        self._assert_open()
        options = self._inject_options(inject)
        if self._state is None:
            self._flight("load", lambda: self._first_load(wait_until))
        elif self._config.refresh == "ttl":
            self._revalidate_if_due(wait_until)
        if options is not None:
            self._inject(options)
        return self

    def refresh(self) -> SnapshotInfo:
        """Checks with the server now, whatever ``refresh`` says. Raises if the check fails."""
        self._assert_open()
        if self._state is None:
            self.load()
        else:
            if self._stopped is not None:
                raise self._stopped
            self._revalidate()
            # A 304 for a refused revision: the server answered, but these aren't its values.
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
        self._closing.set()
        self._cancel_poll()
        self._change_listeners.clear()
        self._error_listeners.clear()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # The load flow

    def _first_load(self, wait_until: WaitUntil | None) -> None:
        stored = self._read_store()
        try:
            if self._use_stored_without_asking(stored):
                assert stored is not None
                refused = self._try_apply(HeldState(stored, "store"))
                if refused is None:
                    self._debug("using the stored copy")
                    return
                # Written before a schema change, most likely. Ask the server, without its ETag.
                self._debug(f"ignoring the stored copy: {refused}")
                stored = None

            failure: DopbaseError | None = None
            try:
                result = self._fetch(stored.etag if stored else None)
            except DopbaseError as error:
                failure = error
            if failure is None:
                self._apply_first(result, stored)
                self._background(self._persist, wait_until)
                return

            if not is_availability_error(failure) or not self._may_fall_back(stored):
                raise failure
            assert stored is not None
            refused = self._try_apply(HeldState(stored, "store"))
            if refused is not None:
                # The outage is the error worth reporting, not the old copy's schema mismatch.
                self._debug(f"ignoring the stored copy: {refused}")
                raise failure
            self._record_fallback(failure, stored)
        finally:
            if self._state is not None:
                self._schedule()

    def _apply_first(self, result: FetchResult, stored: StoredState | None) -> None:
        now = self._clock()
        if result.status == "unchanged" and stored is not None:
            self._debug("the stored copy is current (304)")
            self._apply(HeldState(replace(stored, etag=result.etag, fetched_at=now), "live"), True)
        elif result.status == "fetched" and result.snapshot is not None:
            self._apply(HeldState(StoredState(result.snapshot, result.etag, now), "live"), True)
        else:
            raise DopbaseError(
                "Dopbase answered 304 to a request without an ETag.", code="RESPONSE_INVALID"
            )

    def _revalidate_if_due(self, wait_until: WaitUntil | None) -> None:
        decision = self._decide_revalidation(wait_until is not None)
        if decision == "skip":
            return
        if decision == "background":
            assert wait_until is not None
            wait_until(lambda: self._revalidate_reporting(wait_until))
            return
        # Keep serving what we have; the error is reported, not raised.
        self._revalidate_reporting(wait_until)

    def _revalidate_reporting(self, wait_until: WaitUntil | None = None) -> None:
        try:
            self._revalidate(wait_until)
        except Exception as error:
            self._emit_error(error)

    def _revalidate(self, wait_until: WaitUntil | None = None) -> None:
        self._flight("check", lambda: self._fetch_and_apply(wait_until))

    def _fetch_and_apply(self, wait_until: WaitUntil | None) -> None:
        failure: DopbaseError | None = None
        try:
            result = self._fetch(self._etag)
        except DopbaseError as error:
            failure = error
        if self._closed:
            return
        if failure is not None:
            self._record_failure(failure)
            raise failure
        # The server answered, so polling needs no backoff even if the schema refuses the values.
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
            refused = self._try_apply(state, first=False)
            if refused is not None:
                self._record_refused()
                raise refused
        self._record_success()
        if persist:
            self._background(self._persist, wait_until)

    def _apply(self, state: HeldState, first: bool) -> None:
        raw = self._raw_for(state)
        output: Any = None
        failure: BaseException | None = None
        if self._schema is not None:
            try:
                output = call_schema(self._schema, raw)
            except Exception as error:
                failure = error
            if hasattr(output, "__await__"):
                output.close()
                output = None
                failure = DopbaseValidationError(
                    "an async schema needs AsyncDopbaseSDK",
                    [DopbaseIssue("is async, which needs AsyncDopbaseSDK")],
                )
        changes = self._accept(state, raw, output, failure, first)
        if changes:
            self._notify(changes)

    def _try_apply(self, state: HeldState, first: bool = True) -> DopbaseValidationError | None:
        try:
            self._apply(state, first)
        except DopbaseValidationError as error:
            return error
        return None

    def _fetch(self, etag: str | None) -> FetchResult:
        for attempt_number in range(self._config.retries + 1):
            if self._closing.is_set():
                raise self._api.aborted()
            failure: DopbaseError | None = None
            try:
                return attempt(self._api, self._transport, etag)
            except DopbaseError as error:
                failure = error
            delay = self._api.retry_delay(failure, attempt_number)
            if delay is None or self._closing.wait(delay):
                raise failure
        raise AssertionError("unreachable")

    # Background work

    def _schedule(self) -> None:
        if self._config.refresh != "poll" or self._closed or self._stopped is not None:
            return
        delay = self._poll_delay()
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = self._call_later(delay, self._poll)

    def _poll(self) -> None:
        try:
            self._revalidate_reporting()
        finally:
            self._schedule()

    def _cancel_poll(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _background(self, work: Callable[[], None], wait_until: WaitUntil | None) -> None:
        if wait_until is not None:
            wait_until(work)
        else:
            work()

    def _read_store(self) -> StoredState | None:
        if self._store is None:
            return None
        try:
            return self._decode_stored(self._store.get(self._keys().id))
        except Exception as error:
            self._debug(f"couldn't read the stored copy: {error!r}")
            return None

    def _persist(self) -> None:
        try:
            encoded = self._encoded_state()
            if encoded is None or self._store is None:
                return
            key, blob, fetched_at = encoded
            self._store.set(key, blob)
            self._persisted_at = max(self._persisted_at, fetched_at)
        except Exception as error:
            self._debug(f"couldn't save the stored copy: {error!r}")

    def _flight(self, name: str, work: Callable[[], None]) -> None:
        """Runs ``work`` once for every thread asking at the same time; all of them get its outcome."""
        with self._lock:
            future = self._flights.get(name)
            owner = future is None
            if future is None:
                future = Future()
                self._flights[name] = future
        if owner:
            try:
                work()
            except BaseException as error:
                future.set_exception(error)
            else:
                future.set_result(None)
            finally:
                with self._lock:
                    self._flights.pop(name, None)
        future.result()

    def _after_fork(self) -> None:
        # Only the forking thread survives: the poll timer and any request in
        # flight are gone, and a lock may have been held by a dead thread.
        self._lock = threading.Lock()
        self._env_lock = threading.Lock()
        self._flights = {}
        self._timer = None
        if self._state is not None and not self._closed:
            self._schedule()


_instances: weakref.WeakSet[DopbaseSDK[Any]] = weakref.WeakSet()


def _reschedule_after_fork() -> None:
    for sdk in list(_instances):
        sdk._after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reschedule_after_fork)
