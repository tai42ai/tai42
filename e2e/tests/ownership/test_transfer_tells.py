"""What a transfer's former owner reads (R34): one notification of it, from the transfer's own record.

Over ``ownership_stack`` (access control on, the ownership completer every ``OWNERSHIP_COMPLETE_INTERVAL_SECONDS``):

- a transfer writes ``transferred_by`` and ``transferred_at`` on the record and one ``owner_transfers`` row, and the
  former owner reads one notification of it with its text, through ``GET /api/notifications``, and no other person;
- a transfer whose notification write fails answers ``503 … its former owner is not yet told: <cause>``, the record
  the receiver's, and the completer tells the former owner once from the row;
- a service principal's former owner's notification names the principal, read by every administrator on the
  deployment-wide feed and by no member (R42);
- a transfer whose former owner is removed before the completer tells them: a person's tell written to nobody,
  a service principal's read by every administrator on the deployment-wide feed, ``told_at`` set either way (R42);
- the notice of a failed hook run stays its owner's at the write once the hook is transferred: its former owner
  still reads it and its new owner does not (R38).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_absent_async, wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import OWNERSHIP_COMPLETE_INTERVAL_SECONDS
from tai42_e2e.notifications_feed import deployment_feed_writes_refused, feed_writes_refused
from tai42_e2e.principals import create_principal, display_name_of, remove_principal
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e.team_things import act_on_team_thing

from ._ownership_support import (
    HOOKS,
    PRESETS,
    keyed_principal,
    notifications_with_message,
    sign_in_person,
    slug,
    told_once,
    transfer_told,
)

pytestmark = pytest.mark.needs(
    "kind:identity", "kind:interactions", "kind:accounts", "setting:seeded-access-control", "store:redis"
)

#: The completer tells a debt within one interval; the wait allows two and the reads around them.
_COMPLETER_DEADLINE = 2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS + 10.0


def _transfer_rows(stack: TaiStack, name: str) -> list[tuple[Any, ...]]:
    """The ``owner_transfers`` rows of the record ``name``: kind, former owner, owner, transferred by, whether told."""
    with connect_stack_postgres(stack.resources) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT kind, former_owner, owner, transferred_by, told_at IS NOT NULL"
            " FROM owner_transfers WHERE name = %s",
            (name,),
        )
        return cur.fetchall()


async def _told_row(stack: TaiStack, name: str) -> None:
    async def told() -> list[tuple[Any, ...]] | None:
        rows = _transfer_rows(stack, name)
        return rows if rows and rows[0][4] else None

    await wait_for_async(told, deadline=_COMPLETER_DEADLINE, message=f"the transfer of {name} was never told")


async def _transfer_tells(reader: ApiClient, by: str, whose: str, name: str) -> list[str]:
    opening = f"{by} transferred {whose} preset {name} to {by} at "
    listing = (await reader.get("/api/notifications"))["notifications"]
    return [note["message"] for note in listing if note["message"].startswith(opening)]


async def test_a_transfer_is_on_record_and_its_former_owner_alone_reads_one_notification_of_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    receiver = await sign_in_person(stack, uniq, role="editor")
    admin = await sign_in_person(stack, uniq, role="admin")
    name = slug(uniq, "told")
    await PRESETS.create(maker.key, name, None, {}, 200)

    moved = await act_on_team_thing(admin.key, PRESETS.kind_key, name, "transfer", to=receiver.principal)

    record = await receiver.key.get(PRESETS.resource(name))
    assert (record["owner"], record["transferred_by"]) == (receiver.principal, admin.principal), record
    assert _transfer_rows(stack, name) == [
        (PRESETS.kind_key, maker.principal, receiver.principal, admin.principal, True)
    ]
    root = stack.api()
    told = transfer_told(
        await display_name_of(root, admin.principal),
        "your",
        "preset",
        name,
        await display_name_of(root, receiver.principal),
        moved["transferred_at"],
    )
    notice = await told_once(maker.account, told, deadline=10.0)
    assert (notice["owner"], notice["key"], notice["about"], notice["audience"]) == (
        None,
        None,
        None,
        maker.principal,
    )
    for other in (receiver.account, admin.account, admin.key, root):
        assert await notifications_with_message(other, told) == []


async def test_a_transfer_whose_notification_write_fails_answers_503_and_the_completer_tells_once(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    admin = await sign_in_person(stack, uniq, role="admin")
    name = slug(uniq, "owed")
    await PRESETS.create(maker.key, name, None, {}, 200)

    with feed_writes_refused(stack, maker.principal):
        refused = await act_on_team_thing(admin.key, PRESETS.kind_key, name, "transfer", expect=503)
        assert refused["error"].startswith(
            f"preset {name} is {admin.principal}'s now; its former owner is not yet told: "
        ), refused
        assert _transfer_rows(stack, name) == [
            (PRESETS.kind_key, maker.principal, admin.principal, admin.principal, False)
        ]

    owner = (await admin.key.get(PRESETS.resource(name)))["owner"]
    assert owner == admin.principal

    await _told_row(stack, name)

    async def tells() -> list[dict[str, Any]]:
        listing = (await maker.account.get("/api/notifications"))["notifications"]
        return [note for note in listing if f" transferred your preset {name} to " in note["message"]]

    assert len(await tells()) == 1

    async def a_second_tell() -> list[dict[str, Any]] | None:
        found = await tells()
        return found if len(found) > 1 else None

    await wait_absent_async(
        a_second_tell, window=2 * OWNERSHIP_COMPLETE_INTERVAL_SECONDS, message="the former owner was told twice"
    )


async def test_a_service_principal_s_former_ownership_is_told_to_every_administrator_and_no_member(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    other_admin = await sign_in_person(stack, uniq, role="admin")
    member = await sign_in_person(stack, uniq, role="editor")
    service, display = await create_principal(root, uniq, kind="service")
    service_key = root.with_token((await mint_key_for(root, uniq, service))[1])
    name = slug(uniq, "service-held")
    await PRESETS.create(service_key, name, None, {}, 200)

    moved = await act_on_team_thing(admin.key, PRESETS.kind_key, name, "transfer")

    by = await display_name_of(root, admin.principal)
    told = transfer_told(by, f"{display}'s", "preset", name, by, moved["transferred_at"])
    notice = await told_once(admin.account, told, deadline=10.0)
    assert notice["audience"] == service
    for administrator in (other_admin.account, other_admin.key, root):
        assert len(await notifications_with_message(administrator, told)) == 1
    for outsider in (member.account, member.key):
        assert await notifications_with_message(outsider, told) == []


async def test_a_person_removed_before_the_completer_told_them_of_a_transfer_is_written_to_nobody(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    former = await keyed_principal(stack, uniq)
    name = slug(uniq, "removed-former-owner")
    await PRESETS.create(former.key, name, None, {}, 200)

    with feed_writes_refused(stack, former.principal):
        await act_on_team_thing(admin.key, PRESETS.kind_key, name, "transfer", expect=503)
        await remove_principal(admin.key, former.principal)

    await _told_row(stack, name)
    by = await display_name_of(root, admin.principal)
    for administrator in (admin.account, root):
        assert await _transfer_tells(administrator, by, "your", name) == []


async def test_a_service_principal_removed_before_the_completer_told_its_transfer_is_read_by_every_administrator(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    admin = await sign_in_person(stack, uniq, role="admin")
    other_admin = await sign_in_person(stack, uniq, role="admin")
    service = await keyed_principal(stack, uniq, kind="service")
    name = slug(uniq, "removed-service-owner")
    await PRESETS.create(service.key, name, None, {}, 200)
    by = await display_name_of(root, admin.principal)

    with deployment_feed_writes_refused(stack):
        await act_on_team_thing(admin.key, PRESETS.kind_key, name, "transfer", expect=503)
        await remove_principal(admin.key, service.principal)

    await _told_row(stack, name)
    for administrator in (admin.account, other_admin.account, root):
        assert len(await _transfer_tells(administrator, by, f"{service.name}'s", name)) == 1


# A condition jq cannot evaluate over the webhook body the case posts: the run fails on its first attempt.
_RAISING_CONDITION = ".any | tonumber > 0"


def _notices_of(listing: dict[str, Any], hook: str) -> list[dict[str, Any]]:
    return [note for note in listing["notifications"] if note["about"] == {"kind": "hooks", "name": hook}]


@pytest.mark.needs("probe-tools")
async def test_a_failed_hook_run_s_notice_stays_its_former_owner_s_once_the_hook_is_transferred(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    receiver = await sign_in_person(stack, uniq, role="editor")
    admin = await sign_in_person(stack, uniq, role="admin")
    hook = slug(uniq, "failing-hook")
    await HOOKS.create(maker.key, hook, maker.key_id, {"condition": {"content": _RAISING_CONDITION}}, 200)
    fired = await ApiClient(stack.origin()).request_raw("POST", f"/universal_webhook/{hook}", json={"any": "payload"})
    assert fired.status_code == 200, fired.text

    async def noticed() -> list[dict[str, Any]] | None:
        return _notices_of(await maker.account.get("/api/notifications"), hook) or None

    (notice,) = await wait_for_async(noticed, deadline=30.0, message=f"no notice names failed hook {hook!r}")

    await act_on_team_thing(admin.key, HOOKS.kind_key, hook, "transfer", to=receiver.principal)

    assert _notices_of(await maker.account.get("/api/notifications"), hook) == [notice]
    for reader in (receiver.account, receiver.key):
        assert _notices_of(await reader.get("/api/notifications"), hook) == []
