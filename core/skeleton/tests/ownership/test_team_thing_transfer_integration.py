"""A REAL Postgres exercise of the administrator's one-record transfer: the rewrite with its row, then the tell.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from contextlib import AbstractAsyncContextManager
from typing import Any, LiteralString

import pytest
from tai42_contract.ownership import OwnedRecord, OwnerEndedError, OwnershipAct, RecordOutOfReachError
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests._store_sql import execute_store_sql

from tai42_skeleton.access_control import backup as ac_backup
from tai42_skeleton.access_control import role_surface, roles, startup
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.app import instance
from tai42_skeleton.operations import principals as principals_ops
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.ownership import completer, team_thing_transfer, team_things, tells, transfer_rows, transfer_settle
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.owed_completion import FormerOwnerNotToldError
from tai42_skeleton.ownership.owner_write import owners_write
from tai42_skeleton.ownership.team_thing_refusals import PrincipalMissingError
from tai42_skeleton.ownership.team_thing_transfer import transfer_team_thing
from tai42_skeleton.ownership.transfer_rows import TransferRow
from tai42_skeleton.storage.kind_registration import stored_file_registration
from tai42_skeleton.storage.ownership import (
    FILE_KIND,
    PostgresStoredFileOwnership,
    StoredFileOwnership,
)
from tai42_skeleton.storage.stored_files import delete_stored_file

from .._fakes.bus import FakeBus
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import install_stored_file_ownership
from .._fakes.team_kinds import GADGETS
from .._identity_provider import install_sole_identity_provider
from ..access_control.conftest import SpyApiKeyProvider
from ._acts_world import ActsWorld, acts_world, add_deployment_principal, column, gadget
from ._held import Held, lost_at

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]


@pytest.fixture
def receivers(monkeypatch: pytest.MonkeyPatch, acts_world: ActsWorld) -> ActsWorld:
    """Every human principal of the world is a person's; the service principal is no one's."""
    from tai42_skeleton.access_control.settings import AccessControlSettings
    from tai42_skeleton.operations.limits.person import Person

    async def person_of(principal: str) -> Person:
        key = None if principal == acts_world.service else principal
        return Person(key=key, principal_ids=(principal,))

    monkeypatch.setattr(team_things, "person_of_principal", person_of)
    monkeypatch.setattr(team_things, "access_control_settings", lambda: AccessControlSettings(enable=True))
    return acts_world


async def test_a_transfer_lands_with_its_row_and_tells_the_former_owner(receivers: ActsWorld) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)

    moved = await transfer_team_thing(world.admin, "gadgets", "g-private", world.second_admin)

    record = world.gadgets.records["g-private"]
    assert (record.owner, record.transferred_by, record.transferred_at) == (
        world.second_admin,
        world.admin,
        moved.transferred_at,
    )
    assert (moved.owner, moved.transferred_by, moved.enabled) == (world.second_admin, world.admin, True)
    assert world.told_to(world.maker) == [
        f"Ada transferred your gadget g-private to Bea at {moved.transferred_at.isoformat()}."
    ]
    assert (
        await column(
            "SELECT former_owner_name || '/' || owner_name || '/' || transferred_by_name FROM owner_transfers "
            "WHERE former_owner = %s",
            world.maker,
        )
        == "Max/Bea/Ada"
    )
    assert await column(
        "SELECT told_at IS NOT NULL AND holder IS NULL FROM owner_transfers WHERE former_owner = %s", world.maker
    )


async def test_a_transfer_with_no_receiver_goes_to_the_administrator(receivers: ActsWorld) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    moved = await transfer_team_thing(world.admin, "gadgets", "g-private", None)
    assert moved.owner == world.admin


async def test_a_transfer_to_an_ended_principal_is_refused_with_nothing_written(receivers: ActsWorld) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    await execute_store_sql(
        "UPDATE access_control_principals SET disabled = true WHERE user_id = %s", (world.second_admin,)
    )

    with pytest.raises(OwnerEndedError):
        await transfer_team_thing(world.admin, "gadgets", "g-private", world.second_admin)

    assert world.gadgets.records["g-private"].owner == world.maker
    assert await column("SELECT count(*) FROM owner_transfers WHERE former_owner = %s", world.maker) == 0


_CALLER_ENDED: dict[str, tuple[LiteralString, type[Exception]]] = {
    "removed": ("DELETE FROM access_control_principals WHERE user_id = %s", PrincipalMissingError),
    "disabled": ("UPDATE access_control_principals SET disabled = true WHERE user_id = %s", OwnerEndedError),
}


@pytest.mark.parametrize("ended", sorted(_CALLER_ENDED))
async def test_a_caller_ended_after_its_bind_is_refused_as_its_standing_changed_with_nothing_written(
    receivers: ActsWorld, ended: str
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    end_the_caller, refused_as_receiver = _CALLER_ENDED[ended]
    await execute_store_sql(end_the_caller, (world.second_admin,))

    with pytest.raises(PermissionDeniedError, match=r"^access denied: principal standing changed during the request$"):
        await transfer_team_thing(world.second_admin, "gadgets", "g-private", world.admin)
    with pytest.raises(refused_as_receiver):
        await transfer_team_thing(world.second_admin, "gadgets", "g-private", None)

    assert world.gadgets.records["g-private"].owner == world.maker
    assert await column("SELECT count(*) FROM owner_transfers WHERE former_owner = %s", world.maker) == 0


async def test_a_tell_that_fails_answers_503_and_the_completer_tells_from_the_row(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    recorded = tells.record_notification

    async def down(message: str, **fields: Any) -> dict[str, Any]:
        raise ConnectionError("feed store down")

    monkeypatch.setattr(tells, "record_notification", down)
    with pytest.raises(FormerOwnerNotToldError) as refused:
        await transfer_team_thing(world.admin, "gadgets", "g-private", None)

    assert str(refused.value) == (
        f"gadget g-private is {world.admin}'s now; its former owner is not yet told: feed store down"
    )
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column("SELECT told_at IS NULL FROM owner_transfers WHERE former_owner = %s", world.maker)

    monkeypatch.setattr(tells, "record_notification", recorded)
    await execute_store_sql(
        "UPDATE owner_transfers SET lease_until = now() - interval '1 second' WHERE former_owner = %s", (world.maker,)
    )
    await complete_once()

    assert len(world.told_to(world.maker)) == 1
    assert await column("SELECT told_at IS NOT NULL FROM owner_transfers WHERE former_owner = %s", world.maker)


async def test_a_told_write_that_fails_answers_503_and_the_completer_tells_again_under_the_same_id(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)

    mark = team_thing_transfer.mark_transfer_told

    async def down(_row_id: str, _holder: str) -> bool:
        raise ConnectionError("transfer store down")

    monkeypatch.setattr(team_thing_transfer, "mark_transfer_told", down)
    with pytest.raises(FormerOwnerNotToldError) as refused:
        await transfer_team_thing(world.admin, "gadgets", "g-private", None)

    assert str(refused.value) == (
        f"gadget g-private is {world.admin}'s now; its former owner is not yet told: transfer store down"
    )
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column("SELECT told_at IS NULL FROM owner_transfers WHERE former_owner = %s", world.maker)

    monkeypatch.setattr(team_thing_transfer, "mark_transfer_told", mark)
    await execute_store_sql(
        "UPDATE owner_transfers SET lease_until = now() - interval '1 second' WHERE former_owner = %s", (world.maker,)
    )
    await complete_once()

    assert await column("SELECT told_at IS NOT NULL FROM owner_transfers WHERE former_owner = %s", world.maker)
    told = [call["notification_id"] for call in world.told if call["address"].principal == world.maker]
    assert len(told) == 2
    assert len(set(told)) == 1


async def test_a_transfer_whose_tell_fails_past_its_lease_is_taken_once_a_pass(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)

    async def down_past_the_lease(message: str, **fields: Any) -> dict[str, Any]:
        await execute_store_sql(
            "UPDATE owner_transfers SET lease_until = now() - interval '1 second' WHERE former_owner = %s",
            (world.maker,),
        )
        raise ConnectionError("feed store down")

    monkeypatch.setattr(tells, "record_notification", down_past_the_lease)
    with pytest.raises(FormerOwnerNotToldError):
        await transfer_team_thing(world.admin, "gadgets", "g-private", None)
    taken: list[str] = []
    take = transfer_rows.take_untold_transfer

    async def counted(holder: str, passed: list[str]) -> TransferRow | None:
        row = await take(holder, passed)
        if row is not None:
            assert row.id not in taken, "the pass took one transfer twice"
            taken.append(row.id)
        return row

    monkeypatch.setattr(completer, "take_untold_transfer", counted)
    await complete_once()

    assert len(taken) == 1
    assert await column("SELECT told_at IS NULL FROM owner_transfers WHERE former_owner = %s", world.maker)


async def test_a_service_principal_s_transfer_is_addressed_to_its_kind(receivers: ActsWorld) -> None:
    world = receivers
    world.gadgets.records["g-bot"] = gadget(world.service)
    moved = await transfer_team_thing(world.admin, "gadgets", "g-bot", None)
    told = [call for call in world.told if call["address"].principal == world.service]
    assert [call["address"].kind for call in told] == ["service"]
    assert told[0]["message"] == (
        f"Ada transferred nightly-bot's gadget g-bot to Ada at {moved.transferred_at.isoformat()}."
    )


async def test_a_deployment_owned_record_is_listed_and_transferred_naming_the_deployment_as_its_former_owner(
    receivers: ActsWorld,
) -> None:
    world = receivers
    await add_deployment_principal()
    world.gadgets.records["g-seeded"] = gadget("deployment")

    page = await team_things.list_team_things(world.admin, owners=["deployment"], kind="gadgets", after=None)
    moved = await transfer_team_thing(world.admin, "gadgets", "g-seeded", None)

    assert [(row.name, row.owner) for row in page.items] == [("g-seeded", "deployment")]
    assert (moved.owner, world.gadgets.records["g-seeded"].owner) == (world.admin, world.admin)
    assert (
        await column(
            "SELECT former_owner || '/' || former_owner_name || '/' || former_owner_kind FROM owner_transfers "
            "WHERE name = 'g-seeded'"
        )
        == "deployment/deployment/deployment"
    )
    told = [call for call in world.told if call["address"].principal == "deployment"]
    assert [call["address"].kind for call in told] == ["deployment"]
    assert told[0]["message"] == (f"Ada transferred your gadget g-seeded to Ada at {moved.transferred_at.isoformat()}.")


async def test_a_deployment_restored_with_access_control_off_has_its_owned_record_transferred(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A set-up deployment's archive restored into one without the deployment's own principal, access control off;
    # then, access control on, an administrator transfers a record the deployment owns.
    world = receivers
    install_sole_identity_provider(SpyApiKeyProvider())
    await add_deployment_principal()
    archive = await ac_backup.export_access_control()
    [archived] = [row for row in archive["principals"] if row["user_id"] == "deployment"]
    await execute_store_sql("DELETE FROM access_control_policies WHERE user_id = 'deployment'")
    await execute_store_sql("DELETE FROM access_control_principals WHERE user_id = 'deployment'")
    world.gadgets.records["g-seeded"] = gadget("deployment")
    with monkeypatch.context() as gate:
        gate.setenv("ACCESS_CONTROL_ENABLE", "false")
        reset_all_settings()
        report = await ac_backup.import_access_control({"principals": [archived]}, "skip")
        gate.setenv("ACCESS_CONTROL_ENABLE", "true")
        reset_all_settings()

        moved = await transfer_team_thing(world.admin, "gadgets", "g-seeded", None)
    reset_all_settings()

    assert report.errors == []
    assert (moved.owner, world.gadgets.records["g-seeded"].owner) == (world.admin, world.admin)
    assert (
        await column(
            "SELECT former_owner || '/' || former_owner_name || '/' || former_owner_kind FROM owner_transfers "
            "WHERE name = 'g-seeded'"
        )
        == "deployment/deployment/deployment"
    )


async def test_a_deployment_whose_principals_were_created_with_access_control_off_has_its_owned_record_transferred(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The roles stand from an earlier boot with access control on. With it off a principal is created and a record
    # made the deployment's; then the deployment boots with access control on.
    world = receivers
    created_off = f"{world.maker}-gate-off"
    await role_surface.seed_default_roles()
    try:
        with monkeypatch.context() as gate:
            gate.setenv("ACCESS_CONTROL_ENABLE", "false")
            reset_all_settings()
            await principals_ops.create_principal(created_off, "human", "Cy", roles.RESERVED_ADMIN_ROLE)
            world.gadgets.records["g-seeded"] = gadget("deployment")
            gate.setenv("ACCESS_CONTROL_ENABLE", "true")
            reset_all_settings()

            await startup.seed_deployment_principal()
            first = await access_control_store().create_first_principal(f"{world.maker}-owner", "human", "Owner")
            moved = await transfer_team_thing(world.admin, "gadgets", "g-seeded", None)
        reset_all_settings()
    finally:
        await execute_store_sql("DELETE FROM access_control_policies WHERE user_id = %s", (created_off,))
        await execute_store_sql("DELETE FROM access_control_principals WHERE user_id = %s", (created_off,))

    assert first is None
    assert (await roles.principal_roles([DEPLOYMENT_PRINCIPAL])) == {DEPLOYMENT_PRINCIPAL: roles.EDITOR_ROLE}
    assert (moved.owner, world.gadgets.records["g-seeded"].owner) == (world.admin, world.admin)
    assert (
        await column(
            "SELECT former_owner || '/' || former_owner_name || '/' || former_owner_kind FROM owner_transfers "
            "WHERE name = 'g-seeded'"
        )
        == "deployment/deployment/deployment"
    )


async def _lapse_transfers(former_owner: str) -> None:
    await execute_store_sql(
        "UPDATE owner_transfers SET lease_until = now() - interval '1 second' WHERE former_owner = %s", (former_owner,)
    )


async def _transfers_of(former_owner: str, state: LiteralString) -> int:
    counted: LiteralString = "SELECT count(*) FROM owner_transfers WHERE former_owner = %s AND "
    return int(await column(counted + state, former_owner))


async def test_a_transfer_whose_database_fails_once_the_record_moved_is_still_told(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    mark = transfer_settle.mark_transfer_landed_on

    async def down(_conn: Any, _row_id: str) -> None:
        raise ConnectionError("database down")

    monkeypatch.setattr(transfer_settle, "mark_transfer_landed_on", down)
    with pytest.raises(FormerOwnerNotToldError, match=r"its former owner is not yet told: database down$"):
        await transfer_team_thing(world.admin, "gadgets", "g-private", None)
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await _transfers_of(world.maker, "landed_at IS NULL") == 1

    monkeypatch.setattr(transfer_settle, "mark_transfer_landed_on", mark)
    await _lapse_transfers(world.maker)
    await complete_once()

    (told,) = world.told_to(world.maker)
    assert told.startswith("Ada transferred your gadget g-private to Ada at ")
    assert await _transfers_of(world.maker, "landed_at IS NOT NULL AND told_at IS NOT NULL") == 1


@pytest.mark.parametrize("landed", [False, True])
async def test_a_transfer_whose_record_s_store_fails_stands_only_where_the_record_moved(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    rewrite = world.gadgets.rewrite

    async def failing(name: str, as_read: OwnedRecord, new: OwnedRecord) -> None:
        if landed:
            await rewrite(name, as_read, new)
        raise ConnectionError("record store down")

    monkeypatch.setattr(world.gadgets, "rewrite", failing)
    if landed:
        await transfer_team_thing(world.admin, "gadgets", "g-private", None)
    else:
        with pytest.raises(ConnectionError, match=r"^record store down$"):
            await transfer_team_thing(world.admin, "gadgets", "g-private", None)

    assert world.gadgets.records["g-private"].owner == (world.admin if landed else world.maker)
    assert await _transfers_of(world.maker, "told_at IS NOT NULL") == int(landed)
    assert await _transfers_of(world.maker, "told_at IS NULL") == 0
    assert len(world.told_to(world.maker)) == int(landed)


@pytest.mark.parametrize("moved", [False, True])
async def test_a_transfer_whose_worker_was_lost_is_told_by_the_completer_only_where_the_record_moved(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    if moved:
        held = Held(transfer_settle.mark_transfer_landed_on)
        monkeypatch.setattr(transfer_settle, "mark_transfer_landed_on", held)
    else:
        held = Held(world.gadgets.rewrite)
        monkeypatch.setattr(world.gadgets, "rewrite", held)

    await lost_at(held, transfer_team_thing(world.admin, "gadgets", "g-private", None))
    assert await _transfers_of(world.maker, "landed_at IS NULL") == 1
    await _lapse_transfers(world.maker)
    await complete_once()

    assert world.gadgets.records["g-private"].owner == (world.admin if moved else world.maker)
    assert len(world.told_to(world.maker)) == int(moved)
    assert await _transfers_of(world.maker, "told_at IS NOT NULL") == int(moved)
    assert await _transfers_of(world.maker, "told_at IS NULL") == 0


@pytest.mark.parametrize("fails_late", [False, True], ids=["delete_ends", "delete_fails_after_the_removal"])
@pytest.mark.parametrize("cut", ["lost", "mark_fails"])
async def test_a_transfer_cut_before_its_landed_mark_survives_the_new_owner_s_delete_and_tells_the_former_owner(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch, cut: str, fails_late: bool
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    transfer = transfer_team_thing(world.admin, "gadgets", "g-private", None)
    with monkeypatch.context() as cutting:
        if cut == "lost":
            held = Held(transfer_settle.mark_transfer_landed_on)
            cutting.setattr(transfer_settle, "mark_transfer_landed_on", held)
            await lost_at(held, transfer)
        else:

            async def down(_conn: Any, _row_id: str) -> None:
                raise ConnectionError("database down")

            cutting.setattr(transfer_settle, "mark_transfer_landed_on", down)
            with pytest.raises(FormerOwnerNotToldError):
                await transfer
    assert await _transfers_of(world.maker, "landed_at IS NULL") == 1

    async def read() -> OwnedRecord:
        record = world.gadgets.records.get("g-private")
        if record is None:
            raise RecordOutOfReachError(GADGETS, "g-private")
        return record

    async def delete() -> None:
        async with owners_write(GADGETS, "g-private", OwnershipAct.DELETE, read=read):
            del world.gadgets.records["g-private"]
            if fails_late:
                raise ConnectionError("record store down after the removal")

    set_ownership_gate(monkeypatch, enable=True)
    with bound_caller_identity(world.admin):
        if fails_late:
            with pytest.raises(ConnectionError, match=r"^record store down after the removal$"):
                await delete()
        else:
            await delete()
    await _lapse_transfers(world.maker)
    await complete_once()

    (told,) = world.told_to(world.maker)
    assert told.startswith("Ada transferred your gadget g-private to Ada at ")
    assert await _transfers_of(world.maker, "told_at IS NOT NULL") == 1
    assert await _transfers_of(world.maker, "told_at IS NULL") == 0
    assert "g-private" not in world.gadgets.records


async def test_a_cut_transfer_its_record_does_not_show_is_left_by_the_owner_s_delete_and_deleted_by_the_completer(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    with monkeypatch.context() as cutting:
        held = Held(world.gadgets.rewrite)
        cutting.setattr(world.gadgets, "rewrite", held)
        await lost_at(held, transfer_team_thing(world.admin, "gadgets", "g-private", None))

    async def read() -> OwnedRecord:
        return world.gadgets.records["g-private"]

    set_ownership_gate(monkeypatch, enable=True)
    with bound_caller_identity(world.maker):
        async with owners_write(GADGETS, "g-private", OwnershipAct.DELETE, read=read):
            del world.gadgets.records["g-private"]
    assert await _transfers_of(world.maker, "landed_at IS NULL") == 1

    await _lapse_transfers(world.maker)
    await complete_once()

    assert await _transfers_of(world.maker, "true") == 0
    assert world.told_to(world.maker) == []


async def test_a_transfer_of_a_stored_file_in_flight_keeps_its_row_through_the_owner_s_delete_that_fails(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(instance.app, "_bus", FakeBus())
    files = install_stored_file_ownership(monkeypatch, PostgresStoredFileOwnership())
    registration = stored_file_registration()
    held = Held(registration.rewrite_owner)
    instance.app.ownership.register(dataclasses.replace(registration, rewrite_owner=held))
    name = f"it-{uuid.uuid4().hex[:12]}.txt"
    async with files.claim_or_hold(name, StoredFileOwnership(owner=world.maker)) as claim:
        assert not claim.records

    async def objects_store_down(records: AbstractAsyncContextManager[None]) -> None:
        async with records:
            raise ConnectionError("object store down")

    transfer = asyncio.ensure_future(transfer_team_thing(world.admin, FILE_KIND.key, name, None))
    try:
        await asyncio.wait_for(held.reached.wait(), WAIT_TIMEOUT_S)
        with bound_caller_identity(world.maker), pytest.raises(ConnectionError, match=r"^object store down$"):
            await asyncio.wait_for(delete_stored_file(name, objects_store_down), WAIT_TIMEOUT_S)
        assert await _transfers_of(world.maker, "landed_at IS NULL") == 1
        held.release()
        moved = await asyncio.wait_for(transfer, WAIT_TIMEOUT_S)

        record = await files.get(name)
        assert record is not None
        assert (moved.owner, record.owner, record.transferred_at) == (world.admin, world.admin, moved.transferred_at)
        assert await _transfers_of(world.maker, "landed_at IS NOT NULL AND told_at IS NOT NULL") == 1
        (told,) = world.told_to(world.maker)
        assert told.startswith(f"Ada transferred your file {name} to Ada at ")
    finally:
        held.release()
        await asyncio.gather(transfer, return_exceptions=True)
        await execute_store_sql("DELETE FROM stored_file_ownership WHERE resource_id = %s", (name,))


async def test_a_record_moved_again_after_a_lost_transfer_tells_each_former_owner(
    receivers: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = receivers
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = Held(transfer_settle.mark_transfer_landed_on)
    monkeypatch.setattr(transfer_settle, "mark_transfer_landed_on", held)
    await lost_at(held, transfer_team_thing(world.admin, "gadgets", "g-private", world.second_admin))

    await transfer_team_thing(world.admin, "gadgets", "g-private", None)
    await _lapse_transfers(world.maker)
    await complete_once()

    assert world.gadgets.records["g-private"].owner == world.admin
    (first,) = world.told_to(world.maker)
    assert first.startswith("Ada transferred your gadget g-private to Bea at ")
    (second,) = world.told_to(world.second_admin)
    assert second.startswith("Ada transferred your gadget g-private to Ada at ")
