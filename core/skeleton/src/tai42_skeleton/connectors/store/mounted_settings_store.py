"""The settings of the connectors' mounted servers: the tools offered of each and what the server sets of its own.

One row per server, under its ``{connector_id, sub_service}``; a server with no row offers every
tool with nothing attached, on the installation's timeouts and schema depth. The writes come in
two forms: on a connection of their own, and ``_on`` the caller's, whose transaction then holds them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import sql
from psycopg.types.json import Json
from pydantic import Field
from tai42_contract.manifest import ExtensionsConfigMixin, MCPServerOwnSettings
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.db.reads import skeleton_reading


class MountedServerSettings(MCPServerOwnSettings, ExtensionsConfigMixin):
    """One mounted server's settings, its tools under the server's own names.

    ``sub_service`` is ``None`` for the one server of a connector that has no sub-service.
    Every other field reads as a manifest entry's.
    """

    connector_id: str
    sub_service: str | None
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)


def _pool() -> Any:
    return client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT))


async def read_mounted_settings(
    connector_id: str | None = None, *, conn: Any | None = None
) -> list[MountedServerSettings]:
    """Every server's settings, or those of ``connector_id``'s servers, in one read.

    With ``conn`` it reads in that connection's transaction.
    """
    of_connector = sql.SQL("" if connector_id is None else "WHERE connector_id = %s ")
    async with skeleton_reading(conn) as reading, reading.cursor() as cur:
        await cur.execute(
            sql.SQL(
                "SELECT connector_id, sub_service, include, exclude, extensions, "
                "call_timeout_seconds, probe_timeout_seconds, schema_max_depth FROM mounted_server_settings "
                "{of_connector}ORDER BY connector_id, sub_service"
            ).format(of_connector=of_connector),
            () if connector_id is None else (connector_id,),
        )
        rows = await cur.fetchall()
    return [
        MountedServerSettings(
            connector_id=connector,
            sub_service=sub_service,
            include=include,
            exclude=exclude,
            extensions=extensions,
            call_timeout_seconds=call_timeout,
            probe_timeout_seconds=probe_timeout,
            schema_max_depth=schema_depth,
        )
        for connector, sub_service, include, exclude, extensions, call_timeout, probe_timeout, schema_depth in rows
    ]


async def write_mounted_settings_on(conn: Any, settings: MountedServerSettings) -> None:
    """Write the server's settings whole, in place of the ones stored, on ``conn``'s transaction."""
    await conn.execute(
        "INSERT INTO mounted_server_settings (connector_id, sub_service, include, exclude, extensions, "
        "call_timeout_seconds, probe_timeout_seconds, schema_max_depth) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (connector_id, sub_service) DO UPDATE "
        "SET include = EXCLUDED.include, exclude = EXCLUDED.exclude, extensions = EXCLUDED.extensions, "
        "call_timeout_seconds = EXCLUDED.call_timeout_seconds, "
        "probe_timeout_seconds = EXCLUDED.probe_timeout_seconds, schema_max_depth = EXCLUDED.schema_max_depth",
        (
            settings.connector_id,
            settings.sub_service,
            settings.include,
            settings.exclude,
            Json(settings.model_dump(mode="json")["extensions"]),
            settings.call_timeout_seconds,
            settings.probe_timeout_seconds,
            settings.schema_max_depth,
        ),
    )


async def write_mounted_settings(settings: MountedServerSettings) -> None:
    """:func:`write_mounted_settings_on` a connection of its own."""
    async with _pool() as pool, pool.connection() as conn, conn.transaction():
        await write_mounted_settings_on(conn, settings)


async def delete_mounted_settings_on(conn: Any, connector_ids: Sequence[str]) -> None:
    """Delete the settings of every server of the connectors ``connector_ids``, on ``conn``'s transaction."""
    await conn.execute("DELETE FROM mounted_server_settings WHERE connector_id = ANY(%s)", (list(connector_ids),))


async def delete_mounted_settings(connector_ids: Sequence[str]) -> None:
    """:func:`delete_mounted_settings_on` a connection of its own."""
    async with _pool() as pool, pool.connection() as conn, conn.transaction():
        await delete_mounted_settings_on(conn, connector_ids)
