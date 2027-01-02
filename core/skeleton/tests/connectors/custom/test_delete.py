"""The delete of a custom connector: on real Postgres and Redis everything made under it goes in one transaction and
every worker is told once it has committed; whoever may not delete it changes nothing.

An integration test needs a live backend: set ``TAI42_SKELETON_REAL_PG=1``, point ``TAI_DATABASE_DEFAULT_PG_*`` at a
live Postgres and ``CONNECTOR_STORE_REDIS_URL`` at a Redis. Selected without them, it fails.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import nullcontext
from importlib import import_module
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.media_formats import MediaConversionDeclare
from tai42_contract.ownership import RecordOutOfReachError
from tai42_kit.clients.background_end import wait_for_background_ends

from tai42_skeleton.app import instance
from tai42_skeleton.app.bus.ops import FleetOp
from tai42_skeleton.connectors import fleet
from tai42_skeleton.connectors.custom import delete, kept_names, ownership, removal
from tai42_skeleton.connectors.custom.delete import delete_connector
from tai42_skeleton.connectors.custom.kept_names import kept_tool_names
from tai42_skeleton.connectors.custom.store import read_custom_connector
from tai42_skeleton.media_formats.referees import media_conversion_referee
from tai42_skeleton.media_formats.store import conversions_naming, declare_conversion, remove_conversion

from ..._fakes.caller_identity import bound_caller_identity
from ..._fakes.ownership_check import every_role_reads_every_feature, set_ownership_gate
from ._connector_run import NOTHING, WHOLE, ConnectorRun, real_connector_run
from ._records import custom_record

# Registers the deleted record's type.
import_module("tai42_skeleton.connectors.types")


@pytest.fixture
def told(process_app_bound: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Each connector the workers were told of, with whether its record still stood then."""
    told: list[tuple[str, bool]] = []

    async def broadcast(
        op: FleetOp, targets: object, apply: Callable[[], Awaitable[Any]], **_: object
    ) -> dict[str, Any]:
        assert (op.op, targets) == ("connector_changed", None)
        connector_id = op.model_dump()["connector_id"]
        told.append((connector_id, await read_custom_connector(connector_id) is not None))
        return {"op": op.op}

    monkeypatch.setattr(fleet, "broadcast", broadcast)
    return told


@pytest.fixture
async def run(told: object, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ConnectorRun]:
    set_ownership_gate(monkeypatch, enable=False)
    async with real_connector_run(monkeypatch, "one transaction over every table a connector fills") as run:
        yield run


@pytest.mark.integration
async def test_the_delete_ends_everything_the_connector_made_and_nothing_of_another(
    run: ConnectorRun, told: list[tuple[str, bool]]
) -> None:
    gone, kept = await run.create(), await run.create(owner="bob")
    mine = await run.connect(gone, "alice")
    others = await run.connect(gone, "bob", visibility="shared")
    of_kept = await run.connect(kept, "alice")
    assert (await run.standing(gone), await run.standing(kept)) == (WHOLE, WHOLE)

    assert await delete_connector(gone.connector_id) == 2
    await wait_for_background_ends()

    assert (await run.standing(gone), await run.standing(kept)) == (NOTHING, WHOLE)
    for connection_id in (mine, others):
        ended = await run.facts(connection_id)
        assert (ended.state, ended.state_text) == ("revoked", "Relay does not exist (deleted)")
    assert (await run.facts(of_kept)).state == "connected"
    assert told == [(gone.connector_id, False)]
    with pytest.raises(RecordOutOfReachError):
        await delete_connector(gone.connector_id)


@pytest.mark.integration
async def test_a_delete_that_fails_leaves_everything_as_it_was_and_tells_nobody(
    run: ConnectorRun, told: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = await run.create()
    connection_id = await run.connect(record, "alice")

    async def lost(_conn: object, _connector_id: str) -> bool:
        raise ConnectionError("the database went away")

    monkeypatch.setattr(removal, "delete_custom_connector", lost)
    with pytest.raises(ConnectionError, match="the database went away"):
        await delete_connector(record.connector_id)

    assert await run.standing(record) == WHOLE
    assert (await run.facts(connection_id)).state == "connected"
    assert told == []


@pytest.mark.integration
async def test_the_overlay_of_a_tool_s_branches_goes_with_the_tool_s(
    run: ConnectorRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = await run.create(tools=("send", "send_later"))
    branch = f"{record.name}__send_later"
    monkeypatch.setattr(kept_names, "served_tool_names", lambda name, _listings: [f"{name}__send"])
    tools = SimpleNamespace(branches_of=lambda tool: [branch] if tool == f"{record.name}__send" else [])
    app = SimpleNamespace(tools=tools, tool_meta=instance.app.tool_meta, versioning=instance.app.versioning)
    monkeypatch.setattr(instance, "_app", app)

    assert await kept_tool_names(record) == [f"{record.name}__send", branch]
    await delete_connector(record.connector_id)

    assert await run.standing(record) == NOTHING


@pytest.mark.integration
async def test_a_conversion_that_names_a_tool_does_not_hold_the_delete_and_stays(run: ConnectorRun) -> None:
    record = await run.create()
    tool = f"{record.name}__send"
    declared = MediaConversionDeclare(
        from_format=f"application/x-{record.connector_id}", to_format="text/plain", tool=tool
    )
    stored = await declare_conversion(None, declared, file_argument="document", declared_by="root")
    assert stored is not None
    instance.app.tools.register_delete_referee(media_conversion_referee)
    try:
        assert list(await media_conversion_referee(frozenset({tool}))) == [tool]

        assert await delete_connector(record.connector_id) == 0

        assert await run.standing(record) == NOTHING
        assert await conversions_naming([tool]) == [stored]
    finally:
        instance.app._delete_referee_registry.reset()
        await remove_conversion(None, declared.from_format, declared.to_format, tool)


async def test_a_connector_out_of_the_caller_s_reach_is_not_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    every_role_reads_every_feature(monkeypatch)
    record = custom_record(visibility="shared", shared_with=["bob"])

    async def read(_connector_id: str) -> object:
        return record

    async def removed(_record: object) -> None:
        raise AssertionError("the connector was removed")

    monkeypatch.setattr(ownership, "read_custom_connector", read)
    monkeypatch.setattr(delete, "_remove", removed)
    monkeypatch.setattr("tai42_skeleton.ownership.owner_write.record_held", lambda _kind, _name: nullcontext())

    for caller in ("bob", "carol"):
        with bound_caller_identity(caller), pytest.raises(RecordOutOfReachError):
            await delete_connector(record.connector_id)
