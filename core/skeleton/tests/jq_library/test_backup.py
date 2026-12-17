"""A restore writes the jq library only through the one checked library write.

The storage section leaves the library's place out (it is marked not backed up, and an archived path under it is
refused); the ``jq_library`` section restores the uploaded files and the state templates with their jq files as one
unit, one checked write, and a unit that refuses is reported with nothing of it written.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

pytest.importorskip("jq")

from tai42_contract.app import tai42_app

from tai42_skeleton.app import instance
from tai42_skeleton.backup.jq_library_section import export_jq_library, import_jq_library
from tai42_skeleton.backup.registry import import_mode
from tai42_skeleton.backup.storage_section import export_storage, import_storage
from tai42_skeleton.jq_library import library_candidate
from tai42_skeleton.jq_library.backup import declare_library_prefix_marks
from tai42_skeleton.operations.state_templates import put_state_template
from tai42_skeleton.states import backup as states_backup
from tai42_skeleton.states import service as service_mod

from .._fakes.jq_library_place import LibraryPlace, holder, install_library_place
from .._fakes.prefix_marks import fresh_prefix_marks

_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}
_EVICT_LIBRARY = {"op": "evict_template", "path": "jq-library", "prefix": True}


@pytest.fixture
def place(monkeypatch: pytest.MonkeyPatch) -> Iterator[LibraryPlace]:
    fresh_prefix_marks(monkeypatch)
    monkeypatch.setattr(states_backup, "states_store_configured", lambda: True)
    with install_library_place(monkeypatch, {"jq-library/files/a.jq": "def f: 1;"}) as installed:
        monkeypatch.setattr(states_backup, "PostgresStatesStore", lambda: installed.states_store)
        declare_library_prefix_marks()
        yield installed


def _template(name: str, program: str) -> dict[str, Any]:
    return {
        "kind": "state-template",
        "name": name,
        "schema": _SCHEMA,
        "template_jq": {"uses": {"purpose": "input", "jq": {"content": program}}},
    }


def _unit(files: dict[str, str] | None = None, *templates: tuple[dict[str, Any], str | None]) -> dict[str, Any]:
    return {
        "version": 2,
        "files": files or {},
        "templates": [{"document": document, "jq": jq} for document, jq in templates],
    }


async def _stored_library_verifies() -> None:
    await library_candidate(tai42_app.storage.resource_manager, {}, instance.app.bus)


# --------------------------------------------------------------------------- #
# storage section                                                              #
# --------------------------------------------------------------------------- #
async def test_the_storage_section_refuses_an_archived_library_path_and_writes_none_of_it(place: LibraryPlace) -> None:
    payload = {
        "jq-library/files/b.jq": {"content_text": "def f: 2;", "content_type": "text/plain"},
        "notes/a.txt": {"content_text": "kept", "content_type": "text/plain"},
    }

    with import_mode("overwrite"):
        report = await import_storage(payload)

    assert report.errors == [
        "template 'jq-library/files/b.jq': path is under 'jq-library/', which is marked not backed up"
    ]
    assert "jq-library/files/b.jq" not in place.store.items
    assert place.store.items["notes/a.txt"] == "kept"
    await _stored_library_verifies()


async def test_the_storage_section_exports_nothing_of_the_library_place(place: LibraryPlace) -> None:
    place.store.items["notes/a.txt"] = "kept"

    payload = await export_storage()

    assert set(payload) == {"notes/a.txt"}


# --------------------------------------------------------------------------- #
# jq_library section: the files and the templates, one unit                    #
# --------------------------------------------------------------------------- #
async def test_a_file_calling_a_def_of_a_restored_template_file_restores_with_it(place: LibraryPlace) -> None:
    payload = _unit({"u.jq": "def g: t_one + 1;"}, (_template("tee", "t_one > 0"), "def t_one: 1;"))

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert report.errors == []
    assert (report.created, report.updated) == (2, 0)
    assert report.details == {
        "files": {"created": 1, "updated": 0, "skipped_existing": 0},
        "templates": {"created": 1, "updated": 0, "skipped_existing": 0},
    }
    assert place.store.items["jq-library/files/u.jq"] == "def g: t_one + 1;"
    assert place.store.items["jq-library/state-templates/tee.jq"] == "def t_one: 1;"
    assert await tai42_app.states.get_template("tee") is not None
    assert place.published() == [_EVICT_LIBRARY]
    await _stored_library_verifies()


async def test_a_template_calling_a_def_of_another_restored_template_file_restores_with_it(
    place: LibraryPlace,
) -> None:
    payload = _unit(
        None,
        (_template("a-x", "b_y_def > 0"), None),
        (_template("b-y", "1 > 0"), "def b_y_def: 1;"),
    )

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert report.errors == []
    assert await tai42_app.states.get_template("a-x") is not None
    assert await tai42_app.states.get_template("b-y") is not None
    assert place.published() == [_EVICT_LIBRARY]


async def _stored_t_calling_h(place: LibraryPlace) -> None:
    place.store.items["jq-library/files/u.jq"] = "def g: 1; def h: 2;"
    await put_state_template("tee", _template("tee", "h > 0"), jq="def t: 1;")
    place.bus.publish_calls.clear()


async def test_an_overwrite_dropping_a_def_restores_with_the_template_that_called_it(place: LibraryPlace) -> None:
    await _stored_t_calling_h(place)
    payload = _unit({"u.jq": "def g: 1;"}, (_template("tee", "g > 0"), "def t: 1;"))

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert report.errors == []
    assert report.details == {
        "files": {"created": 0, "updated": 1, "skipped_existing": 0},
        "templates": {"created": 0, "updated": 1, "skipped_existing": 0},
    }
    assert place.store.items["jq-library/files/u.jq"] == "def g: 1;"
    stored = await tai42_app.states.get_template("tee")
    assert stored is not None
    assert stored.model_dump(mode="json", exclude_none=True)["template_jq"]["uses"]["jq"]["content"] == "g > 0"
    assert place.published() == [_EVICT_LIBRARY]
    await _stored_library_verifies()


async def test_an_overwrite_breaking_a_stored_template_the_archive_lacks_is_refused_whole(place: LibraryPlace) -> None:
    await _stored_t_calling_h(place)
    await put_state_template("vee", _template("vee", "h > 1"))
    place.bus.publish_calls.clear()
    before = dict(place.store.items)
    payload = _unit({"u.jq": "def g: 1;"}, (_template("tee", "g > 0"), "def t: 1;"))

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert len(report.errors) == 1
    assert "state template 'vee'" in report.errors[0]
    assert "h/0" in report.errors[0]
    assert (report.created, report.updated, report.skipped) == (0, 0, 2)
    assert place.store.items == before
    assert place.published() == []
    stored = await tai42_app.states.get_template("tee")
    assert stored is not None
    assert stored.model_dump(mode="json", exclude_none=True)["template_jq"]["uses"]["jq"]["content"] == "h > 0"


async def test_one_refused_template_refuses_the_unit_with_nothing_written(place: LibraryPlace) -> None:
    before = dict(place.store.items)
    payload = _unit(
        {"b.jq": "def g: f + 1;"},
        (_template("good", "f > 0"), "def good_def: 1;"),
        (_template("user", "absent_def(1) > 0"), None),
    )

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert len(report.errors) == 1
    assert "template 'user'" in report.errors[0]
    assert "absent_def/1 is not defined" in report.errors[0]
    assert (report.created, report.updated, report.skipped) == (0, 0, 3)
    assert await tai42_app.states.get_template("good") is None
    assert await tai42_app.states.get_template("user") is None
    assert place.store.items == before
    assert place.published() == []


async def test_a_restored_file_redefining_a_stored_def_is_one_error_with_nothing_written(place: LibraryPlace) -> None:
    before = dict(place.store.items)

    with import_mode("overwrite"):
        report = await import_jq_library(_unit({"b.jq": "def f: 2;"}))

    assert len(report.errors) == 1
    assert "f/0" in report.errors[0]
    assert "jq-library/files/a.jq" in report.errors[0]
    assert "jq-library/files/b.jq" in report.errors[0]
    assert (report.created, report.updated) == (0, 0)
    assert place.store.items == before
    assert place.published() == []


async def test_a_restored_valid_file_is_created_under_one_library_eviction(place: LibraryPlace) -> None:
    with import_mode("overwrite"):
        report = await import_jq_library(_unit({"b.jq": "def g: f + 1;"}))

    assert report.errors == []
    assert (report.created, report.updated) == (1, 0)
    assert place.store.items["jq-library/files/b.jq"] == "def g: f + 1;"
    assert place.published() == [_EVICT_LIBRARY]
    await _stored_library_verifies()


async def test_a_skip_restore_lands_what_is_new_and_leaves_what_is_stored(place: LibraryPlace) -> None:
    await put_state_template("tee", _template("tee", "f > 0"))
    place.store.items["jq-library/files/c.jq"] = "def c: 3;"
    place.bus.publish_calls.clear()
    payload = _unit(
        {"a.jq": "def f: 9;", "n.jq": "def n: 1;"},
        (_template("tee", "f > 1"), "def t: 1;"),
        (_template("new", "n > 0"), None),
    )

    with import_mode("skip"):
        report = await import_jq_library(payload)

    assert report.errors == []
    assert report.details == {
        "files": {"created": 1, "updated": 0, "skipped_existing": 1},
        "templates": {"created": 1, "updated": 0, "skipped_existing": 1},
    }
    assert place.store.items["jq-library/files/a.jq"] == "def f: 1;"
    assert place.store.items["jq-library/files/c.jq"] == "def c: 3;"
    assert place.store.items["jq-library/files/n.jq"] == "def n: 1;"
    assert "jq-library/state-templates/tee.jq" not in place.store.items
    stored = await tai42_app.states.get_template("tee")
    assert stored is not None
    assert stored.model_dump(mode="json", exclude_none=True)["template_jq"]["uses"]["jq"]["content"] == "f > 0"
    assert await tai42_app.states.get_template("new") is not None
    assert place.published() == [_EVICT_LIBRARY]


async def test_a_skip_restore_of_a_new_file_redefining_a_stored_def_is_refused(place: LibraryPlace) -> None:
    before = dict(place.store.items)

    with import_mode("skip"):
        report = await import_jq_library(_unit({"b.jq": "def f: 2;"}))

    assert len(report.errors) == 1
    assert "f/0" in report.errors[0]
    assert place.store.items == before
    assert place.published() == []


async def test_archived_templates_into_a_target_without_states_are_refused_by_its_gate(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: False)
    before = dict(place.store.items)

    with import_mode("overwrite"):
        report = await import_jq_library(_unit({"b.jq": "def g: 1;"}, (_template("tee", "1 > 0"), None)))

    assert len(report.errors) == 1
    assert "'states' component" in report.errors[0]
    assert place.store.items == before
    assert place.published() == []


async def test_files_restore_into_a_target_without_states_when_no_template_is_archived(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: False)

    with import_mode("overwrite"):
        report = await import_jq_library(_unit({"b.jq": "def g: 1;"}))

    assert report.errors == []
    assert place.store.items["jq-library/files/b.jq"] == "def g: 1;"
    assert place.published() == [_EVICT_LIBRARY]


async def test_a_restore_removing_a_held_template_file_is_refused_with_nothing_written(place: LibraryPlace) -> None:
    await put_state_template("tee", _template("tee", "1 > 0"), jq="def t: 1;")
    place.holders["jq-library/state-templates/tee.jq"] = [holder("p")]
    place.bus.publish_calls.clear()
    payload = _unit(None, (_template("tee", "2 > 0"), None), (_template("other", "f > 0"), None))

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert len(report.errors) == 1
    assert "preset 'p' names it" in report.errors[0]
    assert place.store.items["jq-library/state-templates/tee.jq"] == "def t: 1;"
    assert await tai42_app.states.get_template("other") is None
    assert place.published() == []


async def test_an_unreadable_template_row_is_refused_with_nothing_written(place: LibraryPlace) -> None:
    payload = {
        "version": 2,
        "files": {"b.jq": "def g: 1;"},
        "templates": [{"document": {"kind": "state-template", "name": "bad", "template_jq": 5}, "jq": None}],
    }

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert len(report.errors) == 1
    assert report.errors[0].startswith("template 'bad': ")
    assert "jq-library/files/b.jq" not in place.store.items
    assert place.published() == []


async def test_a_library_payload_of_the_earlier_version_is_refused(place: LibraryPlace) -> None:
    with pytest.raises(ValueError, match="version 1 is not read by this build, which reads 2"):
        await import_jq_library({"version": 1, "files": {"b.jq": "def g: 1;"}})


async def test_a_states_payload_of_the_earlier_version_is_refused(place: LibraryPlace) -> None:
    with pytest.raises(ValueError, match="version 2 is not read by this build, which reads 3"):
        await states_backup.import_states({"version": 2, "templates": [_template("tee", "1")]})


async def test_the_library_section_round_trips_the_files_and_the_templates(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    place.store.items["jq-library/files/nested/b.jq"] = "def g: f;"
    await put_state_template("tee", _template("tee", "t_one > 0"), jq="def t_one: g;")
    await put_state_template("plain", _template("plain", "f > 0"))

    payload = await export_jq_library()

    assert payload["version"] == 2
    assert payload["files"] == {"a.jq": "def f: 1;", "nested/b.jq": "def g: f;"}
    assert [(row["document"]["name"], row["jq"]) for row in payload["templates"]] == [
        ("tee", "def t_one: g;"),
        ("plain", None),
    ]

    with install_library_place(monkeypatch, {}) as target:
        monkeypatch.setattr(states_backup, "PostgresStatesStore", lambda: target.states_store)
        with import_mode("overwrite"):
            report = await import_jq_library(payload)

        assert report.errors == []
        assert await export_jq_library() == payload


async def test_without_a_storage_provider_a_unit_with_a_file_is_refused_with_the_storage_message(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    monkeypatch.setattr(instance.app._resource_manager_cache, "_provider", None)
    payload = _unit({"u.jq": "def g: 1;"}, (_template("tee", "1 > 0"), "def t_one: 1;"))

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert report.errors == ["jq library: storage needs a storage-provider plugin"]
    assert await tai42_app.states.get_template("tee") is None
    assert place.published() == []
