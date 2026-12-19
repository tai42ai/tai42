"""A route whose target runs a model call: its caller-ask rule at the bind, its landing around a turn, and the
thread delete that forgets the model call's stored conversation."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.conversations import ApiConversationRouteCreate
from tai42_contract.presets import PresetBody
from tai42_contract.template import TemplatedText

from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.conversations import target_validators
from tai42_skeleton.conversations.target_validators import (
    caller_ask_landing_for_tool_route,
    target_bind_refusal_lines,
)
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.conversations import threads_delete
from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.names import stored_thread_name

from .conftest import MODEL_CALL_BASE, RecordingSaver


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
    landing = await caller_ask_landing_for_tool_route(route)
    assert landing is not None
    assert landing.can_land is False
    assert landing.label == "chat"
    assert await caller_ask_landing_for_tool_route(route.model_copy(update={"target_name": "echo-tool"})) is None


async def test_the_thread_delete_forgets_the_model_calls_thread_on_its_store(
    wired: Any, checkpoint_saver: RecordingSaver, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores: dict[str, RecordingSaver] = {}

    class _Registry:
        async def get_checkpointer(self, *, provider: str, conn_string: Any = None) -> RecordingSaver:
            return stores.setdefault(provider, RecordingSaver())

    monkeypatch.setattr(thread_store, "checkpoint_registry", _Registry)
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="tool",
        target_name=MODEL_CALL_BASE,
        runs_as="svc",
        callback_url="https://example.com/cb",
    )
    thread_id = "bridge:chat:+15550001111"

    await ops.delete_conversation_thread("chat", thread_id)

    deployment = thread_store.llm_provider_settings().checkpoint
    assert stores[deployment].deleted == [stored_thread_name(DEPLOYMENT_PRINCIPAL, thread_id)]
    assert checkpoint_saver.deleted == [thread_id]


async def test_a_baked_store_is_the_one_the_delete_reaches(wired: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Presets:
        class store:
            @staticmethod
            async def get_active_body(name: str) -> PresetBody:
                return PresetBody(
                    base_tool=MODEL_CALL_BASE, description="d", fixed_kwargs={"checkpoint_provider": "kept"}
                )

    monkeypatch.setattr(threads_delete.instance.app, "presets", _Presets, raising=False)
    monkeypatch.setattr(target_validators, "component_store_configured", lambda _component: True)
    thread = await thread_store.target_thread("call-preset", "alice", "t1")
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
