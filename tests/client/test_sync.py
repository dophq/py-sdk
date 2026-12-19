from __future__ import annotations

import logging
import os
import pickle
import threading
import traceback
from typing import Any

import pytest
from helpers import HOST, TOKEN, Clock, FakeRuntime, FakeScheduler, fake_runtime, store_with
from pydantic import BaseModel, Field, HttpUrl, ValidationError

from dopbase import (
    DopbaseAuthError,
    DopbaseConfigError,
    DopbaseError,
    DopbaseNetworkError,
    DopbaseSDK,
    DopbaseValidationError,
    FallbackOptions,
    InjectOptions,
    MemoryStore,
)
from dopbase._cache.crypto import derive_cache_keys


class Harness:
    def __init__(self) -> None:
        self.clock = Clock()
        self.scheduler = FakeScheduler(self.clock)

    def create(self, runtime: FakeRuntime, **options: Any) -> DopbaseSDK[Any]:
        settings: dict[str, Any] = {
            "host": HOST,
            "token": TOKEN,
            "refresh": "once",
            "fallback": False,
            "retries": 0,
            "transport": runtime,
        }
        settings.update(options)
        env: DopbaseSDK[Any] = DopbaseSDK(**settings)
        env._clock = self.clock
        env._call_later = self.scheduler
        env._jitter = lambda: 0.5  # waits exactly the interval, doubled per failure
        return env

    def store_with(self, values: dict[str, str], age: float, etag: str = '"etag-1"') -> MemoryStore:
        return store_with(values, age, self.clock.now, etag)


@pytest.fixture
def h() -> Harness:
    return Harness()


@pytest.fixture
def warnings(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.WARNING, logger="dopbase")
    return caplog


# Reading values


def test_loads_once_and_reads_from_memory(h: Harness) -> None:
    runtime = fake_runtime({"DATABASE_URL": "postgres://db", "EMPTY": ""})
    env = h.create(runtime).load()
    assert env.get("DATABASE_URL") == "postgres://db"
    assert env.require("DATABASE_URL") == "postgres://db"
    assert (env.has("EMPTY"), env.has("MISSING"), env.get("MISSING")) == (True, False, None)
    snapshot = env.snapshot()
    assert snapshot is not None
    assert (snapshot.project, snapshot.environment, snapshot.environment_id) == (
        "payment-service",
        "production",
        "env_000123",
    )
    assert (snapshot.revision, snapshot.source, snapshot.stale) == ("rev-1", "live", False)
    env.load()
    assert len(runtime.calls) == 1


def test_get_all_is_read_only(h: Harness) -> None:
    env = h.create(fake_runtime({"A": "1"})).load()
    with pytest.raises(TypeError):
        env.get_all()["A"] = "2"  # type: ignore[index]


def test_raises_before_load(h: Harness) -> None:
    env = h.create(fake_runtime({"A": "1"}))
    with pytest.raises(DopbaseError) as caught:
        env.get("A")
    assert caught.value.code == "NOT_LOADED"
    assert env.snapshot() is None


def test_require_names_the_missing_key_and_environment(h: Harness) -> None:
    env = h.create(fake_runtime({"A": "1"})).load()
    with pytest.raises(DopbaseError) as caught:
        env.require("B")
    assert caught.value.code == "KEY_MISSING"
    assert str(caught.value) == 'B isn\'t set in "production".'


def test_shares_one_request_between_concurrent_loads(h: Harness) -> None:
    gate = threading.Event()
    runtime = fake_runtime({"A": "1"})

    def slow(request):  # type: ignore[no-untyped-def]
        gate.wait(2)
        return runtime(request)

    env = h.create(runtime, transport=slow)
    threads = [threading.Thread(target=env.load) for _ in range(5)]
    for thread in threads:
        thread.start()
    gate.set()
    for thread in threads:
        thread.join(5)
    assert len(runtime.calls) == 1
    assert env.get("A") == "1"


