"""A REAL Postgres round-trip of the ``states`` backup section: export the store, then
import it back through the facet doors in dependency order (modules → declarations →
attachments → aliases → records), asserting the per-entity created/updated/failed counts and
that one refused entity is reported while the rest still lands.

The gate/version/registration seams are pinned without a live store in
``test_states_section.py``; this exercise needs the real facet + Postgres so the import's
validation, ordering and provenance run exactly as production. It needs a live backend: set
``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Selected without them, it fails."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any, Literal

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states.models import (
    AttachBody,
    StateDeclaration,
    StateSubject,
    StateTemplateDocument,
    WriteOrigin,
)
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

from tai42_skeleton.app import instance
from tai42_skeleton.app.build import build_app
from tai42_skeleton.backup.registry import import_mode
from tai42_skeleton.states.backup import export_states, import_states
from tai42_skeleton.states.db import STATES_COMPONENT

from .._boot_read_bus import bus_built_as_the_boot_read
from .._env_gated_tiers import require_real_pg
from .._fakes.access_control_gate import set_execution_gate
from .._platform_chains import apply_platform_chains

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("door_context", "acting_deployment")]

_BASE_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_MODULE_SCHEMA = {"type": "object", "properties": {"m": {"type": "string"}}}
_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
_ORIGIN = WriteOrigin(consumer="consumer-x")
_OWNED = {"owner": "deployment"}


# Names: a state may carry ``_`` (STATE_NAME_RE), a module may NOT (TEMPLATE_NAME_RE: hyphens
# only). Both derive from one per-run token so a shared database stays isolated and teardown
# is exact.
def _state(token: str) -> str:
    return f"st-{token}"


def _module(token: str) -> str:
    return f"mod-{token}"


async def _wipe(token: str) -> None:
    """Delete every row this run wrote — ``state_templates`` and ``state_applied_ops`` by the
    names and op ids carrying the run token, the rest by ``state`` — so a re-run starts clean."""
    state = _state(token)
    await execute_store_sql("DELETE FROM state_writes WHERE state = %s", (state,), component=STATES_COMPONENT)
    await execute_store_sql("DELETE FROM state_subject_aliases WHERE state = %s", (state,), component=STATES_COMPONENT)
    await execute_store_sql("DELETE FROM state_records WHERE state = %s", (state,), component=STATES_COMPONENT)
    await execute_store_sql("DELETE FROM state_attachments WHERE state = %s", (state,), component=STATES_COMPONENT)
    await execute_store_sql(
        "DELETE FROM state_applied_ops WHERE op_id LIKE %s", (f"%{token}%",), component=STATES_COMPONENT
    )
    await execute_store_sql(
        "DELETE FROM state_templates WHERE name LIKE %s", (f"%{token}%",), component=STATES_COMPONENT
    )
    await execute_store_sql("DELETE FROM state_declarations WHERE name = %s", (state,), component=STATES_COMPONENT)


@pytest.fixture
async def run_token() -> AsyncIterator[str]:
    require_real_pg("the facet + jsonb")
    reset_all_settings()
    await apply_platform_chains()
    token = uuid.uuid4().hex[:12]
    await _wipe(token)
    # The section's import writes through the ``tai42_app.states`` facet doors, so a real
    # app must be bound for the duration of the exercise, holding the bus its writes lock on.
    app = build_app()
    with tai42_app.bound(app), bus_built_as_the_boot_read(app):
        yield token
    await _wipe(token)


async def _seed(token: str) -> None:
    """One of each entity the section carries, through the facet doors — the export's
    source and the round-trip's expectation."""
    state, module = _state(token), _module(token)
    await tai42_app.states.put_declaration(
        StateDeclaration(name=state, schema=_BASE_SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")
    )
    await tai42_app.states.put_template(
        StateTemplateDocument.model_validate({"kind": "state-template", "name": module, "schema": _MODULE_SCHEMA}),
        replace=False,
    )
    await tai42_app.states.attach(state, module, AttachBody(path=["a"], parameters={}, declarations={}))
    await tai42_app.states.replace(state, _SUBJECT, {"n": 1}, origin=_ORIGIN)
    await instance.app.states.restore_aliases(
        state,
        [
            {
                "target_kind": "agent",
                "target_name": "a",
                "alias_kind": "thread",
                "alias_key": "old",
                "canonical_kind": "thread",
                "canonical_key": "t1",
                "mode": "switch",
            }
        ],
        origin=_ORIGIN,
        overwrite=True,
    )


def _scope_payload(payload: dict[str, Any], token: str) -> dict[str, Any]:
    """The export payload narrowed to this run's rows — the shared database may hold other
    states' entities the round-trip must not touch."""
    state, module = _state(token), _module(token)
    return {
        "version": payload["version"],
        "templates": [m for m in payload["templates"] if m.get("name") == module],
        "template_programs": {name: texts for name, texts in payload["template_programs"].items() if name == module},
        "declarations": [d for d in payload["declarations"] if d["name"] == state],
        "attachments": [mo for mo in payload["attachments"] if mo["state"] == state],
        "aliases": [a for a in payload["aliases"] if a["state"] == state],
        "records": [r for r in payload["records"] if r["state"] == state],
    }


async def test_backup_round_trip_through_facet_doors(run_token: str) -> None:
    token = run_token
    state, module = _state(token), _module(token)
    await _seed(token)

    payload = await export_states()
    # the export carries this run's one of each entity (a shared database may hold others)
    assert any(d["name"] == state for d in payload["declarations"])
    assert any(m.get("name") == module for m in payload["templates"])
    assert any(mo["state"] == state for mo in payload["attachments"])
    assert any(a["state"] == state and a["alias_key"] == "old" for a in payload["aliases"])
    assert any(r["state"] == state and r["subject_key"] == "t1" for r in payload["records"])

    # scope the payload to THIS run's rows so the counts below are exact on a shared database
    scoped = _scope_payload(payload, token)

    # drop every row, then import the scoped payload — each entity is CREATED
    await _wipe(token)
    with import_mode("overwrite"):
        created = await import_states(scoped)
    assert created.errors == []
    assert created.details["templates"] == {"created": 1, "updated": 0, "skipped_existing": 0, "failed": 0}
    assert created.details["declarations"] == {"created": 1, "updated": 0, "skipped_existing": 0, "failed": 0}
    assert created.details["attachments"] == {"created": 1, "updated": 0, "skipped_existing": 0, "failed": 0}
    assert created.details["aliases"] == {"restored": 1, "skipped_existing": 0, "failed": 0}
    assert created.details["records"] == {"restored": 1, "skipped_existing": 0, "failed": 0}

    # the data landed: declaration (its carried effective schema as held), module, attach, record,
    # and the alias resolves
    restored = await tai42_app.states.get_declaration(state)
    assert restored is not None
    (source,) = [d for d in scoped["declarations"] if d["name"] == state]
    assert restored.effective_schema == source["effective_schema"]
    assert await tai42_app.states.get_template(module) is not None
    assert [m["template"] for m in await tai42_app.states.list_attachments(state)] == [module]
    view = await tai42_app.states.read(state, _SUBJECT)
    assert view is not None
    assert view.data == {"n": 1}
    aliased = await tai42_app.states.read(state, _SUBJECT.model_copy(update={"key": "old"}))
    assert aliased is not None
    assert aliased.data == {"n": 1}

    # a second import of the same payload UPDATES every entity in place
    with import_mode("overwrite"):
        updated = await import_states(scoped)
    assert updated.errors == []
    assert updated.details["templates"]["updated"] == 1
    assert updated.details["declarations"]["updated"] == 1
    assert updated.details["attachments"]["updated"] == 1

    # a skip import of changed rows leaves every stored one untouched
    changed = {
        **scoped,
        "aliases": [{**a, "canonical_key": "other"} for a in scoped["aliases"]],
        "records": [{**r, "data": {"n": 9}} for r in scoped["records"]],
    }
    with import_mode("skip"):
        kept = await import_states(changed)
    assert kept.errors == []
    assert kept.details["templates"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert kept.details["declarations"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert kept.details["attachments"] == {"created": 0, "updated": 0, "skipped_existing": 1, "failed": 0}
    assert kept.details["aliases"] == {"restored": 0, "skipped_existing": 1, "failed": 0}
    assert kept.details["records"] == {"restored": 0, "skipped_existing": 1, "failed": 0}
    view = await tai42_app.states.read(state, _SUBJECT)
    assert view is not None
    assert view.data == {"n": 1}


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
async def test_a_state_restored_after_another_boot_of_the_seeds_is_attached_to_the_seed_that_stands(
    run_token: str, mode: Literal["skip", "overwrite"]
) -> None:
    state, module = _state(run_token), _module(run_token)
    service = instance.app._states_service

    def shipped(schema: dict[str, Any]) -> StateTemplateDocument:
        return StateTemplateDocument.model_validate({"kind": "state-template", "name": module, "schema": schema})

    async def standing() -> str:
        row = await service._store.get_template(module)
        assert row is not None
        return row["id"]

    instance.app.states.register_template_seed(shipped(_MODULE_SCHEMA))
    await service.apply_template_seeds()
    first = await standing()
    await tai42_app.states.put_declaration(
        StateDeclaration(name=state, schema=_BASE_SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")
    )
    await tai42_app.states.attach(state, module, AttachBody(path=["a"]))
    scoped = _scope_payload(await export_states(), run_token)
    await _wipe(run_token)
    await service.apply_template_seeds()
    second = await standing()
    assert second != first

    with import_mode(mode):
        assert (await import_states(scoped)).errors == []

    assert await standing() == second
    assert await service._store.list_states_attaching([module]) == [(module, state)]
    wider = {"type": "object", "properties": {**_MODULE_SCHEMA["properties"], "z": {"type": "string"}}}
    await tai42_app.states.put_template(shipped(wider), replace=True)
    declared = await tai42_app.states.get_declaration(state)
    assert declared is not None
    assert declared.effective_schema is not None
    assert declared.effective_schema["properties"]["a"] == wider


async def test_import_reports_refused_entity_and_lands_the_rest(run_token: str) -> None:
    token = run_token
    state = _state(token)
    good_module = f"modg-{token}"
    bad_module = f"modbad-{token}"
    payload: dict[str, Any] = {
        "version": 4,
        "templates": [
            {
                "kind": "state-template",
                "name": good_module,
                "id": good_module,
                "schema": _MODULE_SCHEMA,
                "ownership": _OWNED,
            },
            # a key outside the platform module document's set: refused, reported, skipped
            {
                "kind": "state-template",
                "name": bad_module,
                "id": bad_module,
                "schema": {"type": "object"},
                "views": {},
                "ownership": _OWNED,
            },
        ],
        "declarations": [
            {
                "name": state,
                "schema": _BASE_SCHEMA,
                "subject_kinds": ["thread"],
                "default_subject_kind": "thread",
                "effective_schema": _BASE_SCHEMA,
                "ownership": _OWNED,
            }
        ],
        "attachments": [],
        "aliases": [],
        "records": [
            {
                "state": state,
                "target_kind": "agent",
                "target_name": "a",
                "subject_kind": "thread",
                "subject_key": "t1",
                "data": {"n": 5},
            }
        ],
    }

    with import_mode("overwrite"):
        report = await import_states(payload)

    # the one bad module is reported and skipped; the good module and every other entity land
    assert report.details["templates"]["created"] == 1
    assert report.details["templates"]["failed"] == 1
    assert any(bad_module in err for err in report.errors)
    assert report.details["declarations"] == {"created": 1, "updated": 0, "skipped_existing": 0, "failed": 0}
    assert report.details["records"] == {"restored": 1, "skipped_existing": 0, "failed": 0}

    assert await tai42_app.states.get_template(good_module) is not None
    with pytest.raises(RecordOutOfReachError):
        await tai42_app.states.get_template(bad_module)
    view = await tai42_app.states.read(state, _SUBJECT)
    assert view is not None
    assert view.data == {"n": 5}


async def test_a_hook_binding_a_state_and_attachment_the_same_document_restores_finds_it_attached(
    run_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``states`` replays before ``webhooks``, so a hook whose binding names a state and a template
    # attached on it by the SAME document restores, finding the attachment the states section wrote.
    import tai42_skeleton.hooks.cache as hooks_cache
    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.hooks.settings import HooksSettings
    from tai42_skeleton.operations.backup import import_backup

    token = run_token
    state, module = _state(token), _module(token)
    manager = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: manager)
    set_execution_gate(monkeypatch, enable=False)
    states_payload: dict[str, Any] = {
        "version": 4,
        "templates": [
            {"kind": "state-template", "name": module, "id": module, "schema": _MODULE_SCHEMA, "ownership": _OWNED}
        ],
        "declarations": [
            {
                "name": state,
                "schema": _BASE_SCHEMA,
                "subject_kinds": ["thread"],
                "default_subject_kind": "thread",
                "effective_schema": {
                    "type": "object",
                    "properties": {**_BASE_SCHEMA["properties"], module: _MODULE_SCHEMA},
                },
                "ownership": _OWNED,
            }
        ],
        "attachments": [
            {
                "state": state,
                "template": module,
                "template_id": module,
                "path": [module],
                "parameters": {},
                "declarations": {},
            }
        ],
        "aliases": [],
        "records": [],
    }
    hook = {
        "name": "bound",
        "topic": "t",
        "owner": "deployment",
        "target_kind": "tool",
        "target_name": "notify",
        "runs_as": None,
        "runs_as_fingerprint": None,
        "state_binding": {"states": [{"state": state, "subject_expr": {"content": ".x"}, "templates": [module]}]},
    }
    document = {
        "version": 1,
        "sections": {
            "webhooks": {"hooks": [hook], "trigger_links": [], "topic_verifiers": {}, "tombstones": []},
            "states": states_payload,
        },
    }

    result = await import_backup(document, ["webhooks", "states"])

    assert result.sections["states"].errors == []
    assert result.sections["webhooks"].errors == []
    assert result.sections["webhooks"].created == 1
    assert set(await manager.list_hooks()) == {"bound"}
    assert [m["template"] for m in await tai42_app.states.list_attachments(state)] == [module]


async def test_a_skip_import_restores_new_records_beside_a_stored_one_the_schema_now_refuses(
    run_token: str,
) -> None:
    state = _state(run_token)
    required_b = {"type": "object", "properties": {"b": {"type": "integer"}}, "required": ["b"]}
    await tai42_app.states.put_declaration(
        StateDeclaration(name=state, schema=required_b, subject_kinds=["thread"], default_subject_kind="thread")
    )
    await tai42_app.states.replace(state, _SUBJECT, {"b": 0}, origin=_ORIGIN)
    record = {"state": state, "target_kind": "agent", "target_name": "a", "subject_kind": "thread"}
    payload: dict[str, Any] = {
        "version": 4,
        "templates": [],
        "declarations": [
            {
                "name": state,
                "schema": _BASE_SCHEMA,
                "subject_kinds": ["thread"],
                "default_subject_kind": "thread",
                "effective_schema": _BASE_SCHEMA,
                "ownership": _OWNED,
            }
        ],
        "attachments": [],
        "aliases": [],
        "records": [
            {**record, "subject_key": "t1", "data": {"a": 1}},
            {**record, "subject_key": "t2", "data": {"b": 2}},
        ],
    }

    with import_mode("skip"):
        report = await import_states(payload)

    assert report.errors == []
    assert report.details["records"] == {"restored": 1, "skipped_existing": 1, "failed": 0}
    kept = await tai42_app.states.read(state, _SUBJECT)
    assert kept is not None
    assert kept.data == {"b": 0}
    added = await tai42_app.states.read(state, _SUBJECT.model_copy(update={"key": "t2"}))
    assert added is not None
    assert added.data == {"b": 2}


async def test_a_restore_after_a_merge_and_an_erase_keeps_one_live_record_per_subject(run_token: str) -> None:
    states, state = tai42_app.states, _state(run_token)
    await states.put_declaration(
        StateDeclaration(name=state, schema=_BASE_SCHEMA, subject_kinds=["thread"], default_subject_kind="thread")
    )

    def _named(key: str) -> StateSubject:
        return _SUBJECT.model_copy(update={"key": key})

    for key, n in (("a", 1), ("b", 2), ("live", 3)):
        await states.replace(state, _named(key), {"n": n}, origin=_ORIGIN)
    await states.fold(state, _named("a"), _named("b"), "switch", origin=_ORIGIN)
    payload = _scope_payload(await export_states(), run_token)
    # After the backup the survivor is itself merged; the archive also merges a subject that holds its own record.
    await states.fold(state, _named("b"), _named("c"), "merge", origin=_ORIGIN)
    [link] = payload["aliases"]
    payload["aliases"].append({**link, "alias_key": "live", "canonical_key": "c"})

    with import_mode("overwrite"):
        report = await import_states(payload)

    assert report.details["aliases"] == {"restored": 1, "skipped_existing": 0, "failed": 1}
    assert report.details["records"] == {"restored": 1, "skipped_existing": 0, "failed": 1}
    assert len(report.errors) == 2
    found = {key: await states.read(state, _named(key)) for key in ("a", "b", "c", "live")}
    assert {key: None if view is None else view.data for key, view in found.items()} == {
        "a": {"n": 2},
        "b": {"n": 2},
        "c": {"n": 2},
        "live": {"n": 3},
    }
