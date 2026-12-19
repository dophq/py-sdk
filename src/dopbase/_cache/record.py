"""The record a store keeps: the Node SDK's format, sealed with the cache key."""

from __future__ import annotations

import json
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from dopbase._cache.crypto import open_sealed, seal
from dopbase._http.snapshot import RuntimeSnapshot, validate_snapshot

_RECORD_VERSION = 1


@dataclass(frozen=True, slots=True)
class StoredState:
    """What the SDK holds, and what a store keeps (encrypted)."""

    snapshot: RuntimeSnapshot
    etag: str | None
    fetched_at: float
    """When the server last confirmed these values, in seconds since the epoch."""


def encode_state(key: AESGCM, state: StoredState) -> bytes:
    # The Node SDK's record: camelCase, fetchedAt in whole milliseconds.
    record = {
        "v": _RECORD_VERSION,
        "snapshot": state.snapshot.to_json(),
        "etag": state.etag,
        "fetchedAt": round(state.fetched_at * 1000),
    }
    return seal(key, json.dumps(record, separators=(",", ":")).encode())


def decode_state(key: AESGCM, blob: bytes) -> StoredState | None:
    """``None`` for anything that doesn't decrypt or doesn't look like a record."""
    try:
        record = json.loads(open_sealed(key, blob))
        fetched_at = record.get("fetchedAt")
        if (
            record.get("v") != _RECORD_VERSION
            or isinstance(fetched_at, bool)
            or not isinstance(fetched_at, int | float)
        ):
            return None
        etag = record.get("etag")
        return StoredState(
            snapshot=validate_snapshot(record.get("snapshot")),
            etag=etag if isinstance(etag, str) else None,
            fetched_at=fetched_at / 1000,
        )
    except Exception:
        return None
