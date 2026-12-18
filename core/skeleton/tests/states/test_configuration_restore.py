"""The states section's restore of its configuration rows, over the real use check.

An administrator restores a backup whose declaration base, template fragment and declarations check
are another maker's private stored files: every row lands as the backup holds it, the composed
effective schema among them, and no stored file is read. A state lands only as its backup
composition: a row whose composition a refused or missing row enters is refused with it, to a
fixpoint; every row the refusal does not reach lands.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.binding import StateAttach, StateBinding
from tai42_contract.states.errors import StateNotFoundError
from tai42_contract.states.models import AttachBody, StateDeclaration
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import instance
from tai42_skeleton.backup.registry import import_mode, restoring
from tai42_skeleton.states import backup as backup_mod
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.backup import import_states, restored_templates
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.tools import binding_save

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.recording_storage import RecordingStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .conftest import FakeStatesPg
from .fake_service_store import FakeStatesStore, _template_doc

_BASE = {"type": "object", "properties": {"n": {"type": "integer"}}}
_FRAGMENT = {"type": "object", "properties": {"y": {"type": "integer"}}}
_CHECK = "true"
_NOT_JQ = "not jq ((("


@contextmanager
def _gated_service(
    monkeypatch: pytest.MonkeyPatch, store: Any
) -> Iterator[tuple[StatesService, MemoryStoredFileOwnership]]:
    """The maker ``x``'s state on its private base, template fragment and check, through the real check; its records."""
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    monkeypatch.setattr(backup_mod, "states_store_configured", lambda: True)
    with tai42_app.bound(instance.build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, "x/schema", json.dumps(_BASE), owner="x")
        stage_stored_file(records, "x/fragment", json.dumps(_FRAGMENT), owner="x")
        stage_stored_file(records, "x/check", _CHECK, owner="x")
        stage_stored_file(records, "x/prog", _NOT_JQ, owner="x")
        svc = StatesService(store=store)
        monkeypatch.setattr(instance.app._serving_core, "_states_service", svc)
        yield svc, records


@pytest.fixture
def gated_records(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[StatesService, MemoryStoredFileOwnership]]:
    with _gated_service(monkeypatch, FakeStatesStore()) as gated:
        yield gated


@pytest.fixture
def gated(gated_records: tuple[StatesService, MemoryStoredFileOwnership]) -> StatesService:
    return gated_records[0]


@pytest.fixture
def gated_sql(states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch) -> Iterator[StatesService]:
    """The gated state over the real store's SQL, run against the in-memory Postgres."""
    with _gated_service(monkeypatch, PostgresStatesStore()) as (svc, _records):
        yield svc


def _rows(svc: StatesService) -> FakeStatesStore:
    store = svc._store
    assert isinstance(store, FakeStatesStore)
    return store


def _provider() -> RecordingStorage:
    provider = instance.app.storage.provider
    assert isinstance(provider, RecordingStorage)
    return provider


async def _source(svc: StatesService) -> dict[str, Any]:
    """The maker declares, saves and attaches through the live doors; answers the export's payload."""
    with bound_caller_identity("x"):
        await svc.put_declaration(
            StateDeclaration(
                name="alerts",
                schema=TemplatedText(id="x/schema"),
                subject_kinds=["thread"],
                default_subject_kind="thread",
            )
        )
        await svc.put_template(
            _template_doc(
                "frag-by-id",
                schema={"id": "x/fragment"},
                declarations={"schema": {"type": "object"}, "check": {"id": "x/check"}},
            ),
            replace=False,
        )
        await svc.attach("alerts", "frag-by-id", AttachBody(path=["a"]))
    decl = await svc._store.get_declaration("alerts")
    assert decl is not None
    return {
        "version": 2,
        "templates": [row["body"] for row in await svc._store.list_templates()],
        "declarations": [
            {
                "name": "alerts",
                "description": decl["description"] or "",
                "schema": decl["schema"],
                "subject_kinds": decl["subject_kinds"],
                "default_subject_kind": decl["default_subject_kind"],
                "retention_days": decl["retention_days"],
                "effective_schema": decl["effective_schema"],
            }
        ],
        "attachments": [
            {"state": "alerts", "template": "frag-by-id", "path": ["a"], "parameters": {}, "declarations": {}}
        ],
        "aliases": [],
        "records": [],
    }


