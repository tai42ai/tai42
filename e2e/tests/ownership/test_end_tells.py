"""What an ended principal's act tells (R32, R35, R42): the administrators' record, and the principal's once enabled.

Over ``ownership_stack`` (access control on, the ownership completer every ``OWNERSHIP_COMPLETE_INTERVAL_SECONDS``):

- a person disabled and enabled again reads one notification naming the performer, the end's time, the receiving
  administrator and each passed record by kind and name, within the completer's interval and once only — also when
  disabled past the feed's expiry; where nothing passed, one saying so — a member whose end expired and revoked
  only, and a self-disabled administrator enabled again by another;
- a service principal disabled and enabled again: its notification addressed to it, read by every administrator on
  the deployment-wide feed and by no member, naming the principal;
- a removed principal's record and a disabled one's not enabled again tell the principal nothing;
- a self-disabled administrator's record is read by every remaining administrator (R32);
- an administrator removed by another while a pass to them is not done: the pass reaches the remover, told once
  (R35);
- an enable arriving while the disable's vendor revocation is in flight waits for the step: the connection
  ``revoked`` and named in the administrator's notification.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e.connections import connect_oauth, connections_of, set_vendor_app, start_connect, vendor_app_path
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import OWNERSHIP_COMPLETE_INTERVAL_SECONDS
from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.principals import (
    create_principal,
    disable_principal,
    display_name_of,
    enable_principal,
    remove_principal,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR, SIGNIN_KIND

from ._ownership_support import (
    PRESETS,
    as_key,
    create_owned,
    notifications_with_message,
    seed_principal,
    sign_in_person,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:identity", "kind:interactions", "kind:accounts", "setting:seeded-access-control", "store:redis"
)

#: The completer tells within one interval; the wait allows two and the reads around them.
_COMPLETER_DEADLINE = 2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS + 10.0

#: The per-identity feed's idle expiry the case sets short, and how long it waits past it.
_SHORT_FEED_TTL_SECONDS = 2


async def _tells_of(reader: ApiClient, opening: str, closing: str) -> list[dict[str, Any]]:
    listing = (await reader.get("/api/notifications"))["notifications"]
    return [note for note in listing if note["message"].startswith(opening) and note["message"].endswith(closing)]


async def _told_once(reader: ApiClient, opening: str, closing: str) -> dict[str, Any]:
    """The one record of ``reader``'s feed reading ``opening … closing``, read within the completer's interval and
    never a second one after it."""

    async def landed() -> list[dict[str, Any]]:
        return await _tells_of(reader, opening, closing)

    (record,) = await wait_for_async(landed, deadline=_COMPLETER_DEADLINE, message=f"never told {opening}…{closing}")

    async def twice() -> list[dict[str, Any]] | None:
        found = await _tells_of(reader, opening, closing)
        return found if len(found) > 1 else None

    await wait_absent_async(twice, window=2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS, message="told twice")
    return record


def _owner_told(stack: TaiStack, principal: str) -> list[bool]:
    """Whether each end of ``principal`` has told its principal, in the order the ends were written."""
    with connect_stack_postgres(stack.resources) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT owner_told_at IS NOT NULL FROM principal_ends WHERE principal = %s ORDER BY written_at",
            (principal,),
        )
        return [told for (told,) in cur.fetchall()]


async def test_a_person_enabled_again_reads_who_disabled_them_and_what_passed_once(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    name = slug(uniq, "passed")
    await create_owned(stack, PRESETS, holder, name)
    admin_name = await display_name_of(root, admin.principal)

    await disable_principal(admin.key, holder.owner_id)
    await enable_principal(admin.key, holder.owner_id)

    await _told_once(
        as_key(stack, holder),
        f"{admin_name} disabled your account at ",
        f". Passed to {admin_name}: 1 presets ({name}).",
    )
    assert _owner_told(stack, holder.owner_id) == [True]


async def test_a_person_disabled_past_the_feed_s_expiry_reads_it_once_enabled_again(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    stack.restart_with_env({"CHANNELS_NOTIFICATIONS_FEED_TTL_SECONDS": str(_SHORT_FEED_TTL_SECONDS)})
    try:
        admin = await sign_in_person(stack, uniq, role="admin")
        holder = seed_principal(stack, uniq)
        name = slug(uniq, "expired-feed")
        await create_owned(stack, PRESETS, holder, name)
        admin_name = await display_name_of(root, admin.principal)
        await disable_principal(admin.key, holder.owner_id)
        disabled_at = time.monotonic()

        async def past_the_expiry() -> bool:
            return time.monotonic() - disabled_at > 2 * _SHORT_FEED_TTL_SECONDS

        await wait_for_async(past_the_expiry, deadline=4 * _SHORT_FEED_TTL_SECONDS, message="the feed never expired")
        await enable_principal(admin.key, holder.owner_id)

        await _told_once(
            as_key(stack, holder),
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
    holder = seed_principal(stack, uniq)
    await start_connect(as_key(stack, holder), SIGNIN_CONNECTOR, way="form", fields={"token": "e2e-tell-token"})
    admin_name = await display_name_of(root, admin.principal)

    await disable_principal(admin.key, holder.owner_id)
    await enable_principal(admin.key, holder.owner_id)

    await _told_once(
        as_key(stack, holder),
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
    own, display = await create_principal(root, uniq, kind="human", role="admin")
    own_key = root.with_token((await mint_key_for(root, uniq, own, scopes=["*"]))[1])
    connection = str(
        (await start_connect(own_key, SIGNIN_CONNECTOR, way="form", fields={"token": "e2e-self-token"}))[
            "connection_id"
        ]
    )

    await disable_principal(own_key, own)

    told = f"{display}'s account was disabled. Revoked: 1 connections ({connection})."
    for administrator in (admin.account, other_admin.account, root):
        await _told_once(administrator, told, told)
    assert await notifications_with_message(member.account, told) == []

    await enable_principal(admin.key, own)

    await _told_once(own_key, f"{display} disabled your account at ", f". Nothing of yours passed to {display}.")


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
    told = await _told_once(admin.account, opening, closing)
    assert told["audience"] == service
    for administrator in (other_admin.account, other_admin.key, root):
        assert len(await _tells_of(administrator, opening, closing)) == 1
    for outsider in (member.account, member.key):
        assert await _tells_of(outsider, opening, closing) == []


async def test_a_removed_principal_and_a_disabled_one_not_enabled_again_are_told_nothing(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    admin = await sign_in_person(stack, uniq, role="admin")
    removed, disabled = seed_principal(stack, uniq), seed_principal(stack, uniq)
    for holder in (removed, disabled):
        await create_owned(stack, PRESETS, holder, slug(uniq, "untold"))
    await remove_principal(admin.key, removed.owner_id)
    await disable_principal(admin.key, disabled.owner_id)

    async def owed_tell_written() -> list[bool] | None:
        told = _owner_told(stack, removed.owner_id) + _owner_told(stack, disabled.owner_id)
        return told if any(told) else None

    await wait_absent_async(
        owed_tell_written, window=2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS, message="an ended principal was told"
    )


async def test_an_administrator_removed_while_a_pass_to_them_is_not_done_passes_it_to_the_remover(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp
) -> None:
    stack = ownership_stack
    root = stack.api()
    remover = await sign_in_person(stack, uniq, role="admin")
    receiver, receiver_name = await create_principal(root, uniq, kind="human", role="admin")
    receiver_key = root.with_token((await mint_key_for(root, uniq, receiver, scopes=["*"]))[1])
    holder = seed_principal(stack, uniq)
    holder_api = as_key(stack, holder)
    passed = slug(uniq, "re-pointed")
    await create_owned(stack, PRESETS, holder, passed)
    holder_name = await display_name_of(root, holder.owner_id)
    await set_vendor_app(root, SIGNIN_KIND, SIGNIN_CONNECTOR)
    try:
        connection = await connect_oauth(holder_api, holder_api, SIGNIN_CONNECTOR, way="signin")
        oauth_idp.hold_revocations()
        try:
            ending = asyncio.ensure_future(disable_principal(receiver_key, holder.owner_id))
            await wait_for_async(
                lambda: _revocation_waiting(oauth_idp), deadline=30.0, message="the disable never reached the revoke"
            )
            await remove_principal(remover.key, receiver)
        finally:
            oauth_idp.release_revocations()
        await ending

        assert (await PRESETS.listed(remover.key))[passed]["owner"] == remover.principal
        opening = f"{holder_name}'s account was disabled."
        told = await _told_once(remover.account, opening, f"Passed to you: 1 presets ({passed}).")
        assert f"Revoked: 1 connections ({connection})." in told["message"], told
        assert receiver_name not in told["message"], told
    finally:
        await root.delete(vendor_app_path(SIGNIN_KIND, SIGNIN_CONNECTOR))


async def test_an_enable_while_the_disable_s_revocation_is_in_flight_waits_for_the_step(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    holder_api = as_key(stack, holder)
    holder_name = await display_name_of(root, holder.owner_id)
    admin_name = await display_name_of(root, admin.principal)
    await set_vendor_app(root, SIGNIN_KIND, SIGNIN_CONNECTOR)
    try:
        connection = await connect_oauth(holder_api, holder_api, SIGNIN_CONNECTOR, way="signin")
        oauth_idp.hold_revocations()
        try:
            disabling = asyncio.ensure_future(disable_principal(admin.key, holder.owner_id))
            await wait_for_async(
                lambda: _revocation_waiting(oauth_idp), deadline=30.0, message="the disable never reached the revoke"
            )
            enabling = asyncio.ensure_future(enable_principal(admin.key, holder.owner_id))
            await wait_absent_async(_done(enabling), window=2.0, message="the enable did not wait for the revocation")
        finally:
            oauth_idp.release_revocations()
        await disabling
        await enabling

        (record,) = [
            row for row in await connections_of(holder_api, SIGNIN_CONNECTOR) if row["connection_id"] == connection
        ]
        assert record["state"] == "revoked", record
        await _told_once(
            admin.account,
            f"{holder_name}'s account was disabled. Revoked: 1 connections ({connection}).",
            f"Revoked: 1 connections ({connection}).",
        )
        await _told_once(holder_api, f"{admin_name} disabled your account at ", f"passed to {admin_name}.")
    finally:
        await root.delete(vendor_app_path(SIGNIN_KIND, SIGNIN_CONNECTOR))


async def _revocation_waiting(idp: OAuthIdp) -> bool:
    return idp.waiting_revocations > 0


def _done(task: asyncio.Future[Any]) -> Callable[[], Any]:
    async def finished() -> bool:
        return task.done()

    return finished
