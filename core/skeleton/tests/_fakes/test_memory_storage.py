"""The in-memory storage doubles keep the ``Storage`` contract, one backend kind each."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from tai42_contract.storage import ObjectStat, StoredObject

from .memory_storage import InMemoryBytesStorage, InMemoryStorage, InMemoryTextStorage


def _calls_on_a_missing_path(storage: InMemoryStorage) -> list[Callable[[], Awaitable[object]]]:
    return [
        lambda: storage.load("absent.txt"),
        lambda: storage.load_bytes("absent.txt"),
        lambda: storage.load_range("absent.txt", 0, 1),
        lambda: storage.stat("absent.txt"),
        lambda: storage.load_object("absent.txt"),
        lambda: storage.delete("absent.txt"),
    ]


async def test_the_bytes_double_answers_the_stored_type_alone() -> None:
    storage = InMemoryBytesStorage()
    storage.put("tagged.txt", b"tagged", "application/x-tagged")
    await storage.upload_bytes("untagged.png", b"untagged")

    assert await storage.stat("tagged.txt") == ObjectStat(content_type="application/x-tagged", size=6)
    assert await storage.stat("untagged.png") == ObjectStat(content_type=None, size=8)
    assert await storage.load_object("tagged.txt") == StoredObject(data=b"tagged", content_type="application/x-tagged")
    assert await storage.load_object("untagged.png") == StoredObject(data=b"untagged", content_type=None)


async def test_the_text_double_types_an_object_by_its_path() -> None:
    storage = InMemoryTextStorage({"page.html": "<p>"})
    await storage.upload_bytes("notes", b"plain")

    assert await storage.stat("page.html") == ObjectStat(content_type="text/html", size=3)
    assert await storage.stat("notes") == ObjectStat(content_type=None, size=5)
    assert await storage.load_object("page.html") == StoredObject(data=b"<p>", content_type="text/html")


@pytest.mark.parametrize("kind", [InMemoryTextStorage, InMemoryBytesStorage], ids=["text", "bytes"])
async def test_every_read_and_delete_of_a_missing_path_raises(kind: type[InMemoryStorage]) -> None:
    for call in _calls_on_a_missing_path(kind()):
        with pytest.raises(FileNotFoundError, match=r"^absent\.txt$"):
            await call()


async def test_the_live_mapping_text_double_writes_and_deletes_the_mapping_it_reads() -> None:
    mapping = {"a.txt": "x"}
    storage = InMemoryTextStorage.sharing(mapping)

    await storage.upload("b.txt", "y")
    assert await storage.load("b.txt") == "y"
    await storage.delete("a.txt")

    assert mapping == {"b.txt": "y"}
    with pytest.raises(FileNotFoundError):
        await storage.load("a.txt")


async def test_the_default_constructor_copies_its_mapping() -> None:
    mapping = {"a.txt": "x"}
    storage = InMemoryTextStorage(mapping)

    await storage.delete("a.txt")

    assert mapping == {"a.txt": "x"}


@pytest.mark.parametrize("kind", [InMemoryTextStorage, InMemoryBytesStorage.of_texts], ids=["text", "bytes"])
async def test_calls_logs_one_entry_per_read_and_listing_call(
    kind: Callable[[dict[str, str]], InMemoryStorage],
) -> None:
    storage = kind({"d/a.txt": "abc"})
    await storage.load("d/a.txt")
    await storage.load_bytes("d/a.txt")
    await storage.load_range("d/a.txt", 1, 1)
    await storage.stat("d/a.txt")
    await storage.load_object("d/a.txt")
    await storage.list("d")
    await storage.upload("d/b.txt", "b")
    await storage.delete("d/b.txt")

    assert storage.calls == [
        ("load", "d/a.txt"),
        ("load_bytes", "d/a.txt"),
        ("load_range", "d/a.txt", 1, 1),
        ("stat", "d/a.txt"),
        ("load_object", "d/a.txt"),
        ("list", "d"),
    ]
