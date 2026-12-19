"""State shared by ``DopbaseSDK`` and ``AsyncDopbaseSDK``, with no I/O.

The drivers fetch, sleep, read the store and schedule polls; this class
decides what each result means. Mirrors ``node-sdk/src/sdk.ts``.
"""

from __future__ import annotations

import logging
import os
import random
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Generic, Literal, NoReturn, Protocol, TypeVar

from dopbase._cache.crypto import CacheKeys, derive_cache_keys
from dopbase._cache.record import StoredState, decode_state, encode_state
from dopbase._client.changes import ChangeSet, diff_values, to_values
from dopbase._client.schema import issues_from, schema_message
from dopbase._config.duration import Duration
from dopbase._config.env import read_env, take_env
from dopbase._config.options import REDACTED_TOKEN, ResolvedConfig, resolve_config
from dopbase._config.platform import PlatformInfo, detect_platform
from dopbase._environ.inject import InjectOptions, inject
from dopbase._http.transport import RuntimeApi
from dopbase._version import __version__
from dopbase.errors import (
    DopbaseConfigError,
    DopbaseError,
    DopbaseValidationError,
    is_access_error,
)
from dopbase.stores import CacheStore, FileStore

T = TypeVar("T")

Source = Literal["live", "store"]

_MAX_POLL_BACKOFF = 30 * 60.0
# A 304 only moves fetched_at. Poll mode reads that just for fallback.max_age, so hourly is enough.
_POLL_PERSIST_UNCHANGED = 60 * 60.0
_DEBUG_PATTERN = re.compile(r"(^|,)\s*(dopbase|dopbase:\*|\*)\s*(,|$)")
_DEFAULT_LOGGER = logging.getLogger("dopbase")


class Logger(Protocol):
    """Anything with ``debug`` and ``warning``, such as a ``logging.Logger``."""

    def debug(self, msg: str, /) -> object: ...

    def warning(self, msg: str, /) -> object: ...


@dataclass(frozen=True, slots=True)
class FallbackOptions:
    store: CacheStore | Literal[False] | None = None
    """Where to keep the encrypted copy. ``False`` keeps it in memory only."""
    max_age: Duration = "7d"
    """How old a stored copy may be and still be used when the server is down."""


@dataclass(frozen=True, slots=True)
class SnapshotInfo:
    project: str
    project_id: str
    environment: str
    environment_id: str
    revision: str
    fetched_at: datetime
    """When the server last confirmed these values."""
    source: Source
    """``'store'`` when the values came from the encrypted copy and the server hasn't confirmed them yet."""
    stale: bool
    """The last refresh failed, or refreshing stopped after the token was refused."""


@dataclass(frozen=True, slots=True)
class HeldState:
    stored: StoredState
    source: Source


ChangeListener = Callable[[Any, ChangeSet], object]
ErrorListener = Callable[[DopbaseError], object]
Decision = Literal["skip", "background", "wait"]


class _Subscription:
    __slots__ = ("keys", "listener")

    def __init__(self, keys: frozenset[str] | None, listener: ChangeListener) -> None:
        self.keys = keys
        self.listener = listener


