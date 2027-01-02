"""The per-kind restore checks of the versioned-document restore, proven with a neutral kind.

A kind registers a checker opener; the restore opens the checker of each kind it writes around
the import and runs it over each document's ACTIVE version body before writing the document: a
refusal skips the document and its version rows and is reported, any other error fails the
section. A kind whose documents are configurations registers a reader of the stored files a
document names; the restore holds every such file in one hold through its commit and refuses a
document naming one that is no stored file or not shared with everyone. The registries are
process registries keyed by kind; the tests register into them through ``monkeypatch`` so
nothing leaks between tests.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib import import_module
from typing import Any, Literal

import pytest
from pydantic import BaseModel
from tai42_contract.states.errors import StateNotFoundError, StatesError, StatesNotConfiguredError
from tai42_contract.tools import TemplateRef
from tai42_contract.versioning.models import DocumentRecord

from tai42_skeleton.versioning import restore_checks
from tai42_skeleton.versioning.backup import import_versioned_documents
from tai42_skeleton.versioning.restore_checks import (
    AfterRestoreOutcome,
    BodyReader,
    RestoreChecker,
    RestoredLive,
    after_restore,
    body_reader,
    is_history_only,
    register_after_restore,
    register_body_reader,
    register_configuration_reader,
    register_history_only,
    register_restore_check,
    restore_check_opener,
)

from .._fakes.ownership_check import set_ownership_gate
from .._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership

_KIND = "probe-doc"
_T0 = "2024-01-01T00:00:00+00:00"


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Register a probe check for ``probe-doc``: it records each row name and body; a body naming ``refuse`` fails."""
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _check(record: DocumentRecord, body: dict[str, Any]) -> None:
        calls.append((record.name, body))
        refusal = body.get("refuse")
        if refusal == "value":
            raise ValueError("the body is refused")
        if refusal == "state":
            raise StateNotFoundError("state 'ghost' is not declared")
        if refusal == "fault":
            raise StatesError("store down")
        if refusal == "unbound":
            raise StatesNotConfiguredError("store unbound")
        if refusal == "transport":
            raise ConnectionError("database down")

    @asynccontextmanager
    async def _open() -> AsyncIterator[RestoreChecker]:
        yield _check

    monkeypatch.setitem(restore_checks._openers, _KIND, _open)
    return calls


def _document(doc_id: int, name: str, *, active: int = 1, is_active: bool = True, kind: str = _KIND) -> dict:
    return {
        "id": doc_id,
        "kind": kind,
        "name": name,
        "active_version": active,
        "is_active": is_active,
        "created_at": _T0,
        "ownership": None,
    }


def _version(version_id: int, doc_id: int, version: int, body: dict) -> dict:
    return {
        "id": version_id,
        "document_id": doc_id,
        "version": version,
        "body": body,
        "tags": [],
        "created_at": _T0,
    }


@asynccontextmanager
async def _open_noop() -> AsyncIterator[RestoreChecker]:
    async def _check(record: DocumentRecord, body: dict[str, Any]) -> None:
        return None

    yield _check


def test_a_registered_opener_is_served_by_its_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore_checks, "_openers", {})
    register_restore_check(_KIND, _open_noop)
    assert restore_check_opener(_KIND) is _open_noop
    assert restore_check_opener("other-kind") is None


def test_a_second_opener_for_one_kind_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore_checks, "_openers", {})
    register_restore_check(_KIND, _open_noop)
    with pytest.raises(ValueError, match="already registered"):
        register_restore_check(_KIND, _open_noop)


