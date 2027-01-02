"""The custom connectors' store on a REAL Postgres: a record reads back as it was written, one record holds a name, and
every write stands or falls with its caller's transaction.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from psycopg import AsyncConnection, Rollback
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_contract.ownership import RecordOutOfReachError
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.custom import store
from tai42_skeleton.connectors.custom.record import CustomConnectorOwnership
from tai42_skeleton.connectors.custom.store import (
    ConnectorNameTakenError,
    create_custom_connector,
    custom_connectors_ownership,
    delete_custom_connector,
    held_connector_names,
    list_custom_connectors,
    read_custom_connector,
    replace_custom_connector,
)
from tai42_skeleton.db.discovery import SKELETON_COMPONENT

from ..._env_gated_tiers import require_real_pg
from ..._platform_chains import apply_platform_chains
from ..._refused_text import each_refused_text
from ..._written_order import written
from ._records import AT, custom_record


async def test_with_no_database_no_custom_connector_stands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "component_store_configured", lambda component: False)

    assert await list_custom_connectors() == []
    assert await custom_connectors_ownership() == []
    assert await held_connector_names(["relay"]) == set()
    assert await read_custom_connector("relay_0a1b2c3d") is None


@pytest.fixture
async def conn() -> AsyncIterator[AsyncConnection[Any]]:
    """A connection of the store's database; every row a test committed is deleted at the end."""
    require_real_pg("the table's columns and its unique name")
    reset_all_settings()
    await apply_platform_chains()
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        yield conn
        async with conn.transaction():
            await conn.execute("DELETE FROM custom_connectors WHERE name LIKE 'c%\\_relay%'")


@pytest.fixture
def name() -> str:
    return f"c{uuid.uuid4().hex[:8]}_relay"


def _record(name: str, *, hexes: str = "0a1b2c3d", **fields: Any) -> CustomConnectorRecord:
    return custom_record(connector_id=f"{name}_{hexes}", name=name, **fields)


async def _created(conn: AsyncConnection[Any], record: CustomConnectorRecord) -> CustomConnectorRecord:
    async with conn.transaction():
        return await create_custom_connector(conn, record)


@pytest.mark.integration
async def test_a_record_reads_back_by_id_as_it_was_created(conn: AsyncConnection[Any], name: str) -> None:
    given = _record(
        name,
        visibility="shared",
        shared_with=["bob"],
        prepared={"requirements.lock": "relay-server==1.0"},
        sandbox_profile="small",
        session_ttl_seconds=3600,
    )

    created = await _created(conn, given)

    assert created == given.model_copy(update={"created_at": created.created_at, "updated_at": created.updated_at})
    assert AT < created.created_at == created.updated_at
    read = await read_custom_connector(given.connector_id)
    assert read is not None
    assert read == created
    assert written(read.definition) == written(given.definition)


@pytest.mark.integration
async def test_an_id_no_record_holds_reads_none(conn: AsyncConnection[Any], name: str) -> None:
    await _created(conn, _record(name))

    assert await read_custom_connector(name) is None


@pytest.mark.integration
async def test_the_list_is_whole_in_the_ids_order(conn: AsyncConnection[Any], name: str) -> None:
    second = await _created(conn, _record(f"{name}_b"))
    first = await _created(conn, _record(f"{name}_a"))
    other = await _created(conn, _record(f"{name}_c", owner="bob"))

    assert [one for one in await list_custom_connectors() if one.name.startswith(name)] == [first, second, other]


@pytest.mark.integration
async def test_the_names_held_are_those_asked_of_alone(conn: AsyncConnection[Any], name: str) -> None:
    for each in (f"{name}_a", f"{name}_b"):
        await _created(conn, _record(each))

    assert await held_connector_names([f"{name}_a", f"{name}_free"]) == {f"{name}_a"}
    assert await held_connector_names([]) == set()


