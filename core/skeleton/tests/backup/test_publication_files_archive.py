"""The archive of the published files: every object of the publications' place out as a tar, and back at its key."""

from __future__ import annotations

import io
import tarfile
import tracemalloc
from collections.abc import AsyncIterator

import pytest
from tai42_contract.storage import Storage, StoragePathConflictError
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.backup.publication_files_archive import (
    PublicationFilesReport,
    import_publication_files,
    publication_files_archive,
)
from tai42_skeleton.backup.registry import BackupMode
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.limits.defaults import PersonSettingsDefaults

from .._fakes.memory_storage import InMemoryBytesStorage, InMemoryTextStorage

_PUBLISHED = {
    "publications/s1/p1/index.html": b"<h1>hi</h1>",
    "publications/s1/p1/img/a.bin": bytes(range(256)) * 9,
    "publications/s1/p1/empty": b"",
    f"publications/s1/p1/{'deep/' * 40}caf\u00e9 menu.txt": b"x" * tarfile.BLOCKSIZE,
    "publications/s2/p2.tar": b"\x00\xff" * 700,
}


async def _exported(store: InMemoryBytesStorage) -> bytes:
    return b"".join([piece async for piece in await publication_files_archive(store)])


async def _in_pieces(archive: bytes, size: int = 1000) -> AsyncIterator[bytes]:
    for start in range(0, len(archive), size):
        yield archive[start : start + size]


async def _imported(store: Storage, archive: bytes, mode: BackupMode = "skip") -> PublicationFilesReport:
    return await import_publication_files(store, _in_pieces(archive), mode)


def _tar(*entries: tuple[str, bytes] | tarfile.TarInfo) -> bytes:
    """A tar of ``entries``: a file by its name and bytes, or a bare header."""
    written = io.BytesIO()
    with tarfile.open(fileobj=written, mode="w") as archive:
        for entry in entries:
            if isinstance(entry, tarfile.TarInfo):
                archive.addfile(entry)
                continue
            name, data = entry
            header = tarfile.TarInfo(name)
            header.size = len(data)
            archive.addfile(header, io.BytesIO(data))
    return written.getvalue()


# -- export ------------------------------------------------------------------


async def test_the_archive_holds_every_published_object_at_its_key_and_nothing_else():
    store = InMemoryBytesStorage({**_PUBLISHED, "notes.txt": b"a stored file", "publications-old/x": b"another"})

    with tarfile.open(fileobj=io.BytesIO(await _exported(store))) as archive:
        held = {member.name: archive.extractfile(member) for member in archive}
        assert {name: file.read() for name, file in held.items() if file is not None} == _PUBLISHED


async def test_the_objects_are_read_one_at_a_time_as_the_archive_is_sent():
    store = InMemoryBytesStorage({"publications/s/a/1": b"one", "publications/s/a/2": b"two"})

    archive = await publication_files_archive(store)
    assert store.calls == [("list", "publications")]
    await anext(archive)
    assert store.calls == [("list", "publications"), ("load_bytes", "publications/s/a/1")]


async def test_an_object_deleted_since_the_listing_is_left_out():
    store = InMemoryBytesStorage({"publications/s/a/1": b"one", "publications/s/a/2": b"two"})
    archive = await publication_files_archive(store)
    del store.items["publications/s/a/1"]

    sent = b"".join([piece async for piece in archive])

    with tarfile.open(fileobj=io.BytesIO(sent)) as read:
        assert read.getnames() == ["publications/s/a/2"]


# -- import ------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
@pytest.mark.parametrize("published", [_PUBLISHED, {}], ids=["files", "none"])
async def test_an_exported_archive_brings_an_empty_store_the_same_objects(
    published: dict[str, bytes], mode: BackupMode
):
    target = InMemoryBytesStorage()

    report = await _imported(target, await _exported(InMemoryBytesStorage(published)), mode)

    assert report == PublicationFilesReport(written=len(published))
    assert target.items == published


async def test_skip_leaves_an_object_that_stands():
    target = InMemoryBytesStorage({"publications/s/a": b"standing"})

    report = await _imported(target, _tar(("publications/s/a", b"archived"), ("publications/s/b", b"new")))

    assert report == PublicationFilesReport(written=1, skipped=1)
    assert target.items == {"publications/s/a": b"standing", "publications/s/b": b"new"}


async def test_overwrite_writes_an_object_that_stands():
    target = InMemoryBytesStorage({"publications/s/a": b"standing"})

    report = await _imported(target, _tar(("publications/s/a", b"archived")), "overwrite")

    assert report == PublicationFilesReport(written=1)
    assert target.items == {"publications/s/a": b"archived"}


def _directory(name: str) -> tarfile.TarInfo:
    header = tarfile.TarInfo(name)
    header.type = tarfile.DIRTYPE
    return header


