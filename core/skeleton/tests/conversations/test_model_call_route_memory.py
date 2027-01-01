"""A channel's route whose target is the model call itself, with no start program, answers with each address's memory.

The model call runs as it is on the platform's own app, its thread store in process; the turn hands it the message as
its input and the address's thread. Two messages of one address are one conversation; another address's message
holds none of it; and the thread's delete forgets the conversation wherever the route points by then.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
import tai42_kit.llm.checkpoint.checkpoint_registry as registry_module
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from tai42_contract.conversations import ChannelConversationRoute
from tai42_contract.doors import DoorDeclaration

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn.route_identity import route_turn_principal
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.names import stored_thread_name

from .._fakes.conversation_operations import serve_operations_manager
from .._fakes.scripted_chat import ScriptedChatModel, answer
from .._held_door import held_door
from ..operations.model_call._rig import RigStores, bind_rig_stores, on_the_platform
from .conftest import FakeChannel, FakeManager, _settle, _store, _wire, serve_tool

pytestmark = pytest.mark.usefixtures("preset_use_admitted")

_OUR = "+15550001111"

#: The channel's door, as a channel declares it: a model call may start on it.
_CHANNEL_DOOR = DoorDeclaration(
    name="channel:twilio", identity="record", thread="session", may_start=("tool-run", "model-call"), owner=__name__
)


def _route() -> ChannelConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name="model-line",
        door="channel:twilio",
        target_kind="tool",
        target_name="model_call",
        runs_as="svc",
        our_identity=_OUR,
        runs_as_fingerprint="fp-1",
    )


@asynccontextmanager
async def _bound_as_runs_as(
    runs_as: str, *, bound_fingerprint: str, door: str, owner: str | None = None
) -> AsyncIterator[CallerIdentity]:
    """The route's identity bound as its ``runs_as`` account: the key's authority is not what the test proves."""
    identity = CallerIdentity(user_id=runs_as, principal=runs_as, key_fingerprint=bound_fingerprint)
    with execution_identity_scope(identity):
        yield identity


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> RigStores:
    bound = RigStores()
    bind_rig_stores(monkeypatch, bound)
    return bound


async def _turn(address: str, text: str, pid: str) -> ConversationRecord:
    message_id = await intake_module.accept(
        "twilio", _OUR, address, address, text, pid, medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    record = await _store().get_record(message_id)
    assert record is not None
    return record


def _said(model: ScriptedChatModel) -> list[str]:
    return [m.text for m in model.sent[0] if isinstance(m, HumanMessage)]


async def test_two_messages_of_one_address_are_one_conversation_and_another_address_holds_none_of_it(
    conversations_env: Any, monkeypatch: pytest.MonkeyPatch, stores: RigStores
) -> None:
    conversations_env.seed_route("model-line")
    stores.script(answer("noted, blue"))
    second = stores.script(answer("you said blue"))
    other = stores.script(answer("I do not know"))

    async with on_the_platform(monkeypatch) as app:
        with held_door(_CHANNEL_DOOR):
            _wire(monkeypatch, FakeManager(_route()), FakeChannel())
            serve_tool(monkeypatch, app.tools)
            monkeypatch.setattr(route_identity_module, "bind_execution_identity", _bound_as_runs_as)
            first_answer = await _turn("+15550002222", "my colour is blue", "P1")
            second_answer = await _turn("+15550002222", "what is my colour?", "P2")
            other_answer = await _turn("+15550003333", "what is my colour?", "P3")

    assert (first_answer.answer, second_answer.answer, other_answer.answer) == (
        "noted, blue",
        "you said blue",
        "I do not know",
    )
    assert _said(second) == ["my colour is blue", "what is my colour?"]
    assert _said(other) == ["what is my colour?"]


@pytest.mark.parametrize(
    "now",
    [
        pytest.param({}, id="the route as it was"),
        pytest.param({"target_name": "echo"}, id="the route re-pointed at another tool"),
        pytest.param({"owner": "other", "runs_as": "other"}, id="the route recreated under another owner"),
        pytest.param(None, id="the route gone"),
    ],
)
async def test_a_turn_records_the_thread_its_conversation_is_kept_in_and_the_thread_delete_forgets_it(
    conversations_env: Any, monkeypatch: pytest.MonkeyPatch, stores: RigStores, now: dict[str, str] | None
) -> None:
    conversations_env.seed_route("model-line")
    stores.script(answer("noted, blue"))
    monkeypatch.setattr(registry_module, "checkpoint_registry", thread_store.checkpoint_registry)
    thread_id = "bridge:model-line:+15550002222"
    route = _route()
    kept: RunnableConfig = {"configurable": {"thread_id": stored_thread_name(route_turn_principal(route), thread_id)}}
    manager = FakeManager(route)

    async with on_the_platform(monkeypatch) as app:
        with held_door(_CHANNEL_DOOR):
            _wire(monkeypatch, manager, FakeChannel())
            serve_tool(monkeypatch, app.tools)
            monkeypatch.setattr(route_identity_module, "bind_execution_identity", _bound_as_runs_as)
            await _turn("+15550002222", "my colour is blue", "P1")
            [(provider, saver)] = stores.savers.items()
            assert await saver.aget_tuple(kept) is not None
            if now is None:
                await manager.delete_route("model-line")
            else:
                await manager.put_route(route.model_copy(update=now))
            serve_operations_manager(monkeypatch, lambda: manager)

            await ops.delete_conversation_thread("model-line", thread_id)

    assert await saver.aget_tuple(kept) is None
    assert list(stores.savers) == [provider]
    assert await _store().thread_memories(thread_id) == []