@pytest.mark.parametrize("fails", [False, True])
async def test_the_checker_stays_open_until_the_import_ends_and_sees_how_it_ended(
    pg, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    events: list[str] = []

    async def _check(record: DocumentRecord, body: dict[str, Any]) -> None:
        events.append(f"check {record.name}")
        if body.get("down"):
            raise ConnectionError("database down")

    @asynccontextmanager
    async def _open() -> AsyncIterator[RestoreChecker]:
        events.append("open")
        try:
            yield _check
        except BaseException as exc:
            events.append(f"close on {type(exc).__name__}")
            raise
        events.append("close")

    monkeypatch.setitem(restore_checks._openers, _KIND, _open)
    payload = {"documents": [_document(1, "doc-a")], "versions": [_version(1, 1, 1, {"down": fails})]}
    if fails:
        with pytest.raises(ConnectionError):
            await import_versioned_documents(payload)
        assert events == ["open", "check doc-a", "close on ConnectionError"]
    else:
        await import_versioned_documents(payload)
        assert events == ["open", "check doc-a", "close"]


async def test_the_check_runs_over_the_active_version_body_with_the_document_name(pg, seen) -> None:
    payload = {
        "documents": [_document(1, "doc-a", active=2)],
        "versions": [_version(1, 1, 1, {"n": 1}), _version(2, 1, 2, {"n": 2})],
    }
    report = await import_versioned_documents(payload)
    assert report.errors == []
    assert report.created == 1
    assert seen == [("doc-a", {"n": 2})]
    assert len(pg.versions) == 2


@pytest.mark.parametrize(
    ("refusal", "message"),
    [("value", "the body is refused"), ("state", "state 'ghost' is not declared")],
)
async def test_a_refused_document_is_skipped_with_its_versions_and_reported(pg, seen, refusal, message) -> None:
    payload = {
        "documents": [_document(1, "doc-a"), _document(2, "doc-b")],
        "versions": [_version(1, 1, 1, {"refuse": refusal}), _version(2, 2, 1, {"n": 1})],
    }
    report = await import_versioned_documents(payload)
    assert report.errors == [f"probe-doc 'doc-a': {message}"]
    assert report.skipped == 1
    assert report.created == 1
    assert [d["name"] for d in pg.documents] == ["doc-b"]
    assert [v["body"] for v in pg.versions] == [{"n": 1}]


async def test_a_row_that_is_no_document_record_is_refused_unchecked(pg, seen) -> None:
    payload = {
        "documents": [_document(1, "doc-a") | {"ownership": "not-an-object"}, _document(2, "doc-b")],
        "versions": [_version(1, 1, 1, {"n": 1}), _version(2, 2, 1, {"n": 1})],
    }
    report = await import_versioned_documents(payload)
    assert report.errors == ["probe-doc 'doc-a': ownership: Input should be a valid dictionary"]
    assert (report.created, report.skipped) == (1, 1)
    assert seen == [("doc-b", {"n": 1})]
    assert [v["body"] for v in pg.versions] == [{"n": 1}]


@pytest.mark.parametrize("refusal", ["fault", "unbound", "transport"])
async def test_any_other_error_fails_the_section(pg, seen, refusal) -> None:
    payload = {"documents": [_document(1, "doc-a")], "versions": [_version(1, 1, 1, {"refuse": refusal})]}
    with pytest.raises((StatesError, ConnectionError)):
        await import_versioned_documents(payload)


async def test_a_kind_with_no_check_restores_unchecked(pg, seen) -> None:
    payload = {
        "documents": [_document(1, "other", kind="other-kind")],
        "versions": [_version(1, 1, 1, {"refuse": "value"})],
    }
    report = await import_versioned_documents(payload)
    assert report.errors == []
    assert report.created == 1
    assert seen == []


async def test_a_soft_deleted_document_restores_as_history_unchecked(pg, seen) -> None:
    # A soft-deleted document is never live, so its body is restored as history with no save rule.
    payload = {
        "documents": [_document(1, "doc-a", is_active=False)],
        "versions": [_version(1, 1, 1, {"refuse": "value"})],
    }
    report = await import_versioned_documents(payload)
    assert report.errors == []
    assert report.created == 1
    assert seen == []


async def test_an_active_document_whose_active_version_is_absent_is_refused(pg, seen) -> None:
    payload = {"documents": [_document(1, "doc-a", active=3)], "versions": [_version(1, 1, 1, {"n": 1})]}
    report = await import_versioned_documents(payload)
    assert report.errors == ["probe-doc 'doc-a': its active version 3 is not in the backup"]
    assert report.skipped == 1
    assert pg.documents == []
    assert pg.versions == []
    assert seen == []


async def test_a_document_of_a_kind_with_no_check_whose_active_version_is_absent_is_refused(pg) -> None:
    payload = {
        "documents": [_document(1, "a", active=2, kind="other-kind")],
        "versions": [_version(1, 1, 1, {"n": 1})],
    }
    report = await import_versioned_documents(payload)
    assert report.errors == ["other-kind 'a': its active version 2 is not in the backup"]
    assert pg.documents == []


def test_a_kind_registers_as_history_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore_checks, "_history_only", set())
    assert not is_history_only(_KIND)
    register_history_only(_KIND)
    assert is_history_only(_KIND)
    with pytest.raises(ValueError, match="already registered"):
        register_history_only(_KIND)


