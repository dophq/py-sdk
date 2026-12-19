import pytest
from helpers import TOKEN

from dopbase._config.options import normalize_host, resolve_config
from dopbase._config.platform import PlatformInfo
from dopbase.errors import DopbaseConfigError

SERVER = PlatformInfo("server", long_running=True, runtime="cpython/test")
SERVERLESS = PlatformInfo("serverless", long_running=False, runtime="cpython/test")


def resolve(platform: PlatformInfo = SERVER, **options: object):
    base = dict(
        host=None,
        token=None,
        env=None,
        refresh=None,
        interval=None,
        ttl=None,
        max_stale=None,
        timeout=None,
        retries=None,
        fallback_max_age=None,
    )
    base.update(options)
    return resolve_config(platform=platform, **base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("acme.dopbase.dev", "https://acme.dopbase.dev"),
        ("https://acme.dopbase.dev/", "https://acme.dopbase.dev"),
        ("https://example.com/dopbase/", "https://example.com/dopbase"),
        ("https://example.com/dopbase///", "https://example.com/dopbase"),
        ("https://acme.dopbase.dev:8443", "https://acme.dopbase.dev:8443"),
        ("http://localhost:8080", "http://localhost:8080"),
        ("http://127.0.0.1:8080", "http://127.0.0.1:8080"),
        ("http://[::1]:8080", "http://[::1]:8080"),
        ("  acme.dopbase.dev  ", "https://acme.dopbase.dev"),
        # What WHATWG URL does in the Node SDK, so both derive the same cache key.
        ("HTTPS://ACME.Dopbase.DEV", "https://acme.dopbase.dev"),
        ("https://acme.dopbase.dev:443/", "https://acme.dopbase.dev"),
        ("http://localhost:80", "http://localhost"),
        ("http://[0:0:0:0:0:0:0:1]:8080", "http://[::1]:8080"),
        ("https://example.com/a b", "https://example.com/a%20b"),
    ],
)
def test_normalizes_hosts_like_the_node_sdk(raw: str, expected: str) -> None:
    assert normalize_host(raw) == expected


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("http://acme.dopbase.dev", "HOST_INSECURE"),
        ("dop://dbs_x@acme.dopbase.dev", "HOST_INVALID"),
        ("ftp://acme.dopbase.dev", "HOST_INVALID"),
        ("https://user:pass@acme.dopbase.dev", "HOST_INVALID"),
        ("https://acme.dopbase.dev?x=1", "HOST_INVALID"),
        ("https://acme.dopbase.dev#top", "HOST_INVALID"),
        ("https://", "HOST_INVALID"),
        ("https://acme.dopbase.dev:99999", "HOST_INVALID"),
        ("https://exa mple.com", "HOST_INVALID"),
        ("", "HOST_MISSING"),
        (None, "HOST_MISSING"),
    ],
)
def test_refuses_bad_hosts_with_a_code(raw: str | None, code: str) -> None:
    with pytest.raises(DopbaseConfigError) as caught:
        normalize_host(raw)
    assert caught.value.code == code


def test_reads_dopbase_server_token_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOPBASE_SERVER", "acme.dopbase.dev")
    monkeypatch.setenv("DOPBASE_TOKEN", TOKEN)
    monkeypatch.setenv("DOPBASE_ENV", "payment-service/production")
    config = resolve()
    assert config.base_url == "https://acme.dopbase.dev"
    assert config.token == TOKEN
    assert config.endpoint == (
        "https://acme.dopbase.dev/api/v1/runtime/secrets?reference=payment-service%2Fproduction"
    )


def test_encodes_the_reference_like_encode_uri_component() -> None:
    config = resolve(host="acme.dopbase.dev", token=TOKEN, env="a b!*'()~&")
    assert config.endpoint.endswith("?reference=a%20b!*'()~%26")


def test_ignores_dopbase_host_and_says_it_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOPBASE_HOST", "0.0.0.0")
    with pytest.raises(DopbaseConfigError, match="DOPBASE_HOST is set") as caught:
        resolve(token=TOKEN)
    assert caught.value.code == "HOST_MISSING"


def test_names_both_old_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOPBASE_HOST", "acme.dopbase.dev")
    monkeypatch.setenv("DOPBASE_URL", "https://acme.dopbase.dev")
    with pytest.raises(DopbaseConfigError, match="DOPBASE_HOST and DOPBASE_URL are set"):
        resolve(token=TOKEN)


def test_leaves_out_the_old_name_hint_when_neither_is_set() -> None:
    with pytest.raises(DopbaseConfigError) as caught:
        resolve(token=TOKEN)
    assert " set, but " not in str(caught.value)


def test_uses_dopbase_server_over_dopbase_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOPBASE_SERVER", "acme.dopbase.dev")
    monkeypatch.setenv("DOPBASE_HOST", "0.0.0.0")
    assert resolve(token=TOKEN).base_url == "https://acme.dopbase.dev"


def test_lets_options_win_over_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOPBASE_SERVER", "env.dopbase.dev")
    monkeypatch.setenv("DOPBASE_ENV", "from-env")
    config = resolve(host="option.dopbase.dev", token=TOKEN, env="env_1")
    assert config.base_url == "https://option.dopbase.dev"
    assert config.reference == "env_1"


def test_applies_the_defaults() -> None:
    config = resolve(host="acme.dopbase.dev", token=TOKEN)
    assert (config.endpoint, config.reference) == (
        "https://acme.dopbase.dev/api/v1/runtime/secrets",
        None,
    )
    assert (config.interval, config.ttl, config.max_stale, config.timeout) == (300, 60, 600, 5)
    assert (config.retries, config.fallback_max_age) == (2, 7 * 86400)


def test_grows_an_unset_max_stale_with_a_longer_ttl() -> None:
    assert resolve(host="acme.dopbase.dev", token=TOKEN, ttl="1h").max_stale == 3600


def test_picks_poll_on_servers_and_ttl_on_serverless() -> None:
    assert resolve(host="h.dev", token=TOKEN).refresh == "poll"
    assert resolve(SERVERLESS, host="h.dev", token=TOKEN).refresh == "ttl"
    assert resolve(SERVERLESS, host="h.dev", token=TOKEN, refresh="once").refresh == "once"


def test_names_a_missing_token() -> None:
    with pytest.raises(DopbaseConfigError) as caught:
        resolve(host="acme.dopbase.dev")
    assert caught.value.code == "TOKEN_MISSING"


def test_names_a_malformed_token_without_printing_it() -> None:
    bad = "dbs_tooshort-secret-value"
    with pytest.raises(DopbaseConfigError) as caught:
        resolve(host="acme.dopbase.dev", token=bad)
    assert caught.value.code == "TOKEN_INVALID"
    assert bad not in str(caught.value)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"refresh": "stream"}, "change events"),
        ({"refresh": "sometimes"}, "refresh must be"),
        ({"interval": "1s"}, "at least '15s'"),
        ({"interval": "14s"}, "at least '15s'"),
        ({"ttl": "5m", "max_stale": "1m"}, "max_stale"),
        ({"timeout": 0}, "timeout"),
        ({"retries": 9}, "retries"),
        ({"retries": True}, "retries"),
    ],
)
def test_refuses_bad_options(extra: dict[str, object], message: str) -> None:
    with pytest.raises(DopbaseConfigError, match=message):
        resolve(host="acme.dopbase.dev", token=TOKEN, **extra)


def test_reads_fallback_max_age() -> None:
    config = resolve(host="acme.dopbase.dev", token=TOKEN, fallback_max_age="1d")
    assert config.fallback_max_age == 86400
