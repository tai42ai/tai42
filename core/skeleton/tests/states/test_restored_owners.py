"""The states section's restore writes each row's archived owner, in whose view of the library its programs compose."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states.models import StateTemplateDocument
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership

from tai42_skeleton.app import instance
from tai42_skeleton.app.build import build_app
from tai42_skeleton.backup.registry import import_mode
from tai42_skeleton.states import backup as backup_mod
from tai42_skeleton.states.backup import import_states
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.states.store.store import PostgresStatesStore

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files
from .._fakes.jq_library_rows import install_library_rows
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.states_gate import set_states_service_gate
from .conftest import FakeStatesPg
from .fake_service_store import FakeStatesStore
from .stored_programs import archived_programs

_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_FRAGMENT = {"type": "object", "properties": {"y": {"type": "integer"}}}
_COMPOSED = {"type": "object", "properties": {**_SCHEMA["properties"], "a": _FRAGMENT}}


def _serve(monkeypatch: pytest.MonkeyPatch, store: Any) -> StatesService:
    """A states service over ``store``, access control on, with one jq library file ``mine`` private to ``x``."""
    set_states_service_gate(monkeypatch, configured=True)
    monkeypatch.setattr(backup_mod, "states_store_configured", lambda: True)
    stage_gated_stored_files(monkeypatch)
    provider = instance.app.storage.provider
    assert isinstance(provider, InMemoryBytesStorage)
    provider.put("jq-library/files/mine.jq", b"def mine: 1;")
    install_library_rows(monkeypatch).own("mine.jq", "def mine: 1;", owner="x")
    svc = StatesService(store=store)
    monkeypatch.setattr(instance.app._serving_core, "_states_service", svc)
    return svc


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeStatesStore]:
    with tai42_app.bound(build_app()):
        rows = FakeStatesStore()
        _serve(monkeypatch, rows)
        yield rows


@pytest.fixture
def sql(states_pg: FakeStatesPg, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeStatesPg]:
    with tai42_app.bound(build_app()):
        _serve(monkeypatch, PostgresStatesStore())
        yield states_pg


def _template(name: str, program: str, *, owner: str = "x", **fields: Any) -> dict[str, Any]:
    """A template row of ``owner``'s whose one input program is ``program``."""
    return {
        "kind": "state-template",
        "name": name,
        "id": f"rec-{name}",
        "schema": _FRAGMENT,
        "template_jq": {"uses": {"purpose": "input", "jq": {"content": program}}},
        "jq_source": None,
        "ownership": {"owner": owner},
        **fields,
    }


def _payload(*templates: dict[str, Any], attached: dict[str, Any] | None = None) -> dict[str, Any]:
    """The section's payload of ``templates``, the first attached on ``alerts`` with ``attached``'s values if given."""
    first = templates[0]
    attachment = {
        "state": "alerts",
        "template": first["name"],
        "template_id": first["id"],
        "path": ["a"],
        "parameters": {},
    }
    declaration = {
        "name": "alerts",
        "description": "",
        "schema": _SCHEMA,
        "subject_kinds": ["thread"],
        "default_subject_kind": "thread",
        "retention_days": None,
        "effective_schema": _COMPOSED,
        "ownership": {"owner": "x"},
    }
    return {
        "version": 4,
        "templates": list(templates),
        "template_programs": archived_programs(templates),
        "declarations": [] if attached is None else [declaration],
        "attachments": [] if attached is None else [{**attachment, "declarations": {}, **attached}],
        "aliases": [],
        "records": [],
    }


async def _restored(payload: dict[str, Any], mode: Any = "overwrite") -> Any:
    with bound_caller_identity("root", is_admin=True), import_mode(mode):
        return await import_states(payload)


async def test_a_restore_writes_the_archived_owners_and_the_jq_text_over_those_stored(store: FakeStatesStore) -> None:
    payload = _payload(_template("t", ".n"), attached={})
    assert (await _restored(payload)).errors == []
    moved = {"owner": "y", "visibility": "shared", "shared_with": ["z"]}
    payload["templates"][0] |= {"ownership": moved, "jq_source": "def t_one: 1;"}
    payload["declarations"][0]["ownership"] = moved

    assert (await _restored(payload)).errors == []

    assert store.templates["t"]["ownership"] == StateTemplateOwnership.model_validate(moved)
    assert store.templates["t"]["jq_source"] == "def t_one: 1;"
    assert "ownership" not in store.templates["t"]["body"]
    assert store.declarations["alerts"]["ownership"] == StateOwnership.model_validate(moved)


async def test_a_restored_attachment_is_made_to_the_record_that_stands_which_its_replace_reaches(
    store: FakeStatesStore,
) -> None:
    payload = _payload(_template("t", ".n"), attached={})
    assert (await _restored(payload)).errors == []
    standing = store.templates["t"]["id"]
    payload["templates"][0]["id"] = payload["attachments"][0]["template_id"] = "rec-other"

    assert (await _restored(payload)).errors == []

    assert store.templates["t"]["id"] == store.attachments["alerts", "t"]["template_id"] == standing
    assert "id" not in store.templates["t"]["body"]
    wider = {**_FRAGMENT, "properties": {**_FRAGMENT["properties"], "z": {"type": "string"}}}
    with bound_caller_identity("x"):
        await instance.app.states.put_template(
            StateTemplateDocument.model_validate({"kind": "state-template", "name": "t", "schema": wider}), replace=True
        )
    assert store.declarations["alerts"]["effective_schema"]["properties"]["a"] == wider


