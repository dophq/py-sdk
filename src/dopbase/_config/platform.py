from __future__ import annotations

import platform
from dataclasses import dataclass
from typing import Literal

from dopbase._config.env import read_env

PlatformName = Literal["serverless", "server"]

# AWS Lambda, Vercel, Netlify, Cloud Run, Cloud Functions, Azure Functions.
_SERVERLESS_ENV = (
    "AWS_LAMBDA_FUNCTION_NAME",
    "VERCEL",
    "NETLIFY",
    "K_SERVICE",
    "FUNCTION_TARGET",
    "FUNCTIONS_WORKER_RUNTIME",
)


@dataclass(frozen=True, slots=True)
class PlatformInfo:
    name: PlatformName
    long_running: bool
    """Threads keep running between requests, so polling works."""
    runtime: str
    """``implementation/version`` for the User-Agent header."""


def detect_platform() -> PlatformInfo:
    runtime = f"{platform.python_implementation().lower()}/{platform.python_version()}"
    if any(read_env(name) is not None for name in _SERVERLESS_ENV):
        return PlatformInfo("serverless", long_running=False, runtime=runtime)
    return PlatformInfo("server", long_running=True, runtime=runtime)
