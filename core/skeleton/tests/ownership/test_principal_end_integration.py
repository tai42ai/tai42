"""A REAL Postgres exercise of a principal's end: its refusals, its record, its steps, its re-point and its tells.

It is OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Without the opt-in the tests SKIP VISIBLY.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.accounts.errors import PrincipalEndRefusedError

from tai42_skeleton.access_control import roles
from tai42_skeleton.ownership import end_steps
from tai42_skeleton.ownership.completer import complete_once

from ._acts_world import ActsWorld, Keepsake, acting_as, acts_world, add_session, column, gadget, lapse_ends, link
from ._held import Held, lost_at

pytestmark = pytest.mark.integration

__all__ = ["acts_world"]


def _stock(world: ActsWorld) -> None:
    world.gadgets.records.update(
        {
            "g-private": gadget(world.maker),
            "g-fires": gadget(world.maker, shared=True, runs_as=world.maker),
            "g-admins": gadget(world.admin),
        }
    )
    world.links.records.update(
        {
            "c-private": link(world.maker),
            "c-refused": link(world.maker),
            "c-old": link(world.maker, state="revoked"),
            "c-shared": link(world.maker, shared=True),
        }
    )
    world.keepsakes["k-1"] = Keepsake(owner=world.maker)
    world.vendor_answers["c-refused"] = "failed"


async def test_a_disable_ends_what_the_principal_held_and_tells_its_administrator(acts_world: ActsWorld) -> None:
    world = acts_world
    _stock(world)
    live = await add_session(world.maker)
    ended = await add_session(world.maker, ended=True)

    with acting_as(world.admin):
        await roles.set_principal_disabled(world.maker, True)

    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is True
    assert await column("SELECT expiry_cause FROM sessions WHERE id = %s", live) == "account_ended"
    assert await column("SELECT expires_at <= now() FROM sessions WHERE id = %s", live) is True
    assert await column("SELECT kind FROM session_commands WHERE session_id = %s", live) == "expire"
    assert await column("SELECT expiry_cause FROM sessions WHERE id = %s", ended) == "lifetime"
    assert world.served == [live]
    assert sorted(world.revoked) == ["c-private", "c-refused"]
    assert world.links.records["c-shared"].owner == world.admin
    assert world.links.records["c-old"].owner == world.maker
    for name in ("g-private", "g-fires"):
        moved = world.gadgets.records[name]
        assert (moved.owner, moved.transferred_by) == (world.admin, world.admin)
        assert moved.transferred_at is not None
    assert world.keepsakes["k-1"].owner == world.maker
    assert world.told_to(world.admin) == [
        "Max's account was disabled. Expired: 1 sessions. Revoked: 2 connections (c-private, c-refused). "
        "Not revoked at the vendor, revoke there: c-refused. Passed to you: 1 connections, 2 gadgets "
        "(c-shared, g-private, g-fires). Need a key of yours to run as: g-fires (a route targeting a session, a "
        "session of yours too; one naming a connection, a connection of yours or the deployment's shared one too)."
    ]
    assert await column(
        "SELECT done_at IS NOT NULL AND administrator_told_at IS NOT NULL AND holder IS NULL "
        "FROM principal_ends WHERE principal = %s",
        world.maker,
    )


async def test_an_end_lists_a_whole_store_kind_with_one_read_of_its_store(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.links.records["c-private"] = link(world.maker)
    reads: list[str] = []
    read_all = world.links.read_all

    async def counted() -> list[tuple[str, Any]]:
        reads.append("links")
        return await read_all()

    monkeypatch.setattr(world.links, "read_all", counted)
    with acting_as(world.admin):
        await roles.set_principal_disabled(world.maker, True)

    assert world.revoked == ["c-private"]
    assert reads == ["links"]


async def test_the_re_enabled_principal_reads_one_notification_of_its_end(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    with acting_as(world.admin):
        await roles.set_principal_disabled(world.maker, True)
        await roles.set_principal_disabled(world.maker, False)

    await complete_once()
    await complete_once()

    told = world.told_to(world.maker)
    assert len(told) == 1
    assert told[0].startswith("Ada disabled your account at ")
    assert told[0].endswith(". Passed to Ada: 1 gadgets (g-private).")
    assert await column("SELECT owner_told_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker)
    assert world.gadgets.records["g-private"].owner == world.admin


async def test_a_removal_takes_the_personal_records_with_the_account(acts_world: ActsWorld) -> None:
    world = acts_world
    _stock(world)
    with acting_as(world.admin):
        await roles.delete_principal(world.maker, person=world.maker)

    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.maker) == 0
    assert sorted(world.removed) == ["c-old", "c-private", "c-refused"]
    assert "k-1" not in world.keepsakes
    text = world.told_to(world.admin)[0]
    assert text.startswith("Max's account was removed. ")
    assert "Removed with the account: 3 connections (c-private, c-refused, c-old), 1 keepsakes (k-1)." in text
    assert await column("SELECT kind FROM principal_ends WHERE principal = %s", world.maker) == "removed"


async def test_an_end_that_holds_nothing_writes_no_record(acts_world: ActsWorld) -> None:
    world = acts_world
    with acting_as(None):
        await roles.set_principal_disabled(world.maker, True)
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0
    assert world.told == []


async def test_an_end_nobody_can_receive_is_refused_with_nothing_written(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    with acting_as(None), pytest.raises(PrincipalEndRefusedError) as refused:
        await roles.set_principal_disabled(world.maker, True)

    assert str(refused.value) == f"principal {world.maker} holds 1 things and no administrator is bound to receive them"
    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is False
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0
    assert world.gadgets.records["g-private"].owner == world.maker


async def test_a_self_removal_holding_things_is_refused(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-own"] = gadget(world.second_admin)
    with acting_as(world.second_admin), pytest.raises(PrincipalEndRefusedError) as refused:
        await roles.delete_principal(world.second_admin)
    assert str(refused.value) == (
        f"principal {world.second_admin} holds 1 things and they would pass to nobody: another administrator removes it"
    )
    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.second_admin) == 1


async def test_a_self_disabled_administrator_passes_nothing_and_every_other_administrator_reads_it(
    acts_world: ActsWorld,
) -> None:
    world = acts_world
    world.gadgets.records["g-own"] = gadget(world.second_admin)
    world.links.records["c-own"] = link(world.second_admin)
    with acting_as(world.second_admin):
        await roles.set_principal_disabled(world.second_admin, True)

    assert world.gadgets.records["g-own"].owner == world.second_admin
    assert world.revoked == ["c-own"]
    assert world.told_to(world.admin) == ["Bea's account was disabled. Revoked: 1 connections (c-own)."]
    assert world.told_to(world.second_admin) == []


async def test_a_failed_step_leaves_the_record_to_the_completer(acts_world: ActsWorld) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    with acting_as(world.admin), pytest.raises(RuntimeError, match="vendor down"):
        await roles.set_principal_disabled(world.maker, True)

    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is True
    assert await column("SELECT done_at IS NULL FROM principal_ends WHERE principal = %s", world.maker)
    assert world.gadgets.records["g-private"].owner == world.maker

    world.failing.clear()
    await lapse_ends(world.maker)
    await complete_once()

    assert world.revoked == ["c-down"]
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column(
        "SELECT administrator_told_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker
    )


async def test_an_end_lost_after_its_revocations_is_completed_without_asking_the_vendor_again(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.links.records["c-refused"] = link(world.maker)
    world.vendor_answers["c-refused"] = "failed"
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = Held(end_steps.lock_owned_records)
    monkeypatch.setattr(end_steps, "lock_owned_records", held)

    async def end_the_maker() -> None:
        with acting_as(world.admin):
            await roles.set_principal_disabled(world.maker, True)

    await lost_at(held, end_the_maker())

    recorded = "SELECT revoked::text || '/' || (done_at IS NULL)::text FROM principal_ends WHERE principal = %s"
    assert await column(recorded, world.maker) == '[{"name": "c-refused", "vendor_revocation": "failed"}]/true'
    assert world.gadgets.records["g-private"].owner == world.maker
    await lapse_ends(world.maker)
    await complete_once()

    assert world.revoked == ["c-refused"]
    assert world.gadgets.records["g-private"].owner == world.admin
    assert world.told_to(world.admin) == [
        "Max's account was disabled. Revoked: 1 connections (c-refused). Not revoked at the vendor, revoke there: "
        "c-refused. Passed to you: 1 gadgets (g-private)."
    ]


async def test_a_disable_again_while_the_first_end_is_not_done_writes_no_second_record(acts_world: ActsWorld) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    with acting_as(world.admin), pytest.raises(RuntimeError, match="vendor down"):
        await roles.set_principal_disabled(world.maker, True)
    world.failing.clear()

    with acting_as(world.admin):
        await roles.set_principal_disabled(world.maker, True)

    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 1
    await lapse_ends(world.maker)
    await complete_once()
    assert world.told_to(world.admin) == [
        "Max's account was disabled. Revoked: 1 connections (c-down). Passed to you: 1 gadgets (g-private)."
    ]


async def test_an_ended_receiver_s_pending_receipts_re_point_to_the_administrator_ending_them(
    acts_world: ActsWorld,
) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    with acting_as(world.second_admin), pytest.raises(RuntimeError):
        await roles.set_principal_disabled(world.maker, True)
    with acting_as(world.admin):
        await roles.delete_principal(world.second_admin)

    record = (
        "SELECT administrator || '/' || administrator_name || '/' || performed_by FROM principal_ends "
        "WHERE principal = %s"
    )
    assert await column(record, world.maker) == f"{world.admin}/Ada/{world.second_admin}"
    world.failing.clear()
    await lapse_ends(world.maker)
    await complete_once()

    moved = world.gadgets.records["g-private"]
    assert (moved.owner, moved.transferred_by) == (world.admin, world.second_admin)
    assert world.told_to(world.admin)


async def test_an_enable_ends_an_act_not_done_and_its_steps_write_no_more(acts_world: ActsWorld) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    with acting_as(world.admin), pytest.raises(RuntimeError):
        await roles.set_principal_disabled(world.maker, True)
    with acting_as(world.admin):
        await roles.set_principal_disabled(world.maker, False)

    assert await column(
        "SELECT done_at IS NOT NULL AND holder IS NULL FROM principal_ends WHERE principal = %s", world.maker
    )
    world.failing.clear()
    await complete_once()

    assert world.gadgets.records["g-private"].owner == world.maker
    assert world.revoked == []
    told = world.told_to(world.maker)
    assert len(told) == 1
    assert told[0].endswith(". Nothing of yours passed to Ada.")


async def test_a_service_principal_s_end_is_read_by_the_administrators(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-bot"] = gadget(world.service)
    with acting_as(world.admin):
        await roles.set_principal_disabled(world.service, True)
        await roles.set_principal_disabled(world.service, False)
    await complete_once()

    told = [call for call in world.told if call["address"].principal == world.service]
    assert [call["address"].kind for call in told] == ["service"]
    assert told[0]["message"].startswith("Ada disabled nightly-bot's account at ")
    assert told[0]["message"].endswith(". Passed to Ada: 1 gadgets (g-bot).")


async def test_a_receiver_who_disabled_itself_reads_the_record_once_enabled_again(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.links.records["c-down"] = link(world.maker)
    world.failing.add("c-down")
    with acting_as(world.second_admin), pytest.raises(RuntimeError):
        await roles.set_principal_disabled(world.maker, True)
    with acting_as(world.second_admin):
        await roles.set_principal_disabled(world.second_admin, True)
    world.failing.clear()
    await lapse_ends(world.maker)
    await complete_once()

    assert world.gadgets.records["g-private"].owner == world.second_admin
    assert not [text for text in world.told_to(world.second_admin) if text.startswith("Max's")]
    with acting_as(world.admin):
        await roles.set_principal_disabled(world.second_admin, False)
    await complete_once()
    assert len([text for text in world.told_to(world.second_admin) if text.startswith("Max's")]) == 1


@pytest.mark.parametrize("remover", ["the-disabler", "another"])
async def test_a_removal_while_a_disable_is_not_done_and_the_disable_each_name_their_own_act_s_work(
    acts_world: ActsWorld, remover: str
) -> None:
    world = acts_world
    disabler = world.admin
    removed_by = disabler if remover == "the-disabler" else world.second_admin
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    with acting_as(disabler), pytest.raises(RuntimeError, match="vendor down"):
        await roles.set_principal_disabled(world.maker, True)
    world.failing.clear()

    with acting_as(removed_by):
        await roles.delete_principal(world.maker)
    await lapse_ends(world.maker)
    await complete_once()

    removal = (
        "Max's account was removed. Revoked: 1 connections (c-down). Removed with the account: 1 connections "
        "(c-down). Passed to you: 1 gadgets (g-private)."
    )
    told = [call["message"] for call in world.told]
    assert sorted(told) == sorted([removal, "Max's account was disabled."])
    assert world.told_to(removed_by).count(removal) == 1
    assert world.told_to(disabler).count("Max's account was disabled.") == 1


def _lost_at_the_pass_s_write(monkeypatch: pytest.MonkeyPatch) -> Held:
    """The end's worker held at its pass's fenced write, the pass's rewrites landed."""
    held = Held(end_steps.write_step_on, when=lambda *_args, done, **_kwargs: done)
    monkeypatch.setattr(end_steps, "write_step_on", held)
    return held