async def test_a_skip_restore_attaches_to_the_kept_template_of_another_whose_use_its_state_is_then_asked(
    store: FakeStatesStore,
) -> None:
    assert (await _restored(_payload(_template("t", ".n", owner="y", id="rec-y")))).errors == []
    standing = store.templates["t"]["id"]

    assert (await _restored(_payload(_template("t", ".n"), attached={}), "skip")).errors == []

    assert store.templates["t"]["ownership"].owner == "y"
    assert store.templates["t"]["id"] == store.attachments["alerts", "t"]["template_id"] == standing
    service = instance.app._states_service
    with bound_caller_identity("x"):
        with pytest.raises(RecordOutOfReachError, match=r"^state template t is not yours or does not exist$"):
            await service.validate_record("alerts", {"n": 1})
        shared = StateTemplateOwnership(owner="y", visibility="shared", shared_with=["x"])
        store.own_template("t", shared)
        await service.validate_record("alerts", {"n": 1})


async def test_an_attachment_row_without_its_template_s_record_is_refused(store: FakeStatesStore) -> None:
    report = await _restored(_payload(_template("t", ".n"), attached={"template_id": None}))
    assert "attachment 'alerts' ← 't': template_id must be a text, got NoneType" in report.errors
    assert store.attachments == {}


async def test_a_skip_restore_leaves_a_stored_owner(store: FakeStatesStore) -> None:
    payload = _payload(_template("t", ".n"), attached={})
    await _restored(payload)
    payload["templates"][0]["ownership"] = payload["declarations"][0]["ownership"] = {"owner": "y"}
    assert (await _restored(payload, "skip")).errors == []
    assert store.templates["t"]["ownership"].owner == store.declarations["alerts"]["ownership"].owner == "x"


async def test_a_program_compiles_in_its_archived_owner_s_view(store: FakeStatesStore) -> None:
    report = await _restored(_payload(_template("hers", "mine", owner="y"), _template("his", "mine")))
    assert len(report.errors) == 1
    assert report.errors[0].startswith("template 'hers': ")
    assert "mine/0 is not defined" in report.errors[0]
    assert set(store.templates) == {"his"}


async def test_a_refused_template_is_named_with_the_state_it_is_attached_on(store: FakeStatesStore) -> None:
    report = await _restored(_payload(_template("hers", "mine", owner="y"), attached={}))
    assert [error.partition(":")[0] for error in report.errors] == [
        "template 'hers'",
        "declaration 'alerts'",
        "attachment 'alerts' ← 'hers'",
    ]
    assert store.templates == store.declarations == store.attachments == {}


async def test_a_check_runs_in_its_template_s_archived_owner_s_view(store: FakeStatesStore) -> None:
    checked: dict[str, Any] = {"declarations": {"schema": {"type": "object"}, "check": {"content": "mine == 1"}}}
    report = await _restored(_payload(_template("t", ".n", **checked), attached={}))
    assert report.errors == []
    assert set(store.attachments) == {("alerts", "t")}


async def test_a_program_calls_a_function_of_an_attachment_restored_beside_it(store: FakeStatesStore) -> None:
    calling = _template("calling", "tjq_alerts__t__uses({})")
    assert (await _restored(_payload(_template("t", ".n"), calling, attached={}))).errors == []
    assert set(store.templates) == {"t", "calling"}


async def test_an_attachment_is_stored_with_its_author_s_parameters_and_checked_with_the_defaults(
    store: FakeStatesStore,
) -> None:
    fields = {
        "parameters": {"limit": {"schema": {"type": "integer"}, "default": 5}},
        "declarations": {"schema": {"type": "object"}, "check": {"content": "$parameters.limit == 5"}},
    }
    assert (await _restored(_payload(_template("t", ".n", **fields), attached={}))).errors == []
    assert store.attachments["alerts", "t"]["parameters"] == {}


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        ({"ownership": None}, "the row carries no ownership"),
        ({"ownership": {"owner": 5}}, "owner: Input should be a valid string"),
        ({"jq_source": 5}, "jq_source must be a text or null, got int"),
        ({"id": None}, "id must be a text, got NoneType"),
    ],
    ids=["no-ownership", "ownership-shape", "jq-source", "id"],
)
async def test_a_template_row_of_another_shape_is_refused(
    store: FakeStatesStore, fields: dict[str, Any], refusal: str
) -> None:
    report = await _restored(_payload(_template("t", ".n", **fields)))
    assert report.errors == [f"template 't': {refusal}"]
    assert store.templates == {}


async def test_a_restore_that_moves_a_template_to_another_owner_evicts_the_library_and_stamps_its_states(
    sql: FakeStatesPg,
) -> None:
    await _restored(_payload(_template("t", ".n"), attached={}))
    evictions, version = sql.library_evictions, sql.declarations["alerts"]["version"]

    assert (await _restored(_payload(_template("t", ".n", owner="y")))).errors == []

    assert sql.library_evictions == evictions + 1
    assert sql.declarations["alerts"]["version"] > version
