"""Every write of the stored jq library goes through one checked write, one writer at a time.

Two writers of the library racing each other each see the library the other leaves, so no pair of writes that
each verify alone stores a library that refuses; and a write that breaks a stored state template's program is
refused naming it, with nothing changed. Driven through the doors over the installed place
(:mod:`tests._fakes.jq_library_place`), with uploads held mid-write so the writers overlap.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_kit.utils.data.jq_library import NO_LIBRARY

import tai42_skeleton.jq_library.writes as writes_mod
import tai42_skeleton.operations.state_templates as template_ops
from tai42_skeleton.app import instance
from tai42_skeleton.backup.jq_library_section import register_jq_library_backup_section
from tai42_skeleton.backup.registry import BackupRegistry, import_mode
from tai42_skeleton.jq_library import library_candidate, library_texts
from tai42_skeleton.operations import ValidationRejectedError
from tai42_skeleton.operations._broadcast import FleetBroadcastError
from tai42_skeleton.operations.jq_library import put_jq_library_files
from tai42_skeleton.template import NoStorageProviderError

from .._fakes.bus import fork_child_bus
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_stored_file
from .._fakes.jq_library_place import LibraryPlace, install_library_place
from .conftest import GatedLibrary

_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}
_PLAIN = {"schema": _SCHEMA}
_BASE = "def base: 5;"


@pytest.fixture
def place(monkeypatch: pytest.MonkeyPatch) -> Iterator[LibraryPlace]:
    with install_library_place(monkeypatch, {"jq-library/files/base.jq": _BASE}) as installed:
        yield installed


def _calling(program: str) -> dict[str, Any]:
    """A template document whose one input program is ``program``."""
    return {"schema": _SCHEMA, "template_jq": {"uses": {"purpose": "input", "jq": {"content": program}}}}


async def _overlapped(place: LibraryPlace, *writes: Awaitable[object]) -> list[object]:
    """Run ``writes`` at once with every upload held until each has had its chance to reach one."""
    gate = asyncio.Event()
    place.store.upload_gate = gate
    tasks = [asyncio.ensure_future(write) for write in writes]
    for _ in range(50):
        await asyncio.sleep(0.01)
    gate.set()
    return await asyncio.gather(*tasks, return_exceptions=True)


async def _stored_library_verifies() -> None:
    manager = tai42_app.storage.resource_manager
    await library_candidate(manager, await library_texts(manager, {}), instance.app.bus)


def _one_refused(results: list[object]) -> ValidationRejectedError:
    refused = [result for result in results if isinstance(result, BaseException)]
    assert len(refused) == 1, results
    assert isinstance(refused[0], ValidationRejectedError), refused[0]
    return refused[0]


# --------------------------------------------------------------------------- #
# Writers racing each other                                                    #
# --------------------------------------------------------------------------- #
async def test_two_templates_bringing_one_def_at_once_store_one_and_refuse_the_other(place: LibraryPlace) -> None:
    results = await _overlapped(
        place,
        template_ops.put_state_template("one", _PLAIN, jq="def helper: 1;"),
        template_ops.put_state_template("two", _PLAIN, jq="def helper: 2;"),
    )

    refused = _one_refused(results)
    assert "helper" in str(refused)
    assert "jq-library/state-templates/one.jq" in str(refused)
    assert "jq-library/state-templates/two.jq" in str(refused)
    await _stored_library_verifies()


async def test_a_set_dropping_a_file_a_template_installing_at_once_calls_is_one_refusal(place: LibraryPlace) -> None:
    place.store.items["jq-library/files/lib_x.jq"] = "def lib_x: 1;"

    results = await _overlapped(
        place,
        put_jq_library_files({"base.jq": "def base: 6;"}),
        template_ops.put_state_template("user", _PLAIN, jq="def user_x: lib_x + 1;"),
    )

    _one_refused(results)
    await _stored_library_verifies()


async def test_two_sets_at_once_leave_exactly_the_later_set(place: LibraryPlace) -> None:
    results = await _overlapped(
        place,
        put_jq_library_files({"base.jq": _BASE, "a.jq": "def a: 1;"}),
        put_jq_library_files({"base.jq": _BASE, "b.jq": "def b: 2;"}),
    )

    assert not [result for result in results if isinstance(result, BaseException)], results
    uploaded = {key for key in place.store.items if key.startswith("jq-library/files/")}
    assert uploaded in (
        {"jq-library/files/base.jq", "jq-library/files/a.jq"},
        {"jq-library/files/base.jq", "jq-library/files/b.jq"},
    )
    later = next(result for result in results if isinstance(result, dict) and result["deleted"])
    assert later["deleted"] in (["a.jq"], ["b.jq"])
    await _stored_library_verifies()


async def test_a_set_calling_a_def_a_template_delete_removes_at_once_is_one_refusal(place: LibraryPlace) -> None:
    await template_ops.put_state_template("tpl", _PLAIN, jq="def tpl_def: 1;")

    results = await _overlapped(
        place,
        put_jq_library_files({"base.jq": _BASE, "uses.jq": "def uses_tpl: tpl_def;"}),
        template_ops.delete_state_template("tpl"),
    )

    _one_refused(results)
    await _stored_library_verifies()


# --------------------------------------------------------------------------- #
# A stored template's programs against the library a write makes              #
# --------------------------------------------------------------------------- #
async def _installed_caller(place: LibraryPlace) -> None:
    await template_ops.put_state_template("tee", _PLAIN, jq="def t_helper($p): $p + 1;")
    await template_ops.put_state_template("user", _calling("t_helper(1) > 0"))
    place.bus.publish_calls.clear()


def _names_the_broken_program(excinfo: pytest.ExceptionInfo[ValidationRejectedError]) -> None:
    message = str(excinfo.value)
    assert excinfo.value.status == 422
    assert "state template 'user'" in message
    assert "uses" in message
    assert "t_helper/1 is not defined" in message


async def test_a_replace_dropping_a_def_a_stored_template_calls_is_refused(place: LibraryPlace) -> None:
    await _installed_caller(place)
    before = dict(place.store.items)

    with pytest.raises(ValidationRejectedError) as excinfo:
        await template_ops.put_state_template("tee", _PLAIN, jq="def other: 1;", replace=True)

    _names_the_broken_program(excinfo)
    assert place.store.items == before
    assert place.published() == []


async def test_a_delete_of_a_template_whose_def_a_stored_template_calls_is_refused(place: LibraryPlace) -> None:
    await _installed_caller(place)
    before = dict(place.store.items)

    with pytest.raises(ValidationRejectedError) as excinfo:
        await template_ops.delete_state_template("tee")

    _names_the_broken_program(excinfo)
    assert place.store.items == before
    assert await place.states.get_template("tee") is not None
    assert place.published() == []


async def test_a_set_dropping_a_def_a_stored_template_calls_is_refused(place: LibraryPlace) -> None:
    place.store.items["jq-library/files/helpers.jq"] = "def t_helper($p): $p + 1;"
    await template_ops.put_state_template("user", _calling("t_helper(1) > 0"))
    place.bus.publish_calls.clear()
    before = dict(place.store.items)

    with pytest.raises(ValidationRejectedError) as excinfo:
        await put_jq_library_files({"base.jq": _BASE})

    _names_the_broken_program(excinfo)
    assert place.store.items == before
    assert place.published() == []


async def test_a_replace_dropping_a_def_only_its_own_old_document_called_is_accepted(place: LibraryPlace) -> None:
    await template_ops.put_state_template("tee", _calling("t_helper(1) > 0"), jq="def t_helper($p): $p + 1;")

    await template_ops.put_state_template("tee", _PLAIN, jq="def other: 1;", replace=True)

    assert place.store.items["jq-library/state-templates/tee.jq"] == "def other: 1;"
    await _stored_library_verifies()


async def test_a_replace_leaving_the_jq_file_as_stored_builds_and_referees_nothing(
    place: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _installed_caller(place)
    asked: list[object] = []

    async def spy(changes: object) -> list[str]:
        asked.append(changes)
        return []

    async def no_candidate(*_args: object) -> None:
        raise AssertionError("a write changing no library file builds no candidate")

    tai42_app.storage.register_jq_library_referee(spy)
    monkeypatch.setattr(writes_mod, "library_candidate", no_candidate)

    await template_ops.put_state_template(
        "tee", _PLAIN | {"description": "v2"}, jq="def t_helper($p): $p + 1;", replace=True
    )

    assert asked == []
    assert place.published() == []
    stored = await place.states.get_template("tee")
    assert stored is not None
    assert stored.description == "v2"


# --------------------------------------------------------------------------- #
# The files a write names, against the referees                                #
# --------------------------------------------------------------------------- #
async def test_the_referees_are_asked_about_every_file_a_write_names(place: LibraryPlace) -> None:
    await template_ops.put_state_template("tee", _PLAIN, jq="def t: 1;")
    asked: list[object] = []

    async def spy(changes: object) -> list[str]:
        asked.append(changes)
        return []

    tai42_app.storage.register_jq_library_referee(spy)
    changes = {"jq-library/files/u.jq": "def g: 1;", "jq-library/state-templates/tee.jq": "def t: 1;"}

    async with writes_mod.checked_library_write(lambda _stored: changes) as write:
        await write.commit()

    assert asked == [changes]


async def test_a_template_whose_file_the_write_names_is_not_compiled_against_it(place: LibraryPlace) -> None:
    place.store.items["jq-library/files/u.jq"] = "def g: 1; def h: 2;"
    await template_ops.put_state_template("tee", _calling("h > 0"), jq="def t: 1;")

    async with writes_mod.checked_library_write(
        lambda _stored: {"jq-library/files/u.jq": "def g: 1;", "jq-library/state-templates/tee.jq": "def t: 2;"}
    ) as write:
        await write.commit()

    assert place.store.items["jq-library/files/u.jq"] == "def g: 1;"
    assert place.store.items["jq-library/state-templates/tee.jq"] == "def t: 2;"


# -- a forked job child: no member of the fleet, and a writer of the shared store like any other -----------------


@pytest.fixture
def fork_child(monkeypatch: pytest.MonkeyPatch) -> Iterator[LibraryPlace]:
    """The place in a forked job child, whose bus is no member's."""
    with install_library_place(monkeypatch, {"jq-library/files/base.jq": _BASE}, bus=fork_child_bus()) as installed:
        yield installed


