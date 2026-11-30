"""The notifications island of a restricted key, A against B and against the owner: a restricted key
reads the records its own acts wrote (``key``) and nothing else of its principal's feed, keyed on its
OWN id and never on its owner, a recipient (a where) never routing the feed. A completeness pin proves
the key reads its own per-identity feed under a flood of the deployment-wide feed; a siblings pin proves
two keys of one owner are two islands, and that the one write clamp addresses a key's write to its
owner's principal, refusing a principal outside that person and an id no principal bears."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.keys import create_service_owner, mint_key_for, provision_operator, two_service_identities
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:identity", "kind:interactions", "setting:seeded-access-control")


def _messages(listing: dict) -> list[str]:
    return [record["message"] for record in listing["notifications"]]


@pytest.mark.needs("kind:accounts", "setting:CHANNELS_NOTIFICATIONS_FEED_MAX=5")
async def test_notification_key_island_and_completeness(owned_keys_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    owned_a_id, owned_a_raw, owned_b_id, owned_b_raw = await two_service_identities(owned_keys_stack, uniq)
    root = owned_keys_stack.api(port=owned_keys_stack.port_a)
    # An administrator's session: reads its own feed and the deployment-wide one.
    operator = root.with_token(await provision_operator(owned_keys_stack, root, uniq))
    owned_a = root.with_token(owned_a_raw)
    owned_b = root.with_token(owned_b_raw)

    msg_a = uniq("na")
    msg_b = uniq("nb")
    msg_broadcast = uniq("bcast")
    # A's write carries B's id as its recipient (a delivery ADDRESS): the island keys on the
    # record's ``key`` (a who), never on its recipient (a where).
    await owned_a.post("/api/notifications", json={"message": msg_a, "recipient": owned_b_id})
    await owned_b.post("/api/notifications", json={"message": msg_b})
    await operator.post("/api/notifications", json={"message": msg_broadcast})

    a_feed = (await owned_a.get("/api/notifications"))["notifications"]
    assert [record["message"] for record in a_feed] == [msg_a]
    record_a = a_feed[0]
    assert record_a["key"] == owned_a_id
    assert record_a["recipient"] == owned_b_id
    # The key's no-audience write is addressed to its owner's principal, a service principal.
    assert record_a["audience"] == record_a["owner"]
    assert record_a["audience"] != owned_a_id

    b_messages = _messages(await owned_b.get("/api/notifications"))
    assert b_messages == [msg_b]

    # A service principal's records are the administrators': on the deployment-wide feed.
    assert {msg_a, msg_b, msg_broadcast} <= set(_messages(await operator.get("/api/notifications")))

    # Completeness pin: A's own record survives a flood that overflows the deployment-wide
    # feed (its max is 5 on this stack) — A reads its OWN per-identity feed.
    msg_a2 = uniq("na2")
    await owned_a.post("/api/notifications", json={"message": msg_a2})
    for _ in range(6):
        await operator.post("/api/notifications", json={"message": uniq("flood")})

    assert msg_a2 in _messages(await owned_a.get("/api/notifications"))
    assert msg_a2 not in _messages(await operator.get("/api/notifications"))


async def test_key_own_not_owner_notifications_two_siblings_under_one_owner(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    """Two keys minted under one service owner share the owner and differ in their own ids, so each
    is its own island: what one writes is read by it and never by its sibling."""
    root = owned_keys_stack.api(port=owned_keys_stack.port_a)
    owner_id = await create_service_owner(root, uniq)
    other_owner_id = await create_service_owner(root, uniq)
    owned_1_id, owned_1_raw = await mint_key_for(root, uniq, owner_id)
    owned_2_id, owned_2_raw = await mint_key_for(root, uniq, owner_id)
    owned_1 = root.with_token(owned_1_raw)
    owned_2 = root.with_token(owned_2_raw)

    msg_self = uniq("self")
    await owned_1.post("/api/notifications", json={"message": msg_self})
    one_feed = (await owned_1.get("/api/notifications"))["notifications"]
    record_self = next(record for record in one_feed if record["message"] == msg_self)
    assert (record_self["audience"], record_self["owner"], record_self["key"]) == (owner_id, owner_id, owned_1_id)
    assert record_self["about"] is None

    # The sibling under the same owner never reads it.
    assert msg_self not in _messages(await owned_2.get("/api/notifications"))

    # The one write clamp: a principal outside the owner's person is a 403, an id no
    # principal bears (the sibling key's own id) a 400, the owner's own principal lands.
    denied = await owned_1.request_raw(
        "POST", "/api/notifications", json={"message": uniq("other"), "audience": other_owner_id}
    )
    assert denied.status_code == 403, denied.text
    assert "a write may address only a principal of the writer's own person" in denied.text
    no_principal = await owned_1.request_raw(
        "POST", "/api/notifications", json={"message": uniq("sibling"), "audience": owned_2_id}
    )
    assert no_principal.status_code == 400, no_principal.text
    assert f"audience {owned_2_id} names no principal" in no_principal.text
    msg_owner = uniq("atowner")
    allowed = await owned_1.request_raw("POST", "/api/notifications", json={"message": msg_owner, "audience": owner_id})
    assert allowed.status_code == 200, allowed.text
    assert msg_owner in _messages(await owned_1.get("/api/notifications"))
    assert msg_owner not in _messages(await owned_2.get("/api/notifications"))