@pytest.mark.integration
async def test_the_ownership_read_answers_every_record_s_own(conn: AsyncConnection[Any], name: str) -> None:
    second = await _created(conn, _record(f"{name}_b", visibility="shared", shared_with=["bob"]))
    first = await _created(conn, _record(f"{name}_a", enabled=False))

    ownership = [(each, held) for each, held in await custom_connectors_ownership() if each.startswith(name)]
    assert [each for each, _ in ownership] == [first.connector_id, second.connector_id]
    for record, (_, held) in zip((first, second), ownership, strict=True):
        assert held.model_dump() == record.model_dump(include=set(CustomConnectorOwnership.model_fields))


@pytest.mark.integration
async def test_a_name_another_record_holds_is_refused_at_a_create_and_a_rename(
    conn: AsyncConnection[Any], name: str
) -> None:
    held = await _created(conn, _record(name))
    other = await _created(conn, _record(f"{name}_b"))

    with pytest.raises(ConnectorNameTakenError, match=rf"^{name} is taken by connector {name}$"):
        await _created(conn, _record(name, hexes="ffffffff"))
    with pytest.raises(ConnectorNameTakenError, match=rf"^{name} is taken by connector {name}$"):
        async with conn.transaction():
            await replace_custom_connector(conn, other.rewritten({"name": name}))

    assert await read_custom_connector(held.connector_id) == held
    assert await read_custom_connector(f"{name}_ffffffff") is None
    assert await read_custom_connector(other.connector_id) == other


@pytest.mark.integration
async def test_a_replace_writes_the_record_whole_and_keeps_when_it_was_created(
    conn: AsyncConnection[Any], name: str
) -> None:
    created = await _created(conn, _record(name))
    edited = created.rewritten(
        {
            "name": f"{name}_b",
            "display_name": "Status",
            "definition": {"command": "npx"},
            "credential": {"kind": "none"},
            "owner": "bob",
            "enabled": False,
            "created_at": AT,
        }
    )

    async with conn.transaction():
        stored = await replace_custom_connector(conn, edited)

    assert stored == edited.model_copy(update={"created_at": created.created_at, "updated_at": stored.updated_at})
    assert stored.updated_at > created.updated_at
    assert await read_custom_connector(created.connector_id) == stored


@pytest.mark.integration
async def test_a_replace_of_a_connector_that_does_not_stand_is_refused(conn: AsyncConnection[Any], name: str) -> None:
    with pytest.raises(RecordOutOfReachError):
        async with conn.transaction():
            await replace_custom_connector(conn, _record(name))

    assert await read_custom_connector(f"{name}_0a1b2c3d") is None


@pytest.mark.integration
async def test_a_delete_says_whether_the_connector_stood(conn: AsyncConnection[Any], name: str) -> None:
    created = await _created(conn, _record(name))

    async with conn.transaction():
        assert await delete_custom_connector(conn, created.connector_id) is True
        assert await delete_custom_connector(conn, created.connector_id) is False

    assert await read_custom_connector(created.connector_id) is None


@pytest.mark.integration
async def test_a_write_stands_or_falls_with_its_callers_transaction(conn: AsyncConnection[Any], name: str) -> None:
    async with conn.transaction():
        created = await create_custom_connector(conn, _record(name))
        assert await read_custom_connector(created.connector_id, conn=conn) == created
        assert created in await list_custom_connectors(conn=conn)
        assert await read_custom_connector(created.connector_id) is None
    assert await read_custom_connector(created.connector_id) == created

    async with conn.transaction():
        await replace_custom_connector(conn, created.rewritten({"display_name": "Status"}))
        raise Rollback
    async with conn.transaction():
        await delete_custom_connector(conn, created.connector_id)
        raise Rollback
    assert await read_custom_connector(created.connector_id) == created


@pytest.mark.integration
@each_refused_text
async def test_a_definition_whose_text_is_refused_stores_nothing(
    conn: AsyncConnection[Any], name: str, text: str, refusal: type[Exception]
) -> None:
    with pytest.raises(refusal):
        await _created(conn, _record(name, definition={"command": "uvx", "env": {"REGION": text}}))

    assert await read_custom_connector(f"{name}_0a1b2c3d") is None
