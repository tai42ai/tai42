"""The lines a conversation route hands its model call: each once, into the address's own thread.

Over ``model_call_stack``, a poll-only api route of a person's key, to ``model_call`` or to a saved call over it: the
exchange of a manual period — a participant's message with a file, its content, an operator's send with one, named in
its text — reaches the next turn's request before its message and stands in the thread once, through the default input
and through a ``start_expr`` that reads ``turn.lines``; a turn the call refuses hands its lines and its message to the
next turn; one stopped after its write leaves them in the thread and hands neither again. A saved call that bakes
``thread`` gives every address one memory, which an address's thread delete leaves, while the delete of a route's own
thread leaves the store none of it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import pytest
from tai42_skeleton.operations.model_call.names import stored_thread_name

from tai42_e2e.api_routes import api_route, route_message, route_outcome
from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.checkpoint_store import opened_checkpoint_store, thread_config
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.session_route_targets import operator_sends, served_attachment
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack

from ._model_call_pause_support import HOLD, held, holding
from ._model_call_support import (
    MODEL_CALL_TOOL,
    called,
    holds,
    image_urls,
    message_text,
    registered_preset,
    sent_messages,
    slug,
)

pytestmark = pytest.mark.needs(
    "helper:llm", "probe-tools", "store:redis", "setting:conversations:redis", "setting:checkpoint:redis"
)

_WAIT_SECONDS = 20

#: The start program that keeps the turn's lines, with the holding tool in the call's reach.
_KEEPS_THE_LINES = f'{{input: {{text: .message, unseen: .turn.lines}}, tools: ["{HOLD}"]}}'


def _spoken(llm_stub: LlmStub, index: int = -1) -> list[tuple[str, str]]:
    """The participant's and the assistant's lines of the ``index``-th model request, in order."""
    return [
        (message["role"], message_text(message))
        for message in sent_messages(llm_stub, index)
        if message["role"] in ("user", "assistant") and message_text(message)
    ]


async def _held_image(api: ApiClient, llm_stub: LlmStub) -> str:
    """The media id of an image the platform holds: an upload of the caller's, bound to the row of a call it read."""
    media_id = await uploaded_media(api, "held.png", "image/png", TINY_PNG)
    llm_stub.reset()
    llm_stub.script([{"content": "held"}])
    await called(api, {"input": {"attachments": [media_id]}})
    return media_id


async def _mode(api: ApiClient, route: str, thread_id: str, mode: str) -> None:
    await api.put(f"/api/conversations/{route}/thread/mode", json={"thread_id": thread_id, "mode": mode})


