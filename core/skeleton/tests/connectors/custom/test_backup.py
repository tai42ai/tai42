"""The ``connectors`` backup section on a REAL Postgres: what it writes back, what it leaves, and what it refuses alone.

The round trips need a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a
live Postgres. Selected without them, they fail.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import mcp.types
import pytest
from psycopg import AsyncConnection
from tai42_contract.app import tai42_app
from tai42_contract.backup import BackupSectionReport
from tai42_contract.connectors.types import CustomConnectorRecord
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.custom import backup
from tai42_skeleton.connectors.custom.backup import export_connectors, import_connectors
from tai42_skeleton.connectors.custom.store import (
    create_custom_connector,
    delete_custom_connector,
    read_custom_connector,
    replace_custom_connector,
)
from tai42_skeleton.connectors.store.listing_store import (
    KeptListing,
    forget_connector_listings,
    read_connector_listings,
    restore_listings,
)
from tai42_skeleton.connectors.store.mounted_settings_store import (
    MountedServerSettings,
    delete_mounted_settings,
    read_mounted_settings,
    write_mounted_settings,
)
from tai42_skeleton.db.discovery import SKELETON_COMPONENT

from ..._env_gated_tiers import require_real_pg
from ..._fakes.stored_settings import serve_stored_settings
from ..._platform_chains import apply_platform_chains
from ._records import custom_record

# Registers the types the records are of.
import_module("tai42_skeleton.connectors.types")

LISTED_AT = datetime(2026, 1, 2, tzinfo=UTC)
EMPTY: dict[str, Any] = {"connectors": [], "settings": [], "listings": []}


@pytest.mark.parametrize("key", list(EMPTY))
async def test_a_section_without_one_of_its_lists_is_refused(key: str) -> None:
    payload = {name: rows for name, rows in EMPTY.items() if name != key}

    with pytest.raises(ValueError, match=f"must hold '{key}' as a list"):
        await import_connectors(payload)


class _Run:
    """The rows of one test, every connector's name opening with ``name``."""

    def __init__(self, conn: AsyncConnection[Any], name: str) -> None:
        self.conn = conn
        self.name = name
        self.mounted: list[str] = []
        self.mount_failure: Callable[[str], Exception | None] = lambda connector_id: None

    async def remount(self, connector_id: str) -> None:
        self.mounted.append(connector_id)
        failure = self.mount_failure(connector_id)
        if failure is not None:
            raise failure

    def record(self, tail: str = "", *, hexes: str = "0a1b2c3d", **fields: Any) -> CustomConnectorRecord:
        name = f"{self.name}{tail}"
        return custom_record(connector_id=f"{name}_{hexes}", name=name, **fields)

    async def stored(self, record: CustomConnectorRecord) -> CustomConnectorRecord:
        async with self.conn.transaction():
            return await create_custom_connector(self.conn, record)

    async def exported(self) -> dict[str, Any]:
        """The section as its file holds it, this test's rows alone."""
        payload = json.loads(json.dumps(await export_connectors()))
        return {
            key: [row for row in rows if row["connector_id"].startswith(self.name)] for key, rows in payload.items()
        }

    async def emptied(self, *records: CustomConnectorRecord) -> None:
        ids = [record.connector_id for record in records]
        async with self.conn.transaction():
            for connector_id in ids:
                await delete_custom_connector(self.conn, connector_id)
                await forget_connector_listings(connector_id, conn=self.conn)
        await delete_mounted_settings(ids)


@pytest.fixture
async def run(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Run]:
    require_real_pg("the section's rows, their unique name and a savepoint per row")
    reset_all_settings()
    await apply_platform_chains()
    store = serve_stored_settings(monkeypatch, {"TOKEN": "tok-9f3a"})
    store.manifest = {"mcp": [], "studio_plugins": ["!ENV ${TOKEN}"]}
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(config=SimpleNamespace(config_manager=store)))
    name = f"c{uuid.uuid4().hex[:8]}"
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        run = _Run(conn, name)
        monkeypatch.setattr(backup, "remount_on_every_worker", run.remount)
        yield run
        async with conn.transaction():
            for table in ("custom_connectors", "mounted_server_settings", "managed_entry_listings"):
                await conn.execute(f"DELETE FROM {table} WHERE connector_id LIKE %s", (f"{name}%",))


