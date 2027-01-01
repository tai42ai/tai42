"""The connector kind's registration: what it declares, a deployment with no database, and on real Postgres a change
of owner, an enable and a removal with the owner's account.

An integration test needs a live backend: set ``TAI42_SKELETON_REAL_PG=1``, point ``TAI_DATABASE_DEFAULT_PG_*`` at a
live Postgres and ``CONNECTOR_STORE_REDIS_URL`` at a Redis. Selected without them, it fails.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from importlib import import_module
from typing import Any

import pytest
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.ownership import OwnerRewrite, RecordOutOfReachError
from tai42_kit.clients.background_end import wait_for_background_ends

from tai42_skeleton.connectors import fleet
from tai42_skeleton.connectors.custom import store
from tai42_skeleton.connectors.custom.ownership import connector_registration

from ._connector_run import NOTHING, WHOLE, ConnectorRun, real_connector_run
from ._records import AT, custom_record

# Registers the owned record's type.
import_module("tai42_skeleton.connectors.types")


def test_the_kind_goes_with_its_owner_is_shared_at_its_route_and_is_listed_by_its_display_name() -> None:
    registration = connector_registration()

    assert registration.kind is CUSTOM_CONNECTOR_KIND
    assert registration.share_route == "/api/connectors/{connector_id}/share"
    assert registration.remove_with_owner is not None
    assert registration.told is None
    assert registration.label is not None
    assert registration.label(custom_record(display_name="Acme relay")) == "Acme relay"


async def test_a_deployment_with_no_database_holds_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "component_store_configured", lambda _component: False)
    registration = connector_registration()
    assert registration.remove_with_owner is not None

    assert await registration.list_by_owner("alice") == []
    assert await registration.remove_with_owner("alice", ["relay_0a1b2c3d"]) == ["relay_0a1b2c3d"]


@pytest.fixture
async def run(process_app_bound: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
    async def told(*_args: object, **_kwargs: object) -> dict[str, Any]:
        return {"op": "connector_changed"}

    monkeypatch.setattr(fleet, "broadcast", told)
    async with real_connector_run(monkeypatch, "the record and its client written together") as run:
        yield run


def _move(connector_id: str) -> OwnerRewrite:
    return OwnerRewrite(name=connector_id, owner="bob", transferred_by="admin", transferred_at=AT)


@pytest.mark.integration
async def test_a_change_of_owner_moves_the_record_whole_without_the_former_owner_s_client(run: ConnectorRun) -> None:
    record = await run.create()
    connection_id = await run.connect(record, "alice")
    registration = connector_registration()

    keyed = record.model_copy(update={"runs_as": "k-1", "runs_as_fingerprint": "fp"})
    await registration.rewrite_owner(_move(record.connector_id), keyed)

    moved = await run.stored(record)
    ownership = {"owner": "bob", "transferred_by": "admin", "transferred_at": AT, "runs_as": None}
    assert moved == record.model_copy(
        update={**ownership, "created_at": moved.created_at, "updated_at": moved.updated_at}
    )
    assert await run.client_ids(record) == {"registered"}
    assert await run.standing(record) == {**WHOLE, "clients": 1}
    assert (await run.facts(connection_id)).state == "connected"


@pytest.mark.integration
async def test_a_disable_and_a_share_keep_the_client(run: ConnectorRun) -> None:
    record = await run.create()
    registration = connector_registration()
    assert registration.write_sharing is not None

    await registration.write_enabled(record.connector_id, record, False)
    await registration.write_sharing(record.connector_id, await run.stored(record), None)

    held = await run.stored(record)
    assert (held.enabled, held.visibility) == (False, "private")
    assert await run.client_ids(record) == {"own-client", "registered"}


@pytest.mark.integration
async def test_a_write_of_a_connector_that_is_gone_is_out_of_reach(run: ConnectorRun) -> None:
    gone = custom_record(connector_id="gone_0a1b2c3d", name="gone")

    with pytest.raises(RecordOutOfReachError):
        await connector_registration().rewrite_owner(_move(gone.connector_id), gone)


@pytest.mark.integration
async def test_a_removal_with_the_account_deletes_the_owner_s_alone(run: ConnectorRun) -> None:
    own, others = await run.create(), await run.create(owner="bob")
    connection_id = await run.connect(own, "bob")
    registration = connector_registration()
    assert registration.remove_with_owner is not None

    asked = [own.connector_id, others.connector_id, "gone_0a1b2c3d"]
    assert set(await registration.remove_with_owner("alice", asked)) == {own.connector_id, "gone_0a1b2c3d"}
    await wait_for_background_ends()

    assert (await run.standing(own), await run.standing(others)) == (NOTHING, WHOLE)
    assert (await run.facts(connection_id)).state_text == "Relay does not exist (deleted)"
