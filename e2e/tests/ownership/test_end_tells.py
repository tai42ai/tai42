"""What an ended principal's act tells: the administrators' record, and the principal's once enabled.

Over ``ownership_stack`` (access control on, the ownership completer every ``OWNERSHIP_COMPLETE_INTERVAL_SECONDS``):

- a person disabled and enabled again reads one notification naming the performer, the end's time, the receiving
  administrator and each passed record by kind and name, within the completer's interval and once only — also when
  disabled past the feed's expiry; where nothing passed, one saying so — a member whose end expired and revoked
  only, and a self-disabled administrator enabled again by another;
- a service principal disabled and enabled again: its notification addressed to it, read by every administrator on
  the deployment-wide feed and by no member, naming the principal;
- a removed principal's record and a disabled one's not enabled again tell the principal nothing;
- a self-disabled administrator's record is read by every remaining administrator;
- a re-enabled person's tell names a performer removed since, and the remover's record names the removed
  administrator, each by the name the record carries;
- an administrator removed by another while a pass to them is not done: the pass reaches the remover, told once;
- an enable arriving while the disable's vendor revocation is in flight waits for the step: the connection
  ``revoked`` and named in the administrator's notification.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e.connections import connections_of
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import OWNERSHIP_COMPLETE_INTERVAL_SECONDS
from tai42_e2e.member_admin import handle_for_user, update_member
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.principals import (
    create_principal,
    disable_principal,
    display_name_of,
    enable_principal,
    remove_principal,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR

from ._end_support import (
    EndRecord,
    end_held_at_its_revoke,
    end_records,
    queued,
    signed_in_connection,
    signin_vendor_app,
    tells_of,
    told_once_between,
)
from ._ownership_support import (
    PRESETS,
    as_key,
    create_owned,
    form_connection,
    keyed_principal,
    notifications_with_message,
    seed_principal,
    sign_in_person,
    signed_in_again,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:identity", "kind:interactions", "kind:accounts", "setting:seeded-access-control", "store:redis"
)

#: The per-identity feed's idle expiry the case sets short, and how long it waits past it.
_SHORT_FEED_TTL_SECONDS = 2


async def test_a_person_enabled_again_reads_who_disabled_them_and_what_passed_once(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = await sign_in_person(stack, uniq, role="editor")
    name = slug(uniq, "passed")
    await PRESETS.create(holder.key, name, None, {}, 200)
    admin_name = await display_name_of(root, admin.principal)
    handle = await handle_for_user(admin.account, holder.principal)

    await update_member(admin.account, handle, disabled=True)
    await update_member(admin.account, handle, disabled=False)

    await told_once_between(
        await signed_in_again(stack, holder),
        f"{admin_name} disabled your account at ",
        f". Passed to {admin_name}: 1 presets ({name}).",
    )
    assert [record.owner_told for record in end_records(stack, holder.principal)] == [True]


async def test_a_person_disabled_past_the_feed_s_expiry_reads_it_once_enabled_again(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    stack.restart_with_env({"CHANNELS_NOTIFICATIONS_FEED_TTL_SECONDS": str(_SHORT_FEED_TTL_SECONDS)})
    try:
        admin = await sign_in_person(stack, uniq, role="admin")
        holder = await sign_in_person(stack, uniq, role="editor")
        name = slug(uniq, "expired-feed")
        await PRESETS.create(holder.key, name, None, {}, 200)
        admin_name = await display_name_of(root, admin.principal)
        handle = await handle_for_user(admin.account, holder.principal)
        await update_member(admin.account, handle, disabled=True)
        disabled_at = time.monotonic()

        async def past_the_expiry() -> bool:
            return time.monotonic() - disabled_at > 2 * _SHORT_FEED_TTL_SECONDS

        await wait_for_async(past_the_expiry, deadline=4 * _SHORT_FEED_TTL_SECONDS, message="the feed never expired")
        await update_member(admin.account, handle, disabled=False)

        await told_once_between(
            await signed_in_again(stack, holder),
            f"{admin_name} disabled your account at ",
            f". Passed to {admin_name}: 1 presets ({name}).",
        )
    finally:
        stack.restart_with_env({"CHANNELS_NOTIFICATIONS_FEED_TTL_SECONDS": None})


async def test_a_member_whose_end_passed_nothing_reads_that_nothing_passed(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = await sign_in_person(stack, uniq, role="editor")
    await form_connection(holder.key, "e2e-tell-token")
    admin_name = await display_name_of(root, admin.principal)
    handle = await handle_for_user(admin.account, holder.principal)

    await update_member(admin.account, handle, disabled=True)
    await update_member(admin.account, handle, disabled=False)

    await told_once_between(
        await signed_in_again(stack, holder),
        f"{admin_name} disabled your account at ",
        f". Nothing of yours passed to {admin_name}.",
    )


async def test_a_self_disabled_administrator_s_record_is_read_by_every_remaining_administrator(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    other_admin = await sign_in_person(stack, uniq, role="admin")
    member = await sign_in_person(stack, uniq, role="editor")
    own = await keyed_principal(stack, uniq, role="admin")
    connection = await form_connection(own.key, "e2e-self-token")

    await disable_principal(own.key, own.principal)

    told = f"{own.name}'s account was disabled. Revoked: 1 connections ({connection})."
    for administrator in (admin.account, other_admin.account, root):
        await told_once_between(administrator, told, told)
    assert await notifications_with_message(member.account, told) == []

    await enable_principal(admin.key, own.principal)

    await told_once_between(
        own.key, f"{own.name} disabled your account at ", f". Nothing of yours passed to {own.name}."
    )


async def test_a_service_principal_enabled_again_is_told_on_the_administrators_feed(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    other_admin = await sign_in_person(stack, uniq, role="admin")
    member = await sign_in_person(stack, uniq, role="editor")
    service, display = await create_principal(root, uniq, kind="service")
    key = root.with_token((await mint_key_for(root, uniq, service))[1])
    name = slug(uniq, "service-passed")
    await PRESETS.create(key, name, None, {}, 200)
    admin_name = await display_name_of(root, admin.principal)

    await disable_principal(admin.key, service)
    await enable_principal(admin.key, service)

    opening = f"{admin_name} disabled {display}'s account at "
    closing = f". Passed to {admin_name}: 1 presets ({name})."
    told = await told_once_between(admin.account, opening, closing)
    assert told["audience"] == service
    for administrator in (other_admin.account, other_admin.key, root):
        assert len(await tells_of(administrator, opening, closing)) == 1
    for outsider in (member.account, member.key):
        assert await tells_of(outsider, opening, closing) == []


async def test_a_removed_principal_and_a_disabled_one_not_enabled_again_are_told_nothing(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    removed, disabled = seed_principal(stack, uniq), seed_principal(stack, uniq)
    for holder in (removed, disabled):
        await create_owned(stack, PRESETS, holder, slug(uniq, "untold"))
    await remove_principal(admin.key, removed.owner_id, owned="keep")
    await disable_principal(admin.key, disabled.owner_id)

    async def owed_tell_written() -> list[EndRecord] | None:
        told = [
            record
            for holder in (removed, disabled)
            for record in end_records(stack, holder.owner_id)
            if record.owner_told
        ]
        return told or None

    await wait_absent_async(
        owed_tell_written, window=2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS, message="an ended principal was told"
    )


async def test_the_tells_name_a_performer_removed_since_by_the_name_the_record_carries(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    remover = await sign_in_person(stack, uniq, role="admin")
    performer = await keyed_principal(stack, uniq, role="admin")
    holder = await sign_in_person(stack, uniq, role="editor")
    passed = slug(uniq, "named-by-record")
    await PRESETS.create(holder.key, passed, None, {}, 200)
    holder_name = await display_name_of(stack.api(), holder.principal)
    passed_to_you = f"Passed to you: 1 presets ({passed})."
    handle = await handle_for_user(remover.account, holder.principal)

    await update_member(performer.key, handle, disabled=True)
    await told_once_between(performer.key, f"{holder_name}'s account was disabled.", passed_to_you)
    await remove_principal(remover.key, performer.principal, owned="keep")
    await told_once_between(remover.account, f"{performer.name}'s account was removed.", passed_to_you)
    await update_member(remover.account, handle, disabled=False)

    await told_once_between(
        await signed_in_again(stack, holder),
        f"{performer.name} disabled your account at ",
        f". Passed to {performer.name}: 1 presets ({passed}).",
    )


async def test_an_administrator_removed_while_a_pass_to_them_is_not_done_passes_it_to_the_remover(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp
) -> None:
    stack = ownership_stack
    root = stack.api()
    remover = await sign_in_person(stack, uniq, role="admin")
    receiver = await keyed_principal(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    holder_api = as_key(stack, holder)
    passed = slug(uniq, "re-pointed")
    await create_owned(stack, PRESETS, holder, passed)
    holder_name = await display_name_of(root, holder.owner_id)
    async with signin_vendor_app(root):
        connection = await signed_in_connection(holder_api)
        async with end_held_at_its_revoke(oauth_idp, disable_principal(receiver.key, holder.owner_id)) as ending:
            removing = await queued(remove_principal(remover.key, receiver.principal), "the removal")
        await ending
        await removing

        assert (await PRESETS.listed(remover.key))[passed]["owner"] == remover.principal
        opening = f"{holder_name}'s account was disabled."
        told = await told_once_between(remover.account, opening, f"Passed to you: 1 presets ({passed}).")
        assert f"Revoked: 1 connections ({connection})." in told["message"], told
        assert receiver.name not in told["message"], told


async def test_an_enable_while_the_disable_s_revocation_is_in_flight_waits_for_the_step(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = await keyed_principal(stack, uniq, role="admin")
    holder_api = holder.key
    admin_name = await display_name_of(root, admin.principal)
    async with signin_vendor_app(root):
        connection = await signed_in_connection(holder_api)
        async with end_held_at_its_revoke(oauth_idp, disable_principal(admin.key, holder.principal)) as disabling:
            enabling = await queued(enable_principal(admin.key, holder.principal), "the enable")
        await disabling
        await enabling

        (record,) = [
            row for row in await connections_of(holder_api, SIGNIN_CONNECTOR) if row["connection_id"] == connection
        ]
        assert record["state"] == "revoked", record
        await told_once_between(
            admin.account,
            f"{holder.name}'s account was disabled. Revoked: 1 connections ({connection}).",
            f"Revoked: 1 connections ({connection}).",
        )
        await told_once_between(holder_api, f"{admin_name} disabled your account at ", f"passed to {admin_name}.")
