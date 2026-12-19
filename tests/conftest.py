from __future__ import annotations

import pytest

_DOPBASE_ENV = (
    "DOPBASE_SERVER",
    "DOPBASE_HOST",
    "DOPBASE_URL",
    "DOPBASE_TOKEN",
    "DOPBASE_ENV",
    "DOPBASE_CACHE_DIR",
    "DEBUG",
    "AWS_LAMBDA_FUNCTION_NAME",
    "VERCEL",
    "NETLIFY",
    "K_SERVICE",
    "FUNCTION_TARGET",
    "FUNCTIONS_WORKER_RUNTIME",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no Dopbase or platform variables, and nothing taken by inject."""
    for name in _DOPBASE_ENV:
        monkeypatch.delenv(name, raising=False)
    from dopbase._config import env as _env

    monkeypatch.setattr(_env, "_taken", {})
