"""A restore writes the jq library only through the one checked library write.

The ``jq_library`` section carries every file under the library's place — the uploaded files and every state
template's jq file — each under its key relative to the place, and restores them as one unit, one checked write; a
unit that refuses is reported with nothing of it written. The template documents are the ``states`` section's.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Literal

import pytest
from tai42_contract.app import tai42_app
from tai42_kit.backup.payload import BackupPayloadVersionError
from tai42_kit.utils.data.jq_errors import JqLibraryError

from tai42_skeleton.app import instance
from tai42_skeleton.backup.jq_library_section import (
    export_jq_library,
    import_jq_library,
    register_jq_library_backup_section,
    restored_library,
)
from tai42_skeleton.backup.registry import BackupRegistry, import_mode, restoring
from tai42_skeleton.backup.storage_section import _export_storage
from tai42_skeleton.jq_library import library_candidate, library_texts
from tai42_skeleton.operations.state_templates import put_state_template
from tai42_skeleton.states import backup as states_backup

from .._fakes.jq_library_place import LibraryPlace, install_library_place
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership

_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}
_EVICT_LIBRARY = {"op": "evict_template", "path": "jq-library", "prefix": True}


@pytest.fixture
def place(monkeypatch: pytest.MonkeyPatch) -> Iterator[LibraryPlace]:
    monkeypatch.setattr(states_backup, "states_store_configured", lambda: True)
    with install_library_place(monkeypatch, {"jq-library/files/a.jq": "def f: 1;"}) as installed:
        monkeypatch.setattr(states_backup, "PostgresStatesStore", lambda: installed.states_store)
        yield installed


def _template(name: str, program: str) -> dict:
    return {
        "kind": "state-template",
        "name": name,
        "schema": _SCHEMA,
        "template_jq": {"uses": {"purpose": "input", "jq": {"content": program}}},
    }


def _unit(files: dict[str, str]) -> dict:
    return {"version": 3, "files": files}


async def _stored_library_verifies() -> None:
    manager = tai42_app.storage.resource_manager
    await library_candidate(manager, await library_texts(manager, {}), instance.app.bus)


async def test_the_section_exports_every_file_under_the_place_by_its_key(place: LibraryPlace) -> None:
    place.store.items["jq-library/files/nested/b.jq"] = "def g: f;"
    place.store.items["notes/a.txt"] = "not the library's"
    await put_state_template("tee", _template("tee", "t_one > 0"), jq="def t_one: g;")
    await put_state_template("plain", _template("plain", "f > 0"))

    payload = await export_jq_library()

    assert payload == {
        "version": 3,
        "files": {
            "files/a.jq": "def f: 1;",
            "files/nested/b.jq": "def g: f;",
            "state-templates/tee.jq": "def t_one: g;",
        },
    }


async def test_the_storage_section_exports_no_library_file_and_the_library_section_exports_them_all(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put_state_template("tee", _template("tee", "t_one > 0"), jq="def t_one: 1;")
    records = install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())
    place.store.items["notes/a.txt"] = "kept"
    records.own("notes/a.txt")

    storage = await _export_storage()
    library = await export_jq_library()

    assert set(storage) == {"notes/a.txt"}
    assert set(library["files"]) == {"files/a.jq", "state-templates/tee.jq"}


async def test_an_export_of_a_place_holding_a_file_that_is_not_a_jq_file_is_refused(place: LibraryPlace) -> None:
    place.store.items["jq-library/files/notes.txt"] = "not a jq file"

    with pytest.raises(JqLibraryError, match=r"holds files that are not \.jq files: \['jq-library/files/notes.txt'\]"):
        await export_jq_library()


async def test_an_export_of_a_listed_file_the_store_no_longer_holds_is_refused(place: LibraryPlace) -> None:
    place.store.failures["jq-library/files/a.jq"] = FileNotFoundError("jq-library/files/a.jq")

    with pytest.raises(JqLibraryError, match=r"^jq library file 'jq-library/files/a\.jq' is not stored$"):
        await export_jq_library()


async def test_the_section_restores_every_archived_file_as_one_write(place: LibraryPlace) -> None:
    payload = _unit({"files/u.jq": "def g: t_one + 1;", "state-templates/tee.jq": "def t_one: 1;"})

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert report.errors == []
    assert (report.created, report.updated) == (2, 0)
    assert report.details == {"files": {"created": 2, "updated": 0, "skipped_existing": 0}}
    assert place.store.items["jq-library/files/u.jq"] == "def g: t_one + 1;"
    assert place.store.items["jq-library/state-templates/tee.jq"] == "def t_one: 1;"
    assert await tai42_app.states.get_template("tee") is None
    assert place.published() == [_EVICT_LIBRARY]
    await _stored_library_verifies()


async def test_the_section_round_trips_the_library_whole(place: LibraryPlace, monkeypatch: pytest.MonkeyPatch) -> None:
    place.store.items["jq-library/files/nested/b.jq"] = "def g: f;"
    await put_state_template("tee", _template("tee", "t_one > 0"), jq="def t_one: g;")
    payload = await export_jq_library()

    with install_library_place(monkeypatch, {}):
        with import_mode("overwrite"):
            report = await import_jq_library(payload)

        assert report.errors == []
        assert await export_jq_library() == payload


async def test_an_overwrite_breaking_a_stored_template_whose_file_it_does_not_name_is_refused_whole(
    place: LibraryPlace,
) -> None:
    place.store.items["jq-library/files/u.jq"] = "def g: 1; def h: 2;"
    await put_state_template("vee", _template("vee", "h > 1"))
    place.bus.publish_calls.clear()
    before = dict(place.store.items)

    with import_mode("overwrite"):
        report = await import_jq_library(_unit({"files/u.jq": "def g: 1;"}))

    assert len(report.errors) == 1
    assert "state template 'vee'" in report.errors[0]
    assert "h/0" in report.errors[0]
    assert (report.created, report.updated, report.skipped) == (0, 0, 1)
    assert place.store.items == before
    assert place.published() == []


async def test_a_restored_file_redefining_a_stored_def_refuses_the_unit_with_nothing_written(
    place: LibraryPlace,
) -> None:
    before = dict(place.store.items)

    with import_mode("overwrite"):
        report = await import_jq_library(_unit({"files/b.jq": "def f: 2;", "files/c.jq": "def c: 3;"}))

    assert len(report.errors) == 1
    assert "f/0" in report.errors[0]
    assert "jq-library/files/a.jq" in report.errors[0]
    assert "jq-library/files/b.jq" in report.errors[0]
    assert (report.created, report.updated, report.skipped) == (0, 0, 2)
    assert report.details == {"files": {"created": 0, "updated": 0, "skipped_existing": 0}}
    assert place.store.items == before
    assert place.published() == []


@pytest.mark.parametrize(
    ("mode", "counts"),
    [
        ("overwrite", {"created": 1, "updated": 2, "skipped_existing": 0}),
        ("skip", {"created": 1, "updated": 0, "skipped_existing": 2}),
    ],
)
async def test_a_restore_that_loses_the_store_part_way_reports_the_files_it_stored(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch, mode: Literal["overwrite", "skip"], counts: dict[str, int]
) -> None:
    place.store.items["jq-library/files/b.jq"] = "def g: 1;"
    upload = place.store.upload

    async def _lost_at_the_last_file(path: str, content: str) -> None:
        if path == "jq-library/files/z.jq":
            raise ConnectionError("store lost")
        await upload(path, content)

    monkeypatch.setattr(place.store, "upload", _lost_at_the_last_file)
    archived = {"a": "def f: 1;", "b": "def g: 2;", "y": "def y: 1;", "z": "def z: 1;"}
    registry = BackupRegistry()
    register_jq_library_backup_section(registry)
    with import_mode(mode):
        report = await registry.import_section(
            "jq_library", _unit({f"files/{name}.jq": text for name, text in archived.items()})
        )

    assert (report.created, report.updated, report.details["files"]) == (counts["created"], counts["updated"], counts)
    assert len(report.errors) == 1
    assert "store lost" in report.errors[0]
    assert place.store.items["jq-library/files/y.jq"] == "def y: 1;"
    assert "jq-library/files/z.jq" not in place.store.items


async def test_a_skip_restore_lands_the_new_files_and_leaves_the_stored_ones(place: LibraryPlace) -> None:
    with import_mode("skip"):
        report = await import_jq_library(_unit({"files/a.jq": "def f: 9;", "files/n.jq": "def n: 1;"}))

    assert report.errors == []
    assert report.details == {"files": {"created": 1, "updated": 0, "skipped_existing": 1}}
    assert place.store.items["jq-library/files/a.jq"] == "def f: 1;"
    assert place.store.items["jq-library/files/n.jq"] == "def n: 1;"
    assert place.published() == [_EVICT_LIBRARY]


@pytest.mark.parametrize(
    "key",
    ["other/x.jq", "state-templates/nested/x.jq", "state-templates/.jq"],
    ids=["outside-both-children", "a-template-file-in-a-directory", "a-template-file-with-no-name"],
)
async def test_an_archived_key_outside_the_two_children_is_a_malformed_payload(place: LibraryPlace, key: str) -> None:
    before = dict(place.store.items)

    with import_mode("overwrite"), pytest.raises(ValueError, match="lies under neither"):
        await import_jq_library(_unit({key: "def x: 1;"}))

    assert place.store.items == before


async def test_a_payload_of_the_version_that_carried_template_documents_is_refused(place: LibraryPlace) -> None:
    with pytest.raises(BackupPayloadVersionError, match="version 2 is not read by this build, which reads 3"):
        await import_jq_library({"version": 2, "files": {"b.jq": "def g: 1;"}, "templates": []})


async def test_without_a_storage_provider_a_unit_with_a_file_is_refused_with_the_storage_message(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    monkeypatch.setattr(instance.app._resource_manager_cache, "_provider", None)

    with import_mode("overwrite"):
        report = await import_jq_library(_unit({"files/u.jq": "def g: 1;"}))

    assert report.errors == ["jq library: storage needs a storage-provider plugin"]
    assert place.published() == []


async def test_the_restored_library_is_the_one_the_import_in_progress_leaves(place: LibraryPlace) -> None:
    payload = _unit({"files/u.jq": "def g: f + 1;"})

    assert await restored_library() is None
    with import_mode("overwrite"), restoring({"jq_library": payload}):
        restored = await restored_library()

    assert restored is not None
    assert restored.files == {"jq-library/files/a.jq": "def f: 1;", "jq-library/files/u.jq": "def g: f + 1;"}
    assert restored.library is not None
    assert restored.library.files == ("jq-library/files/a.jq", "jq-library/files/u.jq")
    assert "jq-library/files/u.jq" not in place.store.items


async def test_the_restored_library_is_none_for_a_unit_the_importer_refuses_its_files_kept(
    place: LibraryPlace,
) -> None:
    with import_mode("overwrite"), restoring({"jq_library": _unit({"files/b.jq": "def f: 2;"})}):
        restored = await restored_library()

    assert restored is not None
    assert restored.files == {"jq-library/files/a.jq": "def f: 1;", "jq-library/files/b.jq": "def f: 2;"}
    assert restored.library is None