def test_a_second_after_restore_step_for_one_kind_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run(_restored: RestoredLive) -> AfterRestoreOutcome:
        return AfterRestoreOutcome()

    monkeypatch.setattr(restore_checks, "_after_restore", {})
    register_after_restore(_KIND, _run)
    assert after_restore(_KIND) is _run
    with pytest.raises(ValueError, match="already registered"):
        register_after_restore(_KIND, _run)


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch, pg) -> list[int]:
    """Register an after-restore step for ``probe-doc`` that records how many documents stood as it ran."""
    ran: list[int] = []

    async def _run(_restored: RestoredLive) -> AfterRestoreOutcome:
        ran.append(len(pg.documents))
        return AfterRestoreOutcome()

    monkeypatch.setitem(restore_checks._after_restore, _KIND, _run)
    return ran


async def test_a_kind_s_after_restore_step_runs_once_when_a_live_document_s_text_was_written(pg, steps) -> None:
    payload = {
        "documents": [_document(1, "a"), _document(2, "b")],
        "versions": [_version(1, 1, 1, {"n": 1}), _version(2, 2, 1, {"n": 1})],
    }
    await import_versioned_documents(payload)
    assert steps == [2]

    await import_versioned_documents(payload, "overwrite")
    await import_versioned_documents(payload, "skip")
    assert steps == [2]

    payload["versions"][0]["body"] = {"n": 2}
    await import_versioned_documents(payload, "overwrite")
    assert steps == [2, 2]


async def test_no_after_restore_step_runs_for_a_refused_or_a_deleted_document(pg, seen, steps) -> None:
    payload = {
        "documents": [_document(1, "a"), _document(2, "b", is_active=False)],
        "versions": [_version(1, 1, 1, {"refuse": "value"}), _version(2, 2, 1, {"n": 1})],
    }
    await import_versioned_documents(payload)
    assert steps == []


