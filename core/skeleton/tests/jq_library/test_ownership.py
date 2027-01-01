"""The jq library file kind's registration over its stored rows."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.ownership import OwnerRewrite, RecordOutOfReachError
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND

from tai42_skeleton.db import owned_rows
from tai42_skeleton.jq_library import ownership, removal
from tai42_skeleton.jq_library.ownership import jq_library_file_registration, rewrite_library_file_ownership
from tai42_skeleton.jq_library.store import JqLibraryFile

from .._fakes.removed_library_files import RemovedLibraryFiles


class _Rows:
    """The files' rows in memory, and how often the library was evicted."""

    def __init__(self, *files: JqLibraryFile) -> None:
        self.files = {file.key: file for file in files}
        self.evictions = 0

    async def list(self) -> list[JqLibraryFile]:
        return list(self.files.values())

    async def write(self, written, deleted) -> None:
        for key in deleted:
            del self.files[key]
        self.files.update({file.key: file for file in written})

    async def write_ownership(self, file: JqLibraryFile) -> bool:
        if file.key not in self.files:
            return False
        self.files[file.key] = file
        return True

    async def evict(self) -> None:
        self.evictions += 1


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> _Rows:
    rows = _Rows(
        JqLibraryFile(key="text/case.jq", source="def up: 1;", owner="user-a"),
        JqLibraryFile(key="sums.jq", source="def sum: 2;", owner="user-b"),
    )
    monkeypatch.setattr(ownership, "list_library_files", rows.list)
    monkeypatch.setattr(ownership, "write_library_files", rows.write)
    monkeypatch.setattr(ownership, "write_library_file_ownership", rows.write_ownership)
    monkeypatch.setattr(ownership, "evict_library", rows.evict)
    return rows


@pytest.fixture
def removed_files(monkeypatch: pytest.MonkeyPatch) -> RemovedLibraryFiles:
    return RemovedLibraryFiles.install(monkeypatch, removal)


async def test_a_file_is_labelled_by_its_key_and_shared_at_its_route(rows: _Rows) -> None:
    registration = jq_library_file_registration()
    (listed,) = await registration.list_by_owner("user-a")
    file = rows.files["text/case.jq"]

    assert registration.kind is JQ_LIBRARY_FILE_KIND
    assert registration.share_route == "/api/jq-library/files/{key:path}/share"
    assert registration.label is not None
    assert (listed.name, registration.label(file)) == ("text/case.jq", "text/case.jq")
    assert "def up" not in repr(file)


async def test_a_new_owner_changes_no_text_and_evicts_the_library(rows: _Rows) -> None:
    await jq_library_file_registration().rewrite_owner(
        OwnerRewrite(name="text/case.jq", owner="user-b", transferred_by="root", transferred_at=datetime.now(UTC)),
        rows.files["text/case.jq"],
    )

    moved = rows.files["text/case.jq"]
    assert (moved.owner, moved.source, rows.evictions) == ("user-b", "def up: 1;", 1)


async def test_an_act_on_a_file_that_does_not_stand_is_out_of_reach(rows: _Rows) -> None:
    with pytest.raises(RecordOutOfReachError):
        await rewrite_library_file_ownership(JqLibraryFile(key="gone.jq", source="", owner="user-a"))
    assert rows.evictions == 0


async def test_an_owner_s_files_go_with_their_stored_text_and_another_s_stand(
    rows: _Rows, removed_files: RemovedLibraryFiles
) -> None:
    remove = jq_library_file_registration().remove_with_owner
    assert remove is not None

    assert sorted(await remove("user-a", ["text/case.jq", "sums.jq", "never-stood.jq"])) == [
        "never-stood.jq",
        "text/case.jq",
    ]
    assert sorted(rows.files) == ["sums.jq"]
    assert removed_files.removed == ["jq-library/files/text/case.jq"]
    assert (removed_files.locks, rows.evictions) == (1, 1)


async def test_a_deployment_with_no_database_holds_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(owned_rows, "component_store_configured", lambda _component: False)
    assert await jq_library_file_registration().list_by_owner("user-a") == []
