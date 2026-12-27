"""The states section's restore of its configuration rows, over the real use check.

An administrator restores a backup whose declaration base, template fragment and declarations check
are another maker's private stored files: every row lands as the backup holds it, the composed
effective schema among them, and no stored file is read. A state lands only as its backup
composition: a row whose composition a refused or missing row enters is refused with it, to a
fixpoint; every row the refusal does not reach lands.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.binding import StateAttach, StateBinding
from tai42_contract.states.errors import SchemaNarrowsError, StateNotFoundError
from tai42_contract.states.models import AttachBody, StateDeclaration
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import instance
from tai42_skeleton.backup.registry import import_mode, restoring
from tai42_skeleton.states import backup as backup_mod
from tai42_skeleton.states import configuration_restore
from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.backup import import_states, restored_templates
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.tools import binding_save

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.memory_storage import InMemoryBytesStorage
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


def _provider() -> InMemoryBytesStorage:
    provider = instance.app.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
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


@pytest.mark.parametrize(
    ("row", "refusal"),
    [
        (
            {"path": ["a", ""]},
            "attach path segment '' must be a non-empty object key (an attach never sits on a list index)",
        ),
        ({"parameters": {"cap": 5}}, "attach supplies unknown parameter 'cap' for template 'frag-by-id'"),
        ({"parameters": {"limit": "x"}}, "attach parameter 'limit' is invalid: 'x' is not of type 'integer'"),
        (
            {"declarations": {"count": None}},
            "attach declarations are invalid under template 'frag-by-id': None is not of type 'integer'",
        ),
        (
            {"declarations": {"count": 6}},
            "attach declarations rejected by template 'frag-by-id': count exceeds the attach limit",
        ),
    ],
    ids=["path", "unknown-parameter", "parameter-value", "declarations-schema", "declarations-check"],
)
async def test_an_attachment_row_breaking_an_attach_rule_is_refused_with_its_state(
    gated: StatesService, row: dict[str, Any], refusal: str
) -> None:
    payload = await _source(gated)
    payload["templates"][0] = {
        **payload["templates"][0],
        "parameters": {"limit": {"schema": {"type": "integer"}, "default": 5}},
        "declarations": {
            "schema": {"type": "object", "properties": {"count": {"type": "integer"}}},
            "check": {"content": 'if .count <= $parameters.limit then true else "count exceeds the attach limit" end'},
        },
    }
    payload["attachments"][0] = {**payload["attachments"][0], **row}
    fresh = _fresh()
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors == [
        "declaration 'alerts': its attachment of 'frag-by-id' is refused",
        f"attachment 'alerts' ← 'frag-by-id': {refusal}",
    ]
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


@dataclass
class _Target:
    """A gated state with its stored records reachable: on the in-memory fake, or on the real store's SQL."""

    svc: StatesService
    seed: Callable[[str, dict[str, Any]], None]
    """Stores a record of ``alerts`` under subject key ``key``, past every door."""
    declarations: Callable[[], dict[str, dict[str, Any]]]
    templates: Callable[[], dict[str, dict[str, Any]]]


@pytest.fixture(params=["fake", "sql"])
def target(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Target]:
    if request.param == "fake":
        with _gated_service(monkeypatch, FakeStatesStore()) as (svc, _records):
            rows = _rows(svc)

            def seed_fake(key: str, data: dict[str, Any]) -> None:
                rows.records[("alerts", "agent", "a", "thread", key)] = data

            yield _Target(svc, seed_fake, lambda: rows.declarations, lambda: rows.templates)
        return
    pg: FakeStatesPg = request.getfixturevalue("states_pg")
    with _gated_service(monkeypatch, PostgresStatesStore()) as (svc, _records):

        def seed_sql(key: str, data: dict[str, Any]) -> None:
            pg.seed_record("alerts", "agent", "a", "thread", key, data)

        yield _Target(svc, seed_sql, lambda: pg.declarations, lambda: pg.templates)


_BEACONS_SCHEMA = {"type": "object", "properties": {"k": {"type": "string"}}}


def _with_beacons(payload: dict[str, Any]) -> dict[str, Any]:
    """``payload`` with a second state that no row of ``alerts`` reaches."""
    payload["declarations"].append(
        {
            "name": "beacons",
            "description": "",
            "schema": _BEACONS_SCHEMA,
            "subject_kinds": ["thread"],
            "default_subject_kind": "thread",
            "retention_days": None,
            "effective_schema": _BEACONS_SCHEMA,
        }
    )
    return payload


def _alerts_effective(payload: dict[str, Any]) -> dict[str, Any]:
    return payload["declarations"][0]["effective_schema"]


async def test_with_records_present_a_restored_schema_adding_an_optional_field_lands(target: _Target) -> None:
    payload = await _source(target.svc)
    target.seed("t1", {"n": 1})
    _alerts_effective(payload)["properties"]["z"] = {"type": "string"}
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors == []
    assert target.declarations()["alerts"]["effective_schema"]["properties"]["z"] == {"type": "string"}


async def test_with_records_present_a_narrowing_restored_schema_is_refused_with_its_reasons_and_the_rest_lands(
    target: _Target,
) -> None:
    payload = _with_beacons(await _source(target.svc))
    target.seed("t1", {"n": 1})
    stored = copy.deepcopy(target.declarations()["alerts"]["effective_schema"])
    del _alerts_effective(payload)["properties"]["n"]
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert report.errors == [
        "declaration 'alerts': state 'alerts' has records and the restore narrows its schema ($.n: the field "
        "is removed) — erase the records first",
        "attachment 'alerts' ← 'frag-by-id': its state 'alerts' is not restored with it",
    ]
    assert target.declarations()["alerts"]["effective_schema"] == stored
    assert target.declarations()["beacons"]["effective_schema"] == _BEACONS_SCHEMA


