"""Where the SDK keeps an encrypted copy of the last good secrets.

The copy is read on a cold start (inside ``ttl`` instead of the server,
otherwise to send the stored ETag) and when the server can't be reached.
Values arrive already encrypted, so a store never sees plaintext.
"""

from __future__ import annotations

import contextlib
import getpass
import os
import re
import secrets
import stat
import tempfile
import threading
from pathlib import Path
from typing import Protocol, runtime_checkable

from dopbase._config.env import read_env

__all__ = ["CacheStore", "FileStore", "MemoryStore", "default_cache_dir"]

_KEY_PATTERN = re.compile(r"[0-9a-f]+")


@runtime_checkable
class CacheStore(Protocol):
    """Blocking ``get``/``set``. The async SDK calls them in a worker thread."""

    def get(self, key: str) -> bytes | None: ...

    def set(self, key: str, value: bytes) -> None: ...


class MemoryStore:
    """Keeps entries in this process only. Useful in tests, or to share a copy between instances."""

    def __init__(self) -> None:
        self._entries: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> bytes | None:
        with self._lock:
            return self._entries.get(key)

    def set(self, key: str, value: bytes) -> None:
        with self._lock:
            self._entries[key] = bytes(value)


def default_cache_dir() -> Path:
    """``DOPBASE_CACHE_DIR`` if set, otherwise a per-user folder in the temp dir.

    The temp dir is writable on serverless platforms, where the app
    directory is read-only.
    """
    configured = read_env("DOPBASE_CACHE_DIR")
    if configured:
        return Path(configured)
    # The temp dir is shared, so another user could create a fixed name first.
    return Path(tempfile.gettempdir()) / f"dopbase-{_current_user()}"


def _current_user() -> str:
    if hasattr(os, "getuid"):
        return str(os.getuid())
    try:
        return re.sub(r"[^\w.-]", "_", getpass.getuser())
    except Exception:
        return "user"


class FileStore:
    """One encrypted file per host and token, readable by the current user only."""

    def __init__(self, directory: str | os.PathLike[str] | None = None) -> None:
        self._dir = Path(directory) if directory is not None else default_cache_dir()

    @property
    def directory(self) -> Path:
        return self._dir

    def get(self, key: str) -> bytes | None:
        path = self._path(key)
        try:
            self._check_dir()
            return path.read_bytes()
        except FileNotFoundError:
            return None

    def set(self, key: str, value: bytes) -> None:
        path = self._path(key)
        self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._check_dir()
        # Write then rename, so a reader never sees half a file.
        temp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as file:
                file.write(value)
            os.replace(temp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                temp.unlink()
            raise

    def _check_dir(self) -> None:
        """mkdir's mode doesn't apply to a folder that already exists, so check who owns it."""
        if not hasattr(os, "getuid"):
            return
        info = os.lstat(self._dir)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & stat.S_IWOTH
        ):
            raise PermissionError(
                f"{self._dir} must be a folder this user owns and others can't write to."
            )

    def _path(self, key: str) -> Path:
        if not _KEY_PATTERN.fullmatch(key):
            raise ValueError("Store keys must be hex.")
        return self._dir / f"{key}.bin"

    def __repr__(self) -> str:
        return f"FileStore({str(self._dir)!r})"