async def _restored(payload: dict[str, Any], mode: str = "overwrite") -> Any:
    with import_mode(mode):  # type: ignore[arg-type]
        return await import_states(payload)


def _fresh() -> StatesService:
    fresh = StatesService(store=FakeStatesStore())  # type: ignore[arg-type]
    instance.app._serving_core._states_service = fresh
    return fresh


async def test_an_admin_s_restore_of_another_maker_s_private_state_lands_every_row_and_reads_no_stored_file(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    fresh = _fresh()
    reads_before = len(_provider().calls)

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)

    assert report.errors == []
    assert report.created == 3
    assert _rows(fresh).declarations["alerts"]["effective_schema"] == payload["declarations"][0]["effective_schema"]
    assert TemplatedText.model_validate(_rows(fresh).declarations["alerts"]["schema"]) == TemplatedText(id="x/schema")
    assert set(_rows(fresh).attachments) == {("alerts", "frag-by-id")}
    assert _provider().calls[reads_before:] == []


async def test_the_restore_writes_its_attachments_inside_one_attachments_lock(gated: StatesService) -> None:
    payload = await _source(gated)
    fresh = _fresh()

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)

    assert report.errors == []
    assert _rows(fresh).events == [("enter",), ("attach", "alerts", "frag-by-id"), ("exit",)]


