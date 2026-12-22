"""A thread's delete forgets every checkpoint thread its turns were kept in, read from the thread's own record of them
and never from what its route targets now."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import NotSupportedError

from .conftest import MODEL_CALL_BASE, RecordingSaver
from .thread_delete_harness import THREAD, seed_delivered_record

_KEPT = "model-call:svc:bridge:chat:+15550001111"


async def _route(target_kind: str, target_name: str) -> None:
    await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind=target_kind,
        target_name=target_name,
        runs_as="svc",
        callback_url="https://example.com/cb",
    )


async def _seed_memories(*memories: tuple[str, str]) -> ConversationRecordStore:
    """One delivered record on the thread, whose turns were kept in ``memories``."""
    await seed_delivered_record(message_id="m0", route_name="chat", thread_id=THREAD)
    store = ConversationRecordStore(ConversationsSettings())
    for provider, checkpoint_thread_id in memories:
        await store.add_thread_memory(THREAD, provider, checkpoint_thread_id)
    return store


@pytest.mark.parametrize(
    ("target", "agent_checkpoint"),
    [
        pytest.param(("tool", MODEL_CALL_BASE), [THREAD], id="the model call"),
        pytest.param(("tool", "echo-tool"), [THREAD], id="re-pointed at another tool"),
        pytest.param(("agent", "relay"), [], id="re-pointed at an agent"),
    ],
)
async def test_the_thread_delete_forgets_each_memory_on_its_own_store_whatever_the_route_targets(
    wired: Any,
    checkpoint_saver: RecordingSaver,
    model_call_savers: dict[str, RecordingSaver],
    target: tuple[str, str],
    agent_checkpoint: list[str],
) -> None:
    await _route(*target)
    store = await _seed_memories(("memory", _KEPT), ("kept", _KEPT))

    await ops.delete_conversation_thread("chat", THREAD)

    assert {name: saver.deleted for name, saver in model_call_savers.items()} == {"memory": [_KEPT], "kept": [_KEPT]}
    assert checkpoint_saver.deleted == agent_checkpoint
    assert await store.thread_memories(THREAD) == []


async def test_the_thread_delete_on_a_deleted_route_forgets_the_threads_memories(
    wired: Any, checkpoint_saver: RecordingSaver, model_call_savers: dict[str, RecordingSaver]
) -> None:
    await _route("tool", MODEL_CALL_BASE)
    store = await _seed_memories(("memory", _KEPT))
    await ops.delete_conversation_route("chat")
    assert model_call_savers == {}

    await ops.delete_conversation_thread("chat", THREAD)

    assert model_call_savers["memory"].deleted == [_KEPT]
    assert await store.thread_memories(THREAD) == []


async def test_a_memory_on_a_store_no_longer_registered_is_a_loud_501_and_its_record_stands(
    wired: Any, checkpoint_saver: RecordingSaver, model_call_savers: dict[str, RecordingSaver]
) -> None:
    await _route("tool", MODEL_CALL_BASE)
    store = await _seed_memories(("gone", _KEPT))

    with pytest.raises(NotSupportedError, match="Unsupported checkpoint provider: 'gone'"):
        await ops.delete_conversation_thread("chat", THREAD)

    assert await store.thread_memories(THREAD) == [("gone", _KEPT)]
    assert await store.get_record("m0") is not None
