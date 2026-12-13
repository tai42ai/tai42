"""The stored folders a dump serializes: each collected in dump order and its mapping stamped with its ordinal."""

from __future__ import annotations

import asyncio

from pydantic import BaseModel

from tai42_contract.sessions import STORED_FOLDER_ORDINAL_KEY, StoredFolder, collected_stored_folders


class _Settings(BaseModel):
    docs: StoredFolder
    shelf: list[StoredFolder]


_SETTINGS = _Settings(
    docs=StoredFolder(name="d", source="docs"),
    shelf=[StoredFolder(name="a", source="a"), StoredFolder(name="b", source="b")],
)


def test_a_folder_dumped_outside_a_collection_carries_no_stamp() -> None:
    assert _SETTINGS.model_dump(mode="json") == {
        "docs": {"name": "d", "source": "docs", "files": None},
        "shelf": [{"name": "a", "source": "a", "files": None}, {"name": "b", "source": "b", "files": None}],
    }
    assert StoredFolder(name="d", source="docs").model_dump() == {"name": "d", "source": "docs", "files": None}


def test_a_dump_inside_a_collection_collects_each_folder_in_dump_order_and_stamps_its_ordinal() -> None:
    with collected_stored_folders() as found:
        dumped = _SETTINGS.model_dump(mode="json")
    assert found == [_SETTINGS.docs, *_SETTINGS.shelf]
    assert [dumped["docs"][STORED_FOLDER_ORDINAL_KEY], *(f[STORED_FOLDER_ORDINAL_KEY] for f in dumped["shelf"])] == [
        0,
        1,
        2,
    ]


def test_a_collection_ends_with_its_block() -> None:
    with collected_stored_folders():
        pass
    assert STORED_FOLDER_ORDINAL_KEY not in _SETTINGS.docs.model_dump()


def test_concurrent_tasks_each_collect_their_own_folders() -> None:
    async def collect(settings: _Settings) -> list[StoredFolder]:
        with collected_stored_folders() as found:
            await asyncio.sleep(0)
            settings.model_dump(mode="json")
            await asyncio.sleep(0)
        return found

    async def scenario() -> list[list[StoredFolder]]:
        tasks = [_SETTINGS.model_copy(update={"shelf": _SETTINGS.shelf[:count]}) for count in range(3)]
        return await asyncio.gather(*(collect(settings) for settings in tasks))

    assert [len(found) for found in asyncio.run(scenario())] == [1, 2, 3]
