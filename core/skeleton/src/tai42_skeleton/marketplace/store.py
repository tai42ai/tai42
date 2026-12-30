"""Postgres-backed attribution store for marketplace-installed plugins.

One row per installed listing in ``marketplace_installs``: the listing ``ref``
(``namespace/name``), the exact installed ``version``, the artifact ``source``
(``pypi``/``github``), the github ``repository_url`` + ``tag`` the pin came from
(both ``None`` for a pypi source), the github ``artifact_ref`` + ``sha256`` the
verified install fetched from (both ``None`` for a pypi source, whose immutable
``package==version`` needs no fetch), and the full ``PluginSpec`` document that
version shipped (``spec``, JSONB). Storing the spec locally is what lets
uninstall unpatch the manifest without asking the registry, and lets
``installed``/``update``/``advisories`` answer from local truth; storing the
github artifact_ref + sha256 is what lets a plugin environment rebuild fetch and
verify the pin's archive through the same path the forward install took.

Written only by the installer: :meth:`~MarketplaceInstallStore.record` serves
both install and update (the update flow replaces the row), :meth:`delete`
drops it on uninstall. There is no cache layer — the table is read on operator
requests and the advisory-poll cadence, never on a hot per-request path.

Postgres is reached through the app-pooled ``PostgresClient`` (module-level
``client_ctx`` import so tests can monkeypatch the seam), sharing one pool per
DSN with the other durable stores and closed centrally at shutdown.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import Json, PostgresClient, read_connection
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT


class InstallRecord(BaseModel):
    """One installed-plugin attribution row.

    ``spec`` is the full ``PluginSpec`` document (as a plain dict) the installed
    version shipped; ``repository_url``, ``tag``, ``artifact_ref``, and ``sha256``
    are set only for a github source. ``contract_version`` and
    ``skeleton_version`` are the core versions that were RUNNING when the row
    was written — diagnostics only, never consulted by any decision (the live
    compat verdict reads the installed dist's metadata instead, which stays
    correct after a core upgrade where these stamps go stale by design). Frozen:
    a record read from the store is an immutable snapshot.
    """

    model_config = ConfigDict(frozen=True)

    ref: str
    version: str
    source: str
    repository_url: str | None = None
    tag: str | None = None
    artifact_ref: str | None = None
    sha256: str | None = None
    spec: dict[str, Any]
    contract_version: str | None = None
    skeleton_version: str | None = None
    # ``{item_name: mount base}`` for every route-carrying item, resolved at install
    # time — the persisted mount the boot mount-map reads to reproduce operator
    # remaps across restart. Empty (the column default) means every item mounts at
    # its declared base.
    route_mounts: dict[str, str] = Field(default_factory=dict)
    installed_at: datetime


class MarketplaceInstallStore:
    """CRUD over the ``marketplace_installs`` attribution table."""

    async def record(
        self,
        ref: str,
        version: str,
        source: str,
        repository_url: str | None,
        tag: str | None,
        artifact_ref: str | None,
        sha256: str | None,
        spec: dict[str, Any],
        *,
        contract_version: str,
        skeleton_version: str,
        route_mounts: dict[str, str] | None = None,
    ) -> None:
        """Insert the install row, or replace it when one already exists.

        Serves install (no prior row) and update (the update flow replaces the
        row's version/source/pin/spec and re-stamps ``installed_at``). The github
        ``artifact_ref`` + ``sha256`` are persisted so an environment rebuild fetches
        the pin through the same verified fetch; both are ``None`` for pypi.
        ``contract_version`` + ``skeleton_version`` stamp the core that performed
        the write — diagnostics only. ``route_mounts`` is the ``{item_name: base}``
        the installer resolved for every route-carrying item (``None`` writes the
        empty map — the boot mount-map then reproduces each item's declared base).
        """
        await self._upsert(
            ref,
            version,
            source,
            repository_url,
            tag,
            artifact_ref,
            sha256,
            Json(spec),
            contract_version,
            skeleton_version,
            Json(route_mounts or {}),
            None,
        )

    async def restore(self, record: InstallRecord) -> None:
        """Put ``record`` back whole as its ref's install row, its ``installed_at`` included."""
        await self._upsert(
            record.ref,
            record.version,
            record.source,
            record.repository_url,
            record.tag,
            record.artifact_ref,
            record.sha256,
            Json(record.spec),
            record.contract_version,
            record.skeleton_version,
            Json(record.route_mounts),
            record.installed_at,
        )

    async def _upsert(self, *row: Any) -> None:
        """Write one row, its values in the statement's column order; a ``None`` ``installed_at`` is now."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "INSERT INTO marketplace_installs "
                "(ref, version, source, repository_url, tag, artifact_ref, sha256, spec, "
                "contract_version, skeleton_version, route_mounts, installed_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, now())) "
                "ON CONFLICT (ref) DO UPDATE SET "
                "version = EXCLUDED.version, source = EXCLUDED.source, "
                "repository_url = EXCLUDED.repository_url, tag = EXCLUDED.tag, "
                "artifact_ref = EXCLUDED.artifact_ref, sha256 = EXCLUDED.sha256, "
                "spec = EXCLUDED.spec, contract_version = EXCLUDED.contract_version, "
                "skeleton_version = EXCLUDED.skeleton_version, route_mounts = EXCLUDED.route_mounts, "
                "installed_at = EXCLUDED.installed_at",
                row,
            )

    async def get(self, ref: str) -> InstallRecord | None:
        """The install record for ``ref``, or ``None`` when it is not installed."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT ref, version, source, repository_url, tag, artifact_ref, sha256, spec, "
                "contract_version, skeleton_version, route_mounts, installed_at "
                "FROM marketplace_installs WHERE ref = %s",
                (ref,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return _row_to_record(row)

    async def delete(self, ref: str) -> bool:
        """Drop the install row; ``True`` when a row existed, ``False`` otherwise."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("DELETE FROM marketplace_installs WHERE ref = %s", (ref,))
            return cur.rowcount > 0

    async def list_installed(self) -> list[InstallRecord]:
        """Every install record, ordered by ``ref``."""
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            read_connection(pool) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT ref, version, source, repository_url, tag, artifact_ref, sha256, spec, "
                "contract_version, skeleton_version, route_mounts, installed_at "
                "FROM marketplace_installs ORDER BY ref"
            )
            rows = await cur.fetchall()
        return [_row_to_record(row) for row in rows]


def _row_to_record(row: tuple[Any, ...]) -> InstallRecord:
    (
        ref,
        version,
        source,
        repository_url,
        tag,
        artifact_ref,
        sha256,
        spec,
        contract_version,
        skeleton_version,
        route_mounts,
        installed_at,
    ) = row
    return InstallRecord(
        ref=ref,
        version=version,
        source=source,
        repository_url=repository_url,
        tag=tag,
        artifact_ref=artifact_ref,
        sha256=sha256,
        spec=spec,
        contract_version=contract_version,
        skeleton_version=skeleton_version,
        route_mounts=route_mounts,
        installed_at=installed_at,
    )
