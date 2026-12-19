"""What changed between two sets of values, by key name."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from dopbase._http.snapshot import SecretEntry


@dataclass(frozen=True, slots=True)
class ChangeSet:
    """Key names only: values never leave the SDK through a change event's diff."""

    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.added or self.changed or self.removed)

    @property
    def keys(self) -> list[str]:
        return [*self.added, *self.changed, *self.removed]


def to_values(entries: Iterable[SecretEntry], defaults: Mapping[str, str] | None) -> dict[str, str]:
    values = dict(defaults or {})
    for entry in entries:
        values[entry.key] = entry.value
    return values


def diff_values(before: Mapping[str, str], after: Mapping[str, str]) -> ChangeSet:
    changes = ChangeSet()
    for key, value in after.items():
        if key not in before:
            changes.added.append(key)
        elif before[key] != value:
            changes.changed.append(key)
    changes.removed.extend(key for key in before if key not in after)
    return changes
