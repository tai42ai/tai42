"""An end done and not yet told: its reader's feed refused the tell, as a worker lost after ``done_at`` leaves it.

Over ``ownership_stack`` (access control on, the ownership completer every ``OWNERSHIP_COMPLETE_INTERVAL_SECONDS``),
the administrator's feed refuses every write while an end of theirs is acted, so the act answers 503 with the
account ended and the record done, its administrators not told:

- the receiving administrator's own removal is refused, ``<n>`` counting the owed receipt;
- the receiving administrator's own disable leaves the receipt untold while they stay disabled; it is read once when
  another administrator enables them again, and where another administrator removes them first it is re-pointed to
  the remover, who reads it once;
- a self-disabled administrator's own record one remaining administrator's feed refused is told by the completer to
  every remaining administrator once, the ended administrator still disabled;
- a member disabled through the Members door answers the same 503 once its accounts provider finished its own steps:
  the directory shows the member disabled, the completer tells the administrator, and the door's enable reverses it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

import pytest

from tai42_e2e import wait_absent_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests import OWNERSHIP_COMPLETE_INTERVAL_SECONDS
from tai42_e2e.member_admin import handle_for_user, members_directory, update_member, update_member_raw
from tai42_e2e.notifications_feed import feed_writes_refused
from tai42_e2e.principals import (
    PRINCIPALS_PATH,
    disable_principal,
    display_name_of,
    enable_principal,
    principal_row,
    remove_principal,
)
from tai42_e2e.stack import TaiStack

from ._end_support import EndRecord, end_records, told_once_between
from ._ownership_support import (
    PRESETS,
    KeyedPrincipal,
    create_owned,
    form_connection,
    keyed_principal,
    seed_principal,
    sign_in_person,
    slug,
)

pytestmark = pytest.mark.needs(
    "kind:identity", "kind:interactions", "kind:accounts", "setting:seeded-access-control", "store:redis"
)


async def _disable_untold(stack: TaiStack, by: KeyedPrincipal, principal: str) -> EndRecord:
    """``by`` disables ``principal`` while ``by``'s feed refuses the tell: the act answers 503, its record done and
    untold."""
    failed = await by.key.request_raw("PUT", f"{PRINCIPALS_PATH}/{principal}", json={"disabled": True})
    assert failed.status_code == 503, failed.text
    assert failed.json()["error"].startswith(
        f"principal {principal} was disabled; administrator {by.principal} is not yet told: "
    ), failed.text
    (record,) = end_records(stack, principal)
    assert (record.administrator, record.done, record.administrator_told) == (by.principal, True, False), record
    return record


async def _held_by(stack: TaiStack, uniq: Callable[[str], str], name: str) -> tuple[str, str]:
    """A principal holding the preset ``name``: its id and its name."""
    holder = seed_principal(stack, uniq)
    await create_owned(stack, PRESETS, holder, name)
    return holder.owner_id, await display_name_of(stack.api(), holder.owner_id)


async def test_a_receiver_s_own_removal_is_refused_while_a_receipt_is_done_and_not_told(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    receiver = await keyed_principal(stack, uniq, role="admin")
    holder, _holder_name = await _held_by(stack, uniq, slug(uniq, "untold-receipt"))

    with feed_writes_refused(stack, receiver.principal):
        await _disable_untold(stack, receiver, holder)
        refused = await remove_principal(receiver.key, receiver.principal, expect=409)

    # The passed preset the receiver now holds, and the owed receipt's one preset.
    assert refused["error"] == (
        f"principal {receiver.principal} holds 2 things and they would pass to nobody: another administrator removes it"
    ), refused


@pytest.mark.parametrize("then", ["enabled", "removed"])
async def test_a_self_disabled_receiver_s_untold_receipt_waits_for_their_enable_or_passes_to_their_remover(
    ownership_stack: TaiStack, uniq: Callable[[str], str], then: Literal["enabled", "removed"]
) -> None:
    stack = ownership_stack
    other = await sign_in_person(stack, uniq, role="admin")
    receiver = await keyed_principal(stack, uniq, role="admin")
    passed = slug(uniq, "waiting-receipt")
    holder, holder_name = await _held_by(stack, uniq, passed)

    with feed_writes_refused(stack, receiver.principal):
        await _disable_untold(stack, receiver, holder)
        await disable_principal(receiver.key, receiver.principal)

    async def told() -> list[EndRecord]:
        return [record for record in end_records(stack, holder) if record.administrator_told]

    await wait_absent_async(
        told, window=2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS, message="a disabled receiver's record was told"
    )

    reader: ApiClient
    if then == "enabled":
        await enable_principal(other.key, receiver.principal)
        reader = receiver.key
    else:
        await remove_principal(other.key, receiver.principal, owned="keep")
        reader = other.account
    opening = f"{holder_name}'s account was disabled."
    await told_once_between(reader, opening, f"Passed to you: 1 presets ({passed}).")
    (record,) = end_records(stack, holder)
    expected = receiver.principal if then == "enabled" else other.principal
    assert (record.administrator, record.administrator_told) == (expected, True), record


async def test_a_self_disabled_administrator_s_untold_record_is_told_to_every_remaining_administrator_once(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    told_first = await sign_in_person(stack, uniq, role="admin")
    refused_first = await sign_in_person(stack, uniq, role="admin")
    ended = await keyed_principal(stack, uniq, role="admin")
    connection = await form_connection(ended.key, "e2e-untold-self-token")

    with feed_writes_refused(stack, refused_first.principal):
        failed = await ended.key.request_raw("PUT", f"{PRINCIPALS_PATH}/{ended.principal}", json={"disabled": True})
        assert failed.status_code == 503, failed.text
        assert failed.json()["error"].startswith(
            f"principal {ended.principal} was disabled; administrator {refused_first.principal} is not yet told: "
        ), failed.text
        (record,) = end_records(stack, ended.principal)
        assert (record.done, record.administrator_told) == (True, False), record

    told = f"{ended.name}'s account was disabled. Revoked: 1 connections ({connection})."
    for administrator in (told_first.account, refused_first.account, root):
        await told_once_between(administrator, told, told)
    assert (await principal_row(root, ended.principal))["disabled"] is True


async def test_a_members_door_disable_whose_tell_fails_answers_503_after_the_provider_s_steps_and_enable_reverses_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    by = await keyed_principal(stack, uniq, role="admin")
    member = await sign_in_person(stack, uniq, role="editor")
    connection = await form_connection(member.key, "e2e-untold-member-token")
    member_name = await display_name_of(root, member.principal)
    handle = await handle_for_user(by.key, member.principal)

    with feed_writes_refused(stack, by.principal):
        failed = await update_member_raw(by.key, handle, disabled=True)
        assert failed.status_code == 503, failed.text
        assert failed.json()["error"].startswith(
            f"principal {member.principal} was disabled; administrator {by.principal} is not yet told: "
        ), failed.text

    (row,) = [row for row in (await members_directory(by.key))["members"] if row["handle"] == handle]
    assert row["disabled"] is True, row
    assert (await principal_row(root, member.principal))["disabled"] is True
    told = f"{member_name}'s account was disabled. Revoked: 1 connections ({connection})."
    await told_once_between(by.key, told, told)

    await update_member(by.key, handle, disabled=False)
    assert (await principal_row(root, member.principal))["disabled"] is False
