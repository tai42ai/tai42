"""A conversation route whose target is ``model_call``, with no program: each address a conversation the model
remembers.

Over ``model_call_stack``, a poll-only api route of a person's key to ``model_call``: two messages of one address are
answered with memory, the second request holding the first message and its answer, while another address's request
holds none of it; each turn is a row of kind ``model-call`` on ``api:conversations-messages``; a message's image
reaches the model; the address's thread deleted, its next message starts a conversation with no memory; a
``start_expr`` that sets ``thread`` is refused.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlencode

import pytest

from tai42_e2e.api_routes import api_route, route_message, route_outcome
from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.session_route_targets import served_attachment
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack

from ._model_call_support import (
    MODEL_CALL_TOOL,
    holds,
    image_urls,
    new_ended_row,
    seen_runs,
    sent_messages,
    slug,
)

pytestmark = pytest.mark.needs("helper:llm", "store:redis", "setting:conversations:redis", "setting:checkpoint:redis")

_WAIT_SECONDS = 20

#: The route's refusal of a start program that sets the thread it owns.
_THREAD_OWNED = "start_expr must not set thread: the route owns it"


async def test_an_address_s_messages_are_answered_with_memory_and_another_address_holds_none_of_it(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    route = slug(uniq, "mc-route")
    await api_route(api, route, "tool", MODEL_CALL_TOOL, key.key_id)
    user, other = uniq("mc-user"), uniq("mc-other")
    first, first_answer = uniq("first"), uniq("first-answer")
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"content": first_answer}, {"content": "remembered"}, {"content": "fresh"}])

    answered = await route_message(api, route, user, first, wait_seconds=_WAIT_SECONDS)
    second = await route_message(api, route, user, uniq("second"), wait_seconds=_WAIT_SECONDS)
    await route_message(api, route, other, uniq("other"), wait_seconds=_WAIT_SECONDS)

    assert (answered["answer"]["answer"], second["answer"]["answer"]) == (first_answer, "remembered")
    assert holds(sent_messages(llm_stub, 1), first)
    assert holds(sent_messages(llm_stub, 1), first_answer)
    assert not holds(sent_messages(llm_stub, 2), first)
    row = await new_ended_row(api, seen, "api:conversations-messages")
    assert (row["kind"], row["tool"]) == ("model-call", MODEL_CALL_TOOL)


async def test_a_message_s_image_reaches_the_model(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    route = slug(uniq, "mc-image-route")
    await api_route(api, route, "tool", MODEL_CALL_TOOL, key.key_id)
    media_id = await uploaded_media(api, "photo.png", "image/png", TINY_PNG)
    llm_stub.reset()
    llm_stub.script([{"content": "a pixel"}])

    answered = await route_message(
        api,
        route,
        uniq("mc-user"),
        "what is this",
        wait_seconds=_WAIT_SECONDS,
        attachments=[served_attachment("image", media_id)],
    )

    assert answered["answer"]["answer"] == "a pixel"
    users = [message for message in sent_messages(llm_stub) if message["role"] == "user"]
    assert len(image_urls(users[-1])) == 1


async def test_the_thread_s_delete_leaves_the_address_no_memory(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    route = slug(uniq, "mc-delete-route")
    await api_route(api, route, "tool", MODEL_CALL_TOOL, key.key_id)
    user, first = uniq("mc-user"), uniq("forgotten")
    llm_stub.reset()
    llm_stub.script([{"content": "noted"}, {"content": "new start"}])

    sent = await route_message(api, route, user, first, wait_seconds=_WAIT_SECONDS)
    await api.delete(f"/api/conversations/{route}/thread?{urlencode({'thread_id': sent['thread_id']})}")
    await route_message(api, route, user, uniq("again"), wait_seconds=_WAIT_SECONDS)

    assert not holds(sent_messages(llm_stub, 1), first)


async def test_a_start_expr_that_sets_thread_is_refused(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    route = slug(uniq, "mc-thread-route")
    await api_route(
        api,
        route,
        "tool",
        MODEL_CALL_TOOL,
        key.key_id,
        start_expr={"content": '{input: {text: .message}, thread: "mine"}'},
    )
    llm_stub.reset()

    sent = await route_message(api, route, uniq("mc-user"), uniq("hello"), wait_seconds=0)
    record = await route_outcome(api, route, sent["message_id"])

    assert record["answer_status"] == "error", record
    assert record["error"] == _THREAD_OWNED, record
    assert llm_stub.requests == []
