from __future__ import annotations

import os
from collections.abc import MutableMapping

# Values removed from os.environ by take_env. Module-level, so a later
# DopbaseSDK in the same process (one the app creates after
# `import dopbase.register`) still finds DOPBASE_TOKEN.
_taken: dict[str, str] = {}


def take_env(env: MutableMapping[str, str], name: str) -> None:
    """Removes ``name`` from ``env`` but keeps it for ``read_env``.

    Child processes and libraries reading ``os.environ`` no longer see it.
    """
    value = env.pop(name, None)
    if value is not None:
        _taken[name] = value


def read_env(name: str) -> str | None:
    """Reads an env var, then what ``take_env`` removed. An empty value counts as unset."""
    value = os.environ.get(name)
    if value:
        return value
    return _taken.get(name) or None
