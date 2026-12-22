"""A REAL Postgres exercise of the administrator's one-record transfer: the rewrite with its row, then the tell.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

from typing import Any, LiteralString

import pytest
from tai42_contract.ownership import OwnerEndedError
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

from tai42_skeleton.access_control import backup as ac_backup
from tai42_skeleton.access_control import role_surface, roles, startup
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.operations import principals as principals_ops
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.ownership import completer, team_thing_transfer, team_things, tells, transfer_rows
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.owed_completion import FormerOwnerNotToldError
from tai42_skeleton.ownership.team_thing_refusals import PrincipalMissingError
from tai42_skeleton.ownership.team_thing_transfer import transfer_team_thing
from tai42_skeleton.ownership.transfer_rows import TransferRow

from .._identity_provider import install_sole_identity_provider
from ..access_control.conftest import SpyApiKeyProvider
from ._acts_world import ActsWorld, acts_world, add_deployment_principal, column, gadget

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