async def test_with_records_present_a_compatible_restored_schema_a_stored_record_does_not_fit_is_refused(
    target: _Target,
) -> None:
    # The stored schema leaves ``z`` open, so a record may already hold any value there.
    payload = _with_beacons(await _source(target.svc))
    target.seed("t1", {"n": 1, "z": "text"})
    target.seed("t2", {"n": 1, "z": 5})
    stored = copy.deepcopy(target.declarations()["alerts"]["effective_schema"])
    _alerts_effective(payload)["properties"]["z"] = {"type": "string"}
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload)
    assert len(report.errors) == 2
    assert re.fullmatch(
        r"declaration 'alerts': state 'alerts' has a record the schema of the restore refuses \(agent/a thread/t2: "
        r".* at \$\.z: 5 is not of type 'string'\) — erase or correct the record first",
        report.errors[0],
    )
    assert report.errors[1] == "attachment 'alerts' ← 'frag-by-id': its state 'alerts' is not restored with it"
    assert target.declarations()["alerts"]["effective_schema"] == stored
    assert target.declarations()["beacons"]["effective_schema"] == _BEACONS_SCHEMA


async def test_a_skip_restore_keeps_a_held_state_whose_stored_record_the_restored_schema_refuses(
    target: _Target,
) -> None:
    payload = await _source(target.svc)
    target.seed("t1", {"n": 1, "z": 5})
    stored = copy.deepcopy(target.declarations()["alerts"])
    _alerts_effective(payload)["properties"]["z"] = {"type": "string"}
    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload, mode="skip")
    assert report.errors == []
    assert report.details["declarations"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert report.details["attachments"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert target.declarations()["alerts"] == stored


async def test_a_record_landing_after_the_row_checks_that_the_restored_schema_refuses_rolls_the_restore_back(
    target: _Target, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _with_beacons(await _source(target.svc))
    target.seed("t1", {"n": 1})
    stored = copy.deepcopy(target.declarations()["alerts"])
    templates = copy.deepcopy(target.templates())
    _alerts_effective(payload)["properties"]["z"] = {"type": "string"}
    store = target.svc._store
    lock_declarations = store.lock_declarations

    async def lock_after_a_record_lands(names: list[str], *, conn: Any) -> None:
        target.seed("t2", {"n": 1, "z": 5})
        await lock_declarations(names, conn=conn)

    monkeypatch.setattr(store, "lock_declarations", lock_after_a_record_lands)
    with (
        bound_caller_identity("root", is_admin=True),
        pytest.raises(SchemaNarrowsError, match=r"agent/a thread/t2: .* at \$\.z: 5 is not of type 'string'"),
    ):
        await _restored(payload)
    assert target.declarations()["alerts"] == stored
    assert target.templates() == templates
    assert "beacons" not in target.declarations()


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


async def test_a_restore_s_check_of_an_unchanged_state_with_records_opens_no_transaction(
    gated: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = await _source(gated)
    store = _rows(gated)
    store.records[("alerts", "agent", "a", "thread", "t1")] = {"n": 1}
    real_begin = store.begin
    entered: list[str] = []

    @asynccontextmanager
    async def recording_begin() -> AsyncIterator[object]:
        entered.append("begin")
        async with real_begin() as conn:
            yield conn

    monkeypatch.setattr(store, "begin", recording_begin)
    with bound_caller_identity("root", is_admin=True), import_mode("overwrite"), restoring({"states": payload}):
        written = await restored_templates()
    assert set(written) == {"frag-by-id"}
    assert entered == []


async def test_a_state_held_by_a_failed_save_is_refused_naming_the_save(
    gated: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_contract.states.errors import StatePendingSaveFailedError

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


async def test_a_skip_restore_refuses_an_attachment_a_held_state_does_not_hold(gated: StatesService) -> None:
    payload = await _source(gated)
    with bound_caller_identity("x"):
        await gated.detach("alerts", "frag-by-id")
    held = dict(_rows(gated).declarations)

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload, mode="skip")

    assert report.errors == ["attachment 'alerts' ← 'frag-by-id': its state 'alerts' is kept as stored without it"]
    assert report.details["declarations"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert report.details["attachments"] == {"created": 0, "updated": 0, "skipped_existing": 0, "failed": 1}
    assert dict(_rows(gated).attachments) == {}
    assert dict(_rows(gated).declarations) == held


async def test_a_skip_restore_leaves_a_held_attachment_its_template_s_newer_rules_would_refuse(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    newer = {
        **payload["templates"][0],
        "parameters": {"limit": {"schema": {"type": "integer"}}},
    }
    await _rows(gated).upsert_template("frag-by-id", newer, None)
    held = dict(_rows(gated).attachments)

    with bound_caller_identity("root", is_admin=True):
        report = await _restored(payload, mode="skip")

    assert report.errors == []
    assert report.details["attachments"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert dict(_rows(gated).attachments) == held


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


async def test_a_stored_file_the_same_import_writes_counts_as_recorded_for_every_row_naming_it(
    gated: StatesService,
) -> None:
    payload = await _source(gated)
    payload["declarations"][0] = {**payload["declarations"][0], "schema": {"id": "new/schema"}}
    payload["templates"][0] = {
        **payload["templates"][0],
        "declarations": {**payload["templates"][0]["declarations"], "check": {"id": "new/check"}},
    }

    async def _written(*files: str) -> set[str]:
        return set(await configuration_restore.restored_templates(gated, payload, overwrite=True, stored_with_it=files))

    with bound_caller_identity("root", is_admin=True):
        assert await _written("new/schema", "new/check") == {"frag-by-id"}
        assert await _written("new/check") == set()
        assert await _written("new/schema") == set()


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
