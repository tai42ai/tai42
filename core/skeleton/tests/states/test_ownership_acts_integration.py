"""The ownership acts of a state and of a state template on a REAL Postgres.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres.
Selected without them, it fails.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from functools import partial
from typing import Any, LiteralString

import pytest
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import (
    AttachBody,
    StateDeclaration,
    StateSubject,
    StateTemplateDocument,
    WriteOrigin,
)
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import park_until, poll_until, wait_reached

from tai42_skeleton.states.db import STATES_COMPONENT
from tai42_skeleton.states.ownership import state_registration
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.store import PostgresStatesStore

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains
from .._store_sql import a_statement_waits_on_a_lock
from .conftest import REAL_POSTGRES_FIXTURES
from .guarded_writes import guarded
from .owned_rows import STATE_OWNERSHIP, TEMPLATE_OWNERSHIP

pytestmark = pytest.mark.integration

_OPEN = {"type": "object"}
_ORIGIN = WriteOrigin(consumer="c")
_TO_B = StateTemplateOwnership(owner="user-b")


async def _sql(statement: LiteralString, *params: object) -> list[tuple]:
    async with (
        client_ctx(PostgresClient, component_store_settings(STATES_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        cur = await conn.execute(statement, params)
        return await cur.fetchall() if cur.description else []


class _World:
    """States and a template of their own names, ``one`` and ``two`` attached to the template."""

    def __init__(self, store: PostgresStatesStore) -> None:
        self.store = store
        token = uuid.uuid4().hex[:12]
        self.one, self.two, self.loose = (f"{name}_{token}" for name in ("one", "two", "loose"))
        self.template = f"t-{token}"

    async def attach(self, state: str) -> None:
        store = self.store
        await guarded(
            store,
            store.upsert_attachment,
            state,
            self.template,
            ["a"],
            {},
            {},
            template_id=self.template,
            effective_schema=_OPEN,
        )

    async def versions(self) -> dict[str, int]:
        return await self.store.declaration_versions([self.one, self.two, self.loose])

    async def pending_save(self, *states: str) -> int:
        rows = await _sql(
            "INSERT INTO state_outbox (status, record_keys, subject_keys, targets, states, records, subjects, calls) "
            "VALUES ('pending', '{}', '{}', '{}', %s, '[]', '[]', '[]') RETURNING id",
            list(states),
        )
        return rows[0][0]


@pytest.fixture
async def world() -> AsyncIterator[_World]:
    require_real_pg("row locks, jsonb and the outbox's arrays")
    reset_all_settings()
    await apply_platform_chains()
    world = _World(PostgresStatesStore())
    states = [world.one, world.two, world.loose]
    for name in states:
        await world.store.upsert_declaration(name, "", _OPEN, ["thread"], "thread", None, ownership=STATE_OWNERSHIP)
    await world.store.upsert_template(
        world.template, {"name": world.template}, None, programs={}, jq_source="def f: 1;", ownership=TEMPLATE_OWNERSHIP
    )
    await world.attach(world.one)
    await world.attach(world.two)
    yield world
    await _sql("DELETE FROM state_outbox WHERE states && %s::text[]", states)
    await world.store.remove_declarations(states)
    await _sql("DELETE FROM state_templates WHERE name = %s", world.template)


async def test_a_template_s_act_draws_the_versions_of_the_states_it_is_attached_on(world: _World) -> None:
    store, before = world.store, await world.versions()

    assert await store.write_template_ownership(world.template, _TO_B) is True
    assert await store.write_template_ownership(world.template + "_absent", _TO_B) is False

    after = await world.versions()
    row = await store.get_template(world.template)
    assert row is not None
    assert (row["ownership"], row["jq_source"]) == (_TO_B, "def f: 1;")
    assert {name for name in after if after[name] > before[name]} == {world.one, world.two}


async def test_a_state_s_act_draws_its_own_version(world: _World) -> None:
    store, before = world.store, await world.versions()

    assert await store.write_declaration_ownership(world.one, StateOwnership(owner="user-b")) is True

    after = await world.versions()
    assert {name for name in after if after[name] > before[name]} == {world.one}
    assert (await store.list_attached_programs())[0]["template_ownership"].owner == "user-a"


async def test_an_attach_that_overlaps_a_template_s_act_is_not_missed(world: _World) -> None:
    store = world.store
    attached = asyncio.Event()
    release = asyncio.Event()

    async def attach() -> None:
        async with store.begin() as conn:
            await store.lock_declarations([world.loose], conn=conn)
            await store.upsert_attachment(
                world.loose, world.template, ["a"], {}, {}, template_id=world.template, conn=conn
            )
            attached.set()
            await park_until(release)

    before = await world.versions()
    attaching = asyncio.create_task(attach())
    await wait_reached(attached, "the attach's write under the declaration's lock")
    act = asyncio.create_task(store.write_template_ownership(world.template, _TO_B))
    await poll_until(partial(a_statement_waits_on_a_lock, component=STATES_COMPONENT))
    assert not act.done()
    release.set()
    await attaching
    assert await act is True

    assert (await world.versions())[world.loose] > before[world.loose]


async def test_a_removed_template_leaves_its_attachments(world: _World) -> None:
    await world.store.remove_templates([world.template])

    row, attachments = await world.store.read_state_catalog_rows(world.one)
    assert row is not None
    assert [(one["template"], one["template_version"], one["template_ownership"]) for one in attachments] == [
        (world.template, None, None)
    ]


@REAL_POSTGRES_FIXTURES
@pytest.mark.usefixtures("acting_deployment", "empty_jq_library")
async def test_a_template_re_made_under_a_removed_one_s_name_leaves_the_state_attached_to_that_one(
    world: _World,
) -> None:
    store, service = world.store, StatesService(store=world.store)
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    await service.put_declaration(
        StateDeclaration(name=world.loose, schema=_OPEN, subject_kinds=["thread"], default_subject_kind="thread")
    )
    y, wider = {"y": {"type": "integer"}}, {"y": {"type": "integer"}, "z": {"type": "string"}}

    def document(properties: dict[str, Any]) -> StateTemplateDocument:
        return StateTemplateDocument(name=world.template, schema={"type": "object", "properties": properties})

    await store.remove_declarations([world.one, world.two])
    await service.put_template(document(y), replace=True)
    await service.attach(world.loose, world.template, AttachBody(path=["sub"]))
    await service.replace(world.loose, subject, {"n": 1, "sub": {"y": 1}}, origin=_ORIGIN)
    await store.remove_templates([world.template])
    row = await store.get_declaration(world.loose)
    assert row is not None

    saved = await service.put_template(document(wider), replace=False, migration=StateMigration(program=".y = 666"))

    after = await store.get_declaration(world.loose)
    assert after is not None
    assert saved.migrated == 0
    assert after["effective_schema"] == row["effective_schema"]
    assert after["version"] > row["version"]
    record = await service.read(world.loose, subject)
    assert record is not None
    assert record.data == {"n": 1, "sub": {"y": 1}}
    assert await service.list_migrations(world.loose) == []
    assert await store.list_states_attaching([world.template]) == []
    made = await store.get_template(world.template)
    assert made is not None
    assert made["id"] not in await store.attached_template_states()
    await service.delete_template(world.template)
    assert await store.get_attachment(world.loose, world.template) is not None


async def test_a_template_s_record_is_kept_by_its_writes_and_ends_with_its_removal(world: _World) -> None:
    store, name = world.store, world.template

    async def written() -> str:
        await store.upsert_template(
            name, {"name": name}, None, programs={}, jq_source=None, ownership=TEMPLATE_OWNERSHIP
        )
        row = await store.get_template(name)
        assert row is not None
        return row["id"]

    first = await written()
    assert await written() == first
    await store.remove_templates([name])
    assert await written() != first


async def test_a_removed_state_takes_its_own_pending_saves_alone(world: _World) -> None:
    own = await world.pending_save(world.one)
    shared = await world.pending_save(world.one, world.two)
    other = await world.pending_save(world.two)

    await world.store.remove_declarations([world.one])

    assert await world.store.get_declaration(world.one) is None
    left = await _sql("SELECT id, states FROM state_outbox WHERE id = ANY(%s) ORDER BY id", [own, shared, other])
    assert left == [(shared, [world.two]), (other, [world.two])]


async def test_a_save_goes_with_the_last_of_the_states_it_writes(world: _World) -> None:
    waiting = await world.pending_save(world.one, world.two)
    calls_failed = await world.pending_save(world.one, world.two)
    calls_running = await world.pending_save(world.one, world.two)
    await _sql(
        "UPDATE state_outbox SET status = 'failed', failed_phase = 'calls', records_applied_at = now() WHERE id = %s",
        calls_failed,
    )
    await _sql("UPDATE state_outbox SET status = 'running', records_applied_at = now() WHERE id = %s", calls_running)
    saves = [waiting, calls_failed, calls_running]

    await world.store.remove_declarations([world.one])
    left = await _sql("SELECT id FROM state_outbox WHERE id = ANY(%s) ORDER BY id", saves)
    assert [row[0] for row in left] == saves

    await world.store.remove_declarations([world.two])
    left = await _sql("SELECT id FROM state_outbox WHERE id = ANY(%s) ORDER BY id", saves)
    assert [row[0] for row in left] == [calls_running]


@REAL_POSTGRES_FIXTURES
@pytest.mark.usefixtures("acting_deployment")
@pytest.mark.parametrize("end", ["the owner's delete", "the account's end"])
async def test_a_state_re_made_under_a_deleted_one_s_name_applies_an_op_id_the_deleted_one_used(
    world: _World, end: str
) -> None:
    store, service = world.store, StatesService(store=world.store)
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    run_key = f"run-{world.loose}"

    async def applied(n: int) -> bool:
        ops = [{"op": "set", "path": ["n"], "value": n}]
        return (await service.apply(world.loose, subject, ops, op_id="seed", origin=_ORIGIN)).applied

    assert [await applied(1), await applied(1)] == [True, False]
    async with store.begin() as conn:
        assert await store.record_write_set(run_key, conn=conn)

    if end == "the owner's delete":
        await service.delete_declaration(world.loose)
    else:
        remove_with_owner = state_registration().remove_with_owner
        assert remove_with_owner is not None
        assert await remove_with_owner(STATE_OWNERSHIP.owner, [world.loose]) == [world.loose]
    await store.upsert_declaration(world.loose, "", _OPEN, ["thread"], "thread", None, ownership=STATE_OWNERSHIP)

    assert await applied(2)
    record = await service.read(world.loose, subject)
    assert record is not None
    assert record.data == {"n": 2}
    assert await store.write_set_recorded(run_key)
    await _sql("DELETE FROM state_applied_ops WHERE op_id = %s", run_key)
