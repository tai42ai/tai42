"""A restore writes the jq library only through the one checked library write.

The ``jq_library`` section carries every file under the library's place — the uploaded files and every state
template's jq file — each under its key relative to the place, and restores them as one unit, one checked write; a
unit that refuses is reported with nothing of it written. The template documents are the ``states`` section's.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_kit.backup.payload import BackupPayloadVersionError
from tai42_kit.utils.data.jq_errors import JqCompileError, JqLibraryError

from tai42_skeleton.app import instance
from tai42_skeleton.backup.jq_library_section import (
    export_jq_library,
    import_jq_library,
    register_jq_library_backup_section,
)
from tai42_skeleton.backup.registry import BackupRegistry, import_mode
from tai42_skeleton.backup.storage_section import _export_storage
from tai42_skeleton.jq_library.holder import library_of
from tai42_skeleton.jq_library.sources import library_sources
from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.operations.state_templates import put_state_template
from tai42_skeleton.states import backup as states_backup

from .._fakes.jq_library_archive import archived_file, archived_library
from .._fakes.jq_library_place import LibraryPlace, install_library_place
from .._fakes.jq_library_rows import copy_of, no_library_rows_store
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership

pytestmark = pytest.mark.usefixtures("acting_deployment")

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


async def _stored_library_builds() -> None:
    await library_of(tai42_app.storage.resource_manager, await library_sources(instance.app._states_service))


async def test_the_section_exports_every_file_under_the_place_by_its_key(place: LibraryPlace) -> None:
    place.store_file("nested/b.jq", "def g: f;")
    place.store.items["notes/a.txt"] = "not the library's"
    await put_state_template("tee", _template("tee", "t_one > 0"), jq="def t_one: g;")

    payload = await export_jq_library()

    assert payload == archived_library(
        {
            "files/a.jq": archived_file(copy_of("def f: 1;"), source="def f: 1;"),
            "files/nested/b.jq": archived_file(copy_of("def g: f;"), source="def g: f;"),
            "state-templates/tee.jq": copy_of("def t_one: g;"),
        }
    )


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
    payload = archived_library({"files/u.jq": "def g: t_one + 1;", "state-templates/tee.jq": "def t_one: 1;"})

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert report.errors == []
    assert (report.created, report.updated) == (2, 0)
    assert report.details == {"files": {"created": 2, "updated": 0, "skipped_existing": 0}}
    assert place.store.items["jq-library/files/u.jq"] == "def g: t_one + 1;"
    assert place.store.items["jq-library/state-templates/tee.jq"] == "def t_one: 1;"
    with pytest.raises(RecordOutOfReachError):
        await tai42_app.states.get_template("tee")
    assert place.published() == [_EVICT_LIBRARY]
    await _stored_library_builds()


async def test_a_restore_with_no_database_for_the_records_is_refused_by_the_setting_with_nothing_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with install_library_place(monkeypatch, {}) as place:
        no_library_rows_store(monkeypatch)
        with (
            import_mode("overwrite"),
            pytest.raises(NotSupportedError, match=r"^the jq library file store is not configured: set "),
        ):
            await import_jq_library(archived_library({"files/u.jq": "def g: 1;"}))
        assert place.store.items == {}
        assert place.published() == []


async def test_the_section_round_trips_the_library_whole(place: LibraryPlace, monkeypatch: pytest.MonkeyPatch) -> None:
    place.store_file("nested/b.jq", "def g: f;")
    await put_state_template("tee", _template("tee", "t_one > 0"), jq="def t_one: g;")
    payload = await export_jq_library()

    with install_library_place(monkeypatch, {}) as restored:
        await restored.store_template_file("tee", "def t_one: 0;")
        with import_mode("overwrite"):
            report = await import_jq_library(payload)

        assert report.errors == []
        assert await export_jq_library() == payload
        assert restored.rows.files == place.rows.files


async def test_a_restored_file_redefining_a_stored_def_refuses_the_unit_with_nothing_written(
    place: LibraryPlace,
) -> None:
    before = dict(place.store.items)

    with import_mode("overwrite"):
        report = await import_jq_library(archived_library({"files/b.jq": "def f: 2;", "files/c.jq": "def c: 3;"}))

    assert len(report.errors) == 1
    assert "f/0" in report.errors[0]
    assert "jq-library/files/a.jq" in report.errors[0]
    assert "jq-library/files/b.jq" in report.errors[0]
    assert (report.created, report.updated, report.skipped) == (0, 0, 2)
    assert report.details == {"files": {"created": 0, "updated": 0, "skipped_existing": 0}}
    assert place.store.items == before
    assert place.published() == []


async def test_an_archived_file_that_is_no_plain_jq_is_restored_with_the_others_and_noted(place: LibraryPlace) -> None:
    archived = {
        "files/b.jq": "def g: f + 1;",
        "files/words.jq": 'def words: {% include "shared/words.txt" %};',
        "state-templates/tee.jq": '{% include "shared/defs.jq" %}',
    }

    with import_mode("overwrite"):
        report = await import_jq_library(archived_library(archived))

    assert (report.created, report.updated, report.skipped, report.errors) == (3, 0, 0, [])
    assert {key: place.store.items[f"jq-library/{key}"] for key in archived} == archived
    assert [(note.split(":")[0], note.rpartition("; ")[2]) for note in report.notes] == [
        (
            "jq library file jq-library/state-templates/tee.jq is not a run of top-level defs",
            "it is restored as archived, and what it defines does not run until it is written again",
        ),
        (
            "jq library file words.jq, def words/0 cannot be read",
            "it is restored as archived, and what it defines does not run until it is written again",
        ),
    ]
    assert await place.run("g") == 2
    with pytest.raises(JqCompileError, match=r"^calls words/0 of jq library file .*, which cannot be read"):
        await place.run("words")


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
    place.store_file("b.jq", "def g: 1;")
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
            "jq_library", archived_library({f"files/{name}.jq": text for name, text in archived.items()})
        )

    assert (report.created, report.updated, report.details["files"]) == (counts["created"], counts["updated"], counts)
    assert len(report.errors) == 1
    assert "store lost" in report.errors[0]
    assert place.store.items["jq-library/files/y.jq"] == "def y: 1;"
    assert "jq-library/files/z.jq" not in place.store.items


async def test_a_skip_restore_lands_the_new_files_and_leaves_the_stored_ones(place: LibraryPlace) -> None:
    with import_mode("skip"):
        report = await import_jq_library(archived_library({"files/a.jq": "def f: 9;", "files/n.jq": "def n: 1;"}))

    assert report.errors == []
    assert report.details == {"files": {"created": 1, "updated": 0, "skipped_existing": 1}}
    assert place.store.items["jq-library/files/a.jq"] == copy_of("def f: 1;")
    assert place.rows.files["a.jq"].source == "def f: 1;"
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
        await import_jq_library(archived_library({key: "def x: 1;"}))

    assert place.store.items == before


async def test_a_payload_of_the_version_that_carried_template_documents_is_refused(place: LibraryPlace) -> None:
    with pytest.raises(BackupPayloadVersionError, match="version 2 is not read by this build, which reads 4"):
        await import_jq_library({"version": 2, "files": {"b.jq": "def g: 1;"}, "templates": []})


async def test_without_a_storage_provider_a_unit_with_a_file_is_refused_with_the_storage_message(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    monkeypatch.setattr(instance.app._resource_manager_cache, "_provider", None)

    with import_mode("overwrite"):
        report = await import_jq_library(archived_library({"files/u.jq": "def g: 1;"}))

    assert report.errors == ["jq library: storage needs a storage-provider plugin"]
    assert place.published() == []


async def test_an_archived_file_comes_back_its_owner_s_with_its_text_as_typed(place: LibraryPlace) -> None:
    typed = "def g:  2; # as typed"
    file = archived_file("def g : 2 ;", source=typed, owner="alice", visibility="shared", shared_with=["bob"])

    with import_mode("overwrite"):
        report = await import_jq_library(archived_library({"files/g.jq": file}))

    assert report.errors == []
    stored = place.rows.files["g.jq"]
    assert (stored.source, stored.owner, stored.shared_with) == (typed, "alice", ["bob"])


async def test_an_archived_record_of_a_file_already_stored_as_archived_is_restored(place: LibraryPlace) -> None:
    file = archived_file(copy_of("def f: 1;"), source="def f: 1;", owner="alice")

    with import_mode("overwrite"):
        report = await import_jq_library(archived_library({"files/a.jq": file}))

    assert report.errors == []
    assert place.rows.files["a.jq"].owner == "alice"
    assert place.published() == [_EVICT_LIBRARY]


async def test_a_restore_of_what_is_stored_writes_and_evicts_nothing(place: LibraryPlace) -> None:
    payload = await export_jq_library()

    with import_mode("overwrite"):
        await import_jq_library(payload)

    assert place.published() == []


async def test_an_archived_file_compiles_as_its_archived_owner_s(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_ownership_gate(monkeypatch, enable=True)
    place.store_file("hidden.jq", "def hidden: 40;", "alice")
    calling = "def {}: hidden + 2 ;"

    with import_mode("overwrite"):
        report = await import_jq_library(
            archived_library(
                {
                    "files/hers.jq": archived_file(calling.format("hers"), owner="alice"),
                    "files/theirs.jq": archived_file(calling.format("theirs"), owner="bob"),
                }
            )
        )

    assert (report.created, report.errors) == (2, [])
    assert [note.split(";")[0] for note in report.notes] == ["jq library file theirs.jq: hidden/0 is not defined"]
    assert await place.run("hers", "alice") == 42


@pytest.mark.parametrize(
    ("key", "entry"),
    [
        pytest.param("files/x.jq", {"text": "def x: 1;"}, id="an-upload-with-no-owner"),
        pytest.param("files/x.jq", archived_file("def x: 1;") | {"more": 1}, id="an-unknown-field"),
        pytest.param("state-templates/x.jq", archived_file("def x: 1;"), id="a-template-file-with-an-owner"),
    ],
)
async def test_an_archived_entry_of_another_shape_is_a_malformed_payload(
    place: LibraryPlace, key: str, entry: dict[str, Any]
) -> None:
    before = dict(place.store.items)

    with import_mode("overwrite"), pytest.raises(ValueError, match=f"jq library file '{key}': "):
        await import_jq_library({"version": 4, "files": {key: entry}})

    assert place.store.items == before