@pytest.mark.parametrize(
    ("saved", "program"),
    [
        pytest.param(False, None, id="the model call"),
        pytest.param(True, None, id="a saved model call"),
        pytest.param(False, _KEEPS_THE_LINES, id="a program that reads turn.lines"),
    ],
)
async def test_a_manual_period_s_lines_are_handed_once_before_the_next_message(
    model_call_stack: TaiStack,
    llm_stub: LlmStub,
    uniq: Callable[[str], str],
    saved: bool,
    program: str | None,
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    target = MODEL_CALL_TOOL
    if saved:
        target = await registered_preset(
            api, uniq("saved_call"), MODEL_CALL_TOOL, {"instructions": {"content": "be brief"}}
        )
    route, user = slug(uniq, "mc-lines-route"), uniq("mc-user")
    fields: dict[str, Any] = {} if program is None else {"start_expr": {"content": program}}
    await api_route(api, route, "tool", target, key.key_id, **fields)
    first, missed, sent, second, third = (uniq(name) for name in ("first", "missed", "operator", "second", "third"))
    theirs = await uploaded_media(api, "theirs.png", "image/png", TINY_PNG)
    ours = await _held_image(api, llm_stub)
    llm_stub.reset()
    llm_stub.script([{"content": "one"}, {"content": "two"}, {"content": "three"}])

    thread_id = (await route_message(api, route, user, first, wait_seconds=_WAIT_SECONDS))["thread_id"]
    await _mode(api, route, thread_id, "manual")
    silent = await route_message(
        api, route, user, missed, wait_seconds=0, attachments=[served_attachment("image", theirs)]
    )
    await route_outcome(api, route, silent["message_id"])
    await api.post(
        f"/api/conversations/{route}/thread/messages",
        json={"thread_id": thread_id, "text": sent, "media": [served_attachment("image", ours)]},
    )
    await _mode(api, route, thread_id, "agent")
    await route_message(api, route, user, second, wait_seconds=_WAIT_SECONDS)
    await route_message(api, route, user, third, wait_seconds=_WAIT_SECONDS)

    caught_up = [
        ("user", first),
        ("assistant", "one"),
        ("user", missed),
        ("assistant", f"{sent}\nAttached file: {ours} (image/png)"),
        ("user", second),
    ]
    assert _spoken(llm_stub, 1) == caught_up
    (with_file,) = [message for message in sent_messages(llm_stub, 1) if message_text(message) == missed]
    assert len(image_urls(with_file)) == 1
    assert _spoken(llm_stub, 2) == [*caught_up, ("assistant", "two"), ("user", third)]


async def test_a_turn_the_call_refuses_hands_its_lines_and_its_message_to_the_next(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    route, user = slug(uniq, "mc-refused-route"), uniq("mc-user")
    no_input = 'if .message == "refused" then {input: {unseen: .turn.lines}} else'
    program = f"{no_input} {{input: {{text: .message, unseen: .turn.lines}}}} end"
    await api_route(api, route, "tool", MODEL_CALL_TOOL, key.key_id, start_expr={"content": program})
    missed = [uniq("operator-one"), uniq("operator-two"), uniq("operator-three")]
    next_text = uniq("next")
    llm_stub.reset()
    llm_stub.script([{"content": "zeroth"}, {"content": "caught up"}])

    thread_id = (await route_message(api, route, user, "zero", wait_seconds=_WAIT_SECONDS))["thread_id"]
    await operator_sends(api, route, thread_id, *missed)
    refused = await route_message(api, route, user, "refused", wait_seconds=0)
    record = await route_outcome(api, route, refused["message_id"])
    assert record["answer_status"] == "error", record
    assert len(llm_stub.requests) == 1
    await route_message(api, route, user, next_text, wait_seconds=_WAIT_SECONDS)

    assert _spoken(llm_stub) == [
        ("user", "zero"),
        ("assistant", "zeroth"),
        *(("assistant", text) for text in missed),
        ("user", "refused"),
        ("assistant", record["answer"]),
        ("user", next_text),
    ]


async def test_a_turn_stopped_after_its_write_hands_neither_its_lines_nor_its_message_again(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    route, user, hold = slug(uniq, "mc-stopped-route"), uniq("mc-user"), uniq("hold")
    await api_route(
        api,
        route,
        "tool",
        MODEL_CALL_TOOL,
        key.key_id,
        start_expr={"content": _KEEPS_THE_LINES},
        overlap={"running": "cancel"},
    )
    missed, stopped, newer = uniq("operator"), uniq("stopped"), uniq("newer")
    llm_stub.reset()
    llm_stub.script([{"content": "zeroth"}, holding(hold), {"content": "after the stop"}])

    thread_id = (await route_message(api, route, user, "zero", wait_seconds=_WAIT_SECONDS))["thread_id"]
    await operator_sends(api, route, thread_id, missed)
    await route_message(api, route, user, stopped, wait_seconds=0)
    await held(stack, hold)
    answered = await route_message(api, route, user, newer, wait_seconds=_WAIT_SECONDS)
    stack.infra.redis.release(hold)

    assert answered["answer"]["answer"] == "after the stop"
    assert _spoken(llm_stub) == [
        ("user", "zero"),
        ("assistant", "zeroth"),
        ("assistant", missed),
        ("user", stopped),
        ("user", newer),
    ]


async def test_a_saved_call_s_baked_thread_is_every_address_s_and_outlives_an_address_s_delete(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    saved = await registered_preset(api, uniq("saved_call"), MODEL_CALL_TOOL, {"thread": uniq("baked")})
    route = slug(uniq, "mc-baked-route")
    await api_route(api, route, "tool", saved, key.key_id)
    one, other, first = uniq("mc-user"), uniq("mc-other"), uniq("first")
    llm_stub.reset()
    llm_stub.script([{"content": f"answer {index}"} for index in range(3)])

    sent = await route_message(api, route, one, first, wait_seconds=_WAIT_SECONDS)
    await route_message(api, route, other, uniq("second"), wait_seconds=_WAIT_SECONDS)
    await api.delete(f"/api/conversations/{route}/thread?{urlencode({'thread_id': sent['thread_id']})}")
    await route_message(api, route, one, uniq("third"), wait_seconds=_WAIT_SECONDS)

    assert holds(sent_messages(llm_stub, 1), first)
    assert holds(sent_messages(llm_stub, 2), first)


async def test_the_delete_of_a_route_s_own_thread_leaves_the_store_none_of_it(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    route = slug(uniq, "mc-stored-route")
    await api_route(api, route, "tool", MODEL_CALL_TOOL, key.key_id)
    store = model_call_stack.resources.checkpoint_redis_url
    assert store is not None
    llm_stub.reset()
    llm_stub.script([{"content": "stored"}])

    sent = await route_message(api, route, uniq("mc-user"), uniq("first"), wait_seconds=_WAIT_SECONDS)
    config = thread_config(stored_thread_name(key.owner_id, sent["thread_id"]))
    async with opened_checkpoint_store("redis", store) as (saver, _ledger, _resource):
        assert await saver.aget_tuple(config) is not None
        await api.delete(f"/api/conversations/{route}/thread?{urlencode({'thread_id': sent['thread_id']})}")
        assert await saver.aget_tuple(config) is None