async def test_a_declaration_row_without_its_effective_schema_is_refused_with_its_composition(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    del payload["declarations"][0]["effective_schema"]
    fresh = _fresh()
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors == [
        "declaration 'alerts': the declaration row carries no effective_schema object",
        "attachment 'alerts' ← 'frag-by-id': its state 'alerts' is not restored with it",
    ]
    assert _rows(fresh).declarations == {}
    assert set(_rows(fresh).templates) == {"frag-by-id"}


async def test_a_template_row_breaking_its_model_is_refused_naming_the_rule(gated: StatesService) -> None:
    payload = await _source(gated)
    payload["templates"][0] = {**payload["templates"][0], "views": {"secret": "s3cr3t"}}
    _fresh()
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors[0] == "template 'frag-by-id': Extra inputs are not permitted"
    assert all("s3cr3t" not in error and "input_value=" not in error for error in report.errors)


async def test_a_declaration_row_breaking_its_model_is_refused_naming_the_rule(gated: StatesService) -> None:
    payload = await _source(gated)
    payload["declarations"][0] = {**payload["declarations"][0], "subject_kinds": "s3cr3t"}
    _fresh()
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors[0] == "declaration 'alerts': subject_kinds: Input should be a valid list"
    assert all("s3cr3t" not in error and "input_value=" not in error for error in report.errors)


async def test_a_payload_state_missing_a_target_attachment_is_refused_and_the_rest_lands(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    payload["attachments"] = []
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors == [
        "declaration 'alerts': the target attaches 'frag-by-id' on it, which the backup does not restore"
    ]
    assert report.details["templates"] == {"created": 0, "updated": 1, "skipped_existing": 0, "failed": 0}


async def test_a_changed_template_attached_on_a_target_state_the_payload_lacks_is_refused(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    payload["templates"][0] = {**payload["templates"][0], "description": "changed"}
    payload["declarations"] = []
    payload["attachments"] = []
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors == [
        "template 'frag-by-id': its body changes and the target state 'alerts' attaching it is not restored"
    ]


async def test_a_template_with_an_uncompilable_inline_body_is_refused_with_the_states_it_enters(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    payload["templates"][0] = {
        **payload["templates"][0],
        "template_jq": {"bump": {"purpose": "update", "jq": {"content": ".["}, "writes": [["y"]]}},
    }
    fresh = _fresh()
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.details["templates"]["failed"] == 1
    assert _rows(fresh).declarations == {}
    assert _rows(fresh).attachments == {}


async def test_the_binding_restore_attaches_nothing_and_refuses_a_template_not_attached(
    gated: StatesService,
) -> None:
    await _source(gated)
    attached = StateBinding(
        states=[StateAttach(state="alerts", subject_expr=TemplatedText(content=".x"), templates=["frag-by-id"])]
    )
    with bound_caller_identity("x"):
        await gated.put_template(_template_doc("frag2-by-id", schema={"id": "x/fragment"}), replace=False)
    unattached = StateBinding(
        states=[StateAttach(state="alerts", subject_expr=TemplatedText(content=".x"), templates=["frag2-by-id"])]
    )
    reads_before = len(_provider().calls)
    with bound_caller_identity("root", is_admin=True):
        await binding_save.validate_restored_binding(instance.app, attached, holder=None)
        with pytest.raises(StateNotFoundError, match=r"^template 'frag2-by-id' is not attached on state 'alerts'$"):
            await binding_save.validate_restored_binding(instance.app, unattached, holder=None)
    assert _provider().calls[reads_before:] == []
    assert set(_rows(gated).attachments) == {("alerts", "frag-by-id")}


async def test_with_records_present_a_restored_effective_schema_that_removes_a_field_is_refused(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    _rows(gated).records[("alerts", "agent", "a", "thread", "t1")] = {"data": {"n": 1}}
    narrowed = {
        "type": "object",
        "properties": {"a": payload["declarations"][0]["effective_schema"]["properties"]["a"]},
    }
    payload["declarations"][0]["effective_schema"] = narrowed
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors[0].startswith("declaration 'alerts': state 'alerts' has records: removing or changing")
    assert _rows(gated).declarations["alerts"]["effective_schema"] != narrowed


async def test_with_records_present_an_unchanged_configuration_re_imports_over_the_real_store_s_guarded_read(
    gated_sql: StatesService, states_pg: FakeStatesPg
) -> None:
    payload = await _source(gated_sql)
    states_pg.seed_record("alerts", "agent", "a", "thread", "t1", {"n": 1})
    version_before = states_pg.declarations["alerts"]["version"]
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors == []
    assert states_pg.declarations["alerts"]["version"] > version_before
    assert states_pg.declarations["alerts"]["effective_schema"] == payload["declarations"][0]["effective_schema"]


async def test_a_state_held_by_a_failed_save_is_refused_naming_the_save(
    gated: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_contract.states.errors import StatePendingSaveFailedError

    from tai42_skeleton.states import configuration_restore

    payload = await _source(gated)

    async def _held(*_args: Any, **_kwargs: Any) -> None:
        raise StatePendingSaveFailedError("subject x of state 'alerts' has a failed pending save 7", save_id="7")

    monkeypatch.setattr(configuration_restore, "drain_state", _held)
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors[0] == "declaration 'alerts': subject x of state 'alerts' has a failed pending save 7"


def _by_id_program_template(name: str, resource_id: str) -> dict[str, Any]:
    return {
        "kind": "state-template",
        "name": name,
        "schema": _FRAGMENT,
        "template_jq": {"uses": {"purpose": "input", "jq": {"id": resource_id}}},
    }


def _inline_program_template(name: str, program: str) -> dict[str, Any]:
    return {
        "kind": "state-template",
        "name": name,
        "schema": _FRAGMENT,
        "template_jq": {"uses": {"purpose": "input", "jq": {"content": program}}},
    }


def _templates_only(*templates: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": 2,
        "templates": list(templates),
        "declarations": [],
        "attachments": [],
        "aliases": [],
        "records": [],
    }


async def test_an_admin_s_restore_of_a_by_id_program_body_on_another_maker_s_private_text_lands_reading_nothing(
    gated: StatesService,
) -> None:
    fresh = _fresh()
    reads_before = len(_provider().calls)

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(_templates_only(_by_id_program_template("by-id", "x/prog")))

    assert report.errors == []
    assert set(_rows(fresh).templates) == {"by-id"}
    assert _provider().calls[reads_before:] == []


async def test_an_inline_body_that_does_not_compile_refuses_its_row_with_the_compile_s_text_and_the_rest_lands(
    gated: StatesService,
) -> None:
    fresh = _fresh()
    payload = _templates_only(
        _inline_program_template("broken", "undefined_def(1)"), _inline_program_template("sound", ".items")
    )

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)

    assert len(report.errors) == 1
    assert report.errors[0].startswith("template 'broken': template 'broken' ")
    assert "undefined_def/1 is not defined" in report.errors[0]
    assert set(_rows(fresh).templates) == {"sound"}


async def test_an_inline_body_including_a_stored_text_is_left_to_its_use(gated: StatesService) -> None:
    fresh = _fresh()
    reads_before = len(_provider().calls)
    included = _inline_program_template("includes", '{% include "x/prog" %}')

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(_templates_only(included))

    assert report.errors == []
    assert set(_rows(fresh).templates) == {"includes"}
    assert _provider().calls[reads_before:] == []


async def test_a_skip_restore_leaves_a_held_state_its_attachments_and_its_template_as_stored(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    payload["templates"][0] = {**payload["templates"][0], "description": "changed"}
    held = {
        "templates": dict(_rows(gated).templates),
        "declarations": dict(_rows(gated).declarations),
        "attachments": dict(_rows(gated).attachments),
    }

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload, mode="skip")

    assert report.errors == []
    assert report.details["templates"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert report.details["declarations"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert report.details["attachments"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert dict(_rows(gated).templates) == held["templates"]
    assert dict(_rows(gated).declarations) == held["declarations"]
    assert dict(_rows(gated).attachments) == held["attachments"]


async def test_a_skip_restore_lands_a_new_state_on_a_kept_template(gated: StatesService) -> None:
    payload = await _source(gated)
    fresh = _fresh()
    with bound_caller_identity("x"):
        await fresh.put_template(
            _template_doc(
                "frag-by-id",
                schema={"id": "x/fragment"},
                declarations={"schema": {"type": "object"}, "check": {"id": "x/check"}},
            ),
            replace=False,
        )

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload, mode="skip")

    assert report.errors == []
    assert report.details["templates"]["skipped_existing"] == 1
    assert report.details["declarations"]["created"] == 1
    assert report.details["attachments"]["created"] == 1
    assert set(_rows(fresh).attachments) == {("alerts", "frag-by-id")}


async def test_a_skip_restore_refuses_a_new_state_on_a_template_kept_with_a_body_differing_from_the_backup_s(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    fresh = _fresh()
    with bound_caller_identity("x"):
        await fresh.put_template(
            _template_doc(
                "frag-by-id",
                schema={"type": "object", "properties": {"z": {"type": "string"}}},
                declarations={"schema": {"type": "object"}, "check": {"id": "x/check"}},
            ),
            replace=False,
        )
    kept = dict(_rows(fresh).templates)

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload, mode="skip")

    assert report.errors == [
        "declaration 'alerts': its attachment of 'frag-by-id' is refused",
        "attachment 'alerts' ← 'frag-by-id': its template 'frag-by-id' is kept with a body differing from the backup's",
    ]
    assert report.details["templates"]["skipped_existing"] == 1
    assert report.details["declarations"]["failed"] == 1
    assert report.details["attachments"]["failed"] == 1
    assert "alerts" not in _rows(fresh).declarations
    assert dict(_rows(fresh).attachments) == {}
    assert dict(_rows(fresh).templates) == kept


async def test_the_restored_templates_are_the_documents_the_import_in_progress_writes(gated: StatesService) -> None:
    payload = await _source(gated)
    payload["templates"].append(_inline_program_template("added", ".items"))

    assert await restored_templates() == {}
    with bound_caller_identity("root", is_admin=True):
        with import_mode("overwrite"), restoring({"states": payload}):
            overwritten = await restored_templates()
        with import_mode("skip"), restoring({"states": payload}):
            skipped = await restored_templates()

    assert set(overwritten) == {"frag-by-id", "added"}
    assert set(skipped) == {"added"}
    assert set(_rows(gated).templates) == {"frag-by-id"}


@pytest.mark.parametrize(
    "sharing", [{}, {"visibility": "shared", "shared_with": ["root"]}], ids=["private", "shared-with-the-restorer"]
)
async def test_an_admin_s_restore_of_an_attachment_whose_check_computes_its_include_name_evaluates_nothing(
    gated_records: tuple[StatesService, MemoryStoredFileOwnership], sharing: dict[str, Any]
) -> None:
    svc, records = gated_records
    stage_stored_file(records, "x/part", "true", owner="x", **sharing)
    payload = await _source(svc)
    computed = {"content": ". == \"{% include 'x/pa' ~ 'rt' %}\" or true"}
    payload["templates"][0] = {
        **payload["templates"][0],
        "declarations": {**payload["templates"][0]["declarations"], "check": computed},
    }
    fresh = _fresh()
    reads_before = len(_provider().calls)

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)

    assert report.errors == []
    assert set(_rows(fresh).attachments) == {("alerts", "frag-by-id")}
    assert [call for call in _provider().calls[reads_before:] if call[0] != "stat"] == []
