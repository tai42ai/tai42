"""What a session answers the address of a route-delivered message, through the api door, on the fake kind.

Every refusal a route-delivered message meets answers its sender from the route's catalogue and is the route's failed
turn of the address, no input of the session: ``unavailable`` for a session-targeted route whose session has closed,
``rejected_unsupported_type`` for an attachment the platform does not serve. An accepted message later dropped — the
session closed with it queued — is answered ``unavailable``; a turn that fails, and one a forced close stops, before a
``message.final`` of its own went back, is answered with the route's ``error`` text; each is a reply of the session to
the input's address. An engine-originated turn of a route-opened session answers to the record's ``origin``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    close,
    event,
    events_named,
    opened,
    person_key,
    state,
    template,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs(
    "kind:versioning", "setting:agent-kind:e2e-fake-kind", "store:redis", "setting:conversations:redis"
)

#: The catalogue's built-in texts the session's answers and the route's refusals read.
_UNAVAILABLE = "This line is not available right now."
_ERROR = "Sorry, something went wrong handling your message. Please try again."
_UNSUPPORTED = "This content type is not supported here."


async def _route(api: ApiClient, uniq: Callable[[str], str], runs_as: str, target_kind: str, target: str) -> str:
    """A poll-only api route of the caller's to ``target``, its turn run as ``runs_as``; its name."""
    name = uniq("route-answers").replace("_", "-")
    body = {"door": "api:conversations-messages", "target_kind": target_kind, "target_name": target, "runs_as": runs_as}
    await api.post(f"/api/conversations/{name}", json=body)
    return name


async def _send(api: ApiClient, route: str, user: str, text: str, **more: Any) -> dict[str, Any]:
    body = {"external_user_id": user, "text": text, "wait_seconds": 20, **more}
    return await api.post(f"/api/conversations/{route}/messages", json=body)


async def _route_opened(api: ApiClient, route: str) -> str:
    """The id of the one session of the caller's that ``route`` opened, once it is listed."""

    async def listed() -> list[str]:
        rows = (await api.get("/api/sessions"))["items"]
        return [row["id"] for row in rows if (row.get("origin") or {}).get("route") == route]

    (session_id,) = await wait_for_async(listed, deadline=SESSION_DEADLINE, message=f"route {route} opened nothing")
    return session_id


async def _reply(api: ApiClient, route: str, reply_id: str) -> dict[str, Any]:
    """The session's reply ``reply_id`` on ``route``, once its record is written."""

    async def written() -> dict[str, Any] | None:
        response = await api.request_raw("GET", f"/api/conversations/{route}/messages/{reply_id}")
        return response.json()["data"] if response.status_code == 200 else None

    return await wait_for_async(written, deadline=SESSION_DEADLINE, message=f"no reply {reply_id} on route {route}")


async def _input_ids(api: ApiClient, session_id: str, count: int) -> dict[str, str]:
    """Each logged input's id by its text, once ``count`` are logged."""

    async def logged() -> dict[str, str] | None:
        frames = await events_named(api, session_id, "input.received")
        return {frame["data"]["text"]: frame["data"]["input_id"] for frame in frames} if len(frames) >= count else None

    return await wait_for_async(logged, deadline=SESSION_DEADLINE, message=f"{count} inputs never reached {session_id}")


async def _engine_turn_final(api: ApiClient, session_id: str) -> dict[str, Any]:
    """The ``message.final`` of the session's engine-originated turn, once it is logged."""

    async def logged() -> dict[str, Any] | None:
        engine_turns = {
            frame["turn"]
            for frame in await events_named(api, session_id, "turn.started")
            if frame["data"].get("origin", {}).get("source") == "engine"
        }
        finals = [
            frame for frame in await events_named(api, session_id, "message.final") if frame["turn"] in engine_turns
        ]
        return finals[0] if finals else None

    return await wait_for_async(
        logged, deadline=SESSION_DEADLINE, message=f"{session_id} logged no engine turn's final"
    )


async def test_a_turn_a_forced_close_stops_answers_error_and_the_input_it_drops_unavailable(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    route = await _route(api, uniq, key.key_id, "agent", await template(api, uniq, kind_settings={"hold": True}))
    user = uniq("end-user")
    await _send(api, route, user, "held")
    session_id = await _route_opened(api, route)
    await event(api, session_id, "turn.started")
    await _send(api, route, user, "queued")
    inputs = await _input_ids(api, session_id, 2)

    await close(api, session_id)

    stopped = await _reply(api, route, f"session-{session_id}-input-{inputs['held']}")
    dropped = await _reply(api, route, f"session-{session_id}-input-{inputs['queued']}")
    assert (stopped["answer"], dropped["answer"]) == (_ERROR, _UNAVAILABLE)
    origin = (await api.get(f"/api/sessions/{session_id}"))["origin"]
    assert stopped["client_address"] == dropped["client_address"] == origin["address"]


async def test_a_turn_that_fails_answers_error(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq, kind_settings={"malformed": "frameless"})
    route = await _route(api, uniq, key.key_id, "agent", agent)

    await _send(api, route, uniq("end-user"), "fails")

    session_id = await _route_opened(api, route)
    inputs = await _input_ids(api, session_id, 1)
    failed = await _reply(api, route, f"session-{session_id}-input-{inputs['fails']}")
    assert failed["answer"] == _ERROR
    (refused,) = await events_named(api, session_id, "error")
    assert refused["data"]["code"] == "event_refused"
    assert await events_named(api, session_id, "message.final") == []


async def test_a_closed_session_s_route_and_an_unserved_attachment_are_refused_from_the_catalogue(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    session_id = await opened(api, await template(api, uniq))
    route = await _route(api, uniq, key.key_id, "session", session_id)
    user = uniq("end-user")

    unserved = await _send(
        api, route, user, "a picture", attachments=[{"kind": "image", "url": "https://example.com/picture.png"}]
    )
    await close(api, session_id)
    await state(api, session_id, "closed")
    closed = await _send(api, route, user, "after the close")

    for sent, text in ((unserved, _UNSUPPORTED), (closed, _UNAVAILABLE)):
        record = await api.get(f"/api/conversations/{route}/messages/{sent['message_id']}")
        assert (record["answer_status"], record["answer"]) == ("error", text), record
    assert await events_named(api, session_id, "input.received") == []


async def test_an_engine_turn_of_a_route_opened_session_answers_to_its_origin(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq, keep_running=True, kind_settings={"engine_event": "scheduled-wakeup"})
    route = await _route(api, uniq, key.key_id, "agent", agent)
    user = uniq("end-user")

    await _send(api, route, user, "wake")

    session_id = await _route_opened(api, route)
    final = await _engine_turn_final(api, session_id)
    reply = await _reply(api, route, f"session-{session_id}-{final['seq']}")
    origin = (await api.get(f"/api/sessions/{session_id}"))["origin"]
    assert (reply["answer"], reply["client_address"]) == ("engine: scheduled-wakeup", origin["address"])
