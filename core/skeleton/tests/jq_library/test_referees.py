"""The jq library referees: asked before every library write, with the library that write makes pinned.

A referee that raises fails the write with nothing written; a referee answers a list of lines, and any other
answer is its bug, raised naming it; one referee registers once.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence

import pytest

pytest.importorskip("jq")

from tai42_kit.utils.data.jq_library import current_library

from tai42_skeleton.app import instance
from tai42_skeleton.jq_library.referees import JqLibraryRefereeRegistry
from tai42_skeleton.operations.jq_library import put_jq_library_files

from .._fakes.jq_library_place import LibraryPlace, install_library_place


@pytest.fixture
def place(monkeypatch: pytest.MonkeyPatch) -> Iterator[LibraryPlace]:
    with install_library_place(monkeypatch, {"jq-library/files/a.jq": "def f: 1;"}) as installed:
        yield installed


async def test_a_referee_is_asked_with_the_changes_and_the_library_they_make_pinned(place: LibraryPlace) -> None:
    seen: list[tuple[dict[str, str | None], set[str]]] = []

    async def watching(changes: Mapping[str, str | None]) -> Sequence[str]:
        seen.append((dict(changes), set((await current_library()).by_name)))
        return []

    instance.app._jq_library_referee_registry.register(watching)

    await put_jq_library_files({"b.jq": "def g: 2;"})

    assert seen == [
        ({"jq-library/files/a.jq": None, "jq-library/files/b.jq": "def g: 2;"}, {"g"}),
    ]


async def test_a_raising_referee_fails_the_write_with_nothing_written(place: LibraryPlace) -> None:
    async def failing(changes: Mapping[str, str | None]) -> Sequence[str]:
        raise ConnectionError("referee store unreachable")

    instance.app._jq_library_referee_registry.register(failing)
    before = dict(place.store.items)

    with pytest.raises(ConnectionError, match="referee store unreachable"):
        await put_jq_library_files({"b.jq": "def g: 2;"})

    assert place.store.items == before
    assert place.published() == []


async def test_an_answer_that_is_not_a_list_of_lines_raises_naming_the_referee() -> None:
    registry = JqLibraryRefereeRegistry()

    async def sloppy(changes: Mapping[str, str | None]) -> Sequence[str]:
        return "broken"

    registry.register(sloppy)

    with pytest.raises(TypeError, match="sloppy answered 'broken'"):
        await registry.reports({})


def test_one_referee_registers_once() -> None:
    registry = JqLibraryRefereeRegistry()

    async def referee(changes: Mapping[str, str | None]) -> Sequence[str]:
        return []

    registry.register(referee)

    with pytest.raises(ValueError, match="already registered"):
        registry.register(referee)
