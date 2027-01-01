"""The ``connectors`` backup section: the custom connectors, the mounted servers' settings and the kept listings.

The settings and the listings are every connector's, an installed item's among them. A row restores as the
backup holds it, but for a custom connector's two dates, which the store sets. A row that cannot be written
is reported and the rest are; a custom connector that is refused keeps its servers' rows out with it.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from psycopg import AsyncConnection
from psycopg.errors import DatabaseError, DataError, IntegrityError
from pydantic import TypeAdapter, ValidationError
from tai42_contract.backend import ScheduleImportMode
from tai42_contract.backup import BackupSectionReport
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_kit.backup.report import section_report
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.model_refusals import refusals_text
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.config.secret_seal import ResolvedSecretError
from tai42_skeleton.config.service.service import ConfigService
from tai42_skeleton.connectors.custom.store import (
    ConnectorNameTakenError,
    create_custom_connector,
    list_custom_connectors,
    replace_custom_connector,
)
from tai42_skeleton.connectors.custom.validation import validated_declaration
from tai42_skeleton.connectors.fleet import remount_on_every_worker
from tai42_skeleton.connectors.store.listing_store import (
    KeptListing,
    RestoreListingOutcome,
    read_all_listings,
    restore_listings,
)
from tai42_skeleton.connectors.store.mounted_settings_store import (
    MountedServerSettings,
    read_mounted_settings,
    write_mounted_settings_on,
)
from tai42_skeleton.db import SKELETON_COMPONENT

if TYPE_CHECKING:
    from tai42_skeleton.config.service.mounted_settings import SettingsSeal

logger = logging.getLogger(__name__)

_LISTING: Final = TypeAdapter(KeptListing)
_LISTS: Final = ("connectors", "settings", "listings")


async def export_connectors() -> dict[str, Any]:
    """Every custom connector, a private one among them, every mounted server's settings and every kept listing."""
    return {
        "connectors": [record.model_dump(mode="json") for record in await list_custom_connectors()],
        "settings": [settings.model_dump(mode="json") for settings in await read_mounted_settings()],
        "listings": [
            _LISTING.dump_python(kept, mode="json", by_alias=True, exclude_none=True)
            for kept in await read_all_listings()
        ],
    }


def _refusal(exc: Exception) -> str:
    # A database error's own text goes on with the whole row it refused.
    primary = exc.diag.message_primary if isinstance(exc, DatabaseError) else None
    return primary or error_text(exc)


