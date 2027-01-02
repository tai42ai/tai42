"""The mounted servers' settings on a REAL Postgres: one row per server, a connector's one server without a
sub-service included, written whole, and both writes on the caller's own transaction.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import pytest
from psycopg import Rollback
from pydantic import ValidationError
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.store.mounted_settings_store import (
    MountedServerSettings,
    delete_mounted_settings,
    delete_mounted_settings_on,
    read_mounted_settings,
    write_mounted_settings,
    write_mounted_settings_on,
)
from tai42_skeleton.db.discovery import SKELETON_COMPONENT

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains


def test_extensions_read_as_a_manifest_entrys() -> None:
    with pytest.raises(ValidationError):
        MountedServerSettings.model_validate({"connector_id": "acme", "sub_service": None, "extensions": {"send": "x"}})


@pytest.fixture
async def connectors() -> AsyncIterator[tuple[str, str]]:
    """Two connector ids of this run over the migrated live Postgres, their settings gone at the end."""
    require_real_pg("the settings' real unique constraint")
    reset_all_settings()
    await apply_platform_chains()
    token = uuid.uuid4().hex[:12]
    ids = (f"mounted_{token}_a", f"mounted_{token}_b")
    yield ids
    await delete_mounted_settings(ids)


@pytest.mark.integration
async def test_a_servers_settings_are_one_row_written_whole(connectors: tuple[str, str]) -> None:
    acme, _ = connectors
    mail = MountedServerSettings(
        connector_id=acme,
        sub_service="mail",
        include=["send", "read"],
        extensions={"send": [["shorten", {"name": "translate", "config": {"to": "en"}}]]},
        call_timeout_seconds=600.5,
        probe_timeout_seconds=60,
        schema_max_depth=80,
    )
    sole = MountedServerSettings(connector_id=acme, sub_service=None, exclude=["drop"], schema_max_depth=12)
    for settings in (mail, sole):
        await write_mounted_settings(settings)
    assert await read_mounted_settings(acme) == [mail, sole]

    again = [
        MountedServerSettings(connector_id=acme, sub_service="mail", exclude=["read"], call_timeout_seconds=30),
        MountedServerSettings(connector_id=acme, sub_service=None),
    ]
    for settings in again:
        await write_mounted_settings(settings)
    assert await read_mounted_settings(acme) == again


@pytest.mark.integration
async def test_every_connectors_settings_are_one_read_and_a_delete_takes_its_connectors_alone(
    connectors: tuple[str, str],
) -> None:
    acme, other = connectors
    kept = MountedServerSettings(connector_id=other, sub_service="mail", include=["send"])
    gone = [MountedServerSettings(connector_id=acme, sub_service=name) for name in ("files", "mail")]
    for settings in (*gone, kept):
        await write_mounted_settings(settings)
    assert [one for one in await read_mounted_settings() if one.connector_id in connectors] == [*gone, kept]

    await delete_mounted_settings([acme])
    assert await read_mounted_settings(acme) == []
    assert await read_mounted_settings(other) == [kept]


@pytest.mark.integration
async def test_the_writes_on_a_callers_transaction_go_with_it(connectors: tuple[str, str]) -> None:
    acme, other = connectors
    kept = MountedServerSettings(connector_id=acme, sub_service="mail", include=["send"])
    await write_mounted_settings(kept)
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
    ):
        await write_mounted_settings_on(conn, MountedServerSettings(connector_id=other, sub_service=None))
        await delete_mounted_settings_on(conn, [acme])
        raise Rollback
    assert await read_mounted_settings(acme) == [kept]
    assert await read_mounted_settings(other) == []
