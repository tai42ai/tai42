"""A conversation route as a door of a session, through the api door, on the fake kind.

A route whose ``agent`` target names a template opens one session per address, owned by the principal of its key, the
record's ``origin`` the route and the address; two first messages together open one. A route may name a session of
its owner's instead. The session's turn answers the address through the route's answer delivery; a structured event
is no input of a session; a thread delete closes the address's session.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.session_driving import SESSION_DEADLINE, event, events_named, person_key, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs(
    "kind:versioning", "setting:agent-kind:e2e-fake-kind", "store:redis", "setting:conversations:redis"
)


async def _route(api: ApiClient, name: str, *, runs_as: str, target_kind: str, target_name: str) -> Any:
    """A poll-only api route of the caller's, its turn run as ``runs_as``."""
    body = {
        "door": "api:conversations-messages",
        "target_kind": target_kind,
        "target_name": target_name,
        "runs_as": runs_as,
    }
    return await api.post(f"/api/conversations/{name}", json=body)


async def _send(api: ApiClient, route: str, user: str, text: str) -> dict[str, Any]:
    return await api.post(
        f"/api/conversations/{route}/messages", json={"external_user_id": user, "text": text, "wait_seconds": 0}
    )


async def _sessions(api: ApiClient) -> list[dict[str, Any]]:
    return (await api.get("/api/sessions"))["items"]


async def _route_opened(api: ApiClient, route: str) -> list[dict[str, Any]]:
    """The caller's sessions the route opened, once one is listed."""

    async def opened() -> list[dict[str, Any]]:
        return [row for row in await _sessions(api) if (row.get("origin") or {}).get("route") == route]

    return await wait_for_async(opened, deadline=SESSION_DEADLINE, message=f"no session of route {route} was listed")


async def _received(api: ApiClient, session_id: str, count: int) -> list[dict[str, Any]]:
    """The session's ``input.received`` frames, once ``count`` are logged."""

    async def logged() -> list[dict[str, Any]] | None:
        frames = await events_named(api, session_id, "input.received")
        return frames if len(frames) >= count else None

    return await wait_for_async(
        logged, deadline=SESSION_DEADLINE, message=f"{count} messages never reached {session_id}"
    )


async def test_a_route_opened_session_and_two_first_messages_at_once(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq)
    route = uniq("route-line").replace("_", "-")
    await _route(api, route, runs_as=key.key_id, target_kind="agent", target_name=agent)
    user = uniq("end-user")

    await asyncio.gather(_send(api, route, user, "one"), _send(api, route, user, "two"))

    (opened,) = await _route_opened(api, route)
    assert opened["origin"]["route"] == route
    assert opened["origin"]["address"].endswith(f"/{user}")
    detail = await api.get(f"/api/sessions/{opened['id']}")
    assert detail["origin"] == opened["origin"]
    received = await _received(api, opened["id"], 2)
    assert sorted(frame["data"]["text"] for frame in received) == ["one", "two"]
    assert {frame["data"]["door"] for frame in received} == {"api:conversations-messages"}
    assert {frame["data"]["reply_to"]["route"] for frame in received} == {route}


async def test_a_route_opened_session_s_reply_is_read_back_from_the_route(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq)
    route = uniq("route-reply").replace("_", "-")
    await _route(api, route, runs_as=key.key_id, target_kind="agent", target_name=agent)

    await _send(api, route, uniq("end-user"), "hello")

    (opened,) = await _route_opened(api, route)
    await event(api, opened["id"], "turn.ended")
    (final,) = await events_named(api, opened["id"], "message.final")
    reply = await api.get(f"/api/conversations/{route}/messages/session-{opened['id']}-{final['seq']}")
    assert (reply["answer_status"], reply["answer"]) == ("answered", final["data"]["text"])


async def test_a_route_targeting_a_session_of_its_owner_and_one_of_another_s(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq)
    session = await api.post("/api/sessions", json={"agent": agent})
    await state(api, session["id"], "idle")
    route = uniq("route-session").replace("_", "-")
    await _route(api, route, runs_as=key.key_id, target_kind="session", target_name=session["id"])

    await _send(api, route, uniq("end-user"), "to the session")

    (received,) = await _received(api, session["id"], 1)
    assert received["data"]["text"] == "to the session"
    other = person_key(ownership_stack, uniq)
    other_api = other.api(ownership_stack.base_url())
    refused = await refusal_of(
        other_api,
        "POST",
        f"/api/conversations/{uniq('route-other').replace('_', '-')}",
        json={
            "door": "api:conversations-messages",
            "target_kind": "session",
            "target_name": session["id"],
            "runs_as": other.key_id,
        },
    )
    assert refused == (400, f"session {session['id']} is not yours")


@pytest.mark.parametrize(("target_kind", "noun"), [("agent", "an agent"), ("session", "a session")])
async def test_an_event_posted_to_an_agent_or_a_session_route_is_refused(
    ownership_stack: TaiStack, uniq: Callable[[str], str], target_kind: str, noun: str
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq)
    target = agent
    if target_kind == "session":
        target = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    route = uniq("route-events").replace("_", "-")
    await _route(api, route, runs_as=key.key_id, target_kind=target_kind, target_name=target)

    refused = await refusal_of(
        api,
        "POST",
        f"/api/conversations/{route}/events",
        json={"address": uniq("end-user"), "event": {"event_id": uniq("evt"), "kind": "neutral", "payload": {}}},
    )

    assert refused == (409, f"conversation route {route} targets {noun}; an event can only run a tool target")
    assert [row for row in await _sessions(api) if (row.get("origin") or {}).get("route") == route] == []


async def test_a_thread_delete_closes_the_address_s_session(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq)
    route = uniq("route-delete").replace("_", "-")
    await _route(api, route, runs_as=key.key_id, target_kind="agent", target_name=agent)
    sent = await _send(api, route, uniq("end-user"), "hi")
    (opened,) = await _route_opened(api, route)

    query = urlencode({"thread_id": sent["thread_id"], "force": "true"})
    await api.delete(f"/api/conversations/{route}/thread?{query}")

    await event(api, opened["id"], "session.closed")