class CoreSDK(Generic[T]):
    _config: ResolvedConfig
    _platform: PlatformInfo

    def __init__(
        self,
        *,
        host: str | None = None,
        token: str | None = None,
        env: str | None = None,
        refresh: str = "auto",
        interval: Duration | None = None,
        ttl: Duration | None = None,
        max_stale: Duration | None = None,
        timeout: Duration | None = None,
        retries: int | None = None,
        schema: object | None = None,
        defaults: Mapping[str, str] | None = None,
        fallback: bool | CacheStore | FallbackOptions = True,
        transport: Any = None,
        logger: Logger | None = None,
    ) -> None:
        self._platform = detect_platform()
        max_age = fallback.max_age if isinstance(fallback, FallbackOptions) else None
        self._config = resolve_config(
            platform=self._platform,
            host=host,
            token=token,
            env=env,
            refresh=refresh,
            interval=interval,
            ttl=ttl,
            max_stale=max_stale,
            timeout=timeout,
            retries=retries,
            fallback_max_age=max_age,
        )
        if schema is not None and not (
            callable(schema)
            or callable(getattr(schema, "model_validate", None))
            or callable(getattr(schema, "validate_python", None))
        ):
            raise DopbaseConfigError(
                "schema must be a pydantic model, a TypeAdapter or a callable."
            )
        self._schema = schema
        self._defaults = dict(defaults) if defaults else None
        self._store = self._pick_store(fallback)
        self._logger: Logger = logger if logger is not None else _default_logger()
        self._api = RuntimeApi(
            endpoint=self._config.endpoint,
            base_url=self._config.base_url,
            token=self._config.token,
            timeout=self._config.timeout,
            retries=self._config.retries,
            user_agent=f"dopbase-python/{__version__} {self._platform.runtime}",
        )
        self._transport = transport
        self._clock: Callable[[], float] = time.time
        self._jitter: Callable[[], float] = random.random

        self._change_listeners: list[_Subscription] = []
        self._error_listeners: list[ErrorListener] = []
        self._injected: set[str] = set()
        self._cache_keys: CacheKeys | None = None
        self._state: HeldState | None = None
        # Sent as If-None-Match. Moves ahead of _state when new values fail the schema.
        self._etag: str | None = None
        self._raw: dict[str, str] = {}
        self._values: Any = None
        self._failures = 0
        # When the last check failed. In 'ttl', load() doesn't wait on another check for one ttl.
        self._failed_at: float | None = None
        self._persisted_at = 0.0
        self._stale = False
        self._rejected: DopbaseValidationError | None = None
        self._stopped: DopbaseError | None = None
        self._closed = False
        self._sync: InjectOptions | None = None
        self._env_lock = threading.Lock()

    # Reading values

    def get(self, key: str) -> Any:
        """The value of ``key``, or ``None``. With a model schema, the model's field."""
        values = self._loaded()
        if isinstance(values, Mapping):
            return values.get(key)
        return _field(values, key)

    def require(self, key: str) -> Any:
        """Like ``get``, but raises when the key isn't set."""
        value = self.get(key)
        if value is None:
            assert self._state is not None
            raise DopbaseError(
                f'{key} isn\'t set in "{self._state.stored.snapshot.environment}".',
                code="KEY_MISSING",
            )
        return value

    def has(self, key: str) -> bool:
        return self.get(key) is not None

    def get_all(self) -> T:
        """Every value, read-only. With a ``schema``, its output."""
        return self._loaded()  # type: ignore[no-any-return]

    def snapshot(self) -> SnapshotInfo | None:
        """Where the values came from and how fresh they are. ``None`` before the first ``load()``."""
        state = self._state
        if state is None:
            return None
        snap = state.stored.snapshot
        return SnapshotInfo(
            project=snap.project,
            project_id=snap.project_id,
            environment=snap.environment,
            environment_id=snap.environment_id,
            revision=snap.revision,
            fetched_at=datetime.fromtimestamp(state.stored.fetched_at, UTC),
            source=state.source,
            stale=self._stale or self._stopped is not None,
        )

    # Listeners

    def on_change(
        self,
        keys_or_listener: list[str] | tuple[str, ...] | ChangeListener,
        listener: ChangeListener | None = None,
    ) -> Callable[[], None]:
        """Calls ``listener(values, changes)`` when values change. Returns an unsubscribe function.

        Pass a list of keys first to hear about those only.
        """
        if callable(keys_or_listener) and listener is None:
            subscription = _Subscription(None, keys_or_listener)
        elif not callable(keys_or_listener) and callable(listener):
            subscription = _Subscription(frozenset(keys_or_listener), listener)
        else:
            raise DopbaseConfigError("on_change needs a listener function.")
        self._change_listeners.append(subscription)
        return lambda: _discard(self._change_listeners, subscription)

    def on_error(self, listener: ErrorListener) -> Callable[[], None]:
        """Background refresh failures land here instead of crashing. Returns an unsubscribe function."""
        if not callable(listener):
            raise DopbaseConfigError("on_error needs a listener function.")
        self._error_listeners.append(listener)
        return lambda: _discard(self._error_listeners, listener)

    # Printing never shows the token or a value.

    def __repr__(self) -> str:
        keys = len(self._raw) if self._state else 0
        environment = repr(self._state.stored.snapshot.environment) if self._state else "None"
        return (
            f"{type(self).__name__}(host={self._config.base_url!r}, token={REDACTED_TOKEN!r}, "
            f"environment={environment}, keys={keys})"
        )

    def __str__(self) -> str:
        return f"{type(self).__name__}({self._config.base_url})"

    def __reduce__(self) -> NoReturn:
        raise TypeError(f"{type(self).__name__} can't be pickled: it holds the runner token.")

    # Decisions the drivers ask for

    def _decide_revalidation(self, has_wait_until: bool) -> Decision:
        state = self._state
        if self._stopped is not None or state is None:
            return "skip"
        now = self._clock()
        age = now - state.stored.fetched_at
        if age < self._config.ttl:
            return "skip"
        # During an outage, don't make every request wait out the timeout and retries again.
        if self._failed_at is not None and now - self._failed_at < self._config.ttl:
            return "skip"
        if has_wait_until and age < self._config.max_stale:
            return "background"
        return "wait"

    def _use_stored_without_asking(self, stored: StoredState | None) -> bool:
        return (
            stored is not None
            and self._config.refresh == "ttl"
            and self._clock() - stored.fetched_at < self._config.ttl
        )

    def _may_fall_back(self, stored: StoredState | None) -> bool:
        return (
            stored is not None
            and self._clock() - stored.fetched_at <= self._config.fallback_max_age
        )

    def _poll_delay(self) -> float:
        interval = self._config.interval
        base = min(interval * 2**self._failures, max(interval, _MAX_POLL_BACKOFF))
        return min(base * (0.9 + self._jitter() * 0.2), threading.TIMEOUT_MAX)

    # State changes

    def _raw_for(self, state: HeldState) -> dict[str, str]:
        return to_values(state.stored.snapshot.entries, self._defaults)

    def _accept(
        self,
        state: HeldState,
        raw: dict[str, str],
        output: Any,
        failure: BaseException | None,
        first: bool,
    ) -> ChangeSet | None:
        """Makes ``state`` current, or raises the schema's refusal and keeps the old values.

        Returns the changes listeners should hear about.
        """
        if failure is not None:
            issues = issues_from(failure)
            error = DopbaseValidationError(
                schema_message(state.stored.snapshot.environment, issues),
                issues,
                code="SCHEMA_INVALID",
            )
            if not first:
                # Don't download the same rejected revision again on every check.
                self._etag = state.stored.etag
                self._rejected = error
            raise error
        values = output if self._schema is not None else MappingProxyType(dict(raw))
        before = self._raw
        self._state = state
        self._etag = state.stored.etag
        self._rejected = None
        self._raw = raw
        self._values = values
        if first:
            return None
        changes = diff_values(before, raw)
        if not changes:
            return None
        self._debug(
            f"revision {state.stored.snapshot.revision[:12]}: {len(changes.added)} added, "
            f"{len(changes.changed)} changed, {len(changes.removed)} removed"
        )
        if self._sync is not None:
            self._inject(self._sync)
        return changes

    def _notify(self, changes: ChangeSet) -> None:
        touched = set(changes.keys)
        for subscription in list(self._change_listeners):
            if subscription.keys is not None and not subscription.keys & touched:
                continue
            try:
                result = subscription.listener(self._values, changes)
            except Exception as error:
                self._warn(f"An on_change listener raised: {error!r}")
                continue
            self._listener_result(result)

    def _listener_result(self, result: object) -> None:
        """The async SDK runs a coroutine a listener returns; the sync one can't."""
        if hasattr(result, "__await__"):
            close = getattr(result, "close", None)
            if callable(close):
                close()
            self._warn("on_change and on_error listeners can't be async on DopbaseSDK.")

    def _record_failure(self, error: DopbaseError) -> None:
        self._failed_at = self._clock()
        if is_access_error(error):
            # A revoked token must not keep pulling. Keep the values, stop asking.
            self._stopped = error
            self._cancel_poll()
        else:
            self._failures += 1
        self._stale = True

    def _record_unchanged(self) -> bool | None:
        """After a 304: whether to write the store, or ``None`` when the 304 confirms a refused revision."""
        now = self._clock()
        if self._rejected is not None:
            # Still the revision the schema refused. The held values are older than the server's.
            self._debug("no changes (304) to the refused revision")
            self._failed_at = now
            self._stale = True
            return None
        assert self._state is not None
        self._state = HeldState(replace(self._state.stored, fetched_at=now), "live")
        self._debug("no changes (304)")
        return self._config.refresh != "poll" or now - self._persisted_at >= _POLL_PERSIST_UNCHANGED

    def _record_refused(self) -> None:
        self._failed_at = self._clock()
        self._stale = True

    def _record_success(self) -> None:
        self._failed_at = None
        self._stale = False

    def _record_fallback(self, error: DopbaseError, stored: StoredState) -> None:
        when = datetime.fromtimestamp(stored.fetched_at, UTC).isoformat(timespec="milliseconds")
        self._warn(f"{error}\nUsing the stored copy from {when.replace('+00:00', 'Z')}.")
        self._stale = True
        # So 'ttl' serves this copy for one ttl instead of waiting out the outage again.
        self._failed_at = self._clock()

    def _cancel_poll(self) -> None:
        """Overridden by drivers that poll."""

    # Store

    def _pick_store(self, fallback: bool | CacheStore | FallbackOptions) -> CacheStore | None:
        if fallback is False:
            return None
        if isinstance(fallback, FallbackOptions):
            if fallback.store is False:
                return None
            if fallback.store is not None:
                return self._check_store(fallback.store)
            return FileStore()
        if fallback is True:
            return FileStore()
        return self._check_store(fallback)

    @staticmethod
    def _check_store(store: object) -> CacheStore:
        if not isinstance(store, CacheStore):
            raise DopbaseConfigError(
                "fallback must be True, False, a FallbackOptions or a store with get and set."
            )
        return store

    def _keys(self) -> CacheKeys:
        if self._cache_keys is None:
            self._cache_keys = derive_cache_keys(self._config.base_url, self._config.token)
        return self._cache_keys

    def _decode_stored(self, blob: bytes | None) -> StoredState | None:
        if not blob:
            return None
        state = decode_state(self._keys().key, blob)
        if state is None:
            self._debug("ignoring a stored copy that did not decrypt")
            return None
        # The copy is keyed by host and token only. Never serve it past a DOPBASE_ENV it doesn't match.
        reference = self._config.reference
        snap = state.snapshot
        if reference is not None and reference not in (
            snap.environment_id,
            f"{snap.project}/{snap.environment}",
        ):
            self._debug(f"ignoring a stored copy of {snap.environment}: env is {reference}")
            return None
        return state

    def _encoded_state(self) -> tuple[str, bytes, float] | None:
        state = self._state
        if self._store is None or state is None:
            return None
        keys = self._keys()
        return keys.id, encode_state(keys.key, state.stored), state.stored.fetched_at

    # Injection

    def _inject(self, options: InjectOptions) -> None:
        with self._env_lock:
            result = inject(os.environ, self._raw, options, self._injected)
            if not options.keep_token:
                take_env(os.environ, "DOPBASE_TOKEN")
        if result.blocked:
            self._warn(
                f"Not injecting {', '.join(result.blocked)}: these names load extra code. "
                "List them in allow to inject them anyway."
            )
        if options.sync:
            self._sync = options
        self._debug(f"injected {len(result.set)} variables into os.environ")

    # Errors and logging

    def _emit_error(self, error: BaseException) -> None:
        wrapped = (
            error
            if isinstance(error, DopbaseError)
            else DopbaseError(str(error) or type(error).__name__, code="UNEXPECTED")
        )
        if not isinstance(error, DopbaseError):
            wrapped.__cause__ = error
        if not self._error_listeners:
            self._warn(str(wrapped))
            return
        for listener in list(self._error_listeners):
            try:
                result = listener(wrapped)
            except Exception as thrown:
                self._warn(f"An on_error listener raised: {thrown!r}")
                continue
            self._listener_result(result)

    def _debug(self, message: str) -> None:
        self._logger.debug(message)

    def _warn(self, message: str) -> None:
        self._logger.warning(message)

    def _loaded(self) -> Any:
        if self._state is None:
            raise DopbaseError(
                "Secrets are not loaded yet. Call sdk.load() first.", code="NOT_LOADED"
            )
        return self._values

    def _assert_open(self) -> None:
        if self._closed:
            raise DopbaseError(f"This {type(self).__name__} was closed.", code="CLOSED")

    def _inject_options(self, value: bool | InjectOptions) -> InjectOptions | None:
        if value is False:
            return None
        if value is True:
            return InjectOptions()
        if isinstance(value, InjectOptions):
            return value
        raise DopbaseConfigError("inject must be True, False or an InjectOptions.")


def _discard(items: list[Any], item: object) -> None:
    for index, existing in enumerate(items):
        if existing is item:
            del items[index]
            return


def _field(values: object, key: str) -> Any:
    """A schema output's field, never one of its methods or internals."""
    kind = type(values)
    model_fields = getattr(kind, "model_fields", None)
    if isinstance(model_fields, Mapping):
        if key in model_fields:
            return getattr(values, key, None)
        extra = getattr(values, "model_extra", None)
        return extra.get(key) if isinstance(extra, Mapping) else None
    names = getattr(kind, "__dataclass_fields__", None) or getattr(kind, "_fields", None)
    if names is not None:
        return getattr(values, key, None) if key in names else None
    attributes = getattr(values, "__dict__", None)
    return attributes.get(key) if isinstance(attributes, dict) else None


def _default_logger() -> logging.Logger:
    # DEBUG=dopbase, as in the Node SDK, for apps that haven't set up logging.
    if _DEBUG_PATTERN.search(read_env("DEBUG") or "") and not _DEFAULT_LOGGER.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("[dopbase] %(message)s"))
        _DEFAULT_LOGGER.addHandler(handler)
        _DEFAULT_LOGGER.setLevel(logging.DEBUG)
    return _DEFAULT_LOGGER
