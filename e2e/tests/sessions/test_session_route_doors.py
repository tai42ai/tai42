"""A conversation route as a door of a session, through the api door, on the fake kind.

A route whose ``agent`` target names a template opens one session per address, owned by the principal of its key, the
record's ``origin`` the route as its record and the address as its key, on the list and the detail; two first messages
together open one. A route may name a session of its owner's instead. The session's turn answers the address through
the route's answer delivery; a thread delete closes the address's session on an agent target, and on a session target
forgets the thread and leaves the session open. ``tai conversations delete-thread`` is refused as the route refuses
while the session's turn waits, and closes it with ``--force``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from tai42_e2e.api_routes import api_route, api_route_body, route_message, route_opened_row, route_outcome
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.session_cli import SessionCli, table_rows
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event, events_named
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import person_key, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, cli_refusal, run_tai
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs(
    "kind:versioning", "setting:agent-kind:e2e-fake-kind", "store:redis", "setting:conversations:redis"
)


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
    await api_route(api, route, "agent", agent, key.key_id)
    user = uniq("end-user")

    await asyncio.gather(
        route_message(api, route, user, "one", wait_seconds=0), route_message(api, route, user, "two", wait_seconds=0)
    )

    opened = await route_opened_row(api, route)
    assert opened["origin"]["record"] == {"kind": "route", "name": route}
    assert opened["origin"]["key"].endswith(f"/{user}")
    detail = await api.get(f"/api/sessions/{opened['id']}")
    assert detail["origin"] == opened["origin"]
    received = await _received(api, opened["id"], 2)
    assert {frame["data"]["reply_to"]["address"] for frame in received} == {opened["origin"]["key"]}
    assert sorted(frame["data"]["text"] for frame in received) == ["one", "two"]
    assert {frame["data"]["door"] for frame in received} == {"api:conversations-messages"}
    assert {frame["data"]["reply_to"]["route"] for frame in received} == {route}


@pytest.mark.needs("cli")
async def test_the_cli_s_list_names_the_address_that_opened_the_session(
    ownership_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    route = uniq("route-listed").replace("_", "-")
    await api_route(api, route, "agent", await template(api, uniq), key.key_id)
    await route_message(api, route, uniq("end-user"), "hello", wait_seconds=0)
    opened = await route_opened_row(api, route)

    (row,) = table_rows(SessionCli(ownership_stack.base_url(), key, tmp_path).printed("list"))

    assert (row["id"], row["origin_key"]) == (opened["id"], opened["origin"]["key"])


async def test_a_route_opened_session_s_reply_is_read_back_from_the_route(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq)
    route = uniq("route-reply").replace("_", "-")
    await api_route(api, route, "agent", agent, key.key_id)

    await route_message(api, route, uniq("end-user"), "hello", wait_seconds=0)

    opened = await route_opened_row(api, route)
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
    await api_route(api, route, "session", session["id"], key.key_id)

    await route_message(api, route, uniq("end-user"), "to the session", wait_seconds=0)

    (received,) = await _received(api, session["id"], 1)
    assert received["data"]["text"] == "to the session"
    other = person_key(ownership_stack, uniq)
    other_api = other.api(ownership_stack.base_url())
    refused = await refusal_of(
        other_api,
        "POST",
        f"/api/conversations/{uniq('route-other').replace('_', '-')}",
        json=api_route_body("session", session["id"], other.key_id),
    )
    assert refused == (400, f"session {session['id']} is not yours")


async def test_a_thread_delete_closes_the_address_s_session(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq)
    route = uniq("route-delete").replace("_", "-")
    await api_route(api, route, "agent", agent, key.key_id)
    sent = await route_message(api, route, uniq("end-user"), "hi", wait_seconds=0)
    opened = await route_opened_row(api, route)
    await route_outcome(api, route, sent["message_id"])

    query = urlencode({"thread_id": sent["thread_id"], "force": "true"})
    await api.delete(f"/api/conversations/{route}/thread?{query}")

    assert (await api.get(f"/api/conversations/{route}/threads"))["items"] == []
    await event(api, opened["id"], "session.closed")


@pytest.mark.needs("cli")
async def test_the_cli_s_thread_delete_is_refused_while_a_turn_waits_and_closes_the_session_forced(
    ownership_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq, kind_settings={"ask": {"question": uniq("which-one")}})
    route = uniq("route-delete-cli").replace("_", "-")
    await api_route(api, route, "agent", agent, key.key_id)
    sent = await route_message(api, route, uniq("end-user"), "hi", wait_seconds=0)
    opened = await route_opened_row(api, route)
    await state(api, opened["id"], "waiting")
    await route_outcome(api, route, sent["message_id"])
    origin = ownership_stack.origin(ownership_stack.port_a)
    delete = ["conversations", "delete-thread", route, sent["thread_id"]]

    refused = run_tai(origin, key.token, tmp_path, *delete, json_flag=False)
    assert cli_refusal(refused, 409) == "a turn is running; close with force to stop it"
    assert await events_named(api, opened["id"], "session.closed") == []

    deleted = cli_json(run_tai(origin, key.token, tmp_path, *delete, "--force"))
    assert (deleted["route_name"], deleted["thread_id"]) == (route, sent["thread_id"])
    await event(api, opened["id"], "session.closed")


@pytest.mark.parametrize("force", ["false", "true"])
async def test_a_thread_delete_on_a_session_target_forgets_the_thread_and_leaves_the_session_open(
    ownership_stack: TaiStack, uniq: Callable[[str], str], force: str
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq)
    session = await api.post("/api/sessions", json={"agent": agent})
    await state(api, session["id"], "idle")
    route = uniq("route-delete-session").replace("_", "-")
    await api_route(api, route, "session", session["id"], key.key_id)
    sent = await route_message(api, route, uniq("end-user"), "hi", wait_seconds=0)
    await event(api, session["id"], "turn.ended")

    query = urlencode({"thread_id": sent["thread_id"], "force": force})
    deleted = await api.delete(f"/api/conversations/{route}/thread?{query}")

    assert deleted["removed"] >= 1
    refused = await refusal_of(api, "GET", f"/api/conversations/{route}/messages/{sent['message_id']}")
    assert refused == (404, f"conversation record not found: {sent['message_id']!r}")
    await state(api, session["id"], "idle")
    assert await events_named(api, session["id"], "session.closed") == []