def _lost_at_the_revocations_write(monkeypatch: pytest.MonkeyPatch) -> Held:
    """The end's worker held at its revocations' fenced write, the vendor's revocation landed."""
    held = Held(end_steps.write_step_on, when=lambda _conn, row, *_args, **_kwargs: bool(row.revoked))
    monkeypatch.setattr(end_steps, "write_step_on", held)
    return held


async def _disable_the_maker(world: ActsWorld) -> None:
    with acting_as(world.admin):
        await roles.set_principal_disabled(world.maker, True)


async def test_a_removal_after_a_disable_s_worker_lost_after_its_pass_leaves_the_pass_named_by_the_disable(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.keepsakes["k-1"] = Keepsake(owner=world.maker)
    await lost_at(_lost_at_the_pass_s_write(monkeypatch), _disable_the_maker(world))
    assert world.gadgets.records["g-private"].owner == world.admin
    await lapse_ends(world.maker)

    with acting_as(world.admin):
        await roles.delete_principal(world.maker)
    await complete_once()

    assert sorted(world.told_to(world.admin)) == [
        "Max's account was disabled. Passed to you: 1 gadgets (g-private).",
        "Max's account was removed. Removed with the account: 1 keepsakes (k-1).",
    ]


async def test_a_removal_after_a_disable_s_worker_lost_after_its_revocation_leaves_the_revocation_named_by_the_disable(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.vendor_answers["c-down"] = "failed"
    await lost_at(_lost_at_the_revocations_write(monkeypatch), _disable_the_maker(world))
    assert world.links.records["c-down"].state == "revoked"
    await lapse_ends(world.maker)

    with acting_as(world.admin):
        await roles.delete_principal(world.maker)
    await complete_once()

    assert sorted(world.told_to(world.admin)) == [
        "Max's account was disabled. Revoked: 1 connections (c-down). Not revoked at the vendor, revoke there: c-down.",
        "Max's account was removed. Removed with the account: 1 connections (c-down).",
    ]
    assert world.revoked == ["c-down"]


async def test_an_enable_after_a_disable_s_worker_lost_after_its_pass_names_the_pass_in_both_tells(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    await lost_at(_lost_at_the_pass_s_write(monkeypatch), _disable_the_maker(world))
    await lapse_ends(world.maker)

    with acting_as(world.admin):
        await roles.set_principal_disabled(world.maker, False)
    await complete_once()

    assert world.told_to(world.admin) == ["Max's account was disabled. Passed to you: 1 gadgets (g-private)."]
    (told,) = world.told_to(world.maker)
    assert told.startswith("Ada disabled your account at ")
    assert told.endswith(". Passed to Ada: 1 gadgets (g-private).")
