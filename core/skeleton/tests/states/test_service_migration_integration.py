"""A REAL Postgres exercise of the schema changes that migrate their records: the rewrite while the records still
stream from the same transaction, the rollback of a failed one, a writer blocked on the declaration lock, and an
attach, a detach and a template replace whose other writes share that transaction.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any, LiteralString

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.states.errors import MigrationFailedError, SchemaNarrowsError, ValueValidationError
from tai42_contract.states.migration import StateMigration
from tai42_contract.states.models import AttachBody, StateDeclaration, StateSubject, StateTemplateDocument, WriteOrigin
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, wait_reached

from tai42_skeleton.states import service as service_mod
from tai42_skeleton.states.db import STATES_COMPONENT
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.service import migration as migration_mod

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains
from .._store_sql import fetch_store_value
from .fake_service_store import _FakeApp, _template_doc

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("door_context")]


# Several times the batch the guard's record stream fetches at once.
_RECORDS = 1200

_OLD = {"text": {"type": "string"}, "rank": {"type": "string"}}
_NEW = {"note": {"type": "string"}, "rank": {"type": "integer"}}
_PROGRAM = (
    'if $subject.kind == "case" then {note: ("case " + .text)} else {note: .text} end + {rank: (.rank | tonumber)}'
)


@pytest.fixture(autouse=True)
def _bound_app() -> Iterator[None]:
    with tai42_app.bound(_FakeApp()):
        yield


async def _query(sql: LiteralString, params: tuple = ()) -> list[tuple[Any, ...]]:
    async with (
        client_ctx(PostgresClient, component_store_settings(STATES_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        cur = await conn.execute(sql, params)
        return list(await cur.fetchall()) if cur.description is not None else []


def _decl(state: str, properties: dict[str, Any]) -> StateDeclaration:
    return StateDeclaration(
        name=state,
        schema={"type": "object", "properties": properties, "additionalProperties": False},
        subject_kinds=["thread", "case"],
        default_subject_kind="thread",
    )


def _subject(key: str, kind: str = "thread") -> StateSubject:
    return StateSubject(target_kind="agent", target_name="a", kind=kind, key=key)


@pytest.fixture
async def filled(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[StatesService, str]]:
    """A declared state with ``_RECORDS`` records, half under each subject kind."""
    require_real_pg("one transaction + row locking")
    reset_all_settings()
    await apply_platform_chains()
    monkeypatch.setattr(service_mod, "states_store_configured", lambda: True)
    state = f"st_{uuid.uuid4().hex[:12]}"
    svc = StatesService()
    await svc.put_declaration(_decl(state, _OLD))
    await _query(
        "INSERT INTO state_records (state, target_kind, target_name, subject_kind, subject_key, data) "
        "SELECT %s, 'agent', 'a', CASE WHEN i %% 2 = 0 THEN 'case' ELSE 'thread' END, 'k' || i, "
        "jsonb_build_object('text', 't' || i, 'rank', i::text) FROM generate_series(1, %s) AS i",
        (state, _RECORDS),
    )
    yield svc, state
    if await svc.get_declaration(state) is not None:
        await svc.delete_declaration(state)
    await release_loop_bound_resources()


async def _tables(state: str) -> list[list[tuple[Any, ...]]]:
    return [
        await _query("SELECT version, effective_schema FROM state_declarations WHERE name = %s", (state,)),
        await _query(
            "SELECT subject_kind, subject_key, data, updated_at FROM state_records WHERE state = %s ORDER BY 1, 2",
            (state,),
        ),
        await _query("SELECT count(*) FROM state_writes WHERE state = %s", (state,)),
        await _query("SELECT count(*) FROM state_migrations WHERE state = %s", (state,)),
    ]


async def test_every_record_is_rewritten_once_in_one_transaction(filled: tuple[StatesService, str]) -> None:
    svc, state = filled
    ((before,),) = await _query("SELECT version FROM state_declarations WHERE name = %s", (state,))

    saved = await svc.put_declaration(_decl(state, _NEW), migration=StateMigration(program=_PROGRAM))

    assert saved.migrated == _RECORDS
    rows = await _query("SELECT subject_kind, subject_key, data FROM state_records WHERE state = %s", (state,))
    expected = {
        f"k{i}": ("case", {"note": f"case t{i}", "rank": i}) if i % 2 == 0 else ("thread", {"note": f"t{i}", "rank": i})
        for i in range(1, _RECORDS + 1)
    }
    assert {key: (kind, data) for kind, key, data in rows} == expected
    ledger = await _query(
        "SELECT count(*), count(DISTINCT (subject_kind, subject_key)) FROM state_writes WHERE state = %s", (state,)
    )
    assert ledger == [(_RECORDS, _RECORDS)]
    (entry,) = await svc.list_migrations(state)
    assert (entry.from_version, entry.to_version, entry.records) == (before, saved.version, _RECORDS)

    await svc.delete_declaration(state)
    assert await _query("SELECT count(*) FROM state_migrations WHERE state = %s", (state,)) == [(0,)]


@pytest.mark.parametrize("failure", ['error("stop")', "{note: 5}"], ids=["program-error", "misfit"])
async def test_one_failing_record_rolls_back_every_rewritten_one(
    filled: tuple[StatesService, str], failure: str
) -> None:
    svc, state = filled
    before = await _tables(state)
    last = "k999"  # the last record of the stream's order
    program = f'if $subject.key == "{last}" then {failure} else ({_PROGRAM}) end'
    with pytest.raises(MigrationFailedError, match=f"agent/a thread/{last}: "):
        await svc.put_declaration(_decl(state, _NEW), migration=StateMigration(program=program))
    assert await _tables(state) == before


async def _two_writes_wait_on_the_declaration_lock() -> bool:
    """Whether two statements of the states database wait on a lock in a declaration's ``FOR SHARE`` read now."""
    waiting = await fetch_store_value(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database() "
        "AND query LIKE '%%FROM state_declarations WHERE name = %%FOR SHARE'",
        component=STATES_COMPONENT,
    )
    return waiting == 2


