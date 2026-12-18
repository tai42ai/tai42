"""A route-delivered turn's ask reaches the route's channel, on the recording channels.

A ``form`` the channel cannot render — its schema outside the channel's subset, or a channel that delivers no forms —
goes as the link frame: the ask's text form, the session's page in the answer link's place; a flat ``form`` on the
channel that delivers forms goes as its form. A form the channel refuses at its send goes as the link in the same
delivery, both attempts on the ask's one send record; the link refused too prunes the ask, withdrawn ``failed``. Each
is raised unrefused, the session ``waiting``, and answered on the answer door as the question card answers it, the turn
going on. The channel is handed one ``settle`` once the answer lands — the ask's id, its address, its deadline,
``answered`` —, ``withdrawn`` for a cancel, and nothing for an expiry. A caller ask a nested tool's run raises
through the session's bridge, carrying a ``payload``, goes as its text form — the question, then the payload's JSON
text. A route-delivered turn's ask is answered by the route's key and by the session's owner alike. A person's plain
reply to a ``free`` ask — posted at the ask's callback as the channel posts it, or in the answer door's
``answer_text`` as the card and the CLI send it — is read by the ask's ``schema``: a reply it refuses is a ``400``
naming each reading's reason, never the reply, the ask standing for the next reply.

Every route of the module takes the recording channels' own identity, which an ask's send resolves to, one route at a
time.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import pytest

from tai42_e2e.channel_recordings import channel_acts, post_channel_message, recording_route, wait_channel_acts
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.keys import mint_owned
from tai42_e2e.session_driving import (
    SESSION_DEADLINE,
    account,
    close,
    event,
    left_the_inbox,
    person_key,
    route_opened_session,
    state,
    template,
    turn_reply,
)
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.recording_channel_names import (
    RECORDING_CHANNEL,
    RECORDING_PLAIN_CHANNEL,
    REFUSES_DELIVERIES_MARK,
    REFUSES_FORMS_MARK,
)
from tai42_e2e_fixtures.stub_addressing import STUB_DEFAULT_IDENTITY

pytestmark = pytest.mark.needs(
    "kind:versioning",
    "kind:channels:recording",
    "setting:agent-kind:e2e-fake-kind",
    "store:redis",
    "setting:conversations:redis",
)

_FLAT = {"type": "object", "properties": {"name": {"type": "string"}}}
#: The probe tool the fake kind's bridge call starts, and the tool one frame down it runs, whose caller ask carries a
#: ``payload``.
_NESTED_RUN = "held_run"
_NESTED_ASK = "held_ask"

_NESTED = {"type": "object", "properties": {"inner": {"type": "object", "properties": {"x": {"type": "string"}}}}}


@dataclass(frozen=True)
class _Asked:
    """A route-opened session waiting on its turn's ask: the person's client, the route, the sender and the ask."""

    api: ApiClient
    route: str
    sender: str
    session_id: str
    ask_id: str
    question: str


@asynccontextmanager
async def _asked(
    stack: TaiStack,
    uniq: Callable[[str], str],
    *,
    channel: str,
    ask: dict[str, Any],
    sender_mark: str = "",
    nested: bool = False,
) -> AsyncIterator[_Asked]:
    """A route on ``channel`` whose session's first turn asks ``ask`` — the fake kind itself, or, ``nested``, the
    caller ask of the nested tool run its bridge call starts —, the sender's message in: the session waiting on the
    ask once it is logged. The route is deleted and the session closed on exit."""
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    question = uniq("route-question")
    if nested:
        script = {"call_tool": _NESTED_RUN, "call_arguments": {"marker": question, **ask}}
        agent = await template(api, uniq, tools=[_NESTED_RUN, _NESTED_ASK], kind_settings=script)
    else:
        agent = await template(api, uniq, kind_settings={"ask": {"question": question, **ask}})
    sender = f"{uniq('sender')}-{sender_mark}" if sender_mark else uniq("sender")
    name = uniq("route-ask").replace("_", "-")
    async with recording_route(
        api,
        name,
        channel=channel,
        our_identity=STUB_DEFAULT_IDENTITY,
        target_kind="agent",
        target_name=agent,
        runs_as=key.key_id,
    ) as route:
        await post_channel_message(stack, channel, our_identity=STUB_DEFAULT_IDENTITY, client_address=sender, text="go")
        session_id = await route_opened_session(api, route)
        asked = await event(api, session_id, "ask")
        try:
            yield _Asked(api, route, sender, session_id, str(asked["data"]["ask_id"]), question)
        finally:
            await close(api, session_id)


async def _answered(asked: _Asked, answer: Any) -> None:
    """Answer the ask on the answer door; the turn goes on with it and answers the sender."""
    await asked.api.post(f"/api/interactions/{asked.ask_id}/answer", json={"answer": answer})
    reply = json.loads((await turn_reply(asked.api, asked.session_id)).removeprefix("echo: "))
    assert reply["outcome"] == "answered"
    assert reply["answer"]["answer"] == answer


def _link_to_the_session_s_page(delivered: dict[str, Any], asked: _Asked) -> None:
    assert delivered["answer_format"] == "external"
    assert asked.question in delivered["question"]
    assert urlsplit(delivered["callback_url"]).path.endswith(f"/{asked.session_id}")
    assert delivered["schema"] is None


@pytest.mark.parametrize(
    ("channel", "schema", "answer"),
    [
        pytest.param(RECORDING_CHANNEL, _NESTED, {"inner": {"x": "y"}}, id="a-nested-property"),
        pytest.param(RECORDING_PLAIN_CHANNEL, _FLAT, {"name": "Ada"}, id="a-channel-without-forms"),
    ],
)
async def test_a_form_the_channel_cannot_render_goes_as_the_link_and_settles_once_answered(
    session_routes_stack: TaiStack, uniq: Callable[[str], str], channel: str, schema: dict[str, Any], answer: Any
) -> None:
    stack = session_routes_stack
    async with _asked(stack, uniq, channel=channel, ask={"answer_format": "form", "schema": schema}) as asked:
        await state(asked.api, asked.session_id, "waiting")
        (delivered,) = await wait_channel_acts(stack, asked.sender, "deliver")
        assert delivered["interaction_id"] == asked.ask_id
        _link_to_the_session_s_page(delivered, asked)

        await _answered(asked, answer)

        (settled,) = await wait_channel_acts(stack, asked.sender, "settle")
        assert settled == {
            "act": "settle",
            "interaction_id": asked.ask_id,
            "recipient": asked.sender,
            "timeout_at": delivered["timeout_at"],
            "end": "answered",
        }


async def test_a_flat_form_on_the_channel_that_delivers_forms_goes_as_its_form(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask={"answer_format": "form", "schema": _FLAT}) as asked:
        (delivered,) = await wait_channel_acts(stack, asked.sender, "deliver")
        assert (delivered["answer_format"], delivered["schema"]) == ("form", _FLAT)
        assert delivered["refused"] is False
        await _answered(asked, {"name": "Ada"})


async def test_a_form_refused_at_its_send_goes_as_the_link_in_the_same_delivery(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    form = {"answer_format": "form", "schema": _FLAT}
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask=form, sender_mark=REFUSES_FORMS_MARK) as asked:
        refused, link = await wait_channel_acts(stack, asked.sender, "deliver", count=2)
        assert (refused["answer_format"], refused["refused"]) == ("form", True)
        assert link["refused"] is False
        _link_to_the_session_s_page(link, asked)
        assert refused["interaction_id"] == link["interaction_id"] == asked.ask_id
        # The ask's delivery bookkeeping is the whole record's, which an administrator reads among
        # the route's readers: the owner shares the route with the deployment.
        await asked.api.post(f"/api/conversations/{asked.route}/share", json={"with": "*"})
        searched = await stack.api().get(
            f"/api/conversations/{asked.route}/messages/search?{urlencode({'q': asked.question})}"
        )
        (record,) = [item for item in searched["items"] if item.get("sent_by") == "ask"]
        assert (record["ask"]["interaction_id"], record["ask"]["attempts"]) == (asked.ask_id, 2)
        await state(asked.api, asked.session_id, "waiting")
        await _answered(asked, {"name": "Ada"})


async def test_a_form_whose_link_is_refused_too_prunes_the_ask(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    form = {"answer_format": "form", "schema": _FLAT}
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask=form, sender_mark=REFUSES_DELIVERIES_MARK) as asked:
        form_frame, link = await wait_channel_acts(stack, asked.sender, "deliver", count=2)
        assert [(frame["answer_format"], frame["refused"]) for frame in (form_frame, link)] == [
            ("form", True),
            ("external", True),
        ]
        withdrawn = await event(asked.api, asked.session_id, "ask.withdrawn")
        assert withdrawn["data"] == {"ask_id": asked.ask_id, "cause": "failed"}
        await left_the_inbox(asked.api, asked.ask_id)


async def test_a_cancelled_ask_settles_withdrawn(session_routes_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    stack = session_routes_stack
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask={}) as asked:
        (delivered,) = await wait_channel_acts(stack, asked.sender, "deliver")

        await asked.api.post(f"/api/interactions/{asked.ask_id}/cancel")

        (settled,) = await wait_channel_acts(stack, asked.sender, "settle")
        assert (settled["interaction_id"], settled["timeout_at"], settled["end"]) == (
            asked.ask_id,
            delivered["timeout_at"],
            "withdrawn",
        )


async def test_an_expired_ask_settles_nothing(session_routes_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    stack = session_routes_stack
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask={"expiry_seconds": 2}) as asked:
        await wait_channel_acts(stack, asked.sender, "deliver")

        await event(asked.api, asked.session_id, "ask.expired", deadline=SESSION_DEADLINE * 2)
        await event(asked.api, asked.session_id, "turn.ended")

        assert channel_acts(stack, asked.sender, "settle") == []


async def test_a_nested_tool_s_payload_ask_goes_as_its_text_form(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    free = {"answer_format": "free", "schema": {"type": "integer"}}
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask=free, nested=True) as asked:
        logged = (await event(asked.api, asked.session_id, "ask"))["data"]
        (delivered,) = await wait_channel_acts(stack, asked.sender, "deliver")

        assert delivered["interaction_id"] == asked.ask_id
        assert delivered["answer_format"] == "free"
        question, payload_text = delivered["question"].split("\n\n", 1)
        assert (question, json.loads(payload_text)) == (asked.question, logged["payload"])
        await asked.api.post(f"/api/interactions/{asked.ask_id}/answer", json={"answer": 7})
        reply = json.loads(await turn_reply(asked.api, asked.session_id))
        assert reply["result"]["answer"] == 7


async def test_a_route_delivered_turn_s_ask_is_answered_by_the_route_s_key_and_by_the_owner(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    _, owner = await account(stack, uniq)
    key_id, raw = await mint_owned(owner, uniq)
    keyed = stack.api().with_token(raw)
    agent = await template(owner, uniq, kind_settings={"ask": {"question": uniq("route-question")}})
    sender = uniq("sender")
    async with recording_route(
        owner,
        uniq("route-answerers").replace("_", "-"),
        channel=RECORDING_CHANNEL,
        our_identity=STUB_DEFAULT_IDENTITY,
        target_kind="agent",
        target_name=agent,
        runs_as=key_id,
    ) as route:
        answered_by: list[str] = []
        for number, (text, answerer) in enumerate((("one", keyed), ("two", owner)), start=1):
            await post_channel_message(
                stack, RECORDING_CHANNEL, our_identity=STUB_DEFAULT_IDENTITY, client_address=sender, text=text
            )
            session_id = await route_opened_session(owner, route)
            ask_id = (await event(owner, session_id, "ask", count=number))["data"]["ask_id"]
            await answerer.post(f"/api/interactions/{ask_id}/answer", json={"answer": text})
            answered = (await event(owner, session_id, "ask.answered", count=number))["data"]
            assert answered["ask_id"] == ask_id
            answered_by.append(str(answered["by"]))
            reply = json.loads((await turn_reply(owner, session_id, count=number)).removeprefix("echo: "))
            assert (reply["outcome"], reply["answer"]["answer"]) == ("answered", text)
        assert answered_by[0] != answered_by[1]
        await close(owner, session_id)


_REFUSED = "answer does not match schema: "
_OBJECT_REQUIRING_A = {"type": "object", "required": ["a"]}
_STRING_MAX_3 = {"type": "string", "maxLength": 3}
_INTEGER_MIN_1 = {"type": "integer", "minimum": 1}
#: pydantic's ``Optional[M]`` for ``class M(BaseModel): a: int``.
_OPTIONAL_MODEL = {
    "$defs": {"M": {"properties": {"a": {"type": "integer"}}, "required": ["a"], "type": "object"}},
    "anyOf": [{"$ref": "#/$defs/M"}, {"type": "null"}],
}
#: pydantic's ``Optional[Literal[1, 2]]``.
_OPTIONAL_LITERAL = {"anyOf": [{"enum": [1, 2], "type": "integer"}, {"type": "null"}]}
_LONG_OBJECT_WITHOUT_A = json.dumps({"b": "x" * 3996})


def _or_null(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


async def _replied(stack: TaiStack, asked: _Asked, door: str, reply: str) -> tuple[int, str | None]:
    """Post ``reply`` as a person's plain reply on ``door``: the status and the refusal, ``None`` where it landed."""
    if door == "callback":
        (delivered,) = await wait_channel_acts(stack, asked.sender, "deliver")
        parts = urlsplit(delivered["callback_url"])
        path = urlunsplit(("", "", parts.path, parts.query, ""))
        answered = await stack.api().request_raw("POST", path, json={"answer": reply})
    else:
        answered = await asked.api.request_raw(
            "POST", f"/api/interactions/{asked.ask_id}/answer", json={"answer_text": reply}
        )
    return answered.status_code, answered.json().get("error") if answered.status_code != 200 else None


