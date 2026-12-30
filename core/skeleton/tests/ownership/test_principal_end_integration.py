"""A REAL Postgres exercise of a principal's end: its refusals, its record, its steps, its re-point and its tells.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, the tests fail.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from tai42_contract.access_control.models import AccessPolicy
from tai42_contract.accounts.errors import PrincipalEndRefusedError
from tai42_contract.sandbox import SandboxError, SandboxPolicy, SandboxSessionSpec
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

from tai42_skeleton.access_control import policy_version, principal_lifecycle
from tai42_skeleton.access_control.owed_completions import (
    EnforcementNotRefreshedError,
    OwnedKeysNotRevokedError,
    PolicyHistoryNotWrittenError,
)
from tai42_skeleton.access_control.principal_lifecycle import SkeletonAccountsAdminServices
from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard
from tai42_skeleton.app import instance
from tai42_skeleton.connectors.command_server.session_identity import command_session_labels, command_workspace_key
from tai42_skeleton.operations import principals as principals_door
from tai42_skeleton.operations._authority import Caller
from tai42_skeleton.ownership import completer, end_rows, end_steps, principal_end, tells
from tai42_skeleton.ownership.completer import complete_once
from tai42_skeleton.ownership.end_rows import EndRow, take_owed_end
from tai42_skeleton.ownership.holds import new_holder_token
from tai42_skeleton.ownership.owed_completion import PrincipalEndNotCompleteError, PrincipalEndNotToldError

from ..sandbox.in_memory_provider import InMemorySandbox
from ._acts_world import (
    ActsWorld,
    Keepsake,
    acting_as,
    acts_world,
    add_session,
    column,
    disable_the_maker,
    gadget,
    held_at_the_pass_s_lock,
    interleave,
    lapse_ends,
    link,
)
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

    await disable_the_maker(world)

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
        assert (moved.owner, moved.transferred_by, moved.runs_as) == (world.admin, world.admin, None)
        assert moved.transferred_at is not None
    assert world.keepsakes["k-1"].owner == world.maker
    assert world.told_to(world.admin) == [
        "Max's account was disabled. Expired: 1 sessions. Revoked: 2 connections (c-private, c-refused). "
        "Not revoked at the vendor, revoke there: c-refused. Passed to you: 1 connections, 2 gadgets "
        "(c-shared, g-private, g-fires)."
    ]
    assert await column(
        "SELECT done_at IS NOT NULL AND administrator_told_at IS NOT NULL AND holder IS NULL "
        "FROM principal_ends WHERE principal = %s",
        world.maker,
    )


async def test_an_end_reads_a_whole_store_kind_once_to_list_it_and_once_to_act_on_what_it_lists(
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
    await disable_the_maker(world)

    assert world.revoked == ["c-private"]
    assert reads == ["links", "links"]


async def test_the_re_enabled_principal_reads_one_notification_of_its_end(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    await disable_the_maker(world)
    with acting_as(world.admin):
        await principal_lifecycle.set_principal_disabled(world.maker, False)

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
        await principal_lifecycle.delete_principal(world.maker, "keep", person=world.maker)

    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.maker) == 0
    assert sorted(world.removed) == ["c-old", "c-private", "c-refused"]
    assert "k-1" not in world.keepsakes
    text = world.told_to(world.admin)[0]
    assert text.startswith("Max's account was removed. ")
    assert "Removed with the account: 3 connections (c-private, c-refused, c-old), 1 keepsakes (k-1)." in text
    assert await column("SELECT kind FROM principal_ends WHERE principal = %s", world.maker) == "removed"


@pytest.fixture
def sandbox(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch, ledger_redis: object, open_reach: None
) -> InMemorySandbox:
    """The world's sandbox provider, in memory."""
    provider = InMemorySandbox()
    provider.bind_policy(SandboxPolicy(egress="egress", isolation="container", scrub_transcript=False, durable=True))
    monkeypatch.setattr(instance.app._sandbox_holder, "_sandbox", provider)
    return provider


async def _command_sandbox(provider: InMemorySandbox, person: str, profile: str = "default") -> str:
    session = await provider.create_session(
        SandboxSessionSpec(
            image="registry.test/mcp@sha256:" + "a" * 64,
            workspace_key=command_workspace_key(person, profile),
            durability="persistent",
            home_path="/home/sandbox",
            ttl_seconds=1800,
            labels=command_session_labels(person, profile),
        )
    )
    return session.id


async def _sandboxes(provider: InMemorySandbox) -> set[str]:
    return {info.id for info in await provider.list_sessions()}