@pytest.mark.parametrize(
    ("entry", "refusal"),
    [
        (("notes.txt", b"x"), "'notes.txt': it is not under 'publications/'"),
        (("publications", b"x"), "'publications': it is not under 'publications/'"),
        (("publications-old/x", b"x"), "'publications-old/x': it is not under 'publications/'"),
        (("publications/../notes.txt", b"x"), "'publications/../notes.txt': non-canonical store key"),
        (_directory("publications/s"), "'publications/s': it is not a file"),
    ],
    ids=["elsewhere", "the-place-itself", "a-longer-name", "out-of-the-place", "a-directory"],
)
@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_an_entry_that_is_no_published_object_is_refused_and_the_rest_is_written(
    entry: tuple[str, bytes] | tarfile.TarInfo, refusal: str, mode: BackupMode
):
    target = InMemoryBytesStorage()

    report = await _imported(target, _tar(entry, ("publications/s/a", b"kept")), mode)

    [refused] = report.refused
    assert refused.startswith(refusal)
    assert (report.written, report.skipped) == (1, 0)
    assert target.items == {"publications/s/a": b"kept"}


async def test_an_entry_over_the_largest_version_is_refused_and_one_at_it_is_written(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TAI_PUBLICATIONS_MAX_VERSION_BYTES", "2000")
    reset_all_settings()
    target = InMemoryBytesStorage()

    report = await _imported(target, _tar(("publications/s/over", b"x" * 2001), ("publications/s/at", b"x" * 2000)))

    assert report.refused == [
        "'publications/s/over': its 2001 bytes are over TAI_PUBLICATIONS_MAX_VERSION_BYTES (2000)"
    ]
    assert target.items == {"publications/s/at": b"x" * 2000}


async def test_an_object_the_store_refuses_is_refused_with_its_words():
    target = InMemoryTextStorage()

    report = await _imported(target, _tar(("publications/s/bin", b"\xff"), ("publications/s/text", b"hi")))

    [refused] = report.refused
    assert refused.startswith("'publications/s/bin': 'utf-8' codec can't decode")
    assert target.items == {"publications/s/text": "hi"}


async def test_an_object_whose_key_another_object_stands_in_the_way_of_is_refused():
    class Colliding(InMemoryBytesStorage):
        async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
            raise StoragePathConflictError(path, ["publications/s"])

    report = await _imported(Colliding(), _tar(("publications/s/a", b"x")))

    assert report == PublicationFilesReport(
        refused=["'publications/s/a': storage path 'publications/s/a' collides with existing objects: 'publications/s'"]
    )


_WHOLE = _tar(("publications/s/a", b"a" * 600), ("publications/s/b", b"b" * 600))
_SECOND_HEADER = 3 * tarfile.BLOCKSIZE


@pytest.mark.parametrize(
    ("archive", "written"),
    [
        (b"", []),
        (b"no tar at all" * 100, []),
        (_WHOLE[: _SECOND_HEADER - 100], ["a"]),
        (_WHOLE[:_SECOND_HEADER], ["a"]),
        (_WHOLE[: _SECOND_HEADER + 100], ["a"]),
        (_WHOLE[: _SECOND_HEADER + tarfile.BLOCKSIZE + 100], ["a"]),
        (_WHOLE[:_SECOND_HEADER] + b"?" * tarfile.BLOCKSIZE + _WHOLE[_SECOND_HEADER:], ["a"]),
    ],
    ids=["empty", "no-tar", "cut-in-padding", "no-end-mark", "cut-in-a-header", "cut-in-a-file", "damaged-header"],
)
async def test_a_body_that_is_no_whole_archive_is_refused_and_the_entries_before_the_fault_stay(
    archive: bytes, written: list[str]
):
    target = InMemoryBytesStorage()

    with pytest.raises(BadRequestError, match="the body is not a whole tar archive: "):
        await _imported(target, archive)

    assert sorted(target.items) == [f"publications/s/{name}" for name in written]


# -- memory ------------------------------------------------------------------

# The largest object there is, and a quarter of it for the pieces in flight and the buffer's growth.
_LARGEST = PersonSettingsDefaults.model_fields["publications_max_version_bytes"].default
_MEMORY_BOUND = _LARGEST + _LARGEST // 4
_LARGE_KEYS = [f"publications/s/{name}.tar" for name in ("a", "b", "c")]


class _LargeObjects(InMemoryBytesStorage):
    """Three objects of the largest size, each made as it is read; one written is measured and dropped."""

    def __init__(self) -> None:
        super().__init__(dict.fromkeys(_LARGE_KEYS, b""))
        self.written: list[int] = []

    async def load_bytes(self, path: str) -> bytes:
        return bytes(_LARGEST)

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        self.written.append(len(data))


async def _large_archive() -> AsyncIterator[bytes]:
    """The archive of those objects, sent in pieces that hold none of them."""
    piece = bytes(64 * 1024)
    for key in _LARGE_KEYS:
        header = tarfile.TarInfo(key)
        header.size = _LARGEST
        yield header.tobuf()
        for _ in range(_LARGEST // len(piece)):
            yield piece
    yield bytes(2 * tarfile.BLOCKSIZE)


async def test_the_export_and_the_import_hold_one_object_at_a_time():
    store = _LargeObjects()
    archive = await publication_files_archive(store)
    tracemalloc.start()
    try:
        sent = 0
        async for piece in archive:
            sent += len(piece)
        _held, exporting = tracemalloc.get_traced_memory()

        tracemalloc.reset_peak()
        report = await import_publication_files(store, _large_archive(), "overwrite")
        _held, importing = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert sent > len(_LARGE_KEYS) * _LARGEST
    assert report == PublicationFilesReport(written=len(_LARGE_KEYS))
    assert store.written == [_LARGEST] * len(_LARGE_KEYS)
    assert exporting < _MEMORY_BOUND
    assert importing < _MEMORY_BOUND
