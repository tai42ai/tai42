"""The notifications feed read per principal, and the one write clamp on the note's door.

Over ``owned_keys_stack`` (access control on, the Postgres accounts provider): members and
administrators sign in as accounts and mint keys of their own, so every case reads a record
through the account, through a key, and as the people who must not read it; an administrator's key
reads as the key once its principal's administrator role is removed. A member's write to another
principal of their own person, and a read of that other principal's whole feed, run over
``build_person_feed_stack``, whose neutral accounts provider holds a member of two principals; the
second is an administrator, so its ``*`` key reads its principal's feed and the deployment-wide feed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from tai42_e2e import Infra, wait_for_async
from tai42_e2e.booting import boot_stack
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import PERSON_FEED_MEMBERS, build_person_feed_stack
from tai42_e2e.member_admin import handle_for_user, update_member
from tai42_e2e.stack import TaiStack

from ._ownership_support import notifications_with_message, sign_in_person

pytestmark = pytest.mark.needs("kind:identity", "kind:interactions", "kind:accounts", "setting:seeded-access-control")

_OUTSIDE_PERSON = "a write may address only a principal of the writer's own person"

#: The member of two principals' second principal, the person-feed stack's one administrator principal.
_PERSON_FEED_ADMIN = PERSON_FEED_MEMBERS["e2e-feed-two"][1]


@pytest.fixture(scope="module")
def person_feed_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from boot_stack(infra, tmp_path_factory.mktemp("person-feed"), build_person_feed_stack, seed_auth=True)


async def _service_principal(stack: TaiStack, uniq: Callable[[str], str]) -> str:
    created = await stack.api(port=stack.port_a).post(
        "/api/auth/principals", json={"kind": "service", "display_name": uniq("svc"), "role": "editor"}
    )
    return created["user_id"]


async def _person_feed_root(stack: TaiStack) -> ApiClient:
    """The root client of the person-feed stack, its members' principals created unless they stand:
    ``_PERSON_FEED_ADMIN`` an administrator, every other an editor."""
    root = stack.api(port=stack.port_a)
    standing = {row["user_id"] for row in await root.get("/api/auth/principals")}
    for principals in PERSON_FEED_MEMBERS.values():
        for principal in principals:
            if principal not in standing:
                await root.post(
                    "/api/auth/principals",
                    json={
                        "kind": "human",
                        "user_id": principal,
                        "display_name": principal,
                        "role": "admin" if principal == _PERSON_FEED_ADMIN else "editor",
                    },
                )
    return root


async def _messages(reader: ApiClient) -> list[str]:
    return [record["message"] for record in (await reader.get("/api/notifications"))["notifications"]]


async def test_a_member_s_unaddressed_note_is_addressed_to_their_principal_from_either_binding(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    member = await sign_in_person(owned_keys_stack, uniq, role="editor")
    other = await sign_in_person(owned_keys_stack, uniq, role="editor")
    admin = await sign_in_person(owned_keys_stack, uniq, role="admin")

    by_account, by_key = uniq("by-account"), uniq("by-key")
    await member.account.post("/api/notifications", json={"message": by_account})
    await member.key.post("/api/notifications", json={"message": by_key})

    (account_record,) = await notifications_with_message(member.account, by_account)
    assert (account_record["audience"], account_record["owner"], account_record["key"]) == (
        member.principal,
        member.principal,
        None,
    )
    (key_record,) = await notifications_with_message(member.account, by_key)
    assert (key_record["audience"], key_record["owner"], key_record["key"]) == (
        member.principal,
        member.principal,
        member.key_id,
    )
    assert key_record["about"] is None
    # The key reads what it wrote and nothing else of its principal's.
    assert await _messages(member.key) == [by_key]
    for outsider in (other.account, other.key, admin.account, admin.key):
        assert {by_account, by_key}.isdisjoint(await _messages(outsider))


async def test_an_administrator_s_unaddressed_note_is_deployment_wide_from_either_binding(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    admin = await sign_in_person(owned_keys_stack, uniq, role="admin")
    second_admin = await sign_in_person(owned_keys_stack, uniq, role="admin")
    member = await sign_in_person(owned_keys_stack, uniq, role="editor")

    by_account, by_key = uniq("admin-account"), uniq("admin-key")
    await admin.account.post("/api/notifications", json={"message": by_account})
    await admin.key.post("/api/notifications", json={"message": by_key})

    for reader in (admin.account, admin.key, second_admin.account, second_admin.key):
        assert {by_account, by_key} <= set(await _messages(reader))
    (key_record,) = await notifications_with_message(second_admin.account, by_key)
    assert key_record["audience"] is None
    for outsider in (member.account, member.key):
        assert {by_account, by_key}.isdisjoint(await _messages(outsider))


async def test_a_member_naming_another_person_is_refused_and_an_administrator_names_anyone(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    member = await sign_in_person(owned_keys_stack, uniq, role="editor")
    other = await sign_in_person(owned_keys_stack, uniq, role="editor")
    admin = await sign_in_person(owned_keys_stack, uniq, role="admin")
    second_admin = await sign_in_person(owned_keys_stack, uniq, role="admin")

    for writer in (member.account, member.key):
        refused = await writer.request_raw(
            "POST", "/api/notifications", json={"message": uniq("refused"), "audience": other.principal}
        )
        assert refused.status_code == 403, refused.text
        assert _OUTSIDE_PERSON in refused.text

    for writer, label in ((admin.account, "to-member-account"), (admin.key, "to-member-key")):
        message = uniq(label)
        await writer.post("/api/notifications", json={"message": message, "audience": member.principal})
        # Read by its addressee and by its writer, and by nobody else — an administrator among them.
        assert message in await _messages(member.account)
        assert message in await _messages(admin.account)
        for outsider in (other.account, second_admin.account, member.key):
            assert message not in await _messages(outsider)


async def test_an_administrator_s_key_reads_its_own_records_once_its_principal_s_administrator_role_is_removed(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = owned_keys_stack.api(port=owned_keys_stack.port_a)
    admin = await sign_in_person(owned_keys_stack, uniq, role="admin")
    by_account, by_key = uniq("admin-account"), uniq("admin-key")
    await admin.account.post("/api/notifications", json={"message": by_account})
    await admin.key.post("/api/notifications", json={"message": by_key})
    assert {by_account, by_key} <= set(await _messages(admin.key))

    await update_member(root, await handle_for_user(root, admin.principal), role="editor")

    async def read_as_its_key() -> list[str] | None:
        messages = await _messages(admin.key)
        return messages if by_account not in messages else None

    messages = await wait_for_async(
        read_as_its_key, deadline=10.0, message="the key kept its principal's read after the administrator role went"
    )
    assert by_key in messages


async def test_an_audience_no_principal_bears_is_refused_from_every_role(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    member = await sign_in_person(owned_keys_stack, uniq, role="editor")
    admin = await sign_in_person(owned_keys_stack, uniq, role="admin")
    ghost = uniq("ghost")

    for writer in (admin.account, member.key):
        refused = await writer.request_raw("POST", "/api/notifications", json={"message": "hi", "audience": ghost})
        assert refused.status_code == 400, refused.text
        assert f"audience {ghost} names no principal" in refused.text


async def test_a_note_to_a_service_principal_is_read_by_every_administrator(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    admin = await sign_in_person(owned_keys_stack, uniq, role="admin")
    second_admin = await sign_in_person(owned_keys_stack, uniq, role="admin")
    member = await sign_in_person(owned_keys_stack, uniq, role="editor")
    service = await _service_principal(owned_keys_stack, uniq)

    message = uniq("to-service")
    await admin.account.post("/api/notifications", json={"message": message, "audience": service})

    (record,) = await notifications_with_message(second_admin.account, message)
    assert record["audience"] == service
    assert message in await _messages(second_admin.key)
    assert message not in await _messages(member.account)


async def test_a_record_whose_readers_are_one_principal_lands_once(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    member = await sign_in_person(owned_keys_stack, uniq, role="editor")
    message = uniq("mine")
    await member.account.post("/api/notifications", json={"message": message, "audience": member.principal})

    assert (await _messages(member.account)).count(message) == 1


async def test_a_member_s_key_naming_their_person_s_other_principal_lands_and_another_person_s_is_refused(
    person_feed_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = await _person_feed_root(person_feed_stack)
    (writer, second), (other,) = PERSON_FEED_MEMBERS["e2e-feed-two"], PERSON_FEED_MEMBERS["e2e-feed-one"]
    key_id, raw = await mint_key_for(root, uniq, writer)
    key = root.with_token(raw)

    message = uniq("to-my-second")
    await key.post("/api/notifications", json={"message": message, "audience": second})
    (record,) = await notifications_with_message(key, message)
    assert (record["audience"], record["owner"], record["key"]) == (second, writer, key_id)

    refused = await key.request_raw("POST", "/api/notifications", json={"message": uniq("refused"), "audience": other})
    assert refused.status_code == 403, refused.text
    assert _OUTSIDE_PERSON in refused.text


async def test_a_member_s_record_is_not_read_through_the_whole_feed_of_another_principal_of_their_person(
    person_feed_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = await _person_feed_root(person_feed_stack)
    first, second = PERSON_FEED_MEMBERS["e2e-feed-two"]
    _first_id, first_raw = await mint_key_for(root, uniq, first)
    _second_id, second_raw = await mint_key_for(root, uniq, second, scopes=["*"])
    first_key, second_reader = root.with_token(first_raw), root.with_token(second_raw)

    mine, to_second = uniq("first-note"), uniq("to-second")
    await first_key.post("/api/notifications", json={"message": mine})
    await first_key.post("/api/notifications", json={"message": to_second, "audience": second})

    (record,) = await notifications_with_message(first_key, mine)
    assert record["audience"] == first
    # The administrator principal's read: its principal's feed and the deployment-wide feed.
    second_reads = await _messages(second_reader)
    assert to_second in second_reads
    assert mine not in second_reads