async def test_a_removal_ends_the_sandboxes_of_an_account_owning_nothing_else(
    acts_world: ActsWorld, sandbox: InMemorySandbox
) -> None:
    world = acts_world
    await _command_sandbox(sandbox, world.maker)
    await sandbox.sleep_session(await _command_sandbox(sandbox, world.maker, "small"))
    another_s = await _command_sandbox(sandbox, world.admin)
    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, None, person=world.maker)

    assert await _sandboxes(sandbox) == {another_s}
    assert set(sandbox.disks) == {command_workspace_key(world.admin, "default")}
    assert await column("SELECT done_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker)


async def test_a_disable_ends_no_sandbox(acts_world: ActsWorld, sandbox: InMemorySandbox) -> None:
    world = acts_world
    kept = await _command_sandbox(sandbox, world.maker)
    await disable_the_maker(world)
    assert await _sandboxes(sandbox) == {kept}
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0


async def test_a_removal_whose_sandbox_cannot_be_ended_leaves_it_to_the_completer(
    acts_world: ActsWorld, sandbox: InMemorySandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    await _command_sandbox(sandbox, world.maker)

    async def failing(*_: Any, **__: Any) -> None:
        raise SandboxError("the engine is down")

    with monkeypatch.context() as down:
        down.setattr(sandbox, "destroy_session", failing)
        with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError, match="the engine is down"):
            await principal_lifecycle.delete_principal(world.maker, None, person=world.maker)
    assert await column("SELECT done_at IS NULL FROM principal_ends WHERE principal = %s", world.maker)

    await lapse_ends(world.maker)
    await complete_once()
    assert await _sandboxes(sandbox) == set()
    assert await column("SELECT done_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker)


async def test_a_removal_of_an_account_with_a_sandbox_by_nobody_is_refused(
    acts_world: ActsWorld, sandbox: InMemorySandbox
) -> None:
    world = acts_world
    kept = await _command_sandbox(sandbox, world.maker)
    with acting_as(None), pytest.raises(PrincipalEndRefusedError, match="has 1 things to settle"):
        await principal_lifecycle.delete_principal(world.maker, None, person=world.maker)
    assert await _sandboxes(sandbox) == {kept}


async def test_an_end_that_holds_nothing_writes_no_record(acts_world: ActsWorld) -> None:
    world = acts_world
    with acting_as(None):
        await principal_lifecycle.set_principal_disabled(world.maker, True)
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0
    assert world.told == []


async def test_an_end_nobody_can_receive_is_refused_with_nothing_written(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    with acting_as(None), pytest.raises(PrincipalEndRefusedError) as refused:
        await principal_lifecycle.set_principal_disabled(world.maker, True)

    assert str(refused.value) == (
        f"the end of principal {world.maker} has 1 things to settle and no administrator is bound to perform it"
    )
    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is False
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0
    assert world.gadgets.records["g-private"].owner == world.maker


async def test_an_end_whose_performer_was_removed_while_it_waited_is_refused_with_nothing_written(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = Held(
        principal_end.list_principal_end,
        when=lambda _guard, principal, *_choice: principal == world.second_admin,
    )
    monkeypatch.setattr(principal_end, "list_principal_end", held)

    async def remove_the_performer() -> None:
        with acting_as(world.admin):
            await principal_lifecycle.delete_principal(world.second_admin, "keep")

    async def disable_as_the_performer() -> None:
        with acting_as(world.second_admin):
            await principal_lifecycle.set_principal_disabled(world.maker, True)

    removed, ended = await interleave(held, remove_the_performer(), disable_as_the_performer)

    assert not isinstance(removed, BaseException), removed
    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.second_admin) == 0
    assert isinstance(ended, PrincipalEndRefusedError), ended
    assert str(ended) == (
        f"the end of principal {world.maker} has 1 things to settle and no administrator is bound to perform it"
    )
    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is False
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0
    assert world.gadgets.records["g-private"].owner == world.maker


async def test_a_self_removal_holding_things_is_refused(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-own"] = gadget(world.second_admin)
    with acting_as(world.second_admin), pytest.raises(PrincipalEndRefusedError) as refused:
        await principal_lifecycle.delete_principal(world.second_admin, "keep")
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
        await principal_lifecycle.set_principal_disabled(world.second_admin, True)

    assert world.gadgets.records["g-own"].owner == world.second_admin
    assert world.revoked == ["c-own"]
    assert world.told_to(world.admin) == ["Bea's account was disabled. Revoked: 1 connections (c-own)."]
    assert world.told_to(world.second_admin) == []


async def test_a_failed_step_leaves_the_record_to_the_completer(acts_world: ActsWorld) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError) as refused:
        await principal_lifecycle.set_principal_disabled(world.maker, True)

    assert refused.value.status == 503
    assert (
        str(refused.value)
        == f"principal {world.maker} was disabled; its end is not yet complete: vendor down for c-down"
    )
    assert isinstance(refused.value.__cause__, RuntimeError)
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


async def _feed_down(message: str, **fields: Any) -> dict[str, Any]:
    raise ConnectionError("feed store down")


def _at_the_principals_door(
    monkeypatch: pytest.MonkeyPatch, world: ActsWorld, ended: Literal["disabled", "removed"]
) -> Callable[[], Awaitable[object]]:
    """The administrator's call ending the maker at the principals door: a ``disabled`` update or the delete."""

    async def administrator() -> Caller:
        return Caller(caller_id=world.admin, policy=AccessPolicy(scopes=["*"]), is_admin=True, owner_claim=None)

    async def unclaimed(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def end_the_maker() -> object:
        if ended == "disabled":
            return await principals_door.update_principal(world.maker, disabled=True)
        return await principals_door.delete_principal(world.maker, "keep")

    monkeypatch.setattr(principals_door, "resolve_caller", administrator)
    monkeypatch.setattr(principals_door, "_refuse_if_claimed", unclaimed)
    return end_the_maker


@pytest.mark.parametrize("ended", ["disabled", "removed"])
async def test_an_end_whose_tell_fails_answers_503_at_the_principals_door_and_the_completer_tells_from_the_record(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch, ended: Literal["disabled", "removed"]
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    recorded = tells.record_notification
    end_the_maker = _at_the_principals_door(monkeypatch, world, ended)
    monkeypatch.setattr(tells, "record_notification", _feed_down)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotToldError) as refused:
        await end_the_maker()

    assert refused.value.status == 503
    assert str(refused.value) == (
        f"principal {world.maker} was {ended}; administrator {world.admin} is not yet told: feed store down"
    )
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column(
        "SELECT done_at IS NOT NULL AND administrator_told_at IS NULL FROM principal_ends WHERE principal = %s",
        world.maker,
    )

    monkeypatch.setattr(tells, "record_notification", recorded)
    await lapse_ends(world.maker)
    await complete_once()

    assert len(world.told_to(world.admin)) == 1
    assert await column(
        "SELECT administrator_told_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker
    )


async def test_an_end_whose_tell_fails_raises_at_the_provider_s_call_and_the_completer_tells_from_the_record(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    recorded = tells.record_notification
    monkeypatch.setattr(tells, "record_notification", _feed_down)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotToldError) as refused:
        await SkeletonAccountsAdminServices().set_user_disabled(world.maker, True)

    assert refused.value.status == 503
    assert str(refused.value) == (
        f"principal {world.maker} was disabled; administrator {world.admin} is not yet told: feed store down"
    )
    assert isinstance(refused.value.__cause__, ConnectionError)
    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is True
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column(
        "SELECT done_at IS NOT NULL AND administrator_told_at IS NULL FROM principal_ends WHERE principal = %s",
        world.maker,
    )

    monkeypatch.setattr(tells, "record_notification", recorded)
    await lapse_ends(world.maker)
    await complete_once()

    assert len(world.told_to(world.admin)) == 1
    assert await column(
        "SELECT administrator_told_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker
    )


async def _database_down(*_args: Any, **_kwargs: Any) -> bool:
    raise ConnectionError("database down")


@pytest.mark.parametrize("ended", ["disabled", "removed"])
async def test_an_end_whose_told_write_fails_answers_503_at_the_principals_door_and_the_completer_tells_from_the_record(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch, ended: Literal["disabled", "removed"]
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    marked = end_steps.mark_administrator_told_on
    end_the_maker = _at_the_principals_door(monkeypatch, world, ended)
    monkeypatch.setattr(end_steps, "mark_administrator_told_on", _database_down)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError) as refused:
        await end_the_maker()

    assert refused.value.status == 503
    assert str(refused.value) == f"principal {world.maker} was {ended}; its end is not yet complete: database down"
    assert isinstance(refused.value.__cause__, ConnectionError)
    assert await column(
        "SELECT done_at IS NOT NULL AND administrator_told_at IS NULL FROM principal_ends WHERE principal = %s",
        world.maker,
    )

    monkeypatch.setattr(end_steps, "mark_administrator_told_on", marked)
    await lapse_ends(world.maker)
    await complete_once()

    assert await column(
        "SELECT administrator_told_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker
    )


async def test_an_end_whose_told_write_fails_raises_at_the_provider_s_call_and_the_completer_tells_from_the_record(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    marked = end_steps.mark_administrator_told_on
    monkeypatch.setattr(end_steps, "mark_administrator_told_on", _database_down)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError) as refused:
        await SkeletonAccountsAdminServices().set_user_disabled(world.maker, True)

    assert refused.value.status == 503
    assert str(refused.value) == f"principal {world.maker} was disabled; its end is not yet complete: database down"
    assert isinstance(refused.value.__cause__, ConnectionError)
    assert await column(
        "SELECT done_at IS NOT NULL AND administrator_told_at IS NULL FROM principal_ends WHERE principal = %s",
        world.maker,
    )

    monkeypatch.setattr(end_steps, "mark_administrator_told_on", marked)
    await lapse_ends(world.maker)
    await complete_once()

    assert await column(
        "SELECT administrator_told_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker
    )


async def test_a_removal_whose_tell_fails_raises_at_the_provider_s_call_and_the_completer_tells_from_the_record(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    recorded = tells.record_notification
    monkeypatch.setattr(tells, "record_notification", _feed_down)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotToldError) as refused:
        await SkeletonAccountsAdminServices().remove_policy(world.maker, "keep")

    assert refused.value.status == 503
    assert str(refused.value) == (
        f"principal {world.maker} was removed; administrator {world.admin} is not yet told: feed store down"
    )
    assert isinstance(refused.value.__cause__, ConnectionError)
    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.maker) == 0
    assert await column(
        "SELECT done_at IS NOT NULL AND administrator_told_at IS NULL FROM principal_ends WHERE principal = %s",
        world.maker,
    )

    monkeypatch.setattr(tells, "record_notification", recorded)
    await lapse_ends(world.maker)
    await complete_once()

    assert len(world.told_to(world.admin)) == 1


async def test_an_update_whose_disable_s_tell_fails_writes_its_display_name_before_it_answers_503(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    _at_the_principals_door(monkeypatch, world, "disabled")
    monkeypatch.setattr(tells, "record_notification", _feed_down)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotToldError) as refused:
        await principals_door.update_principal(world.maker, display_name="Bob", disabled=True)

    assert str(refused.value) == (
        f"principal {world.maker} was disabled; administrator {world.admin} is not yet told: feed store down"
    )
    assert await column("SELECT display_name FROM access_control_principals WHERE user_id = %s", world.maker) == "Bob"
    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is True


async def test_an_administrator_told_again_after_the_owner_s_tell_failed_reads_one_notification(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    recorded = tells.record_notification

    async def the_maker_s_feed_down(message: str, **fields: Any) -> dict[str, Any]:
        if fields["address"].principal == world.maker:
            raise ConnectionError("feed store down")
        return await recorded(message, **fields)

    monkeypatch.setattr(tells, "record_notification", _feed_down)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotToldError):
        await principal_lifecycle.set_principal_disabled(world.maker, True)
    monkeypatch.setattr(tells, "record_notification", recorded)
    with acting_as(world.admin):
        await principal_lifecycle.set_principal_disabled(world.maker, False)

    monkeypatch.setattr(tells, "record_notification", the_maker_s_feed_down)
    await lapse_ends(world.maker)
    await complete_once()
    assert await column(
        "SELECT administrator_told_at IS NULL AND owner_told_at IS NULL FROM principal_ends WHERE principal = %s",
        world.maker,
    )

    monkeypatch.setattr(tells, "record_notification", recorded)
    await lapse_ends(world.maker)
    await complete_once()

    to_the_administrator = [call for call in world.told if call["address"].principal == world.admin]
    assert len(to_the_administrator) == 2
    assert len({call["notification_id"] for call in to_the_administrator}) == 1
    assert len(world.told_to(world.maker)) == 1
    assert await column(
        "SELECT administrator_told_at IS NOT NULL AND owner_told_at IS NOT NULL FROM principal_ends "
        "WHERE principal = %s",
        world.maker,
    )


async def _redis_down(*_args: Any) -> None:
    raise ConnectionError("redis down")


def _policy_version_bumps(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each policy-version bump recorded."""
    bumped: list[str] = []

    async def bump() -> int:
        bumped.append("bumped")
        return len(bumped)

    monkeypatch.setattr(policy_version, "bump_policy_version", bump)
    return bumped


def _history_writes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each principal whose policy's version history is written, recorded."""
    written: list[str] = []

    async def write(user_id: str, _body: dict[str, Any]) -> bool:
        written.append(user_id)
        return True

    monkeypatch.setattr(principal_lifecycle, "ac_policy_store", lambda: SimpleNamespace(write=write))
    return written


async def test_a_disable_whose_policy_version_bump_fails_raises_unwritten_and_leaves_its_end_to_the_completer(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    written = _history_writes(monkeypatch)
    monkeypatch.setattr(policy_version, "bump_policy_version", _redis_down)
    with acting_as(world.admin), pytest.raises(EnforcementNotRefreshedError) as refused:
        await SkeletonAccountsAdminServices().set_user_disabled(world.maker, True)

    assert refused.value.status == 503
    assert (
        str(refused.value) == f"principal {world.maker} was disabled; its enforcement is not yet refreshed: redis down"
    )
    assert isinstance(refused.value.__cause__, ConnectionError)
    assert written == []
    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is True
    assert await column("SELECT done_at IS NULL FROM principal_ends WHERE principal = %s", world.maker)
    assert world.gadgets.records["g-private"].owner == world.maker

    await lapse_ends(world.maker)
    await complete_once()

    assert await column("SELECT done_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker)
    assert world.gadgets.records["g-private"].owner == world.admin


async def test_a_disable_whose_history_write_fails_raises_bumped_and_leaves_its_end_to_the_completer(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    bumped = _policy_version_bumps(monkeypatch)

    async def versioned_store_down(*_args: Any) -> bool:
        raise ConnectionError("versioned store down")

    monkeypatch.setattr(principal_lifecycle, "ac_policy_store", lambda: SimpleNamespace(write=versioned_store_down))
    with acting_as(world.admin), pytest.raises(PolicyHistoryNotWrittenError) as refused:
        await SkeletonAccountsAdminServices().set_user_disabled(world.maker, True)

    assert refused.value.status == 503
    assert str(refused.value) == (
        f"principal {world.maker} was disabled; its policy's version history is not yet written: versioned store down"
    )
    assert isinstance(refused.value.__cause__, ConnectionError)
    assert bumped == ["bumped"]
    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is True
    assert await column("SELECT done_at IS NULL FROM principal_ends WHERE principal = %s", world.maker)
    assert world.gadgets.records["g-private"].owner == world.maker

    await lapse_ends(world.maker)
    await complete_once()

    assert await column("SELECT done_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker)
    assert world.gadgets.records["g-private"].owner == world.admin


async def test_a_re_enable_whose_policy_version_bump_fails_raises_with_the_principal_enabled(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    await disable_the_maker(world)
    monkeypatch.setattr(policy_version, "bump_policy_version", _redis_down)
    with acting_as(world.admin), pytest.raises(EnforcementNotRefreshedError) as refused:
        await SkeletonAccountsAdminServices().set_user_disabled(world.maker, False)

    assert refused.value.status == 503
    assert (
        str(refused.value) == f"principal {world.maker} was enabled; its enforcement is not yet refreshed: redis down"
    )
    assert isinstance(refused.value.__cause__, ConnectionError)
    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is False


async def test_a_removal_whose_key_revocation_fails_raises_bumped_and_leaves_its_end_to_the_completer(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    bumped = _policy_version_bumps(monkeypatch)

    async def identity_provider_down(*_args: Any) -> None:
        raise RuntimeError("identity provider down")

    monkeypatch.setattr(principal_lifecycle, "revoke_owned_keys", identity_provider_down)
    with acting_as(world.admin), pytest.raises(OwnedKeysNotRevokedError) as refused:
        await SkeletonAccountsAdminServices().remove_policy(world.maker, "keep")

    assert refused.value.status == 503
    assert str(refused.value) == (
        f"principal {world.maker} was removed; its owned keys are not all revoked: identity provider down"
    )
    assert isinstance(refused.value.__cause__, RuntimeError)
    assert bumped == ["bumped"]
    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.maker) == 0
    assert await column("SELECT count(*) FROM access_control_policies WHERE user_id = %s", world.maker) == 0
    assert await column("SELECT done_at IS NULL FROM principal_ends WHERE principal = %s", world.maker)

    await lapse_ends(world.maker)
    await complete_once()

    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column(
        "SELECT done_at IS NOT NULL AND administrator_told_at IS NOT NULL FROM principal_ends WHERE principal = %s",
        world.maker,
    )


async def test_a_removal_whose_policy_version_bump_fails_raises_and_leaves_its_end_to_the_completer(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    monkeypatch.setattr(policy_version, "bump_policy_version", _redis_down)
    with acting_as(world.admin), pytest.raises(EnforcementNotRefreshedError) as refused:
        await SkeletonAccountsAdminServices().remove_policy(world.maker, "keep")

    assert refused.value.status == 503
    assert (
        str(refused.value) == f"principal {world.maker} was removed; its enforcement is not yet refreshed: redis down"
    )
    assert isinstance(refused.value.__cause__, ConnectionError)
    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.maker) == 0
    assert await column("SELECT done_at IS NULL FROM principal_ends WHERE principal = %s", world.maker)

    await lapse_ends(world.maker)
    await complete_once()

    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column("SELECT done_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker)


@pytest.mark.parametrize("ended", ["disabled", "removed"])
async def test_an_end_whose_step_fails_answers_503_at_the_principals_door_and_the_completer_completes_it(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch, ended: Literal["disabled", "removed"]
) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    end_the_maker = _at_the_principals_door(monkeypatch, world, ended)
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError) as refused:
        await end_the_maker()

    assert refused.value.status == 503
    assert (
        str(refused.value)
        == f"principal {world.maker} was {ended}; its end is not yet complete: vendor down for c-down"
    )
    assert world.gadgets.records["g-private"].owner == world.maker
    assert await column("SELECT done_at IS NULL FROM principal_ends WHERE principal = %s", world.maker)

    world.failing.clear()
    await lapse_ends(world.maker)
    await complete_once()

    assert world.revoked == ["c-down"]
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column("SELECT done_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker)


async def test_a_removal_whose_step_fails_raises_at_the_provider_s_call_and_the_completer_completes_it(
    acts_world: ActsWorld,
) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError) as refused:
        await SkeletonAccountsAdminServices().remove_policy(world.maker, "keep")

    assert refused.value.status == 503
    assert (
        str(refused.value)
        == f"principal {world.maker} was removed; its end is not yet complete: vendor down for c-down"
    )
    assert isinstance(refused.value.__cause__, RuntimeError)
    assert await column("SELECT count(*) FROM access_control_principals WHERE user_id = %s", world.maker) == 0
    assert await column("SELECT done_at IS NULL FROM principal_ends WHERE principal = %s", world.maker)

    world.failing.clear()
    await lapse_ends(world.maker)
    await complete_once()

    assert world.revoked == ["c-down"]
    assert world.gadgets.records["g-private"].owner == world.admin
    assert await column("SELECT done_at IS NOT NULL FROM principal_ends WHERE principal = %s", world.maker)


async def test_an_end_lost_after_its_revocations_is_completed_without_asking_the_vendor_again(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.links.records["c-refused"] = link(world.maker)
    world.vendor_answers["c-refused"] = "failed"
    world.gadgets.records["g-private"] = gadget(world.maker)
    await lost_at(held_at_the_pass_s_lock(monkeypatch), disable_the_maker(world))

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


def _lost_at_a_step_s_write(monkeypatch: pytest.MonkeyPatch, landed: Callable[[EndRow], bool]) -> Held:
    """The end's worker held at the fenced write of the first step whose row ``landed`` accepts."""
    held = Held(end_steps.write_step_on, when=lambda _conn, row, *_args, **_kwargs: landed(row))
    monkeypatch.setattr(end_steps, "write_step_on", held)
    return held


async def _completed_while_held(held: Held, act: Awaitable[Any], *principals: str) -> None:
    """Run ``act`` up to ``held``; the completer completes the lapsed record meanwhile; then the act goes on."""

    async def complete() -> None:
        await lapse_ends(*principals)
        await complete_once()

    acted, completed = await interleave(held, act, complete)
    assert acted is None, acted
    assert completed is None, completed


async def test_an_end_lost_after_its_expiries_is_completed_without_expiring_again(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    live = await add_session(world.maker)
    await lost_at(_lost_at_a_step_s_write(monkeypatch, lambda row: bool(row.expired)), disable_the_maker(world))
    expired_at = await column("SELECT expires_at FROM sessions WHERE id = %s", live)
    await lapse_ends(world.maker)
    await complete_once()

    assert await column("SELECT expires_at FROM sessions WHERE id = %s", live) == expired_at
    assert await column("SELECT array_agg(kind) FROM session_commands WHERE session_id = %s", live) == ["expire"]
    assert world.told_to(world.admin) == ["Max's account was disabled. Expired: 1 sessions."]


async def test_an_end_whose_connection_is_gone_before_its_revocation_tallies_nothing_of_it(
    acts_world: ActsWorld,
) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError, match="vendor down"):
        await principal_lifecycle.set_principal_disabled(world.maker, True)
    del world.links.records["c-down"]
    await lapse_ends(world.maker)
    await complete_once()

    assert world.revoked == []
    assert world.told_to(world.admin) == ["Max's account was disabled. Passed to you: 1 gadgets (g-private)."]


async def test_a_removal_lost_after_its_removals_is_completed_without_removing_again(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.links.records["c-1"] = link(world.maker)

    async def remove_the_maker() -> None:
        with acting_as(world.admin):
            await principal_lifecycle.delete_principal(world.maker, "keep")

    landed = _lost_at_a_step_s_write(monkeypatch, lambda row: bool(row.removed_with_account))
    await lost_at(landed, remove_the_maker())
    await lapse_ends(world.maker)
    await complete_once()

    assert world.removed == ["c-1"]
    assert world.told_to(world.admin) == [
        "Max's account was removed. Revoked: 1 connections (c-1). Removed with the account: 1 connections (c-1)."
    ]


async def test_a_worker_whose_record_was_completed_before_its_step_read_it_writes_nothing(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.links.records["c-1"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    held = Held(end_steps.read_end_on)
    monkeypatch.setattr(end_steps, "read_end_on", held)

    await _completed_while_held(held, disable_the_maker(world), world.maker)

    assert world.revoked == ["c-1"]
    assert world.told_to(world.admin) == [
        "Max's account was disabled. Revoked: 1 connections (c-1). Passed to you: 1 gadgets (g-private)."
    ]


async def test_a_worker_whose_hold_was_lost_in_a_step_before_the_pass_passes_nothing(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.links.records["c-1"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    passes: list[str] = []
    pass_things = end_steps._pass_things

    async def passing(row: EndRow, share: SharedPrincipalGuard) -> EndRow:
        passes.append(row.id)
        return await pass_things(row, share)

    monkeypatch.setattr(end_steps, "_pass_things", passing)
    held = _lost_at_a_step_s_write(monkeypatch, lambda row: bool(row.revoked))

    await _completed_while_held(held, disable_the_maker(world), world.maker)

    assert len(passes) == 1
    assert world.revoked == ["c-1"]
    assert world.gadgets.records["g-private"].owner == world.admin
    assert world.told_to(world.admin) == [
        "Max's account was disabled. Revoked: 1 connections (c-1). Passed to you: 1 gadgets (g-private)."
    ]


async def test_a_step_that_outlasts_the_lease_keeps_its_hold_and_no_other_worker_takes_the_record(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    world.links.records["c-1"] = link(world.maker)
    held = Held(end_steps.revoke_connection)
    monkeypatch.setattr(end_steps, "revoke_connection", held)
    act = asyncio.ensure_future(disable_the_maker(world))
    await asyncio.wait_for(held.reached.wait(), WAIT_TIMEOUT_S)
    first_lease = await column("SELECT lease_until FROM principal_ends WHERE principal = %s", world.maker)

    async def first_lease_passed() -> bool:
        return bool(await column("SELECT now() > %s", first_lease))

    await poll_until(first_lease_passed)
    taken = await take_owed_end(new_holder_token(), [])
    held.release()
    await act

    assert taken is None
    assert world.revoked == ["c-1"]
    assert world.told_to(world.admin) == ["Max's account was disabled. Revoked: 1 connections (c-1)."]


async def test_an_end_waiting_its_turn_in_a_pass_is_never_told_under_another_worker_s_hold(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    world.links.records["c-1"] = link(world.maker)
    world.gadgets.records["g-bot"] = gadget(world.service)
    world.failing.add("c-1")
    recorded = tells.record_notification
    with acting_as(world.admin):
        with pytest.raises(PrincipalEndNotCompleteError, match="vendor down"):
            await principal_lifecycle.set_principal_disabled(world.maker, True)
        monkeypatch.setattr(tells, "record_notification", _feed_down)
        with pytest.raises(PrincipalEndNotToldError, match="feed store down"):
            await principal_lifecycle.set_principal_disabled(world.service, True)
    monkeypatch.setattr(tells, "record_notification", recorded)
    world.failing.clear()
    await lapse_ends(world.maker, world.service)
    held = Held(end_steps.revoke_connection)
    monkeypatch.setattr(end_steps, "revoke_connection", held)
    passing = asyncio.ensure_future(complete_once())
    await asyncio.wait_for(held.reached.wait(), WAIT_TIMEOUT_S)
    reached = await column("SELECT now()")

    async def one_lease_passed() -> bool:
        return bool(await column("SELECT now() > %s + interval '1 second'", reached))

    await poll_until(one_lease_passed)
    other = new_holder_token()
    taken = await column(
        "UPDATE principal_ends SET holder = %s, lease_until = now() + interval '1 hour' "
        "WHERE principal = %s AND (holder IS NULL OR lease_until < now()) RETURNING principal",
        other,
        world.service,
    )
    held.release()
    await passing

    assert taken == world.service
    assert [call["message"] for call in world.told] == ["Max's account was disabled. Revoked: 1 connections (c-1)."]
    assert await column(
        "SELECT holder = %s AND administrator_told_at IS NULL FROM principal_ends WHERE principal = %s",
        other,
        world.service,
    )


async def test_a_self_ended_record_with_no_enabled_reader_is_taken_once_a_pass(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its tell finds no enabled administrator and releases the hold while the record stays owed: the pass
    # takes it once, never again, and ends.
    world = acts_world
    world.links.records["c-own"] = link(world.second_admin)
    recorded = tells.record_notification
    monkeypatch.setattr(tells, "record_notification", _feed_down)
    with acting_as(world.second_admin), pytest.raises(PrincipalEndNotToldError, match="feed store down"):
        await principal_lifecycle.set_principal_disabled(world.second_admin, True)
    monkeypatch.setattr(tells, "record_notification", recorded)
    await column(
        "UPDATE access_control_principals SET disabled = true WHERE user_id = %s RETURNING user_id", world.admin
    )
    await lapse_ends(world.second_admin)
    taken: list[str] = []
    take = end_rows.take_owed_end

    async def counted(holder: str, passed: list[str]) -> EndRow | None:
        row = await take(holder, passed)
        if row is not None:
            assert row.principal not in taken, "the pass took one record twice"
            taken.append(row.principal)
        return row

    monkeypatch.setattr(completer, "take_owed_end", counted)
    await complete_once()

    assert taken == [world.second_admin]
    assert world.told == []
    assert await column(
        "SELECT holder IS NULL AND administrator_told_at IS NULL FROM principal_ends WHERE principal = %s",
        world.second_admin,
    )


async def test_a_disable_again_while_the_first_end_is_not_done_writes_no_second_record(acts_world: ActsWorld) -> None:
    world = acts_world
    world.links.records["c-down"] = link(world.maker)
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.failing.add("c-down")
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError, match="vendor down"):
        await principal_lifecycle.set_principal_disabled(world.maker, True)
    world.failing.clear()

    await disable_the_maker(world)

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
    with acting_as(world.second_admin), pytest.raises(PrincipalEndNotCompleteError):
        await principal_lifecycle.set_principal_disabled(world.maker, True)
    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.second_admin, "keep")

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
    with acting_as(world.admin), pytest.raises(PrincipalEndNotCompleteError):
        await principal_lifecycle.set_principal_disabled(world.maker, True)
    with acting_as(world.admin):
        await principal_lifecycle.set_principal_disabled(world.maker, False)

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


async def test_a_credential_write_runs_inside_the_guarded_disable_before_it_commits(acts_world: ActsWorld) -> None:
    world = acts_world
    _stock(world)
    seen: list[tuple[bool, int]] = []

    async def credential_write() -> None:
        seen.append(
            (
                await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker),
                await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker),
            )
        )

    with acting_as(world.admin):
        await principal_lifecycle.set_principal_disabled(world.maker, True, credential_write=credential_write)

    assert seen == [(False, 0)]
    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is True
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 1


async def test_a_raising_credential_write_rolls_the_disable_back_with_no_end_record(acts_world: ActsWorld) -> None:
    world = acts_world
    _stock(world)

    async def credential_write() -> None:
        raise RuntimeError("credential store down")

    with acting_as(world.admin), pytest.raises(RuntimeError, match=r"^credential store down$"):
        await principal_lifecycle.set_principal_disabled(world.maker, True, credential_write=credential_write)

    assert await column("SELECT disabled FROM access_control_principals WHERE user_id = %s", world.maker) is False
    assert await column("SELECT count(*) FROM principal_ends WHERE principal = %s", world.maker) == 0
    assert world.revoked == []
    assert world.told == []
    assert world.gadgets.records["g-private"].owner == world.maker


async def test_a_service_principal_s_end_is_read_by_the_administrators(acts_world: ActsWorld) -> None:
    world = acts_world
    world.gadgets.records["g-bot"] = gadget(world.service)
    with acting_as(world.admin):
        await principal_lifecycle.set_principal_disabled(world.service, True)
        await principal_lifecycle.set_principal_disabled(world.service, False)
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
    with acting_as(world.second_admin), pytest.raises(PrincipalEndNotCompleteError):
        await principal_lifecycle.set_principal_disabled(world.maker, True)
    with acting_as(world.second_admin):
        await principal_lifecycle.set_principal_disabled(world.second_admin, True)
    world.failing.clear()
    await lapse_ends(world.maker)
    await complete_once()

    assert world.gadgets.records["g-private"].owner == world.second_admin
    assert not [text for text in world.told_to(world.second_admin) if text.startswith("Max's")]
    with acting_as(world.admin):
        await principal_lifecycle.set_principal_disabled(world.second_admin, False)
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
    with acting_as(disabler), pytest.raises(PrincipalEndNotCompleteError, match="vendor down"):
        await principal_lifecycle.set_principal_disabled(world.maker, True)
    world.failing.clear()

    with acting_as(removed_by):
        await principal_lifecycle.delete_principal(world.maker, "keep")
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


async def test_a_removal_after_a_disable_s_worker_lost_after_its_pass_leaves_the_pass_named_by_the_disable(
    acts_world: ActsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = acts_world
    world.gadgets.records["g-private"] = gadget(world.maker)
    world.keepsakes["k-1"] = Keepsake(owner=world.maker)
    await lost_at(_lost_at_the_pass_s_write(monkeypatch), disable_the_maker(world))
    assert world.gadgets.records["g-private"].owner == world.admin
    await lapse_ends(world.maker)

    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, "keep")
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
    await lost_at(_lost_at_the_revocations_write(monkeypatch), disable_the_maker(world))
    assert world.links.records["c-down"].state == "revoked"
    await lapse_ends(world.maker)

    with acting_as(world.admin):
        await principal_lifecycle.delete_principal(world.maker, "keep")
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
    await lost_at(_lost_at_the_pass_s_write(monkeypatch), disable_the_maker(world))
    await lapse_ends(world.maker)

    with acting_as(world.admin):
        await principal_lifecycle.set_principal_disabled(world.maker, False)
    await complete_once()

    assert world.told_to(world.admin) == ["Max's account was disabled. Passed to you: 1 gadgets (g-private)."]
    (told,) = world.told_to(world.maker)
    assert told.startswith("Ada disabled your account at ")
    assert told.endswith(". Passed to Ada: 1 gadgets (g-private).")