async def test_a_writer_waits_for_the_migration_and_is_held_to_the_new_shape(
    filled: tuple[StatesService, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, state = filled
    started, proceed = asyncio.Event(), asyncio.Event()
    run = migration_mod.run_jq_bounded

    async def _gated(*args: Any, **kwargs: Any) -> list[Any]:
        started.set()
        await park_until(proceed)
        return await run(*args, **kwargs)

    monkeypatch.setattr(migration_mod, "run_jq_bounded", _gated)
    migrating = asyncio.create_task(svc.put_declaration(_decl(state, _NEW), migration=StateMigration(program=_PROGRAM)))
    await wait_reached(started, "the migration's record rewrite")
    old = asyncio.create_task(svc.replace(state, _subject("k1"), {"text": "old"}, origin=WriteOrigin()))
    new = asyncio.create_task(svc.replace(state, _subject("k3"), {"note": "new"}, origin=WriteOrigin()))
    await poll_until(_two_writes_wait_on_the_declaration_lock)
    assert not old.done()
    assert not new.done()
    proceed.set()
    await migrating
    with pytest.raises(ValueValidationError):
        await old
    await new
    first = await svc.read(state, _subject("k1"))
    third = await svc.read(state, _subject("k3"))
    assert first is not None
    assert third is not None
    assert first.data == {"note": "t1", "rank": 1}
    assert third.data == {"note": "new"}


# Integers a double cannot hold: the first past 2**53, and one of 23 digits.
_LONG_INTEGERS = (9007199254740993, 12345678901234567890123)


async def test_a_re_declare_keeps_every_digit_of_a_long_integer(filled: tuple[StatesService, str]) -> None:
    svc, _state = filled
    state = f"st_{uuid.uuid4().hex[:12]}"
    integers = {"type": "array", "items": {"type": "integer"}}
    await svc.put_declaration(_decl(state, {"id": {"type": "integer"}, "ids": integers}))
    document = {"id": _LONG_INTEGERS[0], "ids": list(_LONG_INTEGERS)}
    await svc.replace(state, _subject("k1"), document, origin=WriteOrigin())
    program = StateMigration(program="{serial: .id, ids}")
    await svc.put_declaration(_decl(state, {"serial": {"type": "integer"}, "ids": integers}), migration=program)
    record = await svc.read(state, _subject("k1"))
    assert record is not None
    assert record.data == {"serial": _LONG_INTEGERS[0], "ids": list(_LONG_INTEGERS)}
    await svc.delete_declaration(state)


# --------------------------------------------------------------------------- #
# attach, detach and template replace                                          #
# --------------------------------------------------------------------------- #
def _ranked(name: str, field: str = "rank") -> StateTemplateDocument:
    schema = {"type": "object", "properties": {field: {"type": "integer"}}, "required": [field]}
    return _template_doc(name, schema=schema)


@pytest.fixture
async def attached(
    filled: tuple[StatesService, str], check_resources_held: None
) -> AsyncIterator[tuple[StatesService, str, tuple[str, str]]]:
    """A template attached at ``box`` of two states, in name order, with three ranked records in each."""
    svc, _state = filled
    unique = uuid.uuid4().hex[:12]
    template = f"tpl-{unique}"
    states = (f"a_{unique}", f"b_{unique}")
    await svc.put_template(_ranked(template), replace=False)
    for state in states:
        await svc.put_declaration(_decl(state, _OLD))
        await svc.attach(state, template, AttachBody(path=["box"]))
        for key in ("k1", "k2", "k3"):
            document = {"text": key, "box": {"rank": int(key[1])}}
            await svc.replace(state, _subject(key), document, origin=WriteOrigin())
    yield svc, template, states
    for state in states:
        await svc.delete_declaration(state)
    await svc.delete_template(template)


@pytest.mark.usefixtures("check_resources_held")
async def test_an_attach_migrates_every_record_or_leaves_no_attachment(filled: tuple[StatesService, str]) -> None:
    svc, state = filled
    template = f"tpl-{uuid.uuid4().hex[:12]}"
    await svc.put_template(_ranked(template, "score"), replace=False)
    before = await _tables(state)
    with pytest.raises(SchemaNarrowsError):
        await svc.attach(state, template, AttachBody(path=[]))
    failing = 'if $subject.key == "k999" then . else .score = 1 end'
    with pytest.raises(MigrationFailedError, match="agent/a thread/k999: "):
        await svc.attach(state, template, AttachBody(path=[], migration=StateMigration(program=failing)))
    assert await _tables(state) == before
    assert await svc.list_attachments(state) == []

    program = ".score = (.rank | tonumber)"
    saved = await svc.attach(state, template, AttachBody(path=[], migration=StateMigration(program=program)))
    assert saved.migrated == _RECORDS
    unmoved = await _query(
        "SELECT count(*) FROM state_records WHERE state = %s AND data->>'score' IS DISTINCT FROM data->>'rank'",
        (state,),
    )
    assert unmoved == [(0,)]


async def test_a_detach_migrates_the_records_with_the_attachments_removal(
    attached: tuple[StatesService, str, tuple[str, str]],
) -> None:
    svc, template, (state, _other) = attached
    before = await _tables(state)
    with pytest.raises(SchemaNarrowsError):
        await svc.detach(state, template)
    with pytest.raises(MigrationFailedError):
        await svc.detach(state, template, migration=StateMigration(program="."))
    assert await _tables(state) == before
    assert len(await svc.list_attachments(state)) == 1

    saved = await svc.detach(state, template, migration=StateMigration(program="del(.box)"))
    assert saved.migrated == 3
    assert await svc.list_attachments(state) == []
    assert await _query("SELECT data FROM state_records WHERE state = %s ORDER BY subject_key", (state,)) == [
        ({"text": key},) for key in ("k1", "k2", "k3")
    ]


async def test_a_template_replace_migrates_both_states_or_neither(
    attached: tuple[StatesService, str, tuple[str, str]],
) -> None:
    svc, template, states = attached
    before = [await _tables(state) for state in states]
    stored = await svc.get_template(template)
    await svc.replace(states[1], _subject("k3"), {"text": "k3", "box": {"rank": 9}}, origin=WriteOrigin())
    before[1] = await _tables(states[1])
    failing = 'if .rank == 9 then error("stop") else {score: .rank} end'
    with pytest.raises(MigrationFailedError, match=f"state '{states[1]}' failed"):
        await svc.put_template(_ranked(template, "score"), replace=True, migration=StateMigration(program=failing))
    assert [await _tables(state) for state in states] == before
    assert await svc.get_template(template) == stored

    saved = await svc.put_template(
        _ranked(template, "score"), replace=True, migration=StateMigration(program="{score: .rank}")
    )
    assert saved.migrated == 6
    for state in states:
        (entry,) = await svc.list_migrations(state)
        assert (entry.template, entry.path, entry.records) == (template, ["box"], 3)
        record = await svc.read(state, _subject("k1"))
        assert record is not None
        assert record.data == {"text": "k1", "box": {"score": 1}}


async def test_a_template_replace_keeps_every_digit_of_a_long_integer(
    attached: tuple[StatesService, str, tuple[str, str]],
) -> None:
    svc, template, states = attached
    for state, integer in zip(states, _LONG_INTEGERS, strict=True):
        document = {"text": "k1", "box": {"rank": integer}}
        await svc.replace(state, _subject("k1"), document, origin=WriteOrigin())
    program = StateMigration(program="{score: .rank}")
    await svc.put_template(_ranked(template, "score"), replace=True, migration=program)
    for state, integer in zip(states, _LONG_INTEGERS, strict=True):
        record = await svc.read(state, _subject("k1"))
        assert record is not None
        assert record.data == {"text": "k1", "box": {"score": integer}}


async def test_the_write_beside_a_template_replace_reads_the_store_and_its_failure_rolls_the_migration_back(
    attached: tuple[StatesService, str, tuple[str, str]],
) -> None:
    svc, template, states = attached
    before = [await _tables(state) for state in states]
    seen: list[dict[str, Any]] = []

    async def beside() -> None:
        # Reads of the same declarations, attachments and templates on other connections, as a library write's
        # checks make them: none waits for the open transaction.
        for state in states:
            seen.append(await svc.served_declaration(state))
        await svc.jq_library_referee({})
        raise RuntimeError("the file store is down")

    replace = svc.put_template(
        _ranked(template, "score"),
        replace=True,
        migration=StateMigration(program="{score: .rank}"),
        before_write=beside,
    )
    with pytest.raises(RuntimeError, match="the file store is down"):
        await asyncio.wait_for(replace, WAIT_TIMEOUT_S)
    assert len(seen) == 2
    assert [await _tables(state) for state in states] == before


@pytest.mark.usefixtures("check_resources_held")
async def test_a_reconcilers_write_is_migrated_with_the_attach_and_rolled_back_with_its_refusal(
    filled: tuple[StatesService, str],
) -> None:
    svc, state = filled
    template = f"tpl-{uuid.uuid4().hex[:12]}"
    await svc.put_template(_ranked(template, "score"), replace=False)

    async def reconcile(context: Any) -> None:
        document = {"text": "new", "rank": "77"}
        await context.records.merge(_subject("k1"), document, origin=WriteOrigin())

    svc.register_attach_reconciler(reconcile)
    before = await _tables(state)
    with pytest.raises(SchemaNarrowsError):
        await svc.attach(state, template, AttachBody(path=[]))
    assert await _tables(state) == before

    program = ".score = (.rank | tonumber)"
    await svc.attach(state, template, AttachBody(path=[], migration=StateMigration(program=program)))
    record = await svc.read(state, _subject("k1"))
    assert record is not None
    assert record.data == {"text": "new", "rank": "77", "score": 77}
