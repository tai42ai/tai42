"""The ``storage`` backup section carries every stored file byte for byte, with its ownership record.

The section reads the stored files from their records: an object with no record (another
concern's data) is not exported. A file whose bytes are UTF-8 text travels as ``content_text``,
any other as ``content_base64``, each with the ``content_type`` the store reports and its
``ownership``. The restore writes each row's record and its bytes with that content type. A
malformed entry (a row without its record among them), an entry a text-only store cannot hold,
and a path colliding with a directory are per-path rejections recorded in the report, leaving
the live stored file as it was; the rest of the section still restores.
"""

from __future__ import annotations

import base64
import builtins
import mimetypes
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Protocol

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.storage import ObjectStat, Storage, StoragePathConflictError
from tai42_contract.template import TemplateEviction

from tai42_skeleton.app import instance
from tai42_skeleton.backup import sections
from tai42_skeleton.backup.registry import BackupMode, import_mode
from tai42_skeleton.storage.ownership import StoredFileOwnership
from tai42_skeleton.storage.provider_records import STORED_FILE_RECORDS_PREFIX
from tai42_skeleton.template import ResourceManager

from .._fakes.listing import keys_under
from .._fakes.recording_storage import RecordingStorage
from .._fakes.stored_file_ownership import (
    HeldMemoryRecords,
    MemoryStoredFileOwnership,
    install_stored_file_ownership,
)
from .._fakes.stored_use import EveryStoredIdUsable
from .._fakes.template_holders import app_held_by

_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"


