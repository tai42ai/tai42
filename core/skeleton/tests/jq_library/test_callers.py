"""The callers of the defs of a jq library file and of a state template's jq file."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tai42_skeleton.jq_library.callers import library_file_callers, template_file_callers

from .._fakes.jq_library_place import LibraryPlace, install_library_place
from .._fakes.ownership_check import set_ownership_gate


@pytest.fixture
def place(monkeypatch: pytest.MonkeyPatch) -> Iterator[LibraryPlace]:
    """``alice``'s shared file ``base.jq`` and shared template ``tee``, each with a def."""
    with install_library_place(monkeypatch, {}) as installed:
        set_ownership_gate(monkeypatch, enable=True)
        installed.store_file("base.jq", "def base($n): $n;", "alice", visibility="shared", shared_with="*")
        yield installed


async def test_a_file_is_held_by_the_files_and_templates_of_others_that_call_it(place: LibraryPlace) -> None:
    place.store_file("sub/his.jq", "def his: base(1);", "bob")
    place.store_file("hers.jq", "def hers: base(2);", "alice")
    await place.store_template_file("tally", "def tally: base(3);", owner="bob")

    held = await library_file_callers(frozenset({"base.jq", "sub/his.jq", "absent.jq"}))

    assert held.keys() == {"base.jq"}
    assert [(one.kind, one.name, one.owned_kind, one.summary) for one in held["base.jq"]] == [
        ("jq library file", "sub/his.jq", "jq-library-files", "jq library file 'sub/his.jq' calls 'base/1'"),
        ("state template", "tally", "state-templates", "state template 'tally' calls 'base/1'"),
    ]


async def test_a_template_is_held_by_the_callers_of_its_jq_file_s_defs(place: LibraryPlace) -> None:
    await place.store_template_file("tee", "def t_one: 1;", owner="alice", visibility="shared", shared_with="*")
    place.store_file("his.jq", "def his: t_one;", "bob")

    held = await template_file_callers(frozenset({"tee", "plain"}))

    assert {name: [one.summary for one in holders] for name, holders in held.items()} == {
        "tee": ["jq library file 'his.jq' calls 't_one/0'"]
    }


async def test_a_file_nothing_calls_is_held_by_none(place: LibraryPlace) -> None:
    assert await library_file_callers(frozenset({"base.jq"})) == {}
