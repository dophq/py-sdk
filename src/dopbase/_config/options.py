from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, urlsplit

from dopbase._config.duration import Duration, parse_duration
from dopbase._config.env import read_env
from dopbase._config.platform import PlatformInfo
from dopbase.errors import DopbaseConfigError

RefreshMode = Literal["auto", "once", "poll", "ttl"]
ResolvedRefresh = Literal["once", "poll", "ttl"]

RUNTIME_PATH = "/api/v1/runtime/secrets"
REDACTED_TOKEN = "dbs_***"  # noqa: S105 - a mask, not a credential
"""The token as it may appear anywhere a person could read it."""

_TOKEN_PATTERN = re.compile(r"dbs_[A-Za-z0-9_-]{43}")
_SCHEME_PATTERN = re.compile(r"[a-z][a-z\d+.-]*://", re.IGNORECASE | re.ASCII)
_HOSTNAME_PATTERN = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?")
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
_DEFAULT_PORTS = {"https": 443, "http": 80}
# What encodeURIComponent leaves alone besides what quote() always keeps, so
# both SDKs send the same URL.
_URI_COMPONENT_SAFE = "!*'()"
_MIN_INTERVAL = 15.0
_DEFAULT_MAX_STALE = 600.0


@dataclass(frozen=True, slots=True)
class ResolvedConfig:
    base_url: str
    """The server's origin plus any base path, without a trailing slash."""
    endpoint: str
    token: str
    reference: str | None
    refresh: ResolvedRefresh
    interval: float
    ttl: float
    max_stale: float
    timeout: float
    retries: int
    fallback_max_age: float


def resolve_config(
    *,
    platform: PlatformInfo,
    host: str | None,
    token: str | None,
    env: str | None,
    refresh: str | None,
    interval: Duration | None,
    ttl: Duration | None,
    max_stale: Duration | None,
    timeout: Duration | None,
    retries: int | None,
    fallback_max_age: Duration | None,
) -> ResolvedConfig:
    base_url = normalize_host(host if host is not None else read_env("DOPBASE_SERVER"))
    checked_token = _check_token(token if token is not None else read_env("DOPBASE_TOKEN"))
    reference = env if env is not None else read_env("DOPBASE_ENV")
    query = f"?reference={quote(reference, safe=_URI_COMPONENT_SAFE)}" if reference else ""
    endpoint = base_url + RUNTIME_PATH + query

    resolved_refresh = _resolve_refresh(refresh, platform)
    interval_s = parse_duration(interval if interval is not None else "5m", "interval")
    if interval_s < _MIN_INTERVAL:
        raise DopbaseConfigError("interval must be at least '15s'.")
    ttl_s = parse_duration(ttl if ttl is not None else "60s", "ttl")
    # Unset, it grows with ttl, so `ttl="1h"` alone is enough.
    max_stale_s = (
        max(_DEFAULT_MAX_STALE, ttl_s)
        if max_stale is None
        else parse_duration(max_stale, "max_stale")
    )
    if max_stale_s < ttl_s:
        raise DopbaseConfigError("max_stale must be at least as long as ttl.")
    timeout_s = parse_duration(timeout if timeout is not None else "5s", "timeout")
    if timeout_s <= 0:
        raise DopbaseConfigError("timeout must be more than 0.")
    retries = 2 if retries is None else retries
    if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 5:
        raise DopbaseConfigError("retries must be a whole number from 0 to 5.")
    max_age = parse_duration(
        fallback_max_age if fallback_max_age is not None else "7d", "fallback.max_age"
    )

    return ResolvedConfig(
        base_url=base_url,
        endpoint=endpoint,
        token=checked_token,
        reference=reference,
        refresh=resolved_refresh,
        interval=interval_s,
        ttl=ttl_s,
        max_stale=max_stale_s,
        timeout=timeout_s,
        retries=retries,
        fallback_max_age=max_age,
    )


