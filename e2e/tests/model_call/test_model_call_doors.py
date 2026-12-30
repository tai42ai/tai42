"""A model call started as the outermost dispatch on every door whose row of the door table holds ``model-call``.

Over ``model_call_stack``, each door driven as the door-registry set drives it, the scripted model answering: the
door's run is its own runs-index row of kind ``model-call`` on that door, ended ``success``, and the model was sent
the input the door handed. ``api:model-call`` is the answers set's; ``api:conversations-messages`` the conversation
route set's; ``continuation`` the pause set's. Here: ``api:tools`` (a run, and the tool face answering ``answer``
alone), ``mcp``, ``sub-mcp``, the recording channel's door (a text, and a message whose image a ``start_expr`` maps
into the input, the image then read by its served reference as a bound media), ``schedule`` (a stored file as its
image), ``hook`` and ``trigger-link``; and the door table serves ``api:model-call`` as the model call's own door.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.channel_recordings import post_channel_message, recording_route, wait_channel_acts
from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.seeding import ROOT_KEY_ID
from tai42_e2e.session_route_targets import served_attachment
from tai42_e2e.session_setup import person, person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import run_answer
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL

from ._model_call_support import (
    MODEL_CALL_TOOL,
    called,
    holds,
    image_urls,
    new_ended_row,
    seen_runs,
    sent_messages,
    slug,
    text_input,
)

pytestmark = pytest.mark.needs("helper:llm", "store:redis", "setting:checkpoint:redis")

#: The start program that builds the input of the message's text and its files.
_MAPS_THE_FILES = "{input: {text: .message, attachments: [.attachments[].url]}}"

# A whole-second schedule interval: a scheduler re-arms on integer seconds.
_SCHEDULE_INTERVAL_SECONDS = 2


async def _assert_a_model_call_on(
    api: ApiClient, llm_stub: LlmStub, seen: set[str], door: str, text: str
) -> dict[str, Any]:
    row = await new_ended_row(api, seen, door)
    assert (row["kind"], row["tool"], row["outcome"]) == ("model-call", MODEL_CALL_TOOL, "success"), row
    assert holds(sent_messages(llm_stub), text)
    return row


async def test_the_door_table_serves_the_model_call_s_own_door(model_call_stack: TaiStack) -> None:
    listing = await model_call_stack.api().get("/api/doors")
    (served,) = [row for row in listing["doors"] if row["name"] == "api:model-call"]
    assert (served["identity"], served["thread"], served["may_start"]) == (
        "caller",
        "one-shot",
        ["tool-run", "model-call"],
    )


async def test_through_the_tools_door_the_tool_face_answers_its_answer_alone(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    text, answer = uniq("tools-door"), uniq("answer")
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"content": answer}])

    ran = await run_answer(api, MODEL_CALL_TOOL, {"input": text_input(text)})

    assert ran == {"kind": "result", "result": answer}
    await _assert_a_model_call_on(api, llm_stub, seen, "api:tools", text)


async def test_through_the_mcp_door(model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]) -> None:
    api = model_call_stack.api()
    text = uniq("mcp-door")
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"content": "over mcp"}])

    async with model_call_stack.mcp(auth=model_call_stack.auth_token) as mcp:
        result = await mcp.call_tool(MODEL_CALL_TOOL, {"input": text_input(text)})

    assert not result.is_error, result
    await _assert_a_model_call_on(api, llm_stub, seen, "mcp", text)


@pytest.mark.needs("mutable", "setting:SUB_MCP_REDIS_URL")
async def test_through_a_sub_mcp_mount(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    mount, text = slug(uniq, "mc-mount"), uniq("sub-mcp-door")
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"content": "over the mount"}])
    await api.post("/api/sub-mcp", json={"slug": mount, "tools": [MODEL_CALL_TOOL]})
    try:
        async with model_call_stack.mcp(path=f"/app/{mount}", auth=model_call_stack.auth_token) as mcp:
            result = await mcp.call_tool(MODEL_CALL_TOOL, {"input": text_input(text)})
        assert not result.is_error, result
    finally:
        await api.delete(f"/api/sub-mcp/{mount}")
    await _assert_a_model_call_on(api, llm_stub, seen, "sub-mcp", text)


@pytest.mark.needs("setting:conversations:redis")
async def test_through_the_recording_channel_s_door_the_answer_reaches_the_address(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    identity, sender, text, answer = uniq("line"), uniq("sender"), uniq("channel-door"), uniq("answer")
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"content": answer}])

    async with recording_route(
        api,
        slug(uniq, "mc-channel-route"),
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind="tool",
        target_name=MODEL_CALL_TOOL,
        runs_as=key.key_id,
    ):
        await post_channel_message(stack, RECORDING_CHANNEL, our_identity=identity, client_address=sender, text=text)
        (answered,) = await wait_channel_acts(stack, sender, "notify")

    assert answered["message"] == answer
    await _assert_a_model_call_on(api, llm_stub, seen, f"channel:{RECORDING_CHANNEL}", text)


@pytest.mark.needs("setting:conversations:redis")
async def test_a_channel_message_s_image_reaches_the_model_and_is_then_read_by_its_served_reference(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    identity, sender, text, answer = uniq("line"), uniq("sender"), uniq("channel-image"), uniq("answer")
    image = served_attachment("image", await uploaded_media(api, "photo.png", "image/png", TINY_PNG))
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"content": answer}, {"content": "the same image"}])

    async with recording_route(
        api,
        slug(uniq, "mc-channel-image-route"),
        channel=RECORDING_CHANNEL,
        our_identity=identity,
        target_kind="tool",
        target_name=MODEL_CALL_TOOL,
        runs_as=key.key_id,
        start_expr={"content": _MAPS_THE_FILES},
    ):
        await post_channel_message(
            stack,
            RECORDING_CHANNEL,
            our_identity=identity,
            client_address=sender,
            text=text,
            attachments=[image],
        )
        (answered,) = await wait_channel_acts(stack, sender, "notify")

    assert answered["message"] == answer
    await _assert_a_model_call_on(api, llm_stub, seen, f"channel:{RECORDING_CHANNEL}", text)
    again = await called(person(stack, uniq), {"input": {"text": "again", "attachments": [image["url"]]}})
    assert again["answer"] == "the same image"
    for index in range(2):
        (asked,) = [message for message in sent_messages(llm_stub, index) if message["role"] == "user"]
        assert image_urls(asked) == [f"data:image/png;base64,{base64.b64encode(TINY_PNG).decode()}"]


@pytest.mark.needs("kind:backend", "setting:backend-scheduler-process", "setting:extension:schedule_task")
async def test_through_a_schedule_fire(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    text, name = uniq("schedule-door"), slug(uniq, "mc-schedule")
    resource_id = f"{uniq('scheduled-photo')}.png"
    await api.post(
        "/api/storage/resources", json={"id": resource_id, "content_base64": base64.b64encode(TINY_PNG).decode()}
    )
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"content": "fired"} for _ in range(3)])
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": MODEL_CALL_TOOL,
            "tool_kwargs": {"input": {"text": text, "attachments": [{"file": resource_id}]}},
            "cadence": {"kind": "interval", "every": _SCHEDULE_INTERVAL_SECONDS},
            "schedule_name": name,
            "runs_as": ROOT_KEY_ID,
        },
    )
    try:
        await _assert_a_model_call_on(api, llm_stub, seen, "schedule", text)
        users = [message for message in sent_messages(llm_stub, 0) if message["role"] == "user"]
        assert len(image_urls(users[-1])) == 1, users
    finally:
        await api.delete(f"/api/schedules/{name}")


async def _hook(api: ApiClient, topic: str, text: str) -> None:
    await api.post(
        "/api/hooks",
        json={
            "name": f"{topic}-hook",
            "topic": topic,
            "target_kind": "tool",
            "target_name": MODEL_CALL_TOOL,
            "tool_kwargs": {"input": text_input(text)},
            "runs_as": ROOT_KEY_ID,
        },
    )


async def test_through_a_hook_fire(model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]) -> None:
    api = model_call_stack.api()
    topic, text = slug(uniq, "mc-topic"), uniq("hook-door")
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"content": "hooked"}])
    await _hook(api, topic, text)

    fired = await ApiClient(model_call_stack.origin()).request_raw("POST", f"/universal_webhook/{topic}", json={})

    assert fired.status_code == 200, fired.text
    await _assert_a_model_call_on(api, llm_stub, seen, "hook", text)


async def test_through_a_trigger_link_fire(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    topic, text = slug(uniq, "mc-link-topic"), uniq("trigger-link-door")
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"content": "linked"}])
    await _hook(api, topic, text)
    link = await api.post(
        "/api/hooks/trigger-links", json={"topic": topic, "ttl_seconds": None, "runs_as": ROOT_KEY_ID}
    )

    fired = await ApiClient(model_call_stack.origin()).request_raw("GET", f"/trigger/{link['token']}")

    assert fired.status_code == 200, fired.text
    await _assert_a_model_call_on(api, llm_stub, seen, "trigger-link", text)
