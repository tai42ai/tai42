"""The write of a caller's own set of jq library files, beside the files of others."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.template import TemplatedText

from tai42_skeleton.jq_library import own_set
from tai42_skeleton.operations.api_keys.conditions import validate_condition
from tai42_skeleton.operations.errors import BadRequestError, ValidationRejectedError
from tai42_skeleton.operations.jq_library import put_jq_library_files

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.jq_library_place import LibraryPlace, install_library_place
from .._fakes.jq_library_rows import copy_of
from .._fakes.ownership_check import every_role_reads_every_feature


@pytest.fixture
def place(monkeypatch: pytest.MonkeyPatch) -> Iterator[LibraryPlace]:
    """Access control on: ``alice`` acts and owns ``mine.jq``; ``bob`` owns ``his.jq``."""
    with install_library_place(monkeypatch, {}) as installed, bound_caller_identity("alice"):
        every_role_reads_every_feature(monkeypatch)
        installed.store_file("mine.jq", "def mine: 1;", "alice")
        installed.store_file("his.jq", "def his: 2;", "bob")
        yield installed


async def test_a_set_replaces_the_caller_s_files_and_leaves_those_of_others(place: LibraryPlace) -> None:
    result = await put_jq_library_files({"new.jq": "def fresh:  3; # typed"})

    assert (result["written"], result["deleted"], result["kept"]) == (["new.jq"], ["mine.jq"], 0)
    assert set(place.store.items) == {"jq-library/files/new.jq", "jq-library/files/his.jq"}
    assert place.store.items["jq-library/files/new.jq"] == copy_of("def fresh:  3; ")
    created = place.rows.files["new.jq"]
    assert (created.owner, created.visibility, created.source) == ("alice", "private", "def fresh:  3; # typed")
    assert place.rows.files.keys() == {"new.jq", "his.jq"}


async def test_an_edit_keeps_whom_the_file_is_shared_with(place: LibraryPlace) -> None:
    place.store_file("mine.jq", "def mine: 1;", "alice", visibility="shared", shared_with=["bob"])

    await put_jq_library_files({"mine.jq": "def mine: 5;"})

    assert place.rows.files["mine.jq"].shared_with == ["bob"]
    assert await place.run("mine", "bob") == 5


async def test_a_change_of_the_typed_text_alone_is_stored_with_the_copy_as_it_was(place: LibraryPlace) -> None:
    result = await put_jq_library_files({"mine.jq": "# noted\ndef mine: 1;"})

    assert result["written"] == ["mine.jq"]
    assert place.rows.files["mine.jq"].source == "# noted\ndef mine: 1;"
    assert place.store.items["jq-library/files/mine.jq"] == copy_of("def mine: 1;")


async def test_an_include_whose_text_changed_is_a_new_copy_of_an_unchanged_text(place: LibraryPlace) -> None:
    typed = 'def mine: "{% include "notes/word" %}";'
    place.store.items["notes/word"] = "old"
    await put_jq_library_files({"mine.jq": typed})
    assert await place.run("mine", "alice") == "old"

    await tai42_app.storage.resource_manager.upload_template("notes/word", "new")
    result = await put_jq_library_files({"mine.jq": typed})

    assert result["written"] == ["mine.jq"]
    assert await place.run("mine", "alice") == "new"


@pytest.mark.parametrize("sharing", [{}, {"visibility": "shared", "shared_with": ["alice"]}], ids=["private", "shared"])
async def test_a_key_of_another_s_file_refuses_the_set_with_nothing_written(
    place: LibraryPlace, sharing: dict[str, object]
) -> None:
    place.store_file("his.jq", "def his: 2;", "bob", **sharing)
    before = dict(place.store.items)

    with pytest.raises(RecordOutOfReachError):
        await put_jq_library_files({"his.jq": "def his: 9;"})

    assert place.store.items == before
    assert place.published() == []


async def test_a_def_calls_what_its_writer_may_use_alone(place: LibraryPlace) -> None:
    with pytest.raises(ValidationRejectedError, match=r"his/0"):
        await put_jq_library_files({"mine.jq": "def mine: his;"})

    place.store_file("his.jq", "def his: 2;", "bob", visibility="shared", shared_with=["alice"])
    place.evict()
    await put_jq_library_files({"mine.jq": "def mine: his;"})

    assert await place.run("mine", "alice") == 2


async def test_a_name_another_s_private_file_defines_is_refused(place: LibraryPlace) -> None:
    with pytest.raises(ValidationRejectedError, match=r"his/0"):
        await put_jq_library_files({"mine.jq": "def his: 7;"})


async def test_a_file_the_caller_comes_to_own_while_the_set_waits_is_deleted_with_the_others_not_sent(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = own_set.checked_library_write
    held: list[set[str]] = []

    def handed_over(*args, **kwargs):
        place.store_file("late.jq", "def late: 1;", "alice")
        return write(*args, **kwargs)

    @asynccontextmanager
    async def recorded(_kind, names):
        held.append(set(names))
        yield None

    monkeypatch.setattr(own_set, "checked_library_write", handed_over)
    monkeypatch.setattr(own_set, "records_held", recorded)

    result = await put_jq_library_files({"mine.jq": "def mine: 2;"})

    assert (result["written"], result["deleted"]) == (["mine.jq"], ["late.jq"])
    assert held == [{"mine.jq"}, {"mine.jq", "late.jq"}]


async def test_a_shared_def_whose_private_helper_broke_is_refused_with_nothing_of_the_helper_s_text(
    place: LibraryPlace,
) -> None:
    place.store_file("private.jq", 'def hidden: if .n > 3 then "marker 17 private" else gone end;', "bob")
    place.store_file("open.jq", "def shared: {n: 1} | hidden;", "bob", visibility="shared", shared_with=["alice"])

    with pytest.raises(ValidationRejectedError) as written:
        await put_jq_library_files({"mine.jq": "def mine: shared;"})
    with pytest.raises(BadRequestError) as checked:
        await validate_condition(TemplatedText(content="shared"), None)

    for refusal in (str(written.value), str(checked.value)):
        assert "gone/0 is not defined at jq library file 'jq-library/files/private.jq', def hidden/0, line 1" in refusal
        assert "marker" not in refusal
