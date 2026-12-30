"""The list of the jq library files in a caller's reach, and the shares of one."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.ownership import RecordOutOfReachError

from tai42_skeleton.jq_library import views
from tai42_skeleton.operations.jq_library import (
    list_jq_library_files,
    share_jq_library_file,
    unshare_jq_library_file,
)

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.jq_library_place import LibraryPlace, install_library_place
from .._fakes.jq_library_rows import copy_of
from .._fakes.ownership_check import every_role_reads_every_feature


@pytest.fixture
def place(monkeypatch: pytest.MonkeyPatch) -> Iterator[LibraryPlace]:
    """Access control on: ``alice`` acts, owning ``mine.jq``; ``bob`` shares ``his.jq`` with her, not ``other.jq``."""

    async def names() -> dict[str, str]:
        return {"bob": "Bob B."}

    with install_library_place(monkeypatch, {}) as installed, bound_caller_identity("alice"):
        every_role_reads_every_feature(monkeypatch)
        monkeypatch.setattr(views, "principal_display_names", names)
        installed.store_file("mine.jq", "def mine:  1; # typed", "alice")
        installed.store_file("his.jq", "def his: 2; # typed", "bob", visibility="shared", shared_with=["alice"])
        installed.store_file("other.jq", "def other: 3;", "bob")
        yield installed


async def test_the_list_answers_the_caller_s_files_with_their_source_and_a_shared_one_with_its_copy_alone(
    place: LibraryPlace,
) -> None:
    his, mine = await list_jq_library_files()

    assert (mine.key, mine.text, mine.source) == ("mine.jq", copy_of("def mine:  1; "), "def mine:  1; # typed")
    assert (his.key, his.text, his.source) == ("his.jq", copy_of("def his: 2; "), None)
    assert (his.owner, his.owner_display_name, his.enabled) == ("bob", "Bob B.", True)


async def test_a_file_whose_copy_is_not_stored_is_left_out_and_named_in_the_log(
    place: LibraryPlace, caplog: pytest.LogCaptureFixture
) -> None:
    del place.store.items["jq-library/files/mine.jq"]

    assert [file.key for file in await list_jq_library_files()] == ["his.jq"]
    assert "jq library file 'mine.jq' has no stored copy; it is left out of the list" in caplog.messages


async def test_a_share_puts_the_file_s_defs_in_the_sharee_s_view_until_it_is_unshared(place: LibraryPlace) -> None:
    library = place.library
    assert not (await library.view_of("carol")).defines("mine", 0)

    await share_jq_library_file("mine.jq", ["carol"])
    assert (await library.view_of("carol")).defines("mine", 0)

    await unshare_jq_library_file("mine.jq")
    assert not (await library.view_of("carol")).defines("mine", 0)


@pytest.mark.parametrize("key", ["his.jq", "other.jq", "absent.jq"])
async def test_a_share_of_a_file_that_is_not_the_caller_s_is_out_of_reach(place: LibraryPlace, key: str) -> None:
    with pytest.raises(RecordOutOfReachError):
        await share_jq_library_file(key, "*")