def normalize_host(raw: str | None) -> str:
    """``acme.dopbase.dev`` -> ``https://acme.dopbase.dev``. Keeps a base path, drops a trailing slash.

    Produces the same string as the Node SDK's ``normalizeHost``, so the
    cache keys derived from it match across SDKs.
    """
    host = raw.strip() if raw else ""
    if not host:
        raise DopbaseConfigError(
            "No Dopbase server. Set DOPBASE_SERVER (for example acme.dopbase.dev) "
            f"or pass host=.{_old_name_hint()}",
            "HOST_MISSING",
        )
    with_scheme = host if _SCHEME_PATTERN.match(host) else f"https://{host}"
    invalid = DopbaseConfigError("DOPBASE_SERVER isn't a valid host or URL.", "HOST_INVALID")
    try:
        url = urlsplit(with_scheme)
        port = url.port
    except ValueError:
        raise invalid from None
    scheme = url.scheme.lower()
    if scheme == "dop":
        raise DopbaseConfigError(
            "dop:// connection strings aren't supported. "
            "Set DOPBASE_SERVER and DOPBASE_TOKEN instead.",
            "HOST_INVALID",
        )
    if scheme not in ("https", "http"):
        raise DopbaseConfigError("DOPBASE_SERVER must use https://.", "HOST_INVALID")
    if url.username is not None or url.password is not None:
        raise DopbaseConfigError(
            "DOPBASE_SERVER can't contain credentials. Put the token in DOPBASE_TOKEN.",
            "HOST_INVALID",
        )
    if url.query or url.fragment:
        raise DopbaseConfigError(
            "DOPBASE_SERVER can't have a query string or #fragment.", "HOST_INVALID"
        )
    hostname = _hostname(url.hostname)
    if hostname is None:
        raise invalid
    if scheme == "http" and hostname not in LOCAL_HOSTS:
        raise DopbaseConfigError(
            "Plain http:// is only allowed for localhost. Use https:// for this host.",
            "HOST_INSECURE",
        )
    origin = f"{scheme}://{hostname}"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        origin += f":{port}"
    path = quote(url.path, safe="/%:@!$&'()*+,;=-._~").rstrip("/")
    return origin + path


def _hostname(raw: str | None) -> str | None:
    """Lowercase, with IPv6 in brackets as WHATWG URLs write it. ``None`` if it isn't a host."""
    if not raw:
        return None
    if ":" in raw:
        try:
            return f"[{ipaddress.IPv6Address(raw).compressed}]"
        except ValueError:
            return None
    name = raw.lower()
    return name if _HOSTNAME_PATTERN.fullmatch(name) else None


def _old_name_hint() -> str:
    # Dopbase 0.2.4 renamed the CLI's DOPBASE_URL to DOPBASE_SERVER, and to the
    # server DOPBASE_HOST is the address it listens on, such as 0.0.0.0, which can
    # be set next to an app. Neither is read as the server to call, so a stale one
    # only gets a hint.
    names = [name for name in ("DOPBASE_HOST", "DOPBASE_URL") if read_env(name) is not None]
    if not names:
        return ""
    verb = "are" if len(names) > 1 else "is"
    return f"\n{' and '.join(names)} {verb} set, but the SDK reads the server only from DOPBASE_SERVER."


def _check_token(token: str | None) -> str:
    value = token.strip() if token else ""
    if not value:
        raise DopbaseConfigError(
            "No runner token. Set DOPBASE_TOKEN or pass token=.", "TOKEN_MISSING"
        )
    if not _TOKEN_PATTERN.fullmatch(value):
        raise DopbaseConfigError(
            "DOPBASE_TOKEN isn't a runner token. It should be dbs_ followed by 43 characters.",
            "TOKEN_INVALID",
        )
    return value


def _resolve_refresh(mode: str | None, platform: PlatformInfo) -> ResolvedRefresh:
    match mode if mode is not None else "auto":
        case "auto":
            return "poll" if platform.long_running else "ttl"
        case "once":
            return "once"
        case "poll":
            return "poll"
        case "ttl":
            return "ttl"
        case "stream":
            raise DopbaseConfigError(
                "refresh='stream' needs change events from the Dopbase server, "
                "which aren't available yet. Use 'poll'."
            )
        case _:
            raise DopbaseConfigError("refresh must be 'auto', 'once', 'poll' or 'ttl'.")
