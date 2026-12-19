"""AES-256-GCM with an HKDF-SHA256 key, in the Node SDK's exact format.

Salt, AAD, info, the IV-then-ciphertext layout and the store id all match
``node-sdk/src/crypto.ts``, so a copy one SDK writes the other can read when
both point ``DOPBASE_CACHE_DIR`` at the same folder.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_SALT = b"dopbase-sdk-cache-v1"
_AAD = b"dopbase-sdk-record-v1"
_IV_BYTES = 12


@dataclass(frozen=True, slots=True)
class CacheKeys:
    id: str
    """The store key: a hash, so it reveals neither the token nor the host."""
    key: AESGCM

    def __repr__(self) -> str:
        return f"CacheKeys(id={self.id!r})"


def derive_cache_keys(base_url: str, token: str) -> CacheKeys:
    """One AES-256-GCM key per (host, token), derived with HKDF from the token."""
    digest = hashlib.sha256(f"dopbase-sdk-cache-id\0{base_url}\0{token}".encode()).digest()
    material = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=_SALT, info=base_url.encode()
    ).derive(token.encode())
    return CacheKeys(id=digest[:16].hex(), key=AESGCM(material))


def seal(key: AESGCM, plaintext: bytes) -> bytes:
    iv = os.urandom(_IV_BYTES)
    return iv + key.encrypt(iv, plaintext, _AAD)


def open_sealed(key: AESGCM, blob: bytes) -> bytes:
    """Raises if the blob was changed, or was sealed with another token."""
    return key.decrypt(blob[:_IV_BYTES], blob[_IV_BYTES:], _AAD)