@pytest.mark.parametrize(
    ("door", "schema", "refused", "reply", "answer"),
    [
        pytest.param("callback", None, [], '{"approve": true}', {"approve": True}, id="no-schema-object"),
        pytest.param("answer_text", None, [], "done for now", "done for now", id="no-schema-text"),
        pytest.param("callback", {"type": "string"}, [], '"yes"', '"yes"', id="string-quoted"),
        pytest.param("answer_text", {"type": "string"}, [], "42", "42", id="string-42"),
        pytest.param("answer_text", {"type": ["string", "number"]}, [], "42", "42", id="string-or-number-type"),
        pytest.param(
            "callback", {"anyOf": [{"type": "string"}, {"type": "number"}]}, [], "42", "42", id="string-or-number-anyof"
        ),
        pytest.param(
            "answer_text",
            {"type": "number"},
            [("soon", "as text, the reply is not of type 'number'")],
            "42",
            42,
            id="number",
        ),
        pytest.param(
            "callback",
            _OBJECT_REQUIRING_A,
            [
                ('{"b":1}', "as text, the reply is not of type 'object'; as a value, 'a' is a required property"),
                (
                    _LONG_OBJECT_WITHOUT_A,
                    "as text, the reply is not of type 'object'; as a value, 'a' is a required property",
                ),
            ],
            '{"a":1}',
            {"a": 1},
            id="object-requiring-a",
        ),
        pytest.param(
            "answer_text",
            _OPTIONAL_MODEL,
            [
                (
                    '{"b":1}',
                    "as text, the reply is not valid under any of the given schemas; "
                    "as a value, 'a' is a required property",
                )
            ],
            "null",
            None,
            id="optional-object",
        ),
        pytest.param(
            "callback",
            _STRING_MAX_3,
            [("12345", "as text, the reply is too long; as a value, the reply is not of type 'string'")],
            "abc",
            "abc",
            id="string-max-3",
        ),
        pytest.param(
            "answer_text",
            _or_null(_STRING_MAX_3),
            [
                (
                    "12345",
                    "as text, the reply is too long; as a value, the reply is not valid under any of the given schemas",
                )
            ],
            "abc",
            "abc",
            id="optional-string-max-3",
        ),
        pytest.param(
            "callback",
            _INTEGER_MIN_1,
            [("0", "as text, the reply is not of type 'integer'; as a value, the reply is less than the minimum of 1")],
            "2",
            2,
            id="integer-min-1",
        ),
        pytest.param(
            "answer_text",
            _or_null(_INTEGER_MIN_1),
            [
                (
                    "0",
                    "as text, the reply is not valid under any of the given schemas; "
                    "as a value, the reply is less than the minimum of 1",
                )
            ],
            "1",
            1,
            id="optional-integer-min-1",
        ),
        pytest.param(
            "callback",
            _OPTIONAL_LITERAL,
            [
                (
                    "5",
                    "as text, the reply is not valid under any of the given schemas; "
                    "as a value, the reply is not one of [1, 2]",
                )
            ],
            "1",
            1,
            id="optional-literal",
        ),
    ],
)
async def test_a_person_s_plain_reply_to_a_free_ask_is_read_by_its_schema(
    session_routes_stack: TaiStack,
    uniq: Callable[[str], str],
    door: str,
    schema: dict[str, Any] | None,
    refused: list[tuple[str, str]],
    reply: str,
    answer: Any,
) -> None:
    stack = session_routes_stack
    free: dict[str, Any] = {"answer_format": "free"} | ({} if schema is None else {"schema": schema})
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask=free) as asked:
        for refused_reply, reasons in refused:
            assert await _replied(stack, asked, door, refused_reply) == (400, _REFUSED + reasons)
        await state(asked.api, asked.session_id, "waiting")

        assert await _replied(stack, asked, door, reply) == (200, None)
        outcome = json.loads((await turn_reply(asked.api, asked.session_id)).removeprefix("echo: "))
        assert (outcome["outcome"], outcome["answer"]["answer"]) == ("answered", answer)


