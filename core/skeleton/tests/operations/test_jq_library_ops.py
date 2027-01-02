"""The doors that write the stored jq library: the uploaded set, and the file each state template brings.

Driven against a REAL :class:`ResourceManager` over an in-memory provider and the real states service over an
in-memory store, installed on the app the doors read, with the app's own held library bound: every write is
checked before anything is stored, and a refused one stores, deletes and broadcasts nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import nullcontext
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.tools import ReferenceHolder
from tai42_kit.utils.data.jq_errors import JqProgramError

import tai42_skeleton.operations.state_templates as template_ops
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotSupportedError, ValidationRejectedError
from tai42_skeleton.operations.jq_library import put_jq_library_files
from tai42_skeleton.operations.template_door import template_door

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.jq_library_place import LibraryPlace, install_library_place
from .._fakes.jq_library_rows import copy_of, no_library_rows_store
from .._fakes.ownership_check import every_role_reads_every_feature

pytestmark = pytest.mark.usefixtures("acting_deployment")

_SCHEMA = {"type": "object", "properties": {"ledger": {"type": "array", "items": {"type": "object"}}}}
_SIZE_FILE = "jq-library/state-templates/summary.jq"
_EVICT_LIBRARY = {"op": "evict_template", "path": "jq-library", "prefix": True}
_SIZE_DEF = "def ledger_size: (.ledger // []) | length;"
# A document whose one input program is a call of the def its jq file brings.
_DOCUMENT = {"schema": _SCHEMA, "template_jq": {"any_due": {"purpose": "input", "jq": {"content": "ledger_size > 0"}}}}


def _holder(name: str) -> ReferenceHolder:
    return ReferenceHolder(kind="preset version", tag="presets", name=name, summary=f"preset {name!r} names it")


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> Iterator[LibraryPlace]:
    items = {"jq-library/files/base.jq": "def base: 5;", "notes/readme.txt": "x"}
    with install_library_place(monkeypatch, items) as place:
        yield place


# --------------------------------------------------------------------------- #
# PUT /api/jq-library/files                                                    #
# --------------------------------------------------------------------------- #
async def test_the_uploaded_set_becomes_exactly_the_files_under_one_eviction(installed: LibraryPlace) -> None:
    installed.store_file("old.jq", "def old: 1;")
    assert await installed.held_defs() == {"base", "old"}

    result = await put_jq_library_files({"base.jq": "def base: 5;", "sub/math.jq": "def double: base * 2;"})

    assert result["written"] == ["sub/math.jq"]
    assert result["deleted"] == ["old.jq"]
    assert result["kept"] == 1
    assert result["fanout"]["mode"] == "fleet"
    assert installed.store.items["jq-library/files/sub/math.jq"] == copy_of("def double: base * 2;")
    assert "jq-library/files/old.jq" not in installed.store.items
    assert installed.published() == [_EVICT_LIBRARY]
    assert await installed.held_defs() == {"base", "double"}


async def test_a_set_with_no_database_for_its_records_is_refused_by_the_setting_with_nothing_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with install_library_place(monkeypatch, {}) as place:
        no_library_rows_store(monkeypatch)
        with pytest.raises(NotSupportedError) as refused:
            await put_jq_library_files({"a.jq": "def a: 1;"})
        assert str(refused.value) == (
            "the jq library file store is not configured: set TAI_DATABASE_DEFAULT_PG_PASSWORD"
        )
        assert place.store.items == {}
        assert place.published() == []


async def test_a_set_equal_to_the_stored_files_writes_and_evicts_nothing(installed: LibraryPlace) -> None:
    result = await put_jq_library_files({"base.jq": "def base: 5;"})

    assert result == {"written": [], "deleted": [], "kept": 1, "fanout": None}
    assert installed.published() == []


async def test_an_uploaded_set_with_a_def_that_does_not_compile_writes_nothing(installed: LibraryPlace) -> None:
    before = dict(installed.store.items)
    with pytest.raises(ValidationRejectedError) as excinfo:
        await put_jq_library_files({"base.jq": "def base: 5;", "broken.jq": "def broken: nothere;"})
    assert excinfo.value.status == 422
    assert str(excinfo.value) == "jq library file broken.jq: nothere/0 is not defined"
    assert installed.store.items == before
    assert installed.published() == []


@pytest.mark.parametrize(
    ("files", "message"),
    [
        pytest.param(["base.jq"], "'files' must be an object", id="not-an-object"),
        pytest.param({"base.txt": "def base: 5;"}, "must end with '.jq'", id="not-jq"),
        pytest.param({"../escape.jq": "def base: 5;"}, "escape.jq", id="not-a-store-key"),
        pytest.param({"base.jq": 5}, "must be a string", id="not-text"),
    ],
)
async def test_a_malformed_set_is_refused_before_any_read(installed: LibraryPlace, files: Any, message: str) -> None:
    before = dict(installed.store.items)
    with pytest.raises(BadRequestError, match=message):
        await put_jq_library_files(files)
    assert installed.store.items == before
    assert installed.published() == []


async def test_a_set_where_one_key_is_a_directory_of_another_is_refused_before_any_write(
    installed: LibraryPlace,
) -> None:
    before = dict(installed.store.items)
    with pytest.raises(BadRequestError, match=re.escape("key 'x.jq/y.jq' lies under the file key 'x.jq'")):
        await put_jq_library_files({"base.jq": "def base: 5;", "x.jq": "def x: 1;", "x.jq/y.jq": "def y: 2;"})
    assert installed.store.items == before
    assert installed.published() == []


async def test_a_set_that_turns_a_stored_file_into_a_directory_deletes_it_before_the_upload(
    installed: LibraryPlace,
) -> None:
    installed.store_file("x.jq", "def x: 1;")

    result = await put_jq_library_files({"base.jq": "def base: 5;", "x.jq/y.jq": "def y: 2;"})

    assert result["written"] == ["x.jq/y.jq"]
    assert result["deleted"] == ["x.jq"]
    assert "jq-library/files/x.jq" not in installed.store.items
    assert installed.store.items["jq-library/files/x.jq/y.jq"] == copy_of("def y: 2;")
    assert await installed.held_defs() == {"base", "y"}


async def test_a_set_leaving_out_a_held_file_is_refused_with_nothing_written(installed: LibraryPlace) -> None:
    installed.store_file("old.jq", "def old: 1;")
    installed.holders["jq-library/files/old.jq"] = [_holder("reader")]
    before = dict(installed.store.items)

    with pytest.raises(ConflictError) as excinfo:
        await put_jq_library_files({"base.jq": "def base: 6;", "new.jq": "def fresh: 2;"})
    with pytest.raises(ConflictError) as deleted:
        async with template_door():
            await tai42_app.storage.resource_manager.delete_template("jq-library/files/old.jq", standing=nullcontext())

    assert excinfo.value.status == 409
    assert "file jq-library/files/old.jq cannot be deleted" in str(excinfo.value)
    assert str(excinfo.value) == str(deleted.value)
    assert installed.store.items == before
    assert installed.published() == []


# --------------------------------------------------------------------------- #
# PUT /api/state-templates/{name} with its jq file                             #
# --------------------------------------------------------------------------- #
async def test_a_template_installs_with_its_jq_file_and_its_programs_call_it(installed: LibraryPlace) -> None:
    saved = await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)

    assert saved["name"] == "summary"
    assert installed.store.items[_SIZE_FILE] == copy_of(_SIZE_DEF)
    assert await installed.states.get_template("summary") is not None
    assert installed.published() == [_EVICT_LIBRARY]
    assert "ledger_size" in await installed.held_defs()


async def test_a_template_whose_program_calls_a_def_no_file_brings_writes_nothing(installed: LibraryPlace) -> None:
    before = dict(installed.store.items)
    with pytest.raises(ValidationRejectedError) as excinfo:
        await template_ops.put_state_template("summary", _DOCUMENT)
    assert excinfo.value.status == 422
    assert "ledger_size/0 is not defined" in str(excinfo.value)
    assert installed.store.items == before
    with pytest.raises(RecordOutOfReachError):
        await installed.states.get_template("summary")
    assert installed.published() == []


async def test_a_template_whose_jq_file_does_not_compile_writes_nothing(installed: LibraryPlace) -> None:
    before = dict(installed.store.items)
    with pytest.raises(ValidationRejectedError) as excinfo:
        await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF + "\ndef broken: nothere;")
    assert _SIZE_FILE in str(excinfo.value)
    assert installed.store.items == before
    with pytest.raises(RecordOutOfReachError):
        await installed.states.get_template("summary")
    assert installed.published() == []


async def test_an_existing_template_without_replace_is_a_conflict_before_the_library_check(
    installed: LibraryPlace,
) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)
    installed.bus.publish_calls.clear()
    before = dict(installed.store.items)
    with pytest.raises(ConflictError) as excinfo:
        await template_ops.put_state_template("summary", _DOCUMENT, jq="def broken: nothere;")
    assert excinfo.value.status == 409
    assert installed.store.items == before
    assert installed.published() == []


async def test_an_existing_template_without_replace_is_a_conflict_that_writes_nothing(installed: LibraryPlace) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)
    installed.bus.publish_calls.clear()
    with pytest.raises(ConflictError):
        await template_ops.put_state_template("summary", {"schema": _SCHEMA}, jq="def other: 1;")
    assert installed.store.items[_SIZE_FILE] == copy_of(_SIZE_DEF)
    assert installed.published() == []


async def test_a_replace_without_jq_removes_the_templates_file(installed: LibraryPlace) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)
    installed.bus.publish_calls.clear()

    await template_ops.put_state_template("summary", {"schema": _SCHEMA}, replace=True)

    assert _SIZE_FILE not in installed.store.items
    assert installed.published() == [_EVICT_LIBRARY]
    assert "ledger_size" not in await installed.held_defs()


async def test_a_put_stores_the_jq_file_as_typed_beside_its_copy(installed: LibraryPlace) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)
    assert installed.states_store.templates["summary"]["jq_source"] == _SIZE_DEF
    assert installed.store.items[_SIZE_FILE] == copy_of(_SIZE_DEF)

    await template_ops.put_state_template("summary", {"schema": _SCHEMA}, replace=True)
    assert installed.states_store.templates["summary"]["jq_source"] is None


async def test_a_put_with_no_jq_file_composes_in_the_installer_s_view(
    installed: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    every_role_reads_every_feature(monkeypatch)
    installed.store_file("hers.jq", "def hers: 1;", owner="alice")
    installed.store_file("his.jq", "def his: 2;", owner="bob")

    def calling(name: str) -> dict[str, Any]:
        return {"schema": _SCHEMA, "template_jq": {"uses": {"purpose": "input", "jq": {"content": name}}}}

    with bound_caller_identity("alice"):
        await template_ops.put_state_template("plain", calling("hers"))
        with pytest.raises(ValidationRejectedError, match="his/0 is not defined"):
            await template_ops.put_state_template("other", calling("his"))
    assert set(installed.states_store.templates) == {"plain"}


async def test_a_replace_with_the_same_jq_writes_and_evicts_no_file(installed: LibraryPlace) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)
    installed.bus.publish_calls.clear()

    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF, replace=True)

    assert installed.published() == []


# --------------------------------------------------------------------------- #
# GET /api/state-templates/{name}                                              #
# --------------------------------------------------------------------------- #
async def test_a_get_answers_the_document_and_its_jq_file_as_the_put_takes_them(installed: LibraryPlace) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)

    got = await template_ops.get_state_template("summary")

    assert set(got) == {"document", "jq"}
    assert got["document"]["name"] == "summary"
    assert got["document"]["template_jq"]["any_due"]["jq"] == {"content": "ledger_size > 0"}
    assert got["jq"] == _SIZE_DEF


async def test_a_get_of_a_template_without_a_jq_file_answers_a_null_jq(installed: LibraryPlace) -> None:
    await template_ops.put_state_template("plain", {"schema": _SCHEMA})

    got = await template_ops.get_state_template("plain")

    assert got["document"]["name"] == "plain"
    assert got["jq"] is None


# --------------------------------------------------------------------------- #
# DELETE /api/state-templates/{name}                                           #
# --------------------------------------------------------------------------- #
async def test_a_delete_removes_the_document_and_its_file(installed: LibraryPlace) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)
    installed.bus.publish_calls.clear()

    assert await template_ops.delete_state_template("summary") == {"deleted": True, "name": "summary"}

    with pytest.raises(RecordOutOfReachError):
        await installed.states.get_template("summary")
    assert _SIZE_FILE not in installed.store.items
    assert installed.published() == [_EVICT_LIBRARY]


async def test_a_delete_of_a_def_another_library_file_calls_refuses_that_file_s_uses_alone(
    installed: LibraryPlace,
) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)
    await put_jq_library_files({"base.jq": "def base: 5;", "uses.jq": "def busy: ledger_size > 2;"})

    await template_ops.delete_state_template("summary")

    assert _SIZE_FILE not in installed.store.items
    with pytest.raises(JqProgramError, match=r"ledger_size/0 is not defined at jq library file .*uses\.jq"):
        await installed.run("busy")
    assert await installed.run("base") == 5


async def test_a_delete_whose_file_is_held_is_refused_and_keeps_the_document(installed: LibraryPlace) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)
    installed.holders[_SIZE_FILE] = [_holder("reader")]
    installed.bus.publish_calls.clear()

    with pytest.raises(ConflictError) as excinfo:
        await template_ops.delete_state_template("summary")

    assert excinfo.value.status == 409
    assert f"file {_SIZE_FILE} cannot be deleted" in str(excinfo.value)
    assert await installed.states.get_template("summary") is not None
    assert installed.store.items[_SIZE_FILE] == copy_of(_SIZE_DEF)
    assert installed.published() == []


async def test_a_delete_removes_the_file_under_the_lock_before_the_document(
    installed: LibraryPlace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await template_ops.put_state_template("summary", _DOCUMENT, jq=_SIZE_DEF)
    seen: list[tuple[bool, bool]] = []
    delete = installed.store.delete

    async def observed_delete(path: str) -> None:
        if path == _SIZE_FILE:
            seen.append(
                (
                    installed.states_store._attachments_mutex.locked(),
                    await installed.states_store.get_template("summary") is not None,
                )
            )
        await delete(path)

    monkeypatch.setattr(installed.store, "delete", observed_delete)

    await template_ops.delete_state_template("summary")

    assert seen == [(True, True)]
    with pytest.raises(RecordOutOfReachError):
        await installed.states.get_template("summary")
