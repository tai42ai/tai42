"""A conversation forgotten on a live Redis checkpoint store leaves none of its memory, whatever its address holds."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.monitoring import NoOpMonitoring
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.model_call.names import stored_thread_name

from .._env_gated_tiers import require_real_redis
from .conftest import MODEL_CALL_BASE
from .thread_delete_harness import seed_delivered_record

# No database is configured, so no states store either: the delete's state step forgets nothing.
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("no_database")]


async def test_a_thread_whose_address_holds_a_comma_and_capitals_is_forgotten_whole(
    monkeypatch: pytest.MonkeyPatch, wired: Any
) -> None:
    url = require_real_redis("the checkpoint store's search index")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", "redis")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_CONN_STRING", url)
    reset_all_settings()
    monkeypatch.setattr(instance.app, "monitoring", SimpleNamespace(active=NoOpMonitoring()), raising=False)
    registry = checkpoint_registry()
    token = uuid.uuid4().hex
    thread = route_thread_id("chat", f"{token}/Doe, Jane")
    memory = stored_thread_name("svc", thread)
    try:
        await ops.create_conversation_route(
            route_name="chat",
            door="api:conversations-messages",
            target_kind="tool",
            target_name=MODEL_CALL_BASE,
            runs_as="svc",
            callback_url="https://example.com/cb",
        )
        await seed_delivered_record(message_id="m0", route_name="chat", thread_id=thread)
        await ConversationRecordStore(ConversationsSettings()).add_thread_memory(thread, "redis", memory)
        saver = await registry.get_checkpointer("redis", url)
        for name in (thread, memory):
            config: Any = {"configurable": {"thread_id": name, "checkpoint_ns": ""}}
            saved = await saver.aput(config, empty_checkpoint(), {"source": "input", "step": 0, "parents": {}}, {})
            await saver.aput_writes(saved, [("messages", "a memory")], task_id="task-1")
        client = (await registry.resource("redis", url)).handle.client
        assert await client.keys(f"*{token}*") != []

        await ops.delete_conversation_thread("chat", thread)

        assert await client.keys(f"*{token}*") == []
    finally:
        await registry.close_all()
        monkeypatch.undo()
        reset_all_settings()
