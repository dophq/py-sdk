from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, NoReturn

from dopbase.errors import DopbaseIssue, DopbaseValidationError

# The server's own limit; the CLI checks the same.
MAX_ENTRIES = 1000


@dataclass(frozen=True, slots=True)
class SecretEntry:
    key: str
    value: str


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    """``data`` of a ``RUNTIME_SECRETS_FETCHED`` response."""

    project_id: str
    project: str
    environment: str
    environment_id: str
    revision: str
    """Changes when a secret or the ``.env`` layout changes."""
    entries: tuple[SecretEntry, ...]

    def to_json(self) -> dict[str, Any]:
        """The wire shape, camelCase, as the Node SDK stores it."""
        return {
            "projectId": self.project_id,
            "project": self.project,
            "environment": self.environment,
            "environmentId": self.environment_id,
            "revision": self.revision,
            "entries": [{"key": e.key, "value": e.value} for e in self.entries],
        }


_FIELDS = (
    ("projectId", "project_id"),
    ("project", "project"),
    ("environment", "environment"),
    ("environmentId", "environment_id"),
    ("revision", "revision"),
)


def validate_snapshot(data: object, request_id: str | None = None) -> RuntimeSnapshot:
    """The checks ``dopbase run`` makes before it trusts a response."""

    def fail(message: str, issues: list[DopbaseIssue] | None = None) -> NoReturn:
        raise DopbaseValidationError(
            f"The runtime response was invalid: {message}",
            issues or [DopbaseIssue(message)],
            code="RESPONSE_INVALID",
            request_id=request_id,
        )

    if not isinstance(data, dict):
        fail("data is missing.")
    fields: dict[str, str] = {}
    for wire, name in _FIELDS:
        value = data.get(wire)
        if not isinstance(value, str) or value == "":
            fail(f"{wire} is empty.")
        fields[name] = value
    entries = data.get("entries")
    if not isinstance(entries, list):
        fail("entries is not a list.")
    if len(entries) > MAX_ENTRIES:
        fail(f"more than {MAX_ENTRIES} entries.")
    seen: set[str] = set()
    clean: list[SecretEntry] = []
    for entry in entries:
        key = entry.get("key") if isinstance(entry, dict) else None
        value = entry.get("value") if isinstance(entry, dict) else None
        if not isinstance(key, str) or not isinstance(value, str):
            fail("an entry is malformed.")
        if key == "":
            fail("an entry has an empty key.")
        if "=" in key or "\0" in key:
            fail(
                f"key {json.dumps(key)} contains '=' or NUL.",
                [DopbaseIssue("contains '=' or NUL", key=key)],
            )
        if "\0" in value:
            fail(
                f"the value of {key} contains NUL.",
                [DopbaseIssue("value contains NUL", key=key)],
            )
        if key in seen:
            fail(f"key {key} appears twice.", [DopbaseIssue("duplicate key", key=key)])
        seen.add(key)
        clean.append(SecretEntry(key, value))
    return RuntimeSnapshot(**fields, entries=tuple(clean))