class _MemoryStorage(Storage):
    """A binary-native store keeping each object's bytes and the content type it was written with."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.types: dict[str, str | None] = {}

    async def load(self, path: str) -> str:
        return (await self.load_bytes(path)).decode("utf-8")

    async def load_bytes(self, path: str) -> bytes:
        try:
            return self.objects[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    async def list(self, directory: str | None = None) -> builtins.list[str]:
        return keys_under(sorted(self.objects), directory)

    async def upload(self, path: str, content: str) -> None:
        await self.upload_bytes(path, content.encode("utf-8"), "text/plain; charset=utf-8")

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        self.objects[path] = data
        self.types[path] = content_type

    async def stat(self, path: str) -> ObjectStat:
        if path not in self.objects:
            raise FileNotFoundError(path)
        return ObjectStat(content_type=self.types[path], size=len(self.objects[path]))

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        return (await self.load_bytes(path))[start : start + length]

    async def delete(self, path: str) -> None:
        del self.objects[path]
        del self.types[path]


class _TextOnlyStorage(Storage):
    """A store holding text only: it implements the text methods and inherits the contract's bytes bridges."""

    def __init__(self) -> None:
        self.texts: dict[str, str] = {}

    async def load(self, path: str) -> str:
        try:
            return self.texts[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    async def list(self, directory: str | None = None) -> builtins.list[str]:
        return keys_under(sorted(self.texts), directory)

    async def upload(self, path: str, content: str) -> None:
        self.texts[path] = content

    async def delete(self, path: str) -> None:
        del self.texts[path]

    async def stat(self, path: str) -> ObjectStat:
        content_type, _ = mimetypes.guess_type(path)
        return ObjectStat(content_type=content_type, size=len(await self.load_bytes(path)))

    async def load_range(self, path: str, start: int, length: int) -> bytes:
        return (await self.load_bytes(path))[start : start + length]


class _FailingStorage(_MemoryStorage):
    """A store whose reads fail the way an unreachable backend does."""

    async def load_bytes(self, path: str) -> bytes:
        raise ConnectionError(f"store unreachable reading {path!r}")


def _bound(manager: object):
    return tai42_app.bound(SimpleNamespace(storage=SimpleNamespace(resource_manager=manager)))


def _manager(store: Storage, evictions: list[TemplateEviction] | None = None) -> ResourceManager:
    sink = evictions if evictions is not None else []
    return ResourceManager(store, on_evicted=sink.append, held_by=app_held_by, stored_uses=EveryStoredIdUsable)


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


class _InstallProvider(Protocol):
    def __call__[S: Storage](self, store: S) -> S: ...


@pytest.fixture
def app_provider(monkeypatch: pytest.MonkeyPatch) -> _InstallProvider:
    """Make a store the app's storage provider, the one a restore's create asks whether a key holds an object."""

    def install[S: Storage](store: S) -> S:
        monkeypatch.setattr(instance.app._storage_registry, "_provider", store)
        return store

    return install


def _row(**content: object) -> dict[str, object]:
    return {**content, "ownership": StoredFileOwnership(owner="deployment").model_dump(mode="json")}


async def test_export_reads_each_stored_file_with_its_type_in_one_provider_read(
    records: MemoryStoredFileOwnership,
) -> None:
    store = RecordingStorage({"greeting.j2": (b"hello", "text/plain"), "assets/logo": (_PNG, "image/png")})
    records.own("greeting.j2")
    records.own("assets/logo")

    with _bound(_manager(store)):
        await sections._export_storage()

    assert sorted(store.calls) == [("load_object", "assets/logo"), ("load_object", "greeting.j2")]


async def test_export_carries_text_as_text_and_other_bytes_as_base64_with_the_stored_type_and_record(
    records: MemoryStoredFileOwnership,
) -> None:
    store = _MemoryStorage()
    await store.upload_bytes("greeting.j2", b"hello {{ name }}", "text/plain; charset=utf-8")
    # No suffix to infer a type from: the exported type is the one the store reports.
    await store.upload_bytes("assets/logo", _PNG, "image/png")
    records.own("greeting.j2")
    records.own("assets/logo")

    with _bound(_manager(store)):
        payload = await sections._export_storage()

    assert payload == {
        "greeting.j2": _row(content_text="hello {{ name }}", content_type="text/plain; charset=utf-8"),
        "assets/logo": _row(content_base64=base64.b64encode(_PNG).decode("ascii"), content_type="image/png"),
    }


async def test_export_leaves_out_an_object_with_no_record_without_reading_it(
    records: MemoryStoredFileOwnership,
) -> None:
    store = RecordingStorage({"inbound-media/a": (_PNG, "image/png"), "notes/b.txt": (b"kept", "text/plain")})
    records.own("notes/b.txt")

    with _bound(_manager(store)):
        payload = await sections._export_storage()

    assert payload == {"notes/b.txt": _row(content_text="kept", content_type="text/plain")}
    assert store.calls == [("load_object", "notes/b.txt")]


async def test_export_of_a_record_whose_object_is_gone_raises_naming_it(records: MemoryStoredFileOwnership) -> None:
    records.own("gone.txt")
    with _bound(_manager(_MemoryStorage())), pytest.raises(RuntimeError, match=r"stored file 'gone.txt' has"):
        await sections._export_storage()


async def test_export_reads_a_stored_id_that_looks_like_a_url_scheme_as_a_stored_object(
    records: MemoryStoredFileOwnership,
) -> None:
    store = _MemoryStorage()
    await store.upload_bytes("notes:2026.txt", b"plain", "text/plain")
    records.own("notes:2026.txt")

    with _bound(_manager(store)):
        payload = await sections._export_storage()

    assert payload == {"notes:2026.txt": _row(content_text="plain", content_type="text/plain")}


async def test_export_storage_failure_propagates(records: MemoryStoredFileOwnership) -> None:
    store = _FailingStorage()
    await store.upload_bytes("greeting.j2", b"hello", "text/plain")
    records.own("greeting.j2")

    with _bound(_manager(store)), pytest.raises(ConnectionError, match="store unreachable"):
        await sections._export_storage()


async def test_export_then_restore_reproduces_every_stored_file_byte_equal_with_its_type_and_record(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider
) -> None:
    source = _MemoryStorage()
    await source.upload_bytes("greeting.j2", "hëllo {{ name }}".encode(), "text/x-jinja")
    await source.upload_bytes("assets/logo", _PNG, "image/png")
    records.own("greeting.j2", "alice", visibility="shared", shared_with=["bob"])
    records.own("assets/logo")
    with _bound(_manager(source)):
        payload = await sections._export_storage()

    before = dict(records.records)
    records.records.clear()
    target = app_provider(_MemoryStorage())
    evictions: list[TemplateEviction] = []
    with _bound(_manager(target, evictions)), import_mode("overwrite"):
        report = await sections._import_storage(payload)

    assert (report.created, report.updated, report.skipped, report.errors) == (2, 0, 0, [])
    assert target.objects == source.objects
    assert target.types == source.types
    assert records.records == before
    # Every write evicts that path's compiled entry.
    assert [e.path for e in evictions] == ["assets/logo", "greeting.j2"]


async def test_a_restore_in_skip_mode_leaves_an_existing_stored_file_untouched(
    records: MemoryStoredFileOwnership,
) -> None:
    target = _MemoryStorage()
    await target.upload_bytes("a.txt", b"live", "text/plain")
    live = records.own("a.txt", "alice")
    with _bound(_manager(target)), import_mode("skip"):
        report = await sections._import_storage({"a.txt": _row(content_text="old", content_type=None)})

    assert report.details["skipped_existing"] == 1
    assert target.objects == {"a.txt": b"live"}
    assert records.records == {"a.txt": live}


async def test_a_row_without_its_ownership_record_is_refused_and_the_rest_restores(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider
) -> None:
    target = app_provider(_MemoryStorage())
    payload = {
        "old.txt": {"content_text": "old shape", "content_type": None},
        "clean.j2": _row(content_text="fine", content_type="text/plain"),
    }

    with _bound(_manager(target)), import_mode("overwrite"):
        report = await sections._import_storage(payload)

    assert (report.created, report.skipped) == (1, 1)
    assert report.errors == ["template 'old.txt': ownership: Field required"]
    assert target.objects == {"clean.j2": b"fine"}
    assert sorted(records.records) == ["clean.j2"]


async def test_a_row_whose_key_holds_an_object_that_is_no_stored_file_is_refused_and_the_rest_restores(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider
) -> None:
    target = app_provider(_MemoryStorage())
    await target.upload_bytes("loose.bin", b"another's", "application/octet-stream")
    payload = {
        "loose.bin": _row(content_text="from the backup", content_type=None),
        "clean.j2": _row(content_text="fine", content_type="text/plain"),
    }

    with _bound(_manager(target)), import_mode("overwrite"):
        report = await sections._import_storage(payload)

    assert (report.created, report.skipped) == (1, 1)
    assert report.errors == [
        "template 'loose.bin': cannot store 'loose.bin': an object that is no stored file holds that key"
    ]
    assert target.objects == {"loose.bin": b"another's", "clean.j2": b"fine"}
    assert sorted(records.records) == ["clean.j2"]


@pytest.mark.parametrize("mode", ["overwrite", "skip"])
async def test_a_row_under_the_reserved_prefix_is_refused_and_the_rest_restores(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider, mode: BackupMode
) -> None:
    target = app_provider(_MemoryStorage())
    reserved = f"{STORED_FILE_RECORDS_PREFIX}a.txt"
    payload = {
        reserved: _row(content_text="from the backup", content_type=None),
        "clean.j2": _row(content_text="fine", content_type="text/plain"),
    }

    with _bound(_manager(target)), import_mode(mode):
        report = await sections._import_storage(payload)

    assert (report.created, report.skipped) == (1, 1)
    assert report.errors == [
        f"template {reserved!r}: key {reserved} is under the platform's reserved prefix {STORED_FILE_RECORDS_PREFIX}"
    ]
    assert target.objects == {"clean.j2": b"fine"}
    assert sorted(records.records) == ["clean.j2"]


async def test_a_restore_in_overwrite_mode_writes_the_backup_s_record_and_object_over_an_existing_stored_file(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider
) -> None:
    target = app_provider(_MemoryStorage())
    await target.upload_bytes("a.txt", b"live", "text/plain")
    records.own("a.txt", "alice")
    backed_up = StoredFileOwnership(owner="bob", visibility="shared", shared_with=["carol"])
    row = {"content_text": "from the backup", "content_type": None, "ownership": backed_up.model_dump(mode="json")}

    with _bound(_manager(target)), import_mode("overwrite"):
        report = await sections._import_storage({"a.txt": row})

    assert (report.created, report.updated, report.errors) == (0, 1, [])
    assert target.objects == {"a.txt": b"from the backup"}
    assert records.records == {"a.txt": backed_up}


class _DeletedBeforeItsRow(MemoryStoredFileOwnership):
    """The records, with a delete of ``deleted``'s record and object landing at the first claim of it."""

    def __init__(self, store: Storage, deleted: str) -> None:
        super().__init__()
        self._store = store
        self._deleted: str | None = deleted

    @asynccontextmanager
    async def claim_or_hold(self, resource_id: str, ownership: StoredFileOwnership) -> AsyncIterator[HeldMemoryRecords]:
        if resource_id == self._deleted:
            self._deleted = None
            self.records.pop(resource_id)
            await self._store.delete(resource_id)
        async with super().claim_or_hold(resource_id, ownership) as claim:
            yield claim


async def test_an_overwrite_row_whose_stored_file_was_deleted_before_its_row_is_restored_as_a_create(
    monkeypatch: pytest.MonkeyPatch, app_provider: _InstallProvider
) -> None:
    target = app_provider(_MemoryStorage())
    await target.upload_bytes("a.txt", b"live", "text/plain")
    records = install_stored_file_ownership(monkeypatch, _DeletedBeforeItsRow(target, "a.txt"))
    records.own("a.txt", "alice")
    backed_up = StoredFileOwnership(owner="bob", visibility="shared", shared_with=["carol"])
    row = {"content_text": "from the backup", "content_type": None, "ownership": backed_up.model_dump(mode="json")}

    with _bound(_manager(target)), import_mode("overwrite"):
        report = await sections._import_storage({"a.txt": row})

    assert (report.created, report.updated, report.errors) == (1, 0, [])
    assert target.objects == {"a.txt": b"from the backup"}
    assert records.records == {"a.txt": backed_up}


class _ClaimedBeforeItsRow(MemoryStoredFileOwnership):
    """The records, with bob's create of ``claimed`` (its record and object) landing at the first claim of it."""

    def __init__(self, store: Storage, claimed: str) -> None:
        super().__init__()
        self._store = store
        self._claimed: str | None = claimed

    @asynccontextmanager
    async def claim_or_hold(self, resource_id: str, ownership: StoredFileOwnership) -> AsyncIterator[HeldMemoryRecords]:
        if resource_id == self._claimed:
            self._claimed = None
            await self._store.upload_bytes(resource_id, b"bob's", "text/plain")
            self.own(resource_id, "bob")
        async with super().claim_or_hold(resource_id, ownership) as claim:
            yield claim


@pytest.mark.parametrize("mode", ["overwrite", "skip"])
async def test_a_row_whose_key_became_a_stored_file_before_its_row_is_overwritten_or_skipped_per_mode(
    monkeypatch: pytest.MonkeyPatch, app_provider: _InstallProvider, mode: BackupMode
) -> None:
    target = app_provider(_MemoryStorage())
    records = install_stored_file_ownership(monkeypatch, _ClaimedBeforeItsRow(target, "a.txt"))
    backed_up = StoredFileOwnership(owner="deployment")
    payload = {
        "a.txt": _row(content_text="from the backup", content_type=None),
        "b.txt": _row(content_text="b", content_type=None),
    }

    with _bound(_manager(target)), import_mode(mode):
        report = await sections._import_storage(payload)

    if mode == "overwrite":
        assert (report.created, report.updated, report.errors) == (1, 1, [])
        assert target.objects == {"a.txt": b"from the backup", "b.txt": b"b"}
        assert records.records == {"a.txt": backed_up, "b.txt": backed_up}
    else:
        assert (report.details["skipped_existing"], report.created, report.errors) == (1, 1, [])
        assert target.objects == {"a.txt": b"bob's", "b.txt": b"b"}
        assert records.records == {"a.txt": StoredFileOwnership(owner="bob"), "b.txt": backed_up}


def _shared_row(**content: object) -> dict[str, object]:
    backed_up = StoredFileOwnership(owner="bob", visibility="shared", shared_with=["*"])
    return {**content, "ownership": backed_up.model_dump(mode="json")}


async def test_an_overwrite_row_a_text_only_store_cannot_hold_leaves_the_live_record_and_object_as_they_were(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider
) -> None:
    target = app_provider(_TextOnlyStorage())
    await target.upload("a.bin", "live")
    live = records.own("a.bin", "alice")
    row = _shared_row(content_base64=base64.b64encode(_PNG).decode("ascii"), content_type="image/png")

    with _bound(_manager(target)), import_mode("overwrite"):
        report = await sections._import_storage({"a.bin": row})

    assert (report.updated, report.skipped) == (0, 1)
    assert report.errors == ["template 'a.bin': the storage provider holds text only and cannot store this object"]
    assert target.texts == {"a.bin": "live"}
    assert records.records == {"a.bin": live}


async def test_an_overwrite_row_colliding_with_a_directory_leaves_the_live_record_as_it_was(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider
) -> None:
    app_provider(_MemoryStorage())
    renderer = _ConflictingRenderer("a/b")
    live = records.own("a/b", "alice")

    with _bound(renderer), import_mode("overwrite"):
        report = await sections._import_storage({"a/b": _shared_row(content_text="from the backup", content_type=None)})

    assert (report.updated, report.skipped) == (0, 1)
    assert report.errors == ["template 'a/b': " + str(StoragePathConflictError("a/b", ["a/b/child.j2"]))]
    assert renderer.stored == {}
    assert records.records == {"a/b": live}


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        ("plain text", "entry must be an object carrying content_text or content_base64"),
        (_row(content_type="text/plain"), "entry must carry exactly one of content_text or content_base64"),
        (
            _row(content_text="a", content_base64="YQ==", content_type=None),
            "entry must carry exactly one of content_text or content_base64",
        ),
        (_row(content_text="a", stray=1), "stray: Extra inputs are not permitted"),
        (_row(content_text=3), "content_text: Input should be a valid string"),
        (_row(content_base64="not base64!", content_type=None), "content_base64 is not valid base64"),
    ],
)
async def test_malformed_entry_is_a_per_path_rejection_and_the_rest_restores(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider, entry: object, reason: str
) -> None:
    target = app_provider(_MemoryStorage())
    payload = {"broken.bin": entry, "clean.j2": _row(content_text="fine", content_type="text/plain")}

    with _bound(_manager(target)), import_mode("overwrite"):
        report = await sections._import_storage(payload)

    assert (report.created, report.skipped) == (1, 1)
    assert len(report.errors) == 1
    assert report.errors[0].startswith("template 'broken.bin': ")
    assert reason in report.errors[0]
    assert target.objects == {"clean.j2": b"fine"}
    assert sorted(records.records) == ["clean.j2"]