@dataclass
class _Restore:
    """One restore in progress on ``conn``'s transaction."""

    conn: AsyncConnection[Any]
    overwrite: bool
    report: BackupSectionReport = field(default_factory=lambda: BackupSectionReport(details={"skipped_existing": 0}))
    changed: set[str] = field(default_factory=set[str])
    refused: set[str] = field(default_factory=set[str])

    def read[Row](self, row_type: type[Row], kind: str, key: str, given: Any) -> Row | None:
        """The row ``given`` holds, or ``None``, reported by its ``key``, where it holds none."""
        try:
            return TypeAdapter(row_type).validate_python(given)
        except ValidationError as exc:
            name = given.get(key) if isinstance(given, dict) else None
            self.refuse(f"{kind} {name!r}", refusals_text(row_type, exc))
            return None

    def left_out(self, row: str, connector_id: str) -> bool:
        """Whether ``row`` is of a custom connector this restore refused; it is then reported too."""
        if connector_id not in self.refused:
            return False
        self.refuse(row, f"connector {connector_id!r} is not restored")
        return True

    def refuse(self, row: str, reason: str) -> None:
        self.report.errors.append(f"{row}: {reason}")
        self.report.skipped += 1

    async def write(self, row: str, connector_id: str, act: Callable[[], Awaitable[RestoreListingOutcome]]) -> bool:
        """Write one row in a savepoint of its own and count it; a refused one is reported, ``False``."""
        try:
            async with self.conn.transaction():
                outcome = await act()
        except (ConnectorNameTakenError, ResolvedSecretError, DataError, IntegrityError) as exc:
            self.refuse(row, _refusal(exc))
            return False
        if outcome == "skipped_existing":
            self.report.details["skipped_existing"] += 1
            return True
        if outcome == "created":
            self.report.created += 1
        else:
            self.report.updated += 1
        self.changed.add(connector_id)
        return True

    async def connectors(self, rows: list[Any]) -> None:
        standing = {record.connector_id for record in await list_custom_connectors(conn=self.conn)}
        for given in rows:
            record = self.read(CustomConnectorRecord, "connector", "connector_id", given)
            if record is None:
                if isinstance(given, dict):
                    self.refused.add(str(given.get("connector_id")))
            elif not await self._connector(record, stands=record.connector_id in standing):
                self.refused.add(record.connector_id)

    async def _connector(self, record: CustomConnectorRecord, *, stands: bool) -> bool:
        row = f"connector {record.connector_id!r}"

        async def act() -> RestoreListingOutcome:
            if not stands:
                await create_custom_connector(self.conn, record)
                return "created"
            if not self.overwrite:
                return "skipped_existing"
            await replace_custom_connector(self.conn, record)
            return "updated"

        try:
            if self.overwrite or not stands:
                validated_declaration(record)
        except ValueError as exc:
            self.refuse(row, str(exc))
            return False
        return await self.write(row, record.connector_id, act)

    async def settings(self, rows: list[Any], seal: SettingsSeal) -> None:
        standing = {(row.connector_id, row.sub_service): row for row in await read_mounted_settings(conn=self.conn)}
        for given in rows:
            settings = self.read(MountedServerSettings, "settings of connector", "connector_id", given)
            if settings is not None:
                await self._settings(settings, standing.get((settings.connector_id, settings.sub_service)), seal)

    async def _settings(
        self, settings: MountedServerSettings, stored: MountedServerSettings | None, seal: SettingsSeal
    ) -> None:
        row = f"settings of connector {settings.connector_id!r}"
        if settings.sub_service is not None:
            row = f"{row}, server {settings.sub_service!r}"

        async def act() -> RestoreListingOutcome:
            if stored is not None and not self.overwrite:
                return "skipped_existing"
            await write_mounted_settings_on(self.conn, seal(settings, stored))
            return "created" if stored is None else "updated"

        if not self.left_out(row, settings.connector_id):
            await self.write(row, settings.connector_id, act)

    async def listings(self, rows: list[Any]) -> None:
        for given in rows:
            kept = self.read(KeptListing, "listing", "title", given)
            if kept is not None:
                await self._listing(kept)

    async def _listing(self, kept: KeptListing) -> None:
        row = f"listing {kept.title!r}"

        async def act() -> RestoreListingOutcome:
            [outcome] = await restore_listings([kept], overwrite=self.overwrite, conn=self.conn)
            return outcome

        if not self.left_out(row, kept.connector_id):
            await self.write(row, kept.connector_id, act)


async def import_connectors(payload: dict[str, Any], mode: ScheduleImportMode = "skip") -> BackupSectionReport:
    """Restore the section in one transaction, then mount each connector it wrote a row of on every worker.

    A connector is known by its ``connector_id``, settings by their server, a listing by its title: ``skip``
    leaves the one that stands untouched, ``overwrite`` replaces it. A row that is none, a connector its type
    refuses, settings that would store a secret in plain text and a row the store refuses are each reported;
    any other database error writes nothing.
    """
    for key in _LISTS:
        if not isinstance(payload.get(key), list):
            raise ValueError(f"the connectors section must hold {key!r} as a list")  # noqa: TRY004 - a malformed backup section is a bad value to its caller
    seal = await ConfigService.from_app().mounted_settings_seal("restore_connectors")
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
    ):
        restore = _Restore(conn, overwrite=mode == "overwrite")
        await restore.connectors(payload["connectors"])
        await restore.settings(payload["settings"], seal)
        await restore.listings(payload["listings"])
    report = section_report(restore.report)
    for connector_id in sorted(restore.changed):
        try:
            await remount_on_every_worker(connector_id)
        except Exception as exc:
            # The rows are committed: the failure is the section's, and the other connectors are still mounted.
            logger.warning("mounting the restored connector %r failed", connector_id, exc_info=True)
            report.errors.append(f"connector {connector_id!r} is restored, its servers not mounted: {error_text(exc)}")
    return report


__all__ = ["export_connectors", "import_connectors"]
