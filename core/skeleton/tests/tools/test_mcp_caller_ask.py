"""A tool that asks its caller, called over MCP by a client that names no subject."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import Client
from mcp.types import TextContent
from tai42_contract.interactions import SUSPENDED_INTERACTION_MARKER_KEY
from tai42_kit.interactions.park_marker import read_suspended_interaction_marker

from tai42_skeleton.authz.execution import execution_identity_scope

from .._fakes.scripted_chat import answer
from ..operations.model_call._asking_platform import ALICE, ANSWERING_TOOLS, ask_call, asking_platform, step
from ..operations.model_call._rig import DURABLE

_SUBJECT = {"target_kind": "tool", "target_name": "helper", "kind": "thread", "key": "t-1"}

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")


async def test_a_question_asked_over_mcp_without_a_subject_is_answered_by_its_id(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any
) -> None:
    async with asking_platform(monkeypatch, fake_redis, builtins=ANSWERING_TOOLS) as platform:
        with execution_identity_scope(ALICE):
            await platform.saved_call("helper", tools=["ask"], thread="t", checkpoint_provider=DURABLE)
            async with Client(platform.app.fastmcp) as client:
                platform.stores.script(step(ask_call("c1", to="caller")))
                paused = await client.call_tool("helper", {"input": {"text": "go"}})
                marker = read_suspended_interaction_marker(paused.structured_content)
                assert marker is not None
                assert paused.structured_content is not None
                [asked] = marker["caller_interaction_ids"]
                [first] = paused.structured_content["asks"]
                assert (first["id"], first["question"], first["status"]) == (asked, "c1?", "asking")
                [block] = paused.content
                assert isinstance(block, TextContent)
                assert json.loads(block.text) == paused.structured_content

                platform.stores.script(step(ask_call("c2", to="caller")))
                again = await client.call_tool("resume_parked", {"interaction_id": asked, "payload": "blue"})
                assert again.structured_content is not None
                [question] = again.structured_content["asks"]
                assert question["question"] == "c2?"

                platform.stores.script(answer("went on"))
                ended = await client.call_tool("resume_parked", {"interaction_id": question["id"], "payload": "red"})
                assert ended.structured_content is not None
                assert (ended.structured_content["kind"], ended.structured_content["result"]) == ("result", "went on")


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
async def test_a_question_asked_over_mcp_with_a_subject_names_its_id_alone(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any
) -> None:
    async with asking_platform(monkeypatch, fake_redis) as platform:
        with execution_identity_scope(ALICE):
            await platform.saved_call("helper", tools=["ask"], thread="t", checkpoint_provider=DURABLE)
            platform.stores.script(step(ask_call("c1", to="caller")))
            async with Client(platform.app.fastmcp) as client:
                paused = await client.call_tool("helper", {"input": {"text": "go"}}, meta={"tai42/subject": _SUBJECT})
    assert paused.structured_content is not None
    assert list(paused.structured_content) == [SUSPENDED_INTERACTION_MARKER_KEY]