async def test_an_after_restore_step_that_raises_is_one_error_line_and_the_next_kind_s_step_still_runs(
    pg, steps, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _raise(_restored: RestoredLive) -> AfterRestoreOutcome:
        raise ConnectionError("the version could not be moved")

    earlier = "a-probe"
    assert earlier < _KIND
    monkeypatch.setitem(restore_checks._after_restore, earlier, _raise)
    payload = {
        "documents": [_document(1, "a"), _document(2, "b") | {"kind": earlier}],
        "versions": [_version(1, 1, 1, {"n": 1}), _version(2, 2, 1, {"n": 1})],
    }

    report = await import_versioned_documents(payload)

    assert report.errors == ["a-probe: its after-restore step failed: the version could not be moved"]
    assert steps == [2]
    assert report.created == 2


async def test_an_existing_document_under_skip_is_left_unchecked(pg, seen) -> None:
    pg.documents.append(_document(1, "doc-a") | {"created_at": datetime(2024, 1, 1, tzinfo=UTC)})
    payload = {"documents": [_document(1, "doc-a")], "versions": [_version(1, 1, 1, {"refuse": "value"})]}
    report = await import_versioned_documents(payload, "skip")
    assert report.details["skipped_existing"] == 1
    assert report.errors == []
    assert seen == []


async def test_an_existing_document_under_overwrite_is_checked(pg, seen) -> None:
    pg.documents.append(_document(1, "doc-a") | {"created_at": datetime(2024, 1, 1, tzinfo=UTC)})
    payload = {"documents": [_document(1, "doc-a")], "versions": [_version(1, 1, 1, {"refuse": "value"})]}
    report = await import_versioned_documents(payload, "overwrite")
    assert report.errors == ["probe-doc 'doc-a': the body is refused"]
    assert report.updated == 0
    assert report.skipped == 1


async def test_a_preset_row_the_body_model_refuses_is_refused_naming_the_rule(pg) -> None:
    import_module("tai42_skeleton.presets.definition")  # registers the preset kind's check and body reader

    body = {"base_tool": "b", "description": "d", "extensions": [["chain"], []]}
    document = _document(1, "p", kind="preset") | {"ownership": DEPLOYMENT_PRESET_FIELDS}
    payload = {"documents": [document], "versions": [_version(1, 1, 1, body)]}

    report = await import_versioned_documents(payload)

    assert report.errors == [
        "preset 'p': its active version 1 does not read: extensions.1: Value error, "
        "an extension combo must not be empty; a combo names at least one extension"
    ]
    assert pg.documents == []


async def test_a_preset_row_with_a_blank_description_is_refused_by_the_body_rule(pg) -> None:
    import_module("tai42_skeleton.presets.definition")  # registers the preset kind's check and body reader

    document = _document(1, "p", kind="preset") | {"ownership": DEPLOYMENT_PRESET_FIELDS}
    payload = {"documents": [document], "versions": [_version(1, 1, 1, {"base_tool": "b", "description": ""})]}

    report = await import_versioned_documents(payload)

    assert report.errors == ["preset 'p': a preset description must not be empty"]
    assert pg.documents == []


async def test_a_preset_row_whose_ownership_record_the_model_refuses_is_refused_naming_the_rule(pg) -> None:
    import_module("tai42_skeleton.presets.definition")  # registers the preset kind's check and body reader

    ownership = DEPLOYMENT_PRESET_FIELDS | {"visibility": "sneaky-value"}
    document = _document(1, "p", kind="preset") | {"ownership": ownership}
    payload = {"documents": [document], "versions": [_version(1, 1, 1, {"base_tool": "b", "description": "d"})]}

    report = await import_versioned_documents(payload)

    assert report.errors == ["preset 'p': visibility: Input should be 'private' or 'shared'"]
    assert pg.documents == []


async def test_a_role_row_whose_condition_is_no_templated_text_is_refused_naming_the_rule(pg) -> None:
    import_module(
        "tai42_skeleton.access_control.role_apply"
    )  # registers the role kind's reader and its bind after a restore

    payload = {
        "documents": [_document(1, "r", kind="role")],
        "versions": [_version(1, 1, 1, {"condition": {"content": 1}})],
    }

    report = await import_versioned_documents(payload)

    assert report.errors == ["role 'r': content: Input should be a valid string"]
    assert pg.documents == []


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_a_preset_s_older_version_that_does_not_read_is_left_out(pg, mode: Literal["skip", "overwrite"]) -> None:
    import_module("tai42_skeleton.presets.definition")  # registers the preset kind's check and body reader

    document = _document(1, "p", active=2, kind="preset") | {"ownership": DEPLOYMENT_PRESET_FIELDS}
    good = {"base_tool": "b", "description": "d"}
    payload = {
        "documents": [document],
        "versions": [_version(1, 1, 1, good | {"extensions": [[]]}), _version(2, 1, 2, good)],
    }

    report = await import_versioned_documents(payload, mode)

    assert report.errors == [
        "preset 'p': version 1 is left out: extensions.0: Value error, an extension combo must not be empty; "
        "a combo names at least one extension"
    ]
    assert (report.created, report.skipped) == (1, 1)
    assert [(version["version"], version["body"]) for version in pg.versions] == [(2, good)]


def test_presets_register_their_restore_checker_opener() -> None:
    import_module("tai42_skeleton.presets.definition")  # registers the preset kind's check and body reader

    assert restore_check_opener("preset") is not None


# -- a kind that reads its stored bodies ------------------------------------------------------


class _Probe(BaseModel):
    n: int


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch, seen: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    """``probe-doc`` with a body reader beside its probe check, whose calls these are."""
    monkeypatch.setitem(restore_checks._body_readers, _KIND, BodyReader(_Probe, _Probe.model_validate))
    return seen


def test_a_second_body_reader_for_one_kind_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore_checks, "_body_readers", {})
    reader = BodyReader(_Probe, _Probe.model_validate)
    register_body_reader(_KIND, reader)
    with pytest.raises(ValueError, match="already registered"):
        register_body_reader(_KIND, reader)
    assert body_reader(_KIND) is reader
    assert body_reader("other-kind") is None


