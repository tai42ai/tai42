"""The provider reads the resource manager makes: how many, and how much of the store they cover.

A stored object read with its type is one ``load_object``; a storage-id file load reads at
most one byte past the ``FILE_LOADING_MAX_BYTES`` cap; a directory delete lists no directory, only
the jq library's place for its held check. The store is a recording in-memory double.
"""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from tai42_skeleton.app.instance import app
from tai42_skeleton.jq_library import LIBRARY_DIR_ID
from tai42_skeleton.storage import StorageRegistry
from tai42_skeleton.template import ResourceManager, file_loading
from tai42_skeleton.template.errors import ContentNotLoadableError

from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, StoredFilesStorage, install_stored_file_ownership

pytestmark = pytest.mark.usefixtures("process_app_bound")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> InMemoryBytesStorage:
    """The app's provider: a recording store holding a directory, a sibling and a root object."""
    recording = StoredFilesStorage(install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership()))
    for path, data in {"dir/a.j2": b"A", "dir/sub/b.j2": b"B", "dirx/c.j2": b"C", "top.j2": b"T"}.items():
        recording.stage_stored_file(path, data, "text/plain")
    registry = StorageRegistry()
    registry.register_storage(lambda: recording)  # type: ignore[arg-type]
    monkeypatch.setattr(app, "_storage_registry", registry)
    monkeypatch.setattr(app, "_resource_manager_cache", None)
    set_ownership_gate(monkeypatch, enable=False)
    return recording


@pytest.fixture
def manager(store: InMemoryBytesStorage) -> ResourceManager:
    return app.storage.resource_manager


async def test_a_stored_read_with_its_type_is_one_provider_read(manager, store) -> None:
    assert await manager.load_stored("dir/a.j2") == (b"A", "text/plain")
    assert store.calls == [("load_object", "dir/a.j2")]


async def test_a_stored_read_without_its_type_reads_only_the_bytes(manager, store) -> None:
    assert await manager.load_stored("dir/a.j2", with_mime=False) == (b"A", None)
    assert store.calls == [("load_bytes", "dir/a.j2")]


async def test_a_storage_id_file_load_reads_one_byte_past_the_cap(manager, store, monkeypatch) -> None:
    monkeypatch.setattr(file_loading, "file_loading_settings", lambda: SimpleNamespace(max_bytes=64))
    store.stage_stored_file("notes/small.txt", b"the quick brown fox\n")
    assert await manager.load_file("notes/small.txt") == "the quick brown fox\n"
    assert store.calls == [("load_range", "notes/small.txt", 0, 65)]


async def test_a_storage_id_file_load_over_the_cap_is_refused_without_a_whole_read(manager, store, monkeypatch) -> None:
    monkeypatch.setattr(file_loading, "file_loading_settings", lambda: SimpleNamespace(max_bytes=64))
    store.stage_stored_file("notes/big.txt", b"x" * 10_000)
    with pytest.raises(ContentNotLoadableError, match="over the 64-byte FILE_LOADING_MAX_BYTES cap"):
        await manager.load_file("notes/big.txt")
    assert store.calls == [("load_range", "notes/big.txt", 0, 65)]


async def test_a_directory_delete_deletes_exactly_the_ids_it_is_given_listing_only_the_library_place(
    manager, store
) -> None:
    await manager.delete_template_dir("dir", ["dir/a.j2", "dir/sub/b.j2"], standing=nullcontext())
    assert [call for call in store.calls if call[0] == "list"] == [("list", LIBRARY_DIR_ID)]
    assert sorted(store.items) == ["dirx/c.j2", "top.j2"]


@pytest.mark.parametrize("name", ["....", " ", " . "])
async def test_a_directory_delete_of_a_name_the_key_guard_admits_deletes_its_ids(manager, store, name: str) -> None:
    store.stage_stored_file(f"{name}/a.j2", b"x")
    await manager.delete_template_dir(name, [f"{name}/a.j2"], standing=nullcontext())
    assert sorted(store.items) == ["dir/a.j2", "dir/sub/b.j2", "dirx/c.j2", "top.j2"]


@pytest.mark.parametrize("root", ["", "/", "//", ".", "/./", "a/..", "./x/../..", "../a", "a/../../b"])
async def test_a_directory_delete_of_the_root_is_refused_before_any_read(manager, store, root: str) -> None:
    with pytest.raises(ValueError, match="Refusing to delete the storage root"):
        await manager.delete_template_dir(root, [], standing=nullcontext())
    assert store.calls == []
    assert len(store.items) == 4