async def test_binary_entry_onto_a_text_only_store_is_a_per_path_rejection_leaving_no_record(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider
) -> None:
    target = app_provider(_TextOnlyStorage())
    payload = {
        "assets/logo": _row(content_base64=base64.b64encode(_PNG).decode("ascii"), content_type="image/png"),
        "greeting.j2": _row(content_text="hello", content_type="text/plain"),
    }

    with _bound(_manager(target)), import_mode("overwrite"):
        report = await sections._import_storage(payload)

    assert (report.created, report.skipped) == (1, 1)
    assert report.errors == [
        "template 'assets/logo': the storage provider holds text only and cannot store this object"
    ]
    assert target.texts == {"greeting.j2": "hello"}
    assert sorted(records.records) == ["greeting.j2"]


class _ConflictingRenderer:
    """A resource manager whose write of the ``conflict`` id raises the store's
    typed conflict; every other id is stored."""

    def __init__(self, conflict_id: str) -> None:
        self.conflict_id = conflict_id
        self.stored: dict[str, bytes] = {}

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        if path == self.conflict_id:
            raise StoragePathConflictError(path, [f"{path}/child.j2"])
        self.stored[path] = data


async def test_restore_conflict_is_recorded_and_restore_continues(
    records: MemoryStoredFileOwnership, app_provider: _InstallProvider
) -> None:
    app_provider(_MemoryStorage())
    renderer = _ConflictingRenderer("a/b")
    payload = {
        "a/b": _row(content_text="would clobber a directory", content_type=None),
        "clean.j2": _row(content_text="fine", content_type=None),
    }

    with _bound(renderer), import_mode("overwrite"):
        report = await sections._import_storage(payload)

    # The colliding id is a per-path skip with a loud error; the clean id still restores.
    assert report.skipped == 1
    assert report.created == 1
    assert any("a/b" in e and "a/b/child.j2" in e for e in report.errors)
    assert renderer.stored == {"clean.j2": b"fine"}
    assert sorted(records.records) == ["clean.j2"]


@pytest.mark.parametrize("path", ["./notes/x", "a/../notes/x"])
async def test_a_non_canonical_row_is_refused_by_the_key_guard(records: MemoryStoredFileOwnership, path: str) -> None:
    target = _MemoryStorage()
    payload = {path: _row(content_text="sneaky", content_type=None)}

    with _bound(_manager(target)), import_mode("overwrite"):
        report = await sections._import_storage(payload)

    message = f"non-canonical store key {path!r}: a key is '/'-separated names with no empty, '.' or '..' segment"
    assert report.errors == [f"template {path!r}: {message}"]
    assert report.skipped == 1
    assert target.objects == {}
    assert records.records == {}
