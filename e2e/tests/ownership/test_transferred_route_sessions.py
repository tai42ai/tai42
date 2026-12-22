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

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.api_routes import api_route, api_route_body, route_message, route_opened_session
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.route_reply_texts import UNAVAILABLE_TEXT
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import events_named
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import opened, template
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
    await api_route(maker.key, route, "agent", agent, maker.key_id)
    user = uniq("end-user")
    await route_message(root, route, user, "before", wait_seconds=20)
    before = await route_opened_session(maker.key, route)
    assert await _inputs(maker.key, before, 1) == ["before"]

    await _transfer(stack, uniq, route, receiver)
    await api_route(receiver.key, route, "agent", agent, receiver.key_id)
    await route_message(root, route, user, "after", wait_seconds=20)

    after = await route_opened_session(receiver.key, route)
    assert after != before
    assert await _inputs(receiver.key, after, 1) == ["after"]
    kept = await maker.key.get(f"/api/sessions/{before}")
    assert kept["owner"] == maker.principal
    assert kept["state"] not in ("closing", "closed", "expired", "failed"), kept["state"]
    assert await _inputs(maker.key, before, 1) == ["before"]


async def test_a_session_route_answers_unavailable_until_its_new_owner_retargets_and_rekeys_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    root = stack.api()
    maker = await sign_in_person(stack, uniq, role="editor")
    receiver = await sign_in_person(stack, uniq, role="editor")
    previous = await opened(maker.key, await template(maker.key, uniq))
    route = slug(uniq, "moved-session-route")
    await api_route(maker.key, route, "session", previous, maker.key_id)
    user = uniq("end-user")

    await _transfer(stack, uniq, route, receiver)
    refused = await route_message(root, route, user, "while moved", wait_seconds=20)

    record = await root.get(f"/api/conversations/{route}/messages/{refused['message_id']}")
    assert (record["answer_status"], record["answer"]) == ("error", UNAVAILABLE_TEXT)
    assert await events_named(maker.key, previous, "input.received") == []
    rekeyed_only = await refusal_of(
        receiver.key, "POST", f"/api/conversations/{route}", json=api_route_body("session", previous, receiver.key_id)
    )
    assert rekeyed_only == (400, f"session {previous} is not yours")

    own = await opened(receiver.key, await template(receiver.key, uniq))
    await state(receiver.key, own, "idle")
    await api_route(receiver.key, route, "session", own, receiver.key_id)
    await route_message(root, route, user, "retargeted", wait_seconds=20)

    assert await _inputs(receiver.key, own, 1) == ["retargeted"]
    assert await events_named(maker.key, previous, "input.received") == []