def _settings(connector_id: str, sub_service: str | None = "default", **fields: Any) -> MountedServerSettings:
    return MountedServerSettings(connector_id=connector_id, sub_service=sub_service, **fields)


def _listing(connector_id: str, *tools: str) -> KeptListing:
    listed = [mcp.types.Tool(name=tool, inputSchema={"type": "object"}) for tool in tools]
    return KeptListing(title=connector_id, connector_id=connector_id, tools=listed, listed_at=LISTED_AT)


def _counts(report: BackupSectionReport) -> tuple[int, int, int, int]:
    return report.created, report.updated, report.skipped, report.details["skipped_existing"]


@pytest.mark.integration
async def test_the_section_writes_back_what_it_read(run: _Run) -> None:
    given = run.record(
        owner="bob", visibility="shared", shared_with=["alice"], enabled=False, prepared={"a.lock": "x==1"}
    )
    record = await run.stored(given)
    settings = _settings(
        record.connector_id,
        exclude=["drop"],
        extensions={"send": [["shorten", {"name": "say", "config": {"to": "en"}}]]},
    )
    await write_mounted_settings(settings)
    installed = _settings(f"{run.name}_installed", None, include=["read"])
    await write_mounted_settings(installed)
    listing = _listing(record.connector_id, "send", "drop")
    await restore_listings([listing], overwrite=False)
    payload = await run.exported()
    await run.emptied(record)
    await delete_mounted_settings([installed.connector_id])

    report = await import_connectors(payload)

    assert report.errors == []
    assert _counts(report) == (4, 0, 0, 0)
    restored = await read_custom_connector(record.connector_id)
    assert restored is not None
    assert restored == record.model_copy(update={"created_at": restored.created_at, "updated_at": restored.updated_at})
    assert restored.created_at > record.created_at
    assert await read_mounted_settings(record.connector_id) == [settings]
    assert await read_mounted_settings(installed.connector_id) == [installed]
    assert await read_connector_listings(record.connector_id) == [listing]
    assert run.mounted == sorted([record.connector_id, installed.connector_id])


@pytest.mark.integration
async def test_a_row_that_stands_is_left_or_replaced_by_the_mode(run: _Run) -> None:
    record = await run.stored(run.record())
    await write_mounted_settings(_settings(record.connector_id, exclude=["drop"]))
    await restore_listings([_listing(record.connector_id, "send")], overwrite=False)
    payload = await run.exported()
    edited = record.rewritten({"name": f"{run.name}_new", "display_name": "Status"})
    async with run.conn.transaction():
        edited = await replace_custom_connector(run.conn, edited)
    await write_mounted_settings(_settings(record.connector_id))
    await restore_listings([_listing(record.connector_id, "read")], overwrite=True)

    left = await import_connectors(payload, "skip")

    assert (left.errors, _counts(left)) == ([], (0, 0, 0, 3))
    assert await read_custom_connector(record.connector_id) == edited
    assert run.mounted == []

    replaced = await import_connectors(payload, "overwrite")

    assert (replaced.errors, _counts(replaced)) == ([], (0, 3, 0, 0))
    restored = await read_custom_connector(record.connector_id)
    assert restored is not None
    assert restored == record.model_copy(update={"updated_at": restored.updated_at})
    assert await read_mounted_settings(record.connector_id) == [_settings(record.connector_id, exclude=["drop"])]
    assert await read_connector_listings(record.connector_id) == [_listing(record.connector_id, "send")]
    assert run.mounted == [record.connector_id]