async def test_an_active_version_that_does_not_read_refuses_the_document_unchecked(pg, read) -> None:
    payload = {
        "documents": [_document(1, "doc-a", active=2)],
        "versions": [_version(1, 1, 1, {"n": "x"}), _version(2, 1, 2, {}), _version(3, 1, 3, {"n": 3})],
    }

    report = await import_versioned_documents(payload)

    assert report.errors == ["probe-doc 'doc-a': its active version 2 does not read: n: Field required"]
    assert (report.created, report.skipped) == (0, 1)
    assert (pg.documents, pg.versions, read) == ([], [], [])


async def test_a_deleted_document_s_versions_are_read_too(pg, read) -> None:
    payload = {
        "documents": [
            _document(1, "doc-a", active=2, is_active=False),
            _document(2, "doc-b", is_active=False),
        ],
        "versions": [_version(1, 1, 1, {}), _version(2, 1, 2, {"n": 2}), _version(3, 2, 1, {})],
    }

    report = await import_versioned_documents(payload)

    assert report.errors == [
        "probe-doc 'doc-a': version 1 is left out: n: Field required",
        "probe-doc 'doc-b': its active version 1 does not read: n: Field required",
    ]
    assert (report.created, report.skipped) == (1, 2)
    assert [(version["version"], version["body"]) for version in pg.versions] == [(2, {"n": 2})]


async def test_a_document_its_check_refuses_reports_no_version_left_out(pg, read) -> None:
    payload = {
        "documents": [_document(1, "doc-a", active=2)],
        "versions": [_version(1, 1, 1, {}), _version(2, 1, 2, {"n": 2, "refuse": "value"})],
    }

    report = await import_versioned_documents(payload)

    assert report.errors == ["probe-doc 'doc-a': the body is refused"]
    assert (report.created, report.skipped) == (0, 1)


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_a_kind_with_no_body_reader_restores_every_version(pg, mode: Literal["skip", "overwrite"]) -> None:
    bodies = [{}, {"n": "x"}]
    payload = {
        "documents": [_document(1, "a", active=2, kind="other-kind")],
        "versions": [_version(number, 1, number, body) for number, body in enumerate(bodies, start=1)],
    }

    report = await import_versioned_documents(payload, mode)

    assert (report.created, report.skipped, report.errors) == (1, 0, [])
    assert [version["body"] for version in pg.versions] == bodies


# -- a kind whose documents are configurations -------------------------------------------------

_CONFIGURED = "probe-config"


@pytest.fixture
def named_files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    """Register a reader for ``probe-config``: a body's ``files`` are the stored files it names; access control on."""

    def _reader(record: DocumentRecord, body: dict[str, Any]) -> tuple[str, list[TemplateRef]]:
        if body.get("refuse") == "value":
            raise ValueError("the body names no readable file")
        if body.get("refuse") == "transport":
            raise ConnectionError("database down")
        return f"probe {record.name}", [TemplateRef(id=resource_id, site="files") for resource_id in body["files"]]

    monkeypatch.setitem(restore_checks._readers, _CONFIGURED, _reader)
    set_ownership_gate(monkeypatch, enable=True)
    files = install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())
    files.own("f/everyone", "maker", visibility="shared", shared_with="*")
    files.own("f/private", "maker")
    return files


def test_a_second_configuration_reader_for_one_kind_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore_checks, "_readers", {})

    def _reader(record: DocumentRecord, body: dict[str, Any]) -> tuple[str, list[TemplateRef]]:
        return record.name, []

    register_configuration_reader(_KIND, _reader)
    with pytest.raises(ValueError, match="already registered"):
        register_configuration_reader(_KIND, _reader)