async def _restored(files: dict[str, str]) -> BackupSectionReport:
    """The report of an overwriting restore of ``files``, run as a backup import runs its section."""
    registry = BackupRegistry()
    register_jq_library_backup_section(registry)
    with import_mode("overwrite"):
        return await registry.import_section("jq_library", {"version": 3, "files": files})


def _evicted_once_by_the_member_alone(place: LibraryPlace) -> bool:
    return [(op["path"], local) for op, _targets, local in place.bus.publish_calls] == [("jq-library", None)]


async def test_a_forked_job_child_s_restore_stores_the_archived_files(fork_child: LibraryPlace) -> None:
    report = await _restored({"files/base.jq": "def base: 6;", "files/new.jq": "def new: 1;"})

    assert (report.created, report.updated, report.errors) == (1, 1, [])
    assert fork_child.store.items == {
        "jq-library/files/base.jq": "def base: 6;",
        "jq-library/files/new.jq": "def new: 1;",
    }
    assert _evicted_once_by_the_member_alone(fork_child)


async def test_a_forked_job_child_s_set_of_uploaded_files_is_stored(fork_child: LibraryPlace) -> None:
    answer = await put_jq_library_files({"p.jq": "def p: 1;"})

    assert (answer["written"], answer["deleted"]) == (["p.jq"], ["base.jq"])
    assert [row["name"] for row in answer["fanout"]["results"]] == ["backend-1"]
    assert fork_child.store.items == {"jq-library/files/p.jq": "def p: 1;"}
    assert _evicted_once_by_the_member_alone(fork_child)