async def test_a_text_ask_s_plain_reply_is_taken_as_given_and_a_confirm_ask_s_is_refused(
    session_routes_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = session_routes_stack
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask={"answer_format": "confirm"}) as asked:
        assert await _replied(stack, asked, "answer_text", "yes") == (
            400,
            "a confirm ask takes answer, not answer_text",
        )
        await state(asked.api, asked.session_id, "waiting")
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask={"answer_format": "text"}) as asked:
        assert await _replied(stack, asked, "answer_text", ' {"a": 1} ') == (200, None)
        outcome = json.loads((await turn_reply(asked.api, asked.session_id)).removeprefix("echo: "))
        assert outcome["answer"]["answer"] == ' {"a": 1} '


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({}, "body must contain 'answer' or 'answer_text'"),
        ({"answer": "yes", "answer_text": "yes"}, "body must contain one of 'answer' and 'answer_text', not both"),
    ],
    ids=["neither", "both"],
)
async def test_the_answer_door_takes_exactly_one_of_answer_and_answer_text(
    session_routes_stack: TaiStack, uniq: Callable[[str], str], body: dict[str, Any], error: str
) -> None:
    stack = session_routes_stack
    async with _asked(stack, uniq, channel=RECORDING_CHANNEL, ask={"answer_format": "free"}) as asked:
        answered = await asked.api.request_raw("POST", f"/api/interactions/{asked.ask_id}/answer", json=body)
        assert (answered.status_code, answered.json()["error"]) == (400, error)
        await state(asked.api, asked.session_id, "waiting")
