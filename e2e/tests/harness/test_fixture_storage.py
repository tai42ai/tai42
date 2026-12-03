"""The fixture storage backend keeps the storage contract: an upload seen whole, a path that names no object missing."""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.storage import Storage
from tai42_kit.settings import reset_all_settings

pytestmark = pytest.mark.needs("no-stack")

_OLD = b"o" * 65536
_NEW = b"n" * 65536


class _Registry:
    def register_storage(self, cls: type[Storage]) -> type[Storage]:
        return cls


@pytest.fixture
def fixture_storage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Storage:
    monkeypatch.setenv("E2E_FIXTURE_STORAGE_ROOT_PATH", str(tmp_path))
    reset_all_settings()
    with tai42_app.bound(SimpleNamespace(storage=_Registry())):
        from tai42_e2e_fixtures import storage as fixture_module
    return fixture_module.FixtureStorage()


def _root_entries(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


async def test_an_upload_lands_its_object_and_leaves_no_other_file(fixture_storage: Storage, tmp_path: Path) -> None:
    await fixture_storage.upload_bytes("d/a.bin", b"old")
    await fixture_storage.upload_bytes("d/a.bin", b"new")

    assert await fixture_storage.load_bytes("d/a.bin") == b"new"
    assert _root_entries(tmp_path) == ["objects/d/a.bin"]


async def test_an_upload_whose_replace_fails_leaves_the_object_as_it_stood(
    fixture_storage: Storage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_e2e_fixtures import storage as fixture_module

    await fixture_storage.upload_bytes("a.bin", b"old")

    def _replace_fails(_src: object, _dst: object) -> None:
        raise OSError("the rename failed")

    monkeypatch.setattr(fixture_module.os, "replace", _replace_fails)
    with pytest.raises(OSError, match="the rename failed"):
        await fixture_storage.upload_bytes("a.bin", b"new")

    assert await fixture_storage.load_bytes("a.bin") == b"old"
    assert _root_entries(tmp_path) == ["objects/a.bin"]


async def test_readers_during_uploads_read_the_old_or_the_new_object_whole(fixture_storage: Storage) -> None:
    await fixture_storage.upload_bytes("a.bin", _OLD)
    writing = True
    reads: list[bytes] = []

    async def _writer() -> None:
        nonlocal writing
        for i in range(200):
            await fixture_storage.upload_bytes("a.bin", _NEW if i % 2 else _OLD)
        writing = False

    async def _reader() -> None:
        while writing:
            reads.append(await fixture_storage.load_bytes("a.bin"))

    await asyncio.gather(_writer(), _reader(), _reader())

    assert reads
    assert [len(data) for data in reads if data not in (_OLD, _NEW)] == []


_READS_AND_DELETE: dict[str, Callable[[Storage, str], Awaitable[Any]]] = {
    "load_bytes": lambda storage, path: storage.load_bytes(path),
    "load": lambda storage, path: storage.load(path),
    "load_object": lambda storage, path: storage.load_object(path),
    "stat": lambda storage, path: storage.stat(path),
    "load_range": lambda storage, path: storage.load_range(path, 0, 4),
    "delete": lambda storage, path: storage.delete(path),
}


@pytest.mark.parametrize("method", list(_READS_AND_DELETE), ids=list(_READS_AND_DELETE))
@pytest.mark.parametrize("path", ["d", "a.txt/x"], ids=["a-directory", "under-a-file"])
async def test_a_path_that_names_no_stored_file_is_no_object(
    fixture_storage: Storage, tmp_path: Path, method: str, path: str
) -> None:
    await fixture_storage.upload_bytes("d/inner.txt", b"inner")
    await fixture_storage.upload_bytes("a.txt", b"a")

    with pytest.raises(FileNotFoundError, match=f"^Object not found: {path}$"):
        await _READS_AND_DELETE[method](fixture_storage, path)
    assert await fixture_storage.load_bytes("d/inner.txt") == b"inner"
    assert await fixture_storage.load_bytes("a.txt") == b"a"


class _FailingHandle:
    def __init__(self, handle: Any) -> None:
        self._handle = handle

    def __enter__(self) -> _FailingHandle:
        return self

    def __exit__(self, *exc: object) -> None:
        self._handle.close()

    def write(self, _data: bytes) -> int:
        raise OSError("the disk is full")


async def test_an_upload_whose_partial_write_fails_leaves_the_object_as_it_stood(
    fixture_storage: Storage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await fixture_storage.upload_bytes("a.bin", b"old")
    real_open = Path.open

    def _open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, mode, *args, **kwargs)
        return _FailingHandle(handle) if mode == "xb" else handle

    monkeypatch.setattr(Path, "open", _open)
    with pytest.raises(OSError, match="the disk is full"):
        await fixture_storage.upload_bytes("a.bin", b"new")

    assert await fixture_storage.load_bytes("a.bin") == b"old"
    assert _root_entries(tmp_path) == ["objects/a.bin"]


async def test_an_upload_whose_partial_file_cannot_be_removed_raises_its_removal_error_from_the_write_s(
    fixture_storage: Storage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_e2e_fixtures import storage as fixture_module

    await fixture_storage.upload_bytes("a.bin", b"old")

    def _replace_fails(_src: object, _dst: object) -> None:
        raise OSError("the rename failed")

    def _unlink_fails(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("the partial file is held")

    monkeypatch.setattr(fixture_module.os, "replace", _replace_fails)
    monkeypatch.setattr(fixture_module.Path, "unlink", _unlink_fails)
    with pytest.raises(PermissionError, match="the partial file is held") as caught:
        await fixture_storage.upload_bytes("a.bin", b"new")

    assert str(caught.value.__cause__) == "the rename failed"
    assert await fixture_storage.load_bytes("a.bin") == b"old"


async def test_a_cancelled_upload_runs_to_its_end_and_lands_its_object_whole(
    fixture_storage: Storage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_e2e_fixtures import storage as fixture_module

    await fixture_storage.upload_bytes("a.bin", b"old")
    real_replace = os.replace
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def _block_then_replace(src: str, dst: str) -> None:
        try:
            entered.set()
            release.wait(10)
            real_replace(src, dst)
        finally:
            finished.set()

    monkeypatch.setattr(fixture_module.os, "replace", _block_then_replace)
    task = asyncio.create_task(fixture_storage.upload_bytes("a.bin", b"new"))
    assert await asyncio.to_thread(entered.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    assert await asyncio.to_thread(finished.wait, 10)

    assert await fixture_storage.load_bytes("a.bin") == b"new"
    assert _root_entries(tmp_path) == ["objects/a.bin"]