@pytest.mark.integration
async def test_a_connector_whose_name_is_held_is_refused_with_its_rows_and_the_rest_land(run: _Run) -> None:
    held, other = run.record(), run.record("_b")
    for record in (held, other):
        await run.stored(record)
        await write_mounted_settings(_settings(record.connector_id))
        await restore_listings([_listing(record.connector_id, "send")], overwrite=False)
    payload = await run.exported()
    await run.emptied(held, other)
    holder = await run.stored(run.record(hexes="ffffffff"))

    report = await import_connectors(payload)

    left_out = f"connector '{held.connector_id}' is not restored"
    assert report.errors == [
        f"connector '{held.connector_id}': {run.name} is taken by connector {run.name}",
        f"settings of connector '{held.connector_id}', server 'default': {left_out}",
        f"listing '{held.connector_id}': {left_out}",
    ]
    assert _counts(report) == (3, 0, 3, 0)
    assert await read_custom_connector(held.connector_id) is None
    assert await read_custom_connector(holder.connector_id) == holder
    assert await read_custom_connector(other.connector_id) is not None
    assert await read_mounted_settings(held.connector_id) == []
    assert await read_connector_listings(held.connector_id) == []
    assert run.mounted == [other.connector_id]


@pytest.mark.integration
async def test_each_row_that_cannot_be_written_is_reported_alone(run: _Run) -> None:
    good = run.record().model_dump(mode="json")
    typed = run.record("_typed", type="mcp-gone").model_dump(mode="json")
    nul = run.record("_nul", definition={"command": "uvx", "env": {"REGION": "a\x00b"}}).model_dump(mode="json")
    shapeless = {"connector_id": f"{run.name}_none", "name": "x"}
    payload = {
        "connectors": [typed, nul, shapeless, good],
        "settings": [{"connector_id": f"{run.name}_none", "sub_service": None}, {"sub_service": None}],
        "listings": [{"title": "cut"}],
    }

    report = await import_connectors(payload)

    assert _counts(report) == (1, 0, 6, 0)
    refused_type, refused_text, no_record, of_none, no_settings, no_listing = report.errors
    assert refused_type.startswith(
        f"connector '{typed['connector_id']}': connector {run.name}_typed: type mcp-gone is not"
    )
    assert refused_text == f"connector '{nul['connector_id']}': unsupported Unicode escape sequence"
    assert no_record.startswith(f"connector '{run.name}_none': ")
    assert of_none == f"settings of connector '{run.name}_none': connector '{run.name}_none' is not restored"
    assert no_settings.startswith("settings of connector None: ")
    assert no_listing.startswith("listing 'cut': ")
    assert await read_custom_connector(good["connector_id"]) is not None


@pytest.mark.integration
async def test_settings_that_hold_a_markers_value_in_plain_text_are_refused(run: _Run) -> None:
    def with_word(connector_id: str, word: str) -> dict[str, Any]:
        element = {"name": "say", "config": {"word": word}}
        return _settings(connector_id, extensions={"send": [[element]]}).model_dump(mode="json")

    plain, marked = f"{run.name}_a", f"{run.name}_b"
    payload = {**EMPTY, "settings": [with_word(plain, "tok-9f3a"), with_word(marked, "!ENV ${TOKEN}")]}

    report = await import_connectors(payload)

    [refusal] = report.errors
    assert refusal.startswith(f"settings of connector '{plain}', server 'default': ")
    assert "would store in plain text the value of TOKEN" in refusal
    assert "tok-9f3a" not in refusal
    assert _counts(report) == (1, 0, 1, 0)
    assert await read_mounted_settings(plain) == []
    [stored] = await read_mounted_settings(marked)
    assert stored.model_dump(mode="json") == with_word(marked, "!ENV ${TOKEN}")


@pytest.mark.integration
async def test_a_failed_mount_is_reported_and_the_other_connectors_are_mounted(run: _Run) -> None:
    first, second = run.record("_a"), run.record("_b")
    run.mount_failure = lambda connector_id: RuntimeError("no bus") if connector_id == first.connector_id else None

    report = await import_connectors(
        {**EMPTY, "connectors": [record.model_dump(mode="json") for record in (first, second)]}
    )

    assert report.errors == [f"connector '{first.connector_id}' is restored, its servers not mounted: no bus"]
    assert _counts(report) == (2, 0, 0, 0)
    assert run.mounted == [first.connector_id, second.connector_id]
    assert await read_custom_connector(first.connector_id) is not None
