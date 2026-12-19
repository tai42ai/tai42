"""What a session answers the address of a route-delivered message, through the api door, on the fake kind.

Every refusal a route-delivered message meets answers its sender from the route's catalogue and is the route's failed
turn of the address, no input of the session: ``unavailable`` for a session-targeted route whose session has closed,
``rejected_unsupported_type`` for an image the session's kind reads not. An accepted message later dropped — the
session closed with it queued — is answered ``unavailable``; a turn that fails, and one a forced close stops, before a
``message.final`` of its own went back, is answered with the route's ``error`` text; each is a reply of the session to
the input's address. An engine-originated turn of a route-opened session answers to the record's ``origin``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.api_routes import api_route, route_message, route_opened_session, route_reply
from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.route_reply_texts import ERROR_ANSWER_TEXT, UNAVAILABLE_TEXT, UNSUPPORTED_TEXT
from tai42_e2e.session_log import engine_turn_final, event, events_named, input_ids
from tai42_e2e.session_route_targets import served_attachment
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, person_key, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs(
    "kind:versioning", "setting:agent-kind:e2e-fake-kind", "store:redis", "setting:conversations:redis"
)


async def _route(api: ApiClient, uniq: Callable[[str], str], runs_as: str, target_kind: str, target: str) -> str:
    """A poll-only api route of the caller's to ``target``, its turn run as ``runs_as``; its name."""
    name = uniq("route-answers").replace("_", "-")
    await api_route(api, name, target_kind, target, runs_as)
    return name


async def test_a_turn_a_forced_close_stops_answers_error_and_the_input_it_drops_unavailable(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq, kind_settings={"hold": True, "unanswered_after_hold": True})
    session_id = await opened(api, agent)
    route = await _route(api, uniq, key.key_id, "session", session_id)
    # A thread's next message waits for its turn's end, so the queued input is another address's.
    held = await route_message(api, route, uniq("end-user"), "held", wait_seconds=20)
    await event(api, session_id, "turn.started")
    queued = await route_message(api, route, uniq("end-user"), "queued", wait_seconds=20)
    inputs = await input_ids(api, session_id, 2)

    await close(api, session_id)

    stopped = await route_reply(api, route, f"session-{session_id}-input-{inputs['held']}")
    dropped = await route_reply(api, route, f"session-{session_id}-input-{inputs['queued']}")
    assert (stopped["answer"], dropped["answer"]) == (ERROR_ANSWER_TEXT, UNAVAILABLE_TEXT)
    for reply, sent in ((stopped, held), (dropped, queued)):
        message = await api.get(f"/api/conversations/{route}/messages/{sent['message_id']}")
        assert reply["client_address"] == message["client_address"]


async def test_a_turn_that_fails_answers_error(ownership_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    agent = await template(api, uniq, kind_settings={"malformed": "frameless"})
    route = await _route(api, uniq, key.key_id, "agent", agent)

    await route_message(api, route, uniq("end-user"), "fails", wait_seconds=20)

    session_id = await route_opened_session(api, route)
    inputs = await input_ids(api, session_id, 1)
    failed = await route_reply(api, route, f"session-{session_id}-input-{inputs['fails']}")
    assert failed["answer"] == ERROR_ANSWER_TEXT
    (refused,) = await events_named(api, session_id, "error")
    assert refused["data"]["code"] == "event_refused"
    assert await events_named(api, session_id, "message.final") == []


async def test_a_closed_session_s_route_and_an_image_the_kind_reads_not_are_refused_from_the_catalogue(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    session_id = await opened(api, await template(api, uniq))
    route = await _route(api, uniq, key.key_id, "session", session_id)
    user = uniq("end-user")

    picture = await uploaded_media(api, "picture.png", "image/png", TINY_PNG)
    unread = await route_message(
        api, route, user, "a picture", wait_seconds=20, attachments=[served_attachment("image", picture)]
    )
    await close(api, session_id)
    await state(api, session_id, "closed")
    closed = await route_message(api, route, user, "after the close", wait_seconds=20)

    for sent, text in ((unread, UNSUPPORTED_TEXT), (closed, UNAVAILABLE_TEXT)):
        record = await api.get(f"/api/conversations/{route}/messages/{sent['message_id']}")
        assert (record["answer_status"], record["answer"]) == ("error", text), record
    assert await events_named(api, session_id, "input.received") == []


async def test_an_engine_turn_of_a_route_opened_session_answers_to_its_origin(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    key = person_key(ownership_stack, uniq)
    api = key.api(ownership_stack.base_url())
    script = {"engine_event": "scheduled-wakeup", "engine_event_at": "between_turns"}
    agent = await template(api, uniq, keep_running=True, kind_settings=script)
    route = await _route(api, uniq, key.key_id, "agent", agent)
    user = uniq("end-user")

    await route_message(api, route, user, "wake", wait_seconds=20)

    session_id = await route_opened_session(api, route)
    final = await engine_turn_final(api, session_id)
    reply = await route_reply(api, route, f"session-{session_id}-{final['seq']}")
    origin = (await api.get(f"/api/sessions/{session_id}"))["origin"]
    assert (reply["answer"], reply["client_address"]) == ("engine: scheduled-wakeup", origin["key"])
