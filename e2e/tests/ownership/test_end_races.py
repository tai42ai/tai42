"""An act that lands while an end is between its steps: after the vendor revoke's write, before the pass.

Over ``ownership_stack`` (access control on, the ownership completer every ``OWNERSHIP_COMPLETE_INTERVAL_SECONDS``),
the fake sign-in service holds the vendor revoke of the ended principal's signed-in connection; the act sent then
queues behind the revoke step and lands before the pass:

- the receiving administrator's own removal is refused, ``<n>`` counting what the receipt works on, and the pass then
  reaches them;
- an enable ends the act with its tally, the pass not run: its administrator is told it once by the completer, and a
  second disable passes what the principal made since to its own administrator, the first holding nothing of it;
- the receiving administrator's own disable lands before the pass: the pass reaches them, their record untold and
  its hold released, and they read it once when another administrator enables them again.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.oauth_idp import OAuthIdp
from tai42_e2e.principals import disable_principal, display_name_of, enable_principal, remove_principal
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import team_things_rows

from ._end_support import (
    end_held_at_its_revoke,
    end_records,
    queued,
    signed_in_connection,
    signin_vendor_app,
    told_once_between,
)
from ._ownership_support import (
    PRESETS,
    as_key,
    create_owned,
    keyed_principal,
    seed_principal,
    sign_in_person,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:interactions",
    "kind:accounts",
    "kind:connectors",
    "helper:idp",
    "setting:seeded-access-control",
    "setting:CONNECTORS_REDIRECT_URI_ALLOWLIST=stack-origins",
    "store:redis",
)


async def test_a_receiver_s_own_removal_while_the_pass_to_them_is_not_done_is_refused_counting_the_receipt(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp
) -> None:
    stack = ownership_stack
    root = stack.api()
    receiver = await keyed_principal(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    passed = slug(uniq, "owed-receipt")
    await create_owned(stack, PRESETS, holder, passed)
    holder_name = await display_name_of(root, holder.owner_id)
    async with signin_vendor_app(root):
        connection = await signed_in_connection(as_key(stack, holder))
        async with end_held_at_its_revoke(oauth_idp, disable_principal(receiver.key, holder.owner_id)) as ending:
            removing = await queued(remove_principal(receiver.key, receiver.principal, expect=409), "the removal")
        await ending
        refused = await removing

    # The receipt works on the connection it revokes and the preset it passes.
    assert refused["error"] == (
        f"principal {receiver.principal} holds 2 things and they would pass to nobody: another administrator removes it"
    ), refused
    rows = await team_things_rows(root, owners=[receiver.principal], kind=PRESETS.kind_key)
    assert {"name": passed, "kind": PRESETS.kind_key, "owner": receiver.principal, "enabled": True} in rows
    told = await told_once_between(
        receiver.key, f"{holder_name}'s account was disabled.", f"Passed to you: 1 presets ({passed})."
    )
    assert f"Revoked: 1 connections ({connection})." in told["message"], told


async def test_a_disable_an_enable_and_a_second_disable_each_tell_their_own_act(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp
) -> None:
    stack = ownership_stack
    root = stack.api()
    first, second, enabler = [await sign_in_person(stack, uniq, role="admin") for _ in range(3)]
    holder = seed_principal(stack, uniq)
    holder_name = await display_name_of(root, holder.owner_id)
    opening = f"{holder_name}'s account was disabled."
    async with signin_vendor_app(root):
        connection = await signed_in_connection(as_key(stack, holder))
        async with end_held_at_its_revoke(oauth_idp, disable_principal(first.key, holder.owner_id)) as ending:
            enabling = await queued(enable_principal(enabler.key, holder.owner_id), "the enable")
        await ending
        await enabling
        # The record is owed its tells, so the completer may hold it from its next interval on.
        (ended,) = end_records(stack, holder.owner_id)
        assert (ended.administrator, ended.done) == (first.principal, True), ended

        made = slug(uniq, "window-made")
        await create_owned(stack, PRESETS, holder, made)
        await disable_principal(second.key, holder.owner_id)

        first_told = await told_once_between(first.account, opening, f"Revoked: 1 connections ({connection}).")
        assert first_told["message"] == f"{opening} Revoked: 1 connections ({connection}).", first_told
        await told_once_between(second.account, opening, f"Passed to you: 1 presets ({made}).")
    assert await team_things_rows(root, owners=[first.principal], kind=PRESETS.kind_key) == []
    rows = await team_things_rows(root, owners=[second.principal], kind=PRESETS.kind_key)
    assert {"name": made, "kind": PRESETS.kind_key, "owner": second.principal, "enabled": True} in rows
    records = end_records(stack, holder.owner_id)
    assert [(record.administrator, record.administrator_told) for record in records] == [
        (first.principal, True),
        (second.principal, True),
    ]


async def test_a_receiver_who_disabled_their_own_principal_before_the_pass_is_told_once_enabled_again(
    ownership_stack: TaiStack, uniq: Callable[[str], str], oauth_idp: OAuthIdp
) -> None:
    stack = ownership_stack
    root = stack.api()
    enabler = await sign_in_person(stack, uniq, role="admin")
    receiver = await keyed_principal(stack, uniq, role="admin")
    holder = seed_principal(stack, uniq)
    passed = slug(uniq, "self-disabled-receipt")
    await create_owned(stack, PRESETS, holder, passed)
    holder_name = await display_name_of(root, holder.owner_id)
    async with signin_vendor_app(root):
        await signed_in_connection(as_key(stack, holder))
        async with end_held_at_its_revoke(oauth_idp, disable_principal(receiver.key, holder.owner_id)) as ending:
            self_disabling = await queued(disable_principal(receiver.key, receiver.principal), "the own disable")
        await ending
        await self_disabling

    (record,) = end_records(stack, holder.owner_id)
    assert (record.administrator, record.done, record.held, record.administrator_told) == (
        receiver.principal,
        True,
        False,
        False,
    ), record
    rows = await team_things_rows(root, owners=[receiver.principal], kind=PRESETS.kind_key)
    assert {"name": passed, "kind": PRESETS.kind_key, "owner": receiver.principal, "enabled": True} in rows

    await enable_principal(enabler.key, receiver.principal)

    await told_once_between(
        receiver.key, f"{holder_name}'s account was disabled.", f"Passed to you: 1 presets ({passed})."
    )
    assert end_records(stack, holder.owner_id)[0].administrator_told is True
