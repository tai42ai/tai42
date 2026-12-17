"""A REAL Postgres exercise of an owner's write of its record interleaved with an administrator's act on it.

The owner's share, edit and upsert of a neutral team kind's record are made as a kind's doors
make them; the first of the two is held inside its block, the second run until it has finished
or waits on a lock, then the first goes on. Each decides on the record as the one before it left
it.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.service import FlowOperation
from tai42_contract.ownership import OwnedRecord, OwnerEndedError, OwnershipAct, RecordOutOfReachError

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.connectors.oauth.authorization import ResolvedAuthorization, ResolvedClient
from tai42_skeleton.operations.ownership_acts import kept_ownership, share_record, upserted_ownership
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.ownership import owners_write, standing, team_thing_transfer, team_things
from tai42_skeleton.ownership.team_thing_refusals import TeamThingOutOfReachError
from tai42_skeleton.ownership.team_thing_transfer import transfer_team_thing

from .._fakes.team_kinds import GADGETS, Gadget
from ._acts_world import ActsWorld, acting_as, acts_world, column, disable_the_maker, gadget, interleave
from ._held import Held

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]

_FEATURE = "gadgets"
_NAME = "g-private"
_CID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def owners(monkeypatch: pytest.MonkeyPatch, acts_world: ActsWorld) -> ActsWorld:
    """Access control on for the owner's write and the acts; every human principal of the world is a person's."""
    from tai42_skeleton.operations.limits.person import Person

    settings = AccessControlSettings(enable=True)
    for module in (check_module, standing, team_things):
        monkeypatch.setattr(module, "access_control_settings", lambda: settings)

    async def person_of(principal: str) -> Person:
        return Person(key=principal, principal_ids=(principal,))

    monkeypatch.setattr(team_things, "person_of_principal", person_of)
    acts_world.gadgets.records[_NAME] = gadget(acts_world.maker)
    return acts_world


Write = Callable[[OwnedRecord], Awaitable[None]]


def _store_write(world: ActsWorld) -> Write:
    async def write(record: OwnedRecord) -> None:
        world.gadgets.records[_NAME] = record

    return write


def _read(world: ActsWorld) -> Callable[[], Awaitable[OwnedRecord]]:
    async def read() -> OwnedRecord:
        record = world.gadgets.records.get(_NAME)
        if record is None:
            raise RecordOutOfReachError(GADGETS, _NAME)
        return record

    return read


async def _share(world: ActsWorld, write: Write) -> Any:
    with acting_as(world.maker):
        return await share_record(GADGETS, _NAME, "*", feature=_FEATURE, read=_read(world), write=write)


async def _edit(world: ActsWorld, write: Write) -> None:
    with acting_as(world.maker):
        async with owners_write(GADGETS, _NAME, OwnershipAct.EDIT, feature=_FEATURE, read=_read(world)) as record:
            await write(Gadget(**kept_ownership(record)))


async def _upsert(world: ActsWorld, write: Write) -> None:
    async def read() -> OwnedRecord | None:
        return world.gadgets.records.get(_NAME)

    with acting_as(world.maker):
        async with upserted_ownership(GADGETS, _NAME, feature=_FEATURE, read=read) as fields:
            await write(Gadget(**fields))


Door = Callable[[ActsWorld, Write], Awaitable[Any]]


async def _transfer(world: ActsWorld) -> Any:
    return await transfer_team_thing(world.admin, "gadgets", _NAME, None)


async def _disable(world: ActsWorld) -> Any:
    return await team_things.disable_team_thing(world.admin, "gadgets", _NAME)


async def _held_at_the_store_write(world: ActsWorld, door: Door, act: Callable[[ActsWorld], Awaitable[Any]]) -> Any:
    """The owner's write held at its store write, ``act`` run meanwhile; the act's answer."""
    held = Held(_store_write(world))
    written, acted = await interleave(held, door(world, held), lambda: act(world))
    assert not isinstance(written, BaseException), written
    return acted


@pytest.mark.parametrize("door", [_edit, _upsert], ids=["edit", "upsert"])
async def test_a_transfer_waiting_on_an_owner_s_write_moves_the_record_as_the_write_left_it(
    owners: ActsWorld, door: Door
) -> None:
    world = owners
    transferred = await _held_at_the_store_write(world, door, _transfer)

    assert not isinstance(transferred, BaseException), transferred
    assert world.gadgets.records[_NAME].owner == world.admin
    assert await column("SELECT former_owner FROM owner_transfers WHERE name = %s", _NAME) == world.maker


@pytest.mark.parametrize("door", [_edit, _upsert], ids=["edit", "upsert"])
async def test_a_disable_waiting_on_an_owner_s_write_lands_after_it(owners: ActsWorld, door: Door) -> None:
    world = owners
    disabled = await _held_at_the_store_write(world, door, _disable)

    assert not isinstance(disabled, BaseException), disabled
    record = world.gadgets.records[_NAME]
    assert (record.owner, record.enabled) == (world.maker, False)


@pytest.mark.parametrize("act", [_transfer, _disable], ids=["transfer", "disable"])
async def test_an_act_waiting_on_an_owner_s_share_finds_the_record_shared_and_out_of_its_reach(
    owners: ActsWorld, act: Callable[[ActsWorld], Awaitable[Any]]
) -> None:
    world = owners
    acted = await _held_at_the_store_write(world, _share, act)

    assert isinstance(acted, TeamThingOutOfReachError)
    record = world.gadgets.records[_NAME]
    assert (record.owner, record.enabled, record.shared_with) == (world.maker, True, "*")
    assert await column("SELECT count(*) FROM owner_transfers WHERE name = %s", _NAME) == 0


def _recording(world: ActsWorld, writes: list[OwnedRecord]) -> Write:
    store_write = _store_write(world)

    async def write(record: OwnedRecord) -> None:
        writes.append(record)
        await store_write(record)

    return write


@pytest.mark.parametrize("door", [_share, _edit, _upsert], ids=["share", "edit", "upsert"])
async def test_an_owner_s_write_waiting_on_a_transfer_is_refused_with_nothing_written(
    owners: ActsWorld, monkeypatch: pytest.MonkeyPatch, door: Door
) -> None:
    world = owners
    held = Held(team_thing_transfer.transfer_receiver)
    monkeypatch.setattr(team_thing_transfer, "transfer_receiver", held)
    writes: list[OwnedRecord] = []

    transferred, written = await interleave(held, _transfer(world), lambda: door(world, _recording(world, writes)))

    assert not isinstance(transferred, BaseException), transferred
    assert isinstance(written, RecordOutOfReachError)
    assert writes == []
    record = world.gadgets.records[_NAME]
    assert (record.owner, record.visibility) == (world.admin, "private")


@pytest.mark.parametrize("door", [_share, _edit, _upsert], ids=["share", "edit", "upsert"])
async def test_an_owner_s_write_waiting_on_a_disable_keeps_the_record_disabled(
    owners: ActsWorld, monkeypatch: pytest.MonkeyPatch, door: Door
) -> None:
    world = owners
    held = Held(team_things.another_makers_team_thing)
    monkeypatch.setattr(team_things, "another_makers_team_thing", held)

    disabled, written = await interleave(held, _disable(world), lambda: door(world, _store_write(world)))

    assert not isinstance(disabled, BaseException), disabled
    assert not isinstance(written, BaseException), written
    record = world.gadgets.records[_NAME]
    assert (record.owner, record.enabled) == (world.maker, False)


# -- the OAuth completion's write of a connection against its owner's end ----------------------------------


def _completing(
    world: ActsWorld, monkeypatch: pytest.MonkeyPatch, *, held_at_the_write: bool = False
) -> tuple[Callable[[], Awaitable[Any]], Held, list[str]]:
    """The reconnect completion of the maker's private connection over the world's connection store.

    Its store write is held where ``held_at_the_write``; each revocation of the answer's fresh grant
    is recorded in the list returned beside it.
    """
    from tai42_skeleton.connectors.providers import registry
    from tai42_skeleton.connectors.service import connection_service as service
    from tai42_skeleton.connectors.service.connection_service import complete

    from ..connectors.conftest import installed, make_oauth_descriptor, make_oauth_record
    from ..connectors.service.conftest import _flow, _token_response

    registry.reset_registry()
    registry.register_connector(installed(make_oauth_descriptor()))
    record = make_oauth_record(connection_id=_CID, owner=world.maker)
    world.links.records[_CID] = record

    async def load(connection_id: str, **_kwargs: Any) -> OwnedRecord:
        return world.links.records[connection_id]

    async def load_with_blob(connection_id: str, **_kwargs: Any) -> tuple[OwnedRecord, bytes]:
        return world.links.records[connection_id], b"as-read"

    @contextlib.asynccontextmanager
    async def unlocked(_connection_id: str) -> AsyncIterator[None]:
        yield

    async def persist(updated: OwnedRecord, **_kwargs: Any) -> None:
        world.links.records[_CID] = updated

    async def nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    fresh_grants_revoked: list[str] = []

    async def revoke_fresh_grant(*_args: Any) -> None:
        fresh_grants_revoked.append(_CID)

    monkeypatch.setattr(service, "load_record", load)
    monkeypatch.setattr(service, "load_record_with_blob", load_with_blob)
    monkeypatch.setattr(service, "connection_lock", unlocked)
    monkeypatch.setattr(service, "clear_refresh_cooldown", nothing)
    held = Held(persist, when=lambda *_args, **_kwargs: held_at_the_write)
    monkeypatch.setattr(complete, "_persist", held)
    monkeypatch.setattr(complete, "list_the_acts_entries", nothing)
    monkeypatch.setattr(complete, "_revoke_fresh_grant", revoke_fresh_grant)
    flow = _flow(operation=FlowOperation.RECONNECT, reconnect_cid=_CID).model_copy(update={"owner": world.maker})
    assert record.grant is not None
    grant = record.grant

    async def completion() -> Any:
        with acting_as(world.maker):
            return await complete._complete_reconnect_or_toggle(
                flow_state=flow,
                item="acme-item",
                descriptor=make_oauth_descriptor(),
                # Read only where the answer carries no expiry, or to revoke at the vendor: neither here.
                resolved=cast("ResolvedAuthorization", SimpleNamespace(guarded=False)),
                client=cast("ResolvedClient", SimpleNamespace()),
                token_resp=_token_response(access_token="fresh-at", refresh_token="fresh-rt"),
                grant=grant,
            )

    return completion, held, fresh_grants_revoked


def _stored_connection(world: ActsWorld) -> ConnectionRecord:
    stored = world.links.records[_CID]
    assert isinstance(stored, ConnectionRecord)
    return stored


async def test_a_disable_waiting_on_an_oauth_completion_revokes_the_connection_it_wrote(
    owners: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = owners
    completion, held, _fresh_grants_revoked = _completing(world, monkeypatch, held_at_the_write=True)

    completed, disabled = await interleave(held, completion(), lambda: disable_the_maker(world))

    assert not isinstance(completed, BaseException), completed
    assert not isinstance(disabled, BaseException), disabled
    assert world.revoked == [_CID]
    revoked = _stored_connection(world)
    assert revoked.state == "revoked"
    assert revoked.refresh_token is not None
    assert revoked.refresh_token.get_secret_value() == "fresh-rt"


async def test_an_oauth_completion_after_its_owner_s_disable_is_refused_and_the_connection_stays_revoked(
    owners: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = owners
    completion, _held, fresh_grants_revoked = _completing(world, monkeypatch)
    await disable_the_maker(world)

    with pytest.raises(OwnerEndedError):
        await completion()

    assert fresh_grants_revoked == []
    assert world.revoked == [_CID]
    revoked = _stored_connection(world)
    assert revoked.state == "revoked"
    assert revoked.refresh_token is not None
    assert revoked.refresh_token.get_secret_value() == "refresh-tok"
