"""The sessions of a conversation route transferred to another owner.

Over ``ownership_stack`` (access control on), on the fake kind, a route made by one editor and transferred by an
administrator to another:

- an agent-targeted route's address whose open session is the previous owner's opens a new session for the new
  key's principal on its next message once the new owner re-keys the route; the previous owner's session is
  untouched and still theirs;
- a session-targeted route answers ``unavailable`` until its new owner re-targets and re-keys it in one edit; the
  edit naming the previous owner's session is refused ``400 session <id> is not yours``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.session_driving import SESSION_DEADLINE, events_named, opened, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing

from ._ownership_support import ROUTES, SignedInPerson, sign_in_person, slug

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "kind:versioning",
    "setting:seeded-access-control",
    "setting:agent-kind:e2e-fake-kind",
    "store:redis",
    "setting:conversations:redis",
)

#: The built-in ``reply_texts.unavailable``.
_UNAVAILABLE = "This line is not available right now."


def _route_body(person: SignedInPerson, target_kind: str, target_name: str) -> dict[str, Any]:
    """A poll-only api route of ``person``'s, run as their key."""
    return {
        "door": "api:conversations-messages",
        "target_kind": target_kind,
        "target_name": target_name,
        "runs_as": person.key_id,
    }


async def _send(root: ApiClient, route: str, user: str, text: str) -> dict[str, Any]:
    """Post ``text`` from ``user`` on ``route``, answered within the call where the turn answers at once."""
    return await root.post(
        f"/api/conversations/{route}/messages", json={"external_user_id": user, "text": text, "wait_seconds": 20}
    )


async def _route_opened(api: ApiClient, route: str) -> dict[str, Any]:
    """The one session of the caller's that ``route`` opened, once it is listed."""

    async def listed() -> list[dict[str, Any]]:
        rows = (await api.get("/api/sessions"))["items"]
        return [row for row in rows if (row.get("origin") or {}).get("route") == route]

    (row,) = await wait_for_async(listed, deadline=SESSION_DEADLINE, message=f"no session of route {route} listed")
    return row


async def _inputs(api: ApiClient, session_id: str, count: int) -> list[str]:
    """The texts of the session's ``input.received`` frames, once ``count`` are logged."""

    async def logged() -> list[str] | None:
        texts = [frame["data"]["text"] for frame in await events_named(api, session_id, "input.received")]
        return texts if len(texts) >= count else None

    return await wait_for_async(logged, deadline=SESSION_DEADLINE, message=f"{count} inputs never reached {session_id}")


async def _transfer(stack: TaiStack, uniq: Callable[[str], str], route: str, receiver: SignedInPerson) -> None:
    admin = await sign_in_person(stack, uniq, role="admin")
    await act_on_team_thing(admin.key, ROUTES.kind_key, route, "transfer", to=receiver.principal)


async def test_an_agent_routes_address_opens_a_session_of_the_new_owner_and_leaves_the_previous_one_theirs(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    maker = await sign_in_person(stack, uniq, role="editor")
    receiver = await sign_in_person(stack, uniq, role="editor")
    agent = await template(maker.key, uniq)
    await maker.key.post(f"/api/agents/{agent}/share", json={"with": [receiver.principal]})
    route = slug(uniq, "moved-agent-route")
    await maker.key.post(f"/api/conversations/{route}", json=_route_body(maker, "agent", agent))
    user = uniq("end-user")
    await _send(root, route, user, "before")
    before = await _route_opened(maker.key, route)
    assert await _inputs(maker.key, before["id"], 1) == ["before"]

    await _transfer(stack, uniq, route, receiver)
    await receiver.key.post(f"/api/conversations/{route}", json=_route_body(receiver, "agent", agent))
    await _send(root, route, user, "after")

    after = await _route_opened(receiver.key, route)
    assert after["id"] != before["id"]
    assert await _inputs(receiver.key, after["id"], 1) == ["after"]
    kept = await maker.key.get(f"/api/sessions/{before['id']}")
    assert kept["owner"] == maker.principal
    assert kept["state"] not in ("closing", "closed", "expired", "failed"), kept["state"]
    assert await _inputs(maker.key, before["id"], 1) == ["before"]


async def test_a_session_route_answers_unavailable_until_its_new_owner_retargets_and_rekeys_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    maker = await sign_in_person(stack, uniq, role="editor")
    receiver = await sign_in_person(stack, uniq, role="editor")
    previous = await opened(maker.key, await template(maker.key, uniq))
    route = slug(uniq, "moved-session-route")
    await maker.key.post(f"/api/conversations/{route}", json=_route_body(maker, "session", previous))
    user = uniq("end-user")

    await _transfer(stack, uniq, route, receiver)
    refused = await _send(root, route, user, "while moved")

    record = await root.get(f"/api/conversations/{route}/messages/{refused['message_id']}")
    assert (record["answer_status"], record["answer"]) == ("error", _UNAVAILABLE)
    assert await events_named(maker.key, previous, "input.received") == []
    rekeyed_only = await refusal_of(
        receiver.key, "POST", f"/api/conversations/{route}", json=_route_body(receiver, "session", previous)
    )
    assert rekeyed_only == (400, f"session {previous} is not yours")

    own = await opened(receiver.key, await template(receiver.key, uniq))
    await state(receiver.key, own, "idle")
    await receiver.key.post(f"/api/conversations/{route}", json=_route_body(receiver, "session", own))
    await _send(root, route, user, "retargeted")

    assert await _inputs(receiver.key, own, 1) == ["retargeted"]
    assert await events_named(maker.key, previous, "input.received") == []