def test_gives_every_concurrent_load_the_same_failure(h: Harness) -> None:
    gate = threading.Event()
    runtime = fake_runtime()

    def slow(request):  # type: ignore[no-untyped-def]
        gate.wait(2)
        raise ConnectionRefusedError(61, "refused")

    env = h.create(runtime, transport=slow)
    errors: list[BaseException] = []

    def load() -> None:
        try:
            env.load()
        except DopbaseError as error:
            errors.append(error)

    threads = [threading.Thread(target=load) for _ in range(3)]
    for thread in threads:
        thread.start()
    gate.set()
    for thread in threads:
        thread.join(5)
    assert [type(e) for e in errors] == [DopbaseNetworkError] * 3


def test_uses_defaults_only_for_keys_the_server_lacks(h: Harness) -> None:
    env = h.create(fake_runtime({"A": "server"}), defaults={"A": "default", "B": "default"}).load()
    assert dict(env.get_all()) == {"A": "server", "B": "default"}


def test_sends_the_env_guard_as_reference(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    h.create(runtime, env="payment-service/production").load()
    assert runtime.calls[0].url == (
        f"{HOST}/api/v1/runtime/secrets?reference=payment-service%2Fproduction"
    )


# Schema


class Settings(BaseModel):
    DATABASE_URL: HttpUrl
    PORT: int = Field(default=3000)


def test_parses_values_with_a_pydantic_model(h: Harness) -> None:
    env = h.create(
        fake_runtime({"DATABASE_URL": "https://db.example", "PORT": "8080"}), schema=Settings
    ).load()
    assert env.get("PORT") == 8080
    assert isinstance(env.get_all(), Settings)
    assert env.get_all().PORT == 8080


def test_reads_only_the_model_fields_and_extras(h: Harness) -> None:
    class Loose(BaseModel, extra="allow"):
        PORT: int

    env = h.create(fake_runtime({"PORT": "8080", "EXTRA": "x"}), schema=Loose).load()
    assert (env.get("PORT"), env.get("EXTRA")) == (8080, "x")
    assert (env.get("model_dump"), env.has("model_fields"), env.get("__class__")) == (
        None,
        False,
        None,
    )


def test_accepts_a_plain_callable_schema(h: Harness) -> None:
    env = h.create(
        fake_runtime({"PORT": "8080"}), schema=lambda raw: {"PORT": int(raw["PORT"])}
    ).load()
    assert env.get("PORT") == 8080


def test_rejects_the_first_load_with_key_names_never_values(h: Harness) -> None:
    env = h.create(
        fake_runtime({"DATABASE_URL": "not a url but a secret", "PORT": "eighty"}), schema=Settings
    )
    with pytest.raises(DopbaseValidationError) as caught:
        env.load()
    error = caught.value
    assert error.code == "SCHEMA_INVALID"
    assert [issue.key for issue in error.issues] == ["DATABASE_URL", "PORT"]
    lines = str(error).split("\n")
    assert lines[0] == '2 secrets in "production" don\'t match your schema:'
    assert lines[1].startswith("  - DATABASE_URL: ")
    assert lines[2].startswith("  - PORT: ")
    assert lines[3] == "Fix them in Dopbase, or change the schema."
    printed = "".join(traceback.format_exception(error))
    assert "not a url but a secret" not in printed
    assert "eighty" not in printed


def test_keeps_the_pydantic_error_out_of_the_traceback(h: Harness) -> None:
    env = h.create(fake_runtime({"PORT": "eighty-secret"}), schema=Settings)
    with pytest.raises(DopbaseValidationError) as caught:
        env.load()
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert not isinstance(caught.value.__context__, ValidationError)


def test_words_a_single_failing_key_in_the_singular(h: Harness) -> None:
    env = h.create(fake_runtime({"DATABASE_URL": "nope"}), schema=Settings)
    with pytest.raises(DopbaseValidationError) as caught:
        env.load()
    message = str(caught.value)
    assert message.startswith('1 secret in "production" doesn\'t match your schema:\n')
    assert message.endswith("\nFix it in Dopbase, or change the schema.")


def test_names_only_the_exception_type_from_a_plain_callable(h: Harness) -> None:
    def schema(raw: dict[str, str]) -> dict[str, int]:
        return {"PORT": int(raw["PORT"])}  # ValueError quotes the value

    with pytest.raises(DopbaseValidationError) as caught:
        h.create(fake_runtime({"PORT": "hunter2"}), schema=schema).load()
    assert "hunter2" not in str(caught.value)
    assert caught.value.issues[0].message == "the schema raised ValueError"


def test_refuses_an_async_schema(h: Harness) -> None:
    async def schema(raw: dict[str, str]) -> dict[str, str]:
        return raw

    with pytest.raises(DopbaseValidationError, match="needs AsyncDopbaseSDK"):
        h.create(fake_runtime({"A": "1"}), schema=schema).load()


def test_refuses_a_schema_it_cant_call() -> None:
    with pytest.raises(DopbaseConfigError, match="schema must be"):
        DopbaseSDK(host=HOST, token=TOKEN, schema=42)  # type: ignore[call-overload]


# Errors the app sees


def test_keeps_status_and_request_id_when_the_server_answered(h: Harness) -> None:
    runtime = fake_runtime()
    runtime.fail(401, "AUTHENTICATION_INVALID")
    with pytest.raises(DopbaseAuthError) as caught:
        h.create(runtime).load()
    error = caught.value
    assert (error.code, error.status, error.request_id) == (
        "AUTHENTICATION_INVALID",
        401,
        "req-err",
    )


def test_prints_without_empty_fields(h: Harness) -> None:
    class Port(BaseModel):
        PORT: int

    env = h.create(fake_runtime({"PORT": "eighty"}), schema=Port)
    with pytest.raises(DopbaseValidationError) as caught:
        env.load()
    assert "status" not in repr(caught.value)
    assert "request_id" not in repr(caught.value)
    assert len(caught.value.issues) == 1
    assert isinstance(caught.value.issues, tuple)


# Poll


def test_poll_checks_with_the_etag_and_reports_changes_by_key(h: Harness) -> None:
    runtime = fake_runtime({"A": "1", "B": "1", "C": "1"})
    env = h.create(runtime, refresh="poll", interval="15s").load()
    heard: list[tuple[dict[str, str], tuple[list[str], list[str], list[str]]]] = []
    only_c: list[object] = []
    env.on_change(lambda values, c: heard.append((dict(values), (c.added, c.changed, c.removed))))
    env.on_change(["C"], lambda values, c: only_c.append(c))

    h.scheduler.advance(15)
    assert len(runtime.calls) == 2
    assert runtime.sent_etag(1) == '"etag-1"'
    assert heard == []

    runtime.set({"A": "2", "B": "1", "D": "1"})
    h.scheduler.advance(15)
    assert heard == [({"A": "2", "B": "1", "D": "1"}, (["D"], ["A"], ["C"]))]
    assert len(only_c) == 1
    assert env.get("A") == "2"

    runtime.set({"A": "3", "B": "1", "D": "1"})
    h.scheduler.advance(15)
    assert len(heard) == 2
    assert len(only_c) == 1


def test_poll_unsubscribe_stops_a_listener(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="poll", interval="15s").load()
    heard: list[object] = []
    stop = env.on_change(lambda values, changes: heard.append(changes))
    stop()
    runtime.set({"A": "2"})
    h.scheduler.advance(15)
    assert heard == []


def test_poll_stops_once_the_token_is_revoked_keeping_the_values(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="poll", interval="15s").load()
    errors: list[DopbaseError] = []
    env.on_error(errors.append)

    runtime.fail(401, "AUTHENTICATION_INVALID")
    h.scheduler.advance(15)
    assert isinstance(errors[0], DopbaseAuthError)
    assert env.snapshot().stale is True  # type: ignore[union-attr]
    assert env.get("A") == "1"

    h.scheduler.advance(60)
    assert len(runtime.calls) == 2
    with pytest.raises(DopbaseAuthError):
        env.refresh()


def test_poll_backs_off_after_a_failure_and_recovers(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="poll", interval="15s").load()
    errors: list[DopbaseError] = []
    env.on_error(errors.append)

    runtime.fail(503, "INSTANCE_RESETTING")
    h.scheduler.advance(15)
    assert len(errors) == 1
    assert env.snapshot().stale is True  # type: ignore[union-attr]

    # The next check waits twice the interval.
    h.scheduler.advance(29)
    assert len(runtime.calls) == 2
    h.scheduler.advance(1)
    assert len(runtime.calls) == 3
    assert env.snapshot().stale is False  # type: ignore[union-attr]


def test_poll_backs_off_to_30m_while_the_server_is_down(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="poll").load()
    env.on_error(lambda error: None)
    for _ in range(6):
        runtime.fail(503, "INSTANCE_RESETTING")
    waits: list[float] = []
    for _ in range(6):
        before = h.clock.now
        due = min(p.at for p in h.scheduler.pending if not p.cancelled)
        h.scheduler.advance(due - before)
        waits.append(h.clock.now - before)
    # 5m, then doubled per failure, capped at 30m. Uncapped, the last would be 160m.
    assert [w / 60 for w in waits] == [5, 10, 20, 30, 30, 30]


def test_poll_writes_the_stored_copy_on_changes_not_on_every_304(h: Harness) -> None:
    store = MemoryStore()
    writes: list[bytes] = []
    original = store.set
    store.set = lambda key, value: (writes.append(value), original(key, value))  # type: ignore[method-assign]
    runtime = fake_runtime({"A": "1"})
    h.create(runtime, refresh="poll", interval="15s", fallback=store).load()
    assert len(writes) == 1

    h.scheduler.advance(45)
    assert len(runtime.calls) == 4
    assert len(writes) == 1
    runtime.set({"A": "2"})
    h.scheduler.advance(15)
    assert len(writes) == 2


def test_poll_keeps_old_values_when_new_ones_fail_the_schema(h: Harness) -> None:
    class Port(BaseModel):
        PORT: int

    runtime = fake_runtime({"PORT": "80"})
    env = h.create(runtime, refresh="poll", interval="15s", schema=Port).load()
    errors: list[DopbaseError] = []
    env.on_error(errors.append)

    runtime.set({"PORT": "eighty"})
    h.scheduler.advance(15)
    assert env.get("PORT") == 80
    assert [e.code for e in errors] == ["SCHEMA_INVALID"]

    h.scheduler.advance(15)
    # Not downloaded again: the refused revision's ETag is sent.
    assert runtime.sent_etag(2) == runtime.etag
    snapshot = env.snapshot()
    assert snapshot is not None
    assert (snapshot.revision, snapshot.stale) == ("rev-1", True)
    assert len(errors) == 1
    with pytest.raises(DopbaseValidationError):
        env.refresh()

    runtime.set({"PORT": "81"})
    env.refresh()
    snapshot = env.snapshot()
    assert snapshot is not None
    assert (snapshot.revision, snapshot.stale) == ("rev-3", False)


def test_poll_stops_on_close(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="poll", interval="15s").load()
    env.close()
    h.scheduler.advance(60)
    assert len(runtime.calls) == 1
    assert env.get("A") == "1"
    with pytest.raises(DopbaseError) as caught:
        env.load()
    assert caught.value.code == "CLOSED"


def test_poll_runs_on_a_daemon_thread_by_default() -> None:
    runtime = fake_runtime({"A": "1"})
    env = DopbaseSDK(
        host=HOST, token=TOKEN, refresh="poll", fallback=False, transport=runtime
    ).load()
    timer = env._timer
    assert isinstance(timer, threading.Timer)
    assert timer.daemon is True
    env.close()
    assert not timer.is_alive() or timer.finished.is_set()


def test_close_interrupts_a_retry_wait(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, retries=1)
    runtime.fail(503, "X", **{"retry-after": "4"})
    threading.Timer(0.1, env.close).start()
    with pytest.raises(DopbaseError):
        env.load()
    assert len(runtime.calls) == 1


# ttl


def test_ttl_trusts_values_then_refreshes_in_the_background_until_max_stale(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="ttl", ttl="1m", max_stale="10m").load()
    handed: list[Any] = []

    h.clock.advance(30)
    env.load(wait_until=handed.append)
    assert len(runtime.calls) == 1

    runtime.set({"A": "2"})
    h.clock.advance(60)
    env.load(wait_until=handed.append)
    assert env.get("A") == "1"
    assert len(handed) == 1
    handed[0]()
    assert env.get("A") == "2"

    runtime.set({"A": "3"})
    h.clock.advance(11 * 60)
    env.load(wait_until=handed.append)
    assert env.get("A") == "3"
    assert len(handed) == 1


def test_ttl_waits_for_the_check_without_wait_until(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="ttl", ttl="1m").load()
    runtime.set({"A": "2"})
    h.clock.advance(61)
    env.load()
    assert env.get("A") == "2"


def test_ttl_keeps_serving_when_the_check_fails_and_waits_a_ttl(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="ttl", ttl="1m").load()
    errors: list[DopbaseError] = []
    env.on_error(errors.append)
    runtime.unreachable()
    h.clock.advance(61)
    env.load()
    assert env.get("A") == "1"
    assert [type(e) for e in errors] == [DopbaseNetworkError]

    h.clock.advance(30)
    env.load()
    assert len(runtime.calls) == 2
    h.clock.advance(31)
    env.load()
    assert len(runtime.calls) == 3


def test_ttl_hands_the_store_write_after_a_background_check_to_wait_until(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="ttl", ttl="1m", fallback=MemoryStore())
    env.load(wait_until=lambda work: None)
    handed: list[Any] = []
    h.clock.advance(61)
    env.load(wait_until=handed.append)
    handed[0]()
    assert len(handed) == 2


# Stored copy


def test_sends_the_stored_etag_on_a_cold_start_and_uses_the_copy_on_a_304(h: Harness) -> None:
    runtime = fake_runtime({"A": "stored"})
    env = h.create(runtime, fallback=h.store_with({"A": "stored"}, 3600)).load()
    assert runtime.sent_etag(0) == '"etag-1"'
    assert env.get("A") == "stored"
    assert env.snapshot().source == "live"  # type: ignore[union-attr]


def test_skips_the_server_inside_ttl(h: Harness) -> None:
    runtime = fake_runtime({"A": "live"})
    store = h.store_with({"A": "stored"}, 10)
    env = h.create(runtime, refresh="ttl", ttl="1m", fallback=store).load()
    assert runtime.calls == []
    assert env.get("A") == "stored"
    assert env.snapshot().source == "store"  # type: ignore[union-attr]


def test_asks_the_server_when_the_copy_inside_ttl_fails_the_schema(h: Harness) -> None:
    class Both(BaseModel):
        A: str
        NEW_KEY: str

    runtime = fake_runtime({"A": "live", "NEW_KEY": "x"})
    store = h.store_with({"A": "stored"}, 10)
    env = h.create(runtime, refresh="ttl", ttl="1m", fallback=store, schema=Both).load()
    assert env.get("NEW_KEY") == "x"
    assert runtime.sent_etag(0) is None


def test_reports_the_outage_not_the_schema_when_the_fallback_copy_fails_it(h: Harness) -> None:
    class New(BaseModel):
        NEW_KEY: str

    runtime = fake_runtime()
    runtime.unreachable()
    store = h.store_with({"A": "stored"}, 3600)
    with pytest.raises(DopbaseNetworkError):
        h.create(runtime, fallback=store, schema=New).load()


def test_uses_a_copy_only_for_the_environment_env_names(h: Harness) -> None:
    store = h.store_with({"A": "stored"}, 10)
    matching = fake_runtime({"A": "live"})
    for reference in ("payment-service/production", "env_000123"):
        h.create(matching, refresh="ttl", ttl="1m", fallback=store, env=reference).load()
    assert matching.calls == []

    other = fake_runtime({"A": "live"})
    env = h.create(
        other, refresh="ttl", ttl="1m", fallback=store, env="payment-service/staging"
    ).load()
    assert len(other.calls) == 1
    assert env.get("A") == "live"


def test_falls_back_when_the_server_is_down(h: Harness, warnings: pytest.LogCaptureFixture) -> None:
    runtime = fake_runtime()
    runtime.unreachable()
    env = h.create(runtime, fallback=h.store_with({"A": "stored"}, 3600)).load()
    assert env.get("A") == "stored"
    snapshot = env.snapshot()
    assert snapshot is not None
    assert (snapshot.source, snapshot.stale) == ("store", True)
    assert "Using the stored copy from" in warnings.text


def test_waits_a_ttl_after_falling_back_before_trying_again(h: Harness) -> None:
    runtime = fake_runtime()
    runtime.unreachable()
    store = h.store_with({"A": "stored"}, 3600)
    env = h.create(runtime, refresh="ttl", ttl="1m", fallback=store).load()
    env.load()
    assert len(runtime.calls) == 1
    assert env.get("A") == "stored"


def test_never_falls_back_on_an_auth_error(h: Harness) -> None:
    runtime = fake_runtime()
    runtime.fail(401, "AUTHENTICATION_INVALID")
    with pytest.raises(DopbaseAuthError):
        h.create(runtime, fallback=h.store_with({"A": "stored"}, 1)).load()


def test_ignores_a_copy_older_than_fallback_max_age(h: Harness) -> None:
    runtime = fake_runtime()
    runtime.unreachable()
    store = h.store_with({"A": "stored"}, 2 * 86400)
    with pytest.raises(DopbaseNetworkError):
        h.create(runtime, fallback=FallbackOptions(store=store, max_age="1d")).load()


def test_raises_with_no_network_and_no_copy(h: Harness) -> None:
    runtime = fake_runtime()
    runtime.unreachable()
    with pytest.raises(DopbaseNetworkError):
        h.create(runtime).load()


def test_keeps_the_copy_encrypted(h: Harness) -> None:
    store = MemoryStore()
    h.create(fake_runtime({"A": "very-secret-value"}), fallback=store).load()
    keys = derive_cache_keys(HOST, TOKEN)
    blob = store.get(keys.id)
    assert blob is not None
    assert b"very-secret-value" not in blob
    assert TOKEN not in keys.id


def test_writes_the_default_file_store_under_dopbase_cache_dir(
    h: Harness, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOPBASE_CACHE_DIR", str(tmp_path))
    h.create(fake_runtime({"A": "1"}), fallback=True).load()
    assert os.listdir(tmp_path) == [f"{derive_cache_keys(HOST, TOKEN).id}.bin"]


# Injection


@pytest.fixture
def scrub_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("SDK_INJECT_A", "SDK_INJECT_B", "NODE_OPTIONS"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.usefixtures("scrub_environ")
def test_inject_fills_os_environ_and_removes_the_token(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOPBASE_TOKEN", TOKEN)
    h.create(fake_runtime({"SDK_INJECT_A": "1"}), token=None).load(inject=True)
    assert os.environ.get("SDK_INJECT_A") == "1"
    assert "DOPBASE_TOKEN" not in os.environ
    # Another SDK in the same process, as with `import dopbase.register` plus one in the app.
    later = h.create(fake_runtime({"SDK_INJECT_A": "1"}), token=None).load()
    assert later.get("SDK_INJECT_A") == "1"


@pytest.mark.usefixtures("scrub_environ")
def test_inject_keeps_the_token_and_syncs_later_changes_when_asked(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DOPBASE_TOKEN", TOKEN)
    runtime = fake_runtime({"SDK_INJECT_A": "1"})
    env = h.create(runtime, token=None).load(inject=InjectOptions(keep_token=True, sync=True))
    assert os.environ["DOPBASE_TOKEN"] == TOKEN
    runtime.set({"SDK_INJECT_B": "2"})
    env.refresh()
    assert "SDK_INJECT_A" not in os.environ
    assert os.environ["SDK_INJECT_B"] == "2"


@pytest.mark.usefixtures("scrub_environ")
def test_inject_warns_about_blocked_names(h: Harness, warnings: pytest.LogCaptureFixture) -> None:
    h.create(fake_runtime({"NODE_OPTIONS": "--require evil"})).load(inject=True)
    assert "NODE_OPTIONS" not in os.environ
    assert "Not injecting NODE_OPTIONS" in warnings.text


# Redaction and safety


def test_never_prints_the_token_or_values(h: Harness) -> None:
    env = h.create(fake_runtime({"PASSWORD": "hunter2"})).load()
    for text in (repr(env), str(env), f"{env!r}"):
        assert TOKEN not in text
        assert "hunter2" not in text
    assert "token='dbs_***'" in repr(env)


def test_cant_be_pickled(h: Harness) -> None:
    env = h.create(fake_runtime({"A": "1"})).load()
    with pytest.raises(TypeError, match="runner token"):
        pickle.dumps(env)


def test_warns_when_a_background_error_has_no_listener(
    h: Harness, warnings: pytest.LogCaptureFixture
) -> None:
    runtime = fake_runtime({"A": "1"})
    h.create(runtime, refresh="poll", interval="15s").load()
    runtime.fail(503, "INTERNAL_ERROR")
    h.scheduler.advance(15)
    assert "returned 503" in warnings.text


def test_a_raising_listener_doesnt_stop_the_others(
    h: Harness, warnings: pytest.LogCaptureFixture
) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime).load()
    heard: list[object] = []

    def boom(values: object, changes: object) -> None:
        raise RuntimeError("listener bug")

    env.on_change(boom)
    env.on_change(lambda values, changes: heard.append(changes))
    runtime.set({"A": "2"})
    env.refresh()
    assert len(heard) == 1
    assert "An on_change listener raised" in warnings.text


def test_on_change_needs_a_listener(h: Harness) -> None:
    env = h.create(fake_runtime())
    with pytest.raises(DopbaseConfigError, match="listener"):
        env.on_change(["A"])  # type: ignore[call-overload]


def test_turns_on_debug_logs_with_debug_dopbase(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    logger = logging.getLogger("dopbase")
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "level", logging.NOTSET)
    monkeypatch.setenv("DEBUG", "app,dopbase")
    DopbaseSDK(
        host=HOST, token=TOKEN, refresh="once", fallback=False, transport=fake_runtime({"A": "1"})
    ).load(inject=False)
    runtime = fake_runtime({"A": "1"})
    env = DopbaseSDK(host=HOST, token=TOKEN, refresh="once", fallback=False, transport=runtime)
    env.load()
    runtime.set({"A": "2"})
    env.refresh()
    assert "[dopbase] revision rev-2: 0 added, 1 changed, 0 removed" in capsys.readouterr().err


def test_context_manager_closes(h: Harness) -> None:
    with h.create(fake_runtime({"A": "1"})) as env:
        env.load()
    with pytest.raises(DopbaseError) as caught:
        env.refresh()
    assert caught.value.code == "CLOSED"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork")
def test_reschedules_polling_in_a_forked_child(h: Harness) -> None:
    runtime = fake_runtime({"A": "1"})
    env = h.create(runtime, refresh="poll", interval="15s").load()
    parent_timer = env._timer
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        os.close(read)
        scheduled = env._timer is not None and env._timer is not parent_timer
        os.write(write, b"1" if scheduled else b"0")
        os._exit(0)
    os.close(write)
    result = os.read(read, 1)
    os.waitpid(pid, 0)
    assert result == b"1"