async def test_a_forked_job_child_s_template_goes_in_and_out_with_its_jq_file(fork_child: LibraryPlace) -> None:
    await template_ops.put_state_template("tee", _calling("t > 0"), jq="def t: 1;")
    assert fork_child.store.items.get("jq-library/state-templates/tee.jq") == "def t: 1;"
    assert await fork_child.states_store.get_template("tee") is not None

    await template_ops.delete_state_template("tee")
    assert "jq-library/state-templates/tee.jq" not in fork_child.store.items
    assert await fork_child.states_store.get_template("tee") is None


@pytest.fixture(params=["place", "fork_child"])
def losing_place(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> LibraryPlace:
    """The place of a member and of a forked job child, its store lost at every upload of a file named ``lost``."""
    installed: LibraryPlace = request.getfixturevalue(request.param)
    upload = installed.store.upload

    async def _lost(path: str, content: str) -> None:
        if path.endswith("/lost.jq"):
            raise ConnectionError("store lost")
        await upload(path, content)

    monkeypatch.setattr(installed.store, "upload", _lost)
    return installed


async def test_a_restore_that_loses_the_store_counts_what_it_stored_and_evicts(losing_place: LibraryPlace) -> None:
    report = await _restored({"files/a.jq": "def a: 1;", "files/lost.jq": "def lost: 1;"})

    assert (report.created, report.updated, len(report.errors)) == (1, 0, 1)
    assert "store lost" in report.errors[0]
    assert losing_place.store.items == {
        "jq-library/files/base.jq": _BASE,
        "jq-library/files/a.jq": "def a: 1;",
    }
    assert [op["path"] for op in losing_place.published()] == ["jq-library"]


async def test_a_template_whose_jq_file_is_lost_is_not_stored_either(losing_place: LibraryPlace) -> None:
    with pytest.raises(FleetBroadcastError) as caught:
        await template_ops.put_state_template("lost", _calling("t > 0"), jq="def t: 1;")

    assert isinstance(caught.value.__cause__, ConnectionError)
    assert await losing_place.states_store.get_template("lost") is None
    assert losing_place.store.items == {"jq-library/files/base.jq": _BASE}


# -- no storage provider: a stored jq file is the storage doors' 501 -----------------


@pytest.fixture
def no_store(place: LibraryPlace, monkeypatch: pytest.MonkeyPatch) -> LibraryPlace:
    """The place with no storage provider registered (dead by default)."""
    monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    monkeypatch.setattr(instance.app._resource_manager_cache, "_provider", None)
    return place


async def test_without_a_storage_provider_a_template_with_a_jq_file_is_the_501(no_store: LibraryPlace) -> None:
    with pytest.raises(NoStorageProviderError) as caught:
        await template_ops.put_state_template("one", _PLAIN, jq="def helper: 1;")
    assert (caught.value.status, caught.value.message) == (501, "storage needs a storage-provider plugin")
    assert await no_store.states_store.list_templates() == []


async def test_without_a_storage_provider_the_library_changes_storing_a_text_are_the_501(
    no_store: LibraryPlace,
) -> None:
    with pytest.raises(NoStorageProviderError):
        await writes_mod.library_changes(lambda _stored: {"jq-library/files/new.jq": "def new: 1;"})


async def test_without_a_storage_provider_a_change_storing_no_text_leaves_the_empty_library(
    no_store: LibraryPlace,
) -> None:
    changes = await writes_mod.library_changes(lambda _stored: {"jq-library/files/base.jq": None})
    assert await writes_mod.library_texts_after(changes) == {}
    assert await writes_mod.library_after({}) is NO_LIBRARY


@pytest.mark.usefixtures("door_context")
async def test_a_library_file_whose_include_its_writer_cannot_read_is_the_422_naming_it(
    gated_library: GatedLibrary,
) -> None:
    stage_stored_file(gated_library.records, "a/secret", "hidden", owner="a")
    with bound_caller_identity("b"), pytest.raises(ValidationRejectedError) as excinfo:
        await put_jq_library_files({"x.jq": 'def x: "{% include "a/secret" %}";'})
    assert excinfo.value.status == 422
    assert str(excinfo.value).startswith("jq library file 'jq-library/files/x.jq' does not render: ")
    assert "jq-library/files/x.jq" not in gated_library.provider.items
