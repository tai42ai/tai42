"""A route whose target runs a model call: its caller-ask rule at the bind, its landing around a turn, and the
checkpoint thread its turns are kept in."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.conversations import ApiConversationRouteCreate
from tai42_contract.presets import PresetBody
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations import target_validators
from tai42_skeleton.conversations.target_validators import (
    caller_ask_landing_for_tool_route,
    runs_model_call,
    target_bind_refusal_lines,
)
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations import threads_delete
from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.names import stored_thread_name

from .conftest import MODEL_CALL_BASE


def _route(target_name: str, **exprs: Any) -> ApiConversationRouteCreate:
    return ApiConversationRouteCreate(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name=target_name,
        runs_as="svc",
        callback_url="https://example.com/cb",
        **exprs,
    )


async def test_a_saved_model_call_whose_tools_name_ask_needs_both_programs(wired: Any) -> None:
    asking = PresetBody(base_tool=MODEL_CALL_BASE, description="d", fixed_kwargs={"tools": ["ask"]})
    assert await target_bind_refusal_lines(_route("call-preset"), asking) == [
        f"preset 'call-preset' runs model call {MODEL_CALL_BASE!r}, which can ask its caller (its tools include "
        "'ask') but the route declares no reply_expr and no resume_expr: a caller-ask has no reply/resume path"
    ]
    landed = _route(
        "call-preset",
        reply_expr=TemplatedText(content=".result"),
        resume_expr=TemplatedText(content="$parked[0].id"),
    )
    assert await target_bind_refusal_lines(landed, asking) == []


async def test_a_model_call_that_bakes_no_ask_carries_no_rule(wired: Any) -> None:
    quiet = PresetBody(base_tool=MODEL_CALL_BASE, description="d", fixed_kwargs={"tools": ["clock"]})
    assert await target_bind_refusal_lines(_route("call-preset"), quiet) == []
    assert await target_bind_refusal_lines(_route(MODEL_CALL_BASE), None) == []


async def test_a_model_call_target_declares_the_routes_landing_and_a_plain_tool_none(wired: Any) -> None:
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="call-preset",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    route = wired.rows["chat"]
    landing = caller_ask_landing_for_tool_route(route, model_call=await runs_model_call(route.target_name))
    assert landing is not None
    assert landing.can_land is False
    assert landing.label == "chat"
    plain = route.model_copy(update={"target_name": "echo-tool"})
    assert caller_ask_landing_for_tool_route(plain, model_call=await runs_model_call(plain.target_name)) is None


@pytest.mark.parametrize("target_name", ["call-preset", "call-preset_exta"], ids=["a preset", "a branch of it"])
async def test_a_targets_thread_is_on_the_store_its_preset_bakes(
    wired: Any, monkeypatch: pytest.MonkeyPatch, target_name: str
) -> None:
    class _Presets:
        class store:
            @staticmethod
            async def get_active_body(name: str) -> PresetBody:
                if name != "call-preset":
                    raise PresetNotFoundError(name)
                return PresetBody(
                    base_tool=MODEL_CALL_BASE, description="d", fixed_kwargs={"checkpoint_provider": "kept"}
                )

    monkeypatch.setattr(threads_delete.instance.app, "presets", _Presets, raising=False)
    monkeypatch.setattr(target_validators, "component_store_configured", lambda _component: True)
    thread = await thread_store.target_thread(target_name, "alice", "t1")
    assert (thread.provider, thread.stored_name) == ("kept", stored_thread_name("alice", "t1"))


async def test_with_no_preset_store_a_targets_thread_is_on_the_deployments_store(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Presets:
        class store:
            @staticmethod
            async def get_active_body(name: str) -> PresetBody:
                raise AssertionError("the preset store was read with no database configured")

    monkeypatch.setattr(threads_delete.instance.app, "presets", _Presets, raising=False)
    monkeypatch.setattr(target_validators, "component_store_configured", lambda _component: False)
    thread = await thread_store.target_thread("call-preset", "alice", "t1")
    deployment = thread_store.llm_provider_settings().checkpoint
    assert (thread.provider, thread.stored_name) == (deployment, stored_thread_name("alice", "t1"))
