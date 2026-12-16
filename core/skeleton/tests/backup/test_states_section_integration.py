"""A REAL Postgres round-trip of the ``states`` backup section beside the ``jq_library`` section
that carries the state templates: export the store, then import it back (the templates as one
unit, then declarations → attachments → aliases → records through the facet doors), asserting
the per-entity counts, that one refused entity is reported while the rest of the states section
still lands, and that a refused template refuses its whole unit.

The gate/version/registration seams are pinned without a live store in
``test_states_section.py``; this exercise needs the real facet + Postgres so the import's
validation, ordering and provenance run exactly as production. It is OPT-IN: set
``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Without the opt-in it SKIPS VISIBLY with a clear reason (never a silent skip)."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from typing import Any, LiteralString

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.models import (
    AttachBody,
    StateDeclaration,
    StateSubject,
    StateTemplateDocument,
    WriteOrigin,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import apply_migrations, component_store_settings
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.backup.jq_library_section import export_jq_library, import_jq_library
from tai42_skeleton.backup.registry import import_mode
from tai42_skeleton.states.backup import export_states, import_states
from tai42_skeleton.states.db import STATES_COMPONENT, states_entry

from .._fakes.bus import FakeBus

pytestmark = pytest.mark.integration

_OPT_IN_ENV = "TAI42_SKELETON_REAL_PG"

_BASE_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
_MODULE_SCHEMA = {"type": "object", "properties": {"m": {"type": "string"}}}
_SUBJECT = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
_ORIGIN = WriteOrigin(consumer="consumer-x")


# Names: a state may carry ``_`` (STATE_NAME_RE), a module may NOT (TEMPLATE_NAME_RE: hyphens
# only). Both derive from one per-run token so a shared database stays isolated and teardown
# is exact.
def _state(token: str) -> str:
    return f"st-{token}"


def _module(token: str) -> str:
    return f"mod-{token}"


async def _exec(sql: LiteralString, params: tuple = ()) -> None:
    async with (
        client_ctx(PostgresClient, component_store_settings(STATES_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute(sql, params)


async def _wipe(token: str) -> None:
    """Delete every row this run wrote — the state-columned tables by ``state`` and the two
    global ledgers (``state_templates`` and ``state_applied_ops``, both keyed by names/ids
    carrying the run token) — so a re-run starts clean."""
    state = _state(token)
    await _exec("DELETE FROM state_writes WHERE state = %s", (state,))
    await _exec("DELETE FROM state_subject_aliases WHERE state = %s", (state,))
    await _exec("DELETE FROM state_records WHERE state = %s", (state,))
    await _exec("DELETE FROM state_attachments WHERE state = %s", (state,))
    await _exec("DELETE FROM state_applied_ops WHERE op_id LIKE %s", (f"%{token}%",))
    await _exec("DELETE FROM state_templates WHERE name LIKE %s", (f"%{token}%",))
    await _exec("DELETE FROM state_declarations WHERE name = %s", (state,))


@pytest.fixture
async def run_token(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    if os.environ.get(_OPT_IN_ENV) not in ("1", "true", "True"):
        pytest.skip(
            f"real-Postgres states backup round-trip is opt-in: set {_OPT_IN_ENV}=1 and point the "
            "TAI_DATABASE_DEFAULT_PG_* env at a live Postgres to run it (needs the facet + jsonb — no fake)"
        )
    reset_all_settings()
    await apply_migrations([states_entry()])
    token = uuid.uuid4().hex[:12]
    await _wipe(token)
    # The section's import writes through the ``tai42_app.states`` facet doors, so a real
    # app must be bound for the duration of the exercise; a template write holds the worker bus's
    # library lock, so the app's bus is a fake member.
    app = instance.build_app()
    monkeypatch.setattr(app, "_bus", FakeBus(remotes=[]))
    with tai42_app.bound(app):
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


def _scope_library(payload: dict[str, Any], token: str) -> dict[str, Any]:
    """The ``jq_library`` export narrowed to this run's template, no uploaded file: the shared database may hold
    other templates, and the store other files, the round-trip must not touch."""
    module = _module(token)
    return {
        "version": payload["version"],
        "files": {},
        "templates": [m for m in payload["templates"] if m["document"].get("name") == module],
    }


def _scope_payload(payload: dict[str, Any], token: str) -> dict[str, Any]:
    """The export payload narrowed to this run's rows — the shared database may hold other
    states' entities the round-trip must not touch."""
    state = _state(token)
    return {
        "version": payload["version"],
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
    library = await export_jq_library()
    # the export carries this run's one of each entity (a shared database may hold others)
    assert any(d["name"] == state for d in payload["declarations"])
    assert any(m["document"].get("name") == module for m in library["templates"])
    assert any(mo["state"] == state for mo in payload["attachments"])
    assert any(a["state"] == state and a["alias_key"] == "old" for a in payload["aliases"])
    assert any(r["state"] == state and r["subject_key"] == "t1" for r in payload["records"])

    # scope the payload to THIS run's rows so the counts below are exact on a shared database
    scoped = _scope_payload(payload, token)
    scoped_library = _scope_library(library, token)

    # drop every row, then import the scoped payloads in the registry's order — each entity is CREATED
    await _wipe(token)
    with import_mode("overwrite"):
        unit = await import_jq_library(scoped_library)
        created = await import_states(scoped)
    assert unit.errors == []
    assert unit.details["templates"] == {"created": 1, "updated": 0, "skipped_existing": 0}
    assert created.errors == []
    assert created.details["declarations"] == {"created": 1, "updated": 0, "skipped_existing": 0, "failed": 0}
    assert created.details["attachments"] == {"created": 1, "updated": 0, "skipped_existing": 0, "failed": 0}
    assert created.details["aliases"] == {"restored": 1, "skipped_existing": 0, "failed": 0}
    assert created.details["records"] == {"restored": 1, "skipped_existing": 0, "failed": 0}

    # the data landed: declaration, module, attach, record, and the alias resolves
    assert await tai42_app.states.get_declaration(state) is not None
    assert await tai42_app.states.get_template(module) is not None
    assert [m["template"] for m in await tai42_app.states.list_attachments(state)] == [module]
    view = await tai42_app.states.read(state, _SUBJECT)
    assert view is not None
    assert view.data == {"n": 1}
    aliased = await tai42_app.states.read(state, _SUBJECT.model_copy(update={"key": "old"}))
    assert aliased is not None
    assert aliased.data == {"n": 1}

    # a second overwrite import of the same payloads UPDATES every entity in place
    with import_mode("overwrite"):
        unit = await import_jq_library(scoped_library)
        updated = await import_states(scoped)
    assert unit.errors == []
    assert unit.details["templates"]["updated"] == 1
    assert updated.errors == []
    assert updated.details["declarations"]["updated"] == 1
    assert updated.details["attachments"]["updated"] == 1

    # a skip import of changed alias and record rows leaves the stored ones untouched
    changed = {
        **scoped,
        "aliases": [{**a, "canonical_key": "other"} for a in scoped["aliases"]],
        "records": [{**r, "data": {"n": 9}} for r in scoped["records"]],
    }
    with import_mode("skip"):
        kept = await import_states(changed)
    assert kept.errors == []
    assert kept.details["aliases"] == {"restored": 0, "skipped_existing": 1, "failed": 0}
    assert kept.details["records"] == {"restored": 0, "skipped_existing": 1, "failed": 0}
    view = await tai42_app.states.read(state, _SUBJECT)
    assert view is not None
    assert view.data == {"n": 1}
    aliased = await tai42_app.states.read(state, _SUBJECT.model_copy(update={"key": "old"}))
    assert aliased is not None
    assert aliased.data == {"n": 1}


async def test_a_refused_template_refuses_its_unit_with_nothing_stored(run_token: str) -> None:
    token = run_token
    good_module = f"modg-{token}"
    bad_module = f"modbad-{token}"
    payload: dict[str, Any] = {
        "version": 2,
        "files": {},
        "templates": [
            {"document": {"kind": "state-template", "name": good_module, "schema": _MODULE_SCHEMA}, "jq": None},
            # a key outside the platform module document's set: refused, and with it the whole unit
            {
                "document": {"kind": "state-template", "name": bad_module, "schema": {"type": "object"}, "views": {}},
                "jq": None,
            },
        ],
    }

    with import_mode("overwrite"):
        report = await import_jq_library(payload)

    assert len(report.errors) == 1
    assert bad_module in report.errors[0]
    assert (report.created, report.skipped) == (0, 2)
    assert await tai42_app.states.get_template(good_module) is None
    assert await tai42_app.states.get_template(bad_module) is None


async def test_import_reports_refused_entity_and_lands_the_rest(run_token: str) -> None:
    token = run_token
    state = _state(token)
    bad_state = f"st_bad-{token}"
    payload: dict[str, Any] = {
        "version": 3,
        "declarations": [
            # a default subject kind outside its subject kinds: refused, reported, skipped
            {"name": bad_state, "schema": _BASE_SCHEMA, "subject_kinds": ["thread"], "default_subject_kind": "x"},
            {"name": state, "schema": _BASE_SCHEMA, "subject_kinds": ["thread"], "default_subject_kind": "thread"},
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

    report = await import_states(payload)

    # the one bad declaration is reported and skipped; the good one and every other entity land
    assert report.details["declarations"] == {"created": 1, "updated": 0, "skipped_existing": 0, "failed": 1}
    assert len(report.errors) == 1
    assert bad_state in report.errors[0]
    assert report.details["records"] == {"restored": 1, "skipped_existing": 0, "failed": 0}

    assert await tai42_app.states.get_declaration(bad_state) is None
    view = await tai42_app.states.read(state, _SUBJECT)
    assert view is not None
    assert view.data == {"n": 5}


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
        "version": 3,
        "declarations": [
            {"name": state, "schema": _BASE_SCHEMA, "subject_kinds": ["thread"], "default_subject_kind": "thread"}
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


async def test_a_hook_binding_a_state_the_same_document_restores_restores_and_attaches(
    run_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``jq_library`` and ``states`` replay before ``webhooks``, so a hook whose binding names a
    # state (and a template on it) declared by the SAME document restores, and its template is
    # attached by the hook write service the restore runs.
    import tai42_skeleton.hooks.cache as hooks_cache
    from tai42_skeleton.access_control.settings import AccessControlSettings
    from tai42_skeleton.authz import execution as execution_module
    from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
    from tai42_skeleton.hooks.settings import HooksSettings
    from tai42_skeleton.operations.backup import import_backup

    token = run_token
    state, module = _state(token), _module(token)
    manager = InMemoryHooksManager(HooksSettings())
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: manager)
    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=False))
    library_payload: dict[str, Any] = {
        "version": 2,
        "files": {},
        "templates": [{"document": {"kind": "state-template", "name": module, "schema": _MODULE_SCHEMA}, "jq": None}],
    }
    states_payload: dict[str, Any] = {
        "version": 3,
        "declarations": [
            {"name": state, "schema": _BASE_SCHEMA, "subject_kinds": ["thread"], "default_subject_kind": "thread"}
        ],
        "attachments": [],
        "aliases": [],
        "records": [],
    }
    hook = {
        "name": "bound",
        "topic": "t",
        "tool": "notify",
        "execution_key": "k-fire",
        "execution_key_fingerprint": "fp",
        "state_binding": {"states": [{"state": state, "subject_expr": {"content": ".x"}, "templates": [module]}]},
    }
    document = {
        "version": 1,
        "sections": {
            "webhooks": {"hooks": [hook], "trigger_links": [], "topic_verifiers": {}, "tombstones": []},
            "jq_library": library_payload,
            "states": states_payload,
        },
    }

    result = await import_backup(document, ["webhooks", "jq_library", "states"])

    assert result.sections["jq_library"].errors == []
    assert result.sections["states"].errors == []
    assert result.sections["webhooks"].errors == []
    assert result.sections["webhooks"].created == 1
    assert set(await manager.list_hooks()) == {"bound"}
    assert [m["template"] for m in await tai42_app.states.list_attachments(state)] == [module]