async def test_the_files_every_configuration_names_are_held_once_and_each_document_answered(
    monkeypatch: pytest.MonkeyPatch, pg, named_files: MemoryStoredFileOwnership
) -> None:
    holds: list[list[str]] = []
    held = named_files.held

    def recording(resource_ids: Any) -> Any:
        holds.append(sorted(resource_ids))
        return held(resource_ids)

    monkeypatch.setattr(named_files, "held", recording)
    payload = {
        "documents": [
            _document(1, "a", kind=_CONFIGURED),
            _document(2, "b", kind=_CONFIGURED),
            _document(3, "c", kind=_CONFIGURED),
        ],
        "versions": [
            _version(1, 1, 1, {"files": ["f/everyone"]}),
            _version(2, 2, 1, {"files": ["f/private"]}),
            _version(3, 3, 1, {"files": ["f/absent"]}),
        ],
    }

    report = await import_versioned_documents(payload)

    assert holds == [["f/absent", "f/everyone", "f/private"]]
    assert report.errors == [
        "probe-config 'b': probe b names file f/private, which is not shared with everyone",
        "probe-config 'c': stored id 'f/absent' at files is not a stored template",
    ]
    assert [d["name"] for d in pg.documents] == ["a"]
    assert [v["body"] for v in pg.versions] == [{"files": ["f/everyone"]}]


async def test_a_document_refused_by_its_check_is_read_for_no_file(
    monkeypatch: pytest.MonkeyPatch, pg, seen, named_files: MemoryStoredFileOwnership
) -> None:
    monkeypatch.setitem(restore_checks._readers, _KIND, restore_checks._readers[_CONFIGURED])
    payload = {"documents": [_document(1, "doc-a")], "versions": [_version(1, 1, 1, {"refuse": "value"})]}

    report = await import_versioned_documents(payload)

    assert report.errors == ["probe-doc 'doc-a': the body is refused"]
    assert pg.documents == []


async def test_a_reader_s_value_error_is_the_document_s_refusal(pg, named_files: MemoryStoredFileOwnership) -> None:
    payload = {
        "documents": [_document(1, "a", kind=_CONFIGURED), _document(2, "b", kind=_CONFIGURED)],
        "versions": [_version(1, 1, 1, {"refuse": "value"}), _version(2, 2, 1, {"files": ["f/everyone"]})],
    }

    report = await import_versioned_documents(payload)

    assert report.errors == ["probe-config 'a': the body names no readable file"]
    assert [d["name"] for d in pg.documents] == ["b"]


async def test_a_reader_s_other_error_fails_the_section(pg, named_files: MemoryStoredFileOwnership) -> None:
    payload = {
        "documents": [_document(1, "a", kind=_CONFIGURED)],
        "versions": [_version(1, 1, 1, {"refuse": "transport"})],
    }

    with pytest.raises(ConnectionError, match="database down"):
        await import_versioned_documents(payload)

    assert pg.documents == []


async def test_a_hold_that_fails_fails_the_section_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, pg, named_files: MemoryStoredFileOwnership
) -> None:
    def failing(_resource_ids: Any) -> Any:
        raise ConnectionError("the records store is down")

    monkeypatch.setattr(named_files, "held", failing)
    payload = {
        "documents": [_document(1, "a", kind=_CONFIGURED)],
        "versions": [_version(1, 1, 1, {"files": ["f/everyone"]})],
    }

    with pytest.raises(ConnectionError, match="records store is down"):
        await import_versioned_documents(payload)

    assert pg.documents == []


async def test_a_configuration_with_access_control_off_is_restored_whatever_its_files_share(
    monkeypatch: pytest.MonkeyPatch, pg, named_files: MemoryStoredFileOwnership
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    payload = {
        "documents": [_document(1, "a", kind=_CONFIGURED)],
        "versions": [_version(1, 1, 1, {"files": ["f/private"]})],
    }

    report = await import_versioned_documents(payload)

    assert report.errors == []
    assert [d["name"] for d in pg.documents] == ["a"]


def test_roles_register_their_configuration_reader() -> None:
    import_module(
        "tai42_skeleton.access_control.role_apply"
    )  # registers the role kind's reader and its bind after a restore

    assert restore_checks.configuration_reader("role") is not None
