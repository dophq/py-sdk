import os
import stat
import tempfile
from pathlib import Path

import pytest

from dopbase.stores import FileStore, MemoryStore, default_cache_dir


def test_file_store_reads_back_what_it_wrote(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "cache")
    assert store.get("abc") is None
    store.set("abc", b"\x09\x08\x07")
    assert store.get("abc") == b"\x09\x08\x07"
    assert os.listdir(tmp_path / "cache") == ["abc.bin"]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX file modes")
def test_file_store_makes_the_folder_and_files_owner_only(tmp_path: Path) -> None:
    FileStore(tmp_path / "cache").set("abc", b"\x01")
    assert stat.S_IMODE(os.stat(tmp_path / "cache" / "abc.bin").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path / "cache").st_mode) == 0o700


def test_file_store_refuses_keys_that_could_escape_the_folder(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="hex"):
        FileStore(tmp_path).set("../etc", b"")


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership")
def test_file_store_refuses_a_folder_others_can_write_to(tmp_path: Path) -> None:
    os.chmod(tmp_path, 0o777)
    store = FileStore(tmp_path)
    with pytest.raises(PermissionError, match="others can't write"):
        store.set("abc", b"\x01")
    with pytest.raises(PermissionError, match="others can't write"):
        store.get("abc")


def test_file_store_removes_its_temp_file_when_the_write_fails(tmp_path: Path) -> None:
    # A non-empty folder where the file should go makes the rename fail.
    (tmp_path / "abc.bin" / "inside").mkdir(parents=True)
    with pytest.raises(OSError):  # noqa: PT011 - the message differs by platform
        FileStore(tmp_path).set("abc", b"\x01")
    assert os.listdir(tmp_path) == ["abc.bin"]


def test_default_cache_dir_uses_dopbase_cache_dir_then_a_per_user_temp_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = str(os.getuid()) if hasattr(os, "getuid") else None
    if user is not None:
        assert default_cache_dir() == Path(tempfile.gettempdir()) / f"dopbase-{user}"
    monkeypatch.setenv("DOPBASE_CACHE_DIR", "/var/cache/app")
    assert default_cache_dir() == Path("/var/cache/app")


def test_memory_store_keeps_entries_per_key() -> None:
    store = MemoryStore()
    store.set("a", b"1")
    assert (store.get("a"), store.get("b")) == (b"1", None)
