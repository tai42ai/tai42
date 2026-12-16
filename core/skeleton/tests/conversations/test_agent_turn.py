"""The agent-target turn: error outcomes, the serialized final, locale, and answer splitting."""

from __future__ import annotations

import json
import mimetypes
import time
from typing import cast

import pytest
from pydantic import BaseModel
from tai42_contract.agent import Agent
from tai42_contract.agent.events import MessageFinal, StructuredOutputUnresolvedFinal
from tai42_contract.template import TemplatedText
from tai42_contract.tools import current_call_chain
from tests.agent._memoryless import MemorylessTestAgent

from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import agent_turn as agent_turn_module
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.states.context import current_state_context

from .._fakes.listing import keys_under
from .._fakes.template_holders import app_held_templates, app_write_refused_by
from .conftest import (
    EchoAgent,
    FakeChannel,
    FakeManager,
    _channel_route,
    _EchoInput,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
    create_record,
)


async def test_agent_turn_opens_the_push_frame_of_the_target_agent(env, monkeypatch):
    # The agent route opens the outermost minting frame as a PUSH of the target agent's name, so the
    # drive runs under a call chain rooted at the agent and its first ask records ``[agent]``.
    seen: dict[str, tuple[str, ...]] = {}

    class _ChainAgent(EchoAgent):
        async def astream(self, **kwargs):  # type: ignore[override]
            seen["chain"] = current_call_chain()
            yield MessageFinal(text="ok")

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": _ChainAgent()})

    await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert seen["chain"] == ("echo",)


async def test_denied_turn_delivers_an_error_outcome(env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": EchoAgent()})

    async def _deny(identity, agent_name, **kwargs):
        raise PermissionDeniedError("no run grant")

    monkeypatch.setattr(agent_turn_module, "authorize_execution_agent_run", _deny)

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer is not None
    assert "something went wrong" in record.answer.lower()
    assert record.error is not None
    assert "denied" in record.error
    # The error outcome is DELIVERED, not silently dropped.
    assert channel.sends  # a message went out


async def test_agent_structured_array_final_stays_one_serialized_message(env, monkeypatch):
    # An agent whose structured final is a JSON array of strings is
    # serialized to ONE string and delivered as ONE message — NEVER split into ordered parts.
    # An agent's structured output may legitimately be a string array as DATA; only TOOL routes
    # author multi-message parts. Reverting to magic-array detection reddens this.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)

    class _ArrayAgent(MemorylessTestAgent):
        tool_name = "arr"
        ToolInput = _EchoInput

        async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
            return ["alpha", "beta", "gamma"]

    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": _ArrayAgent()})

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    # ONE serialized string, no parts — the array is DATA, not a multi-message answer.
    assert record.answer_parts is None
    assert record.answer == json.dumps(["alpha", "beta", "gamma"])
    assert len(channel.sends) == 1
    assert channel.sends[0].message == json.dumps(["alpha", "beta", "gamma"])


async def test_agent_reprompt_cap_outcome_reaches_the_turn_reply(env, monkeypatch):
    # A capped structured-output run ends on a typed, non-fatal outcome: the conversation route
    # surfaces it to the turn's reply as the serialized typed outcome, never a generic empty-answer
    # error and never a dropped turn.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)

    class _OutcomeAgent(MemorylessTestAgent):
        tool_name = "oc"
        ToolInput = _EchoInput

        async def run(self, **kwargs):
            return await self._drain(self.astream(**kwargs))

        async def astream(self, **kwargs):
            yield StructuredOutputUnresolvedFinal(schema_name="Answer", attempts=4, error="value is not an integer")

    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": _OutcomeAgent()})

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer is not None
    payload = json.loads(record.answer)
    assert payload["type"] == "structured_output_unresolved_final"
    assert payload["attempts"] == 4
    assert len(channel.sends) == 1


async def test_agent_target_ignores_params(env, monkeypatch):
    agent = EchoAgent()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": agent})

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        params={"token": "abc"},
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    # accept() takes params for every target, but the agent turn receives exactly the raw
    # text and nothing else — no params reach the agent.
    assert agent.calls == [("hi", "bridge:line:+15550002222")]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer == "echo: hi"


async def test_a_long_answer_is_split_into_ordered_channel_sends(env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)
    # Past twilio's 1600 cap: several ordered chunks concatenating to the whole answer,
    # never a silent truncation.
    long_text = "x" * 4000
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": _fixed_answer_agent(long_text)})

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID-L",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert len(channel.sends) > 1
    assert "".join(n.message for n in channel.sends) == record.answer
    assert all(len(n.message) <= 1600 for n in channel.sends)


def _fixed_answer_agent(answer: str) -> Agent:
    class _Fixed(MemorylessTestAgent):
        tool_name = "fixed"
        ToolInput = _EchoInput

        async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
            return answer

    return _Fixed()


async def test_channel_with_no_resolvable_split_cap_is_a_loud_failure(env, monkeypatch):
    # A channel that declares no ``max_message_chars`` cap and has no operator override cannot be
    # split against: the record fails loudly, never a silent unbounded or truncated send.
    class _CaplessChannel(FakeChannel):
        max_message_chars = None

    _wire(monkeypatch, FakeManager(), _CaplessChannel())
    now = time.time()
    record = ConversationRecord(
        message_id="unmapped",
        route_name="line",
        door="channel",
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        channel="not-in-the-map",
        our_identity="+15550001111",
        origin="client",
        inbound_text="ask hello",
        answer_status="answered",
        answer="hello",
        created_at=now,
        updated_at=now,
    )
    await create_record(_store(), record)

    with pytest.raises(RuntimeError, match="declares no max_message_chars cap and none is configured"):
        await delivery_module.deliver("unmapped")
    # The record is marked failed so the misconfiguration is operationally visible,
    # not left dangling in pending_delivery.
    got = await _store().get_record("unmapped")
    assert got is not None
    assert got.delivery_status is DeliveryStatus.FAILED


async def test_a_routed_channel_that_is_not_registered_is_a_loud_failure(env, monkeypatch):
    # An unloaded channel plugin can never be delivered by retrying, so the record
    # reaches ``failed`` instead of being re-driven by every sweep forever.

    class _NoChannels:
        def get(self, name: str):
            raise KeyError(f"unknown channel {name!r} (registered: [])")

    class _AppWithoutTheChannel:
        channels = _NoChannels()

    _wire(monkeypatch, FakeManager())
    monkeypatch.setattr(delivery_module, "tai42_app", _AppWithoutTheChannel())
    now = time.time()
    await create_record(
        _store(),
        ConversationRecord(
            message_id="unregistered",
            route_name="line",
            door="channel",
            thread_id="bridge:line:+15550002222",
            client_address="+15550002222",
            channel="twilio",
            our_identity="+15550001111",
            origin="client",
            inbound_text="ask hello",
            answer_status="answered",
            answer="hello",
            created_at=now,
            updated_at=now,
        ),
    )

    with pytest.raises(RuntimeError, match="is not registered on this deployment"):
        await delivery_module.deliver("unregistered")
    got = await _store().get_record("unregistered")
    assert got is not None
    assert got.delivery_status is DeliveryStatus.FAILED
    assert got.attempts == 1


async def test_channel_locale_composes_through_the_turn_into_a_rendered_variant(env, monkeypatch):
    """The composed participant path: a channel accepts a message with the participant's locale, the turn
    carries it onto the subject block AND the ambient state context, and the rendering layer
    resolves the per-locale template variant off that same locale — the run selects no
    language. Without a variant (and no default) the render refuses loudly."""
    from tai42_contract.storage import ObjectStat, Storage
    from tai42_contract.template import TemplateNotFoundError

    from tai42_skeleton.storage import StorageRegistry
    from tai42_skeleton.template import ResourceManager

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)

    seen: dict[str, object] = {}

    def _fn(kw: dict) -> str:
        ctx = current_state_context()
        seen["subject_block_locale"] = kw["turn"]["subject"]["locale"]
        seen["ambient_locale"] = ctx.candidates.locale if ctx is not None else None
        return "ok"

    _wire_tool(monkeypatch, _fn)

    await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        locale="he-IL",
    )
    await _settle()

    # Channel -> turn -> subject: the participant's locale reached both the payload subject block
    # and the ambient context the renderer reads.
    assert seen["subject_block_locale"] == "he-IL"
    assert seen["ambient_locale"] == "he-IL"

    # Context locale -> render: the store resolves the he variant off that same locale, and a
    # locale with no variant and no default refuses loudly.
    class _InMemory(Storage):
        def __init__(self) -> None:
            self.items = {"welcome": "default", "welcome@he": "shalom"}

        async def load(self, path: str) -> str:
            try:
                return self.items[path]
            except KeyError as exc:
                raise FileNotFoundError(path) from exc

        async def list(self, directory: str | None = None) -> list[str]:
            return keys_under(sorted(self.items), directory)

        async def upload(self, path: str, content: str) -> None:
            self.items[path] = content

        async def delete(self, path: str) -> None:
            self.items.pop(path, None)

        async def delete_dir(self, path: str) -> None:
            pass

        async def stat(self, path: str) -> ObjectStat:
            content_type, _ = mimetypes.guess_type(path)
            return ObjectStat(content_type=content_type, size=len(await self.load_bytes(path)))

        async def load_range(self, path: str, start: int, length: int) -> bytes:
            return (await self.load_bytes(path))[start : start + length]

    registry = StorageRegistry()
    registry.register_storage(_InMemory)
    manager = ResourceManager(
        registry.provider,
        on_evicted=lambda _eviction: None,
        held_templates=app_held_templates,
        write_refused_by=app_write_refused_by,
    )

    assert await manager.render_by_id("welcome", locale=cast(str, seen["ambient_locale"])) == "shalom"
    with pytest.raises(TemplateNotFoundError):
        await manager.render_by_id("missing", locale=cast(str, seen["ambient_locale"]))


class _NoFields(BaseModel):
    pass


async def test_the_conversation_door_reads_the_park_off_the_terminal_with_no_store_read(monkeypatch):
    # The park value carries the caller subset and the deadline the run's ``SuspendedFinal``
    # reported; the run's parked list is never read to rebuild it.
    from datetime import UTC, datetime

    from tai42_contract.agent.events import SuspendedFinal
    from tai42_contract.interactions import SuspendedInteraction
    from tests.agent._memoryless import MemorylessTestAgent

    from tai42_skeleton.conversations.turn import agent_turn

    class _Parks(MemorylessTestAgent):
        tool_name = "parks"
        ToolInput = _NoFields

        async def run(self, **_kwargs):  # pragma: no cover - astream is overridden
            raise NotImplementedError

        async def astream(self, **_kwargs):
            yield SuspendedFinal(
                interaction_ids=["i1", "i2"],
                caller_interaction_ids=["i2"],
                thread_id="t",
                expiry_at="2030-01-01T00:00:00+00:00",
            )

    async def _no_store_read():
        raise AssertionError("the parked list must not be read")

    monkeypatch.setattr(agent_turn, "list_parked", _no_store_read)
    value = await agent_turn._drive_agent_terminal(_Parks(), {})
    assert value == SuspendedInteraction(
        interaction_id="i1",
        interaction_ids=["i1", "i2"],
        caller_interaction_ids=["i2"],
        expiry_at=datetime(2030, 1, 1, tzinfo=UTC),
    )


async def test_the_conversation_door_closes_the_agent_stream_before_it_returns():
    # The drive reads the stream to its end and closes it before it returns, so its cleanup runs
    # inside the turn and a cleanup failure raises out of it.
    from tests.agent._memoryless import MemorylessTestAgent

    from tai42_skeleton.conversations.turn import agent_turn

    closed: list[bool] = []

    class _CleanupFails(MemorylessTestAgent):
        tool_name = "cleanup_fails"
        ToolInput = _NoFields

        async def run(self, **_kwargs):  # pragma: no cover - astream is overridden
            raise NotImplementedError

        async def astream(self, **_kwargs):
            try:
                yield MessageFinal(text="done")
            finally:
                closed.append(True)
                raise RuntimeError("stream cleanup failed")

    with pytest.raises(RuntimeError, match="stream cleanup failed"):
        await agent_turn._drive_agent_terminal(_CleanupFails(), {})
    assert closed == [True]


async def test_the_conversation_door_drives_a_plain_async_iterator_stream():
    # The contract types ``astream`` as an async iterator; one without ``aclose`` is driven to
    # its terminal, and the door returns that terminal.
    from tests.agent._memoryless import MemorylessTestAgent

    from tai42_skeleton.conversations.turn import agent_turn

    class _Events:
        def __init__(self) -> None:
            self._sent = False

        def __aiter__(self) -> _Events:
            return self

        async def __anext__(self) -> MessageFinal:
            if self._sent:
                raise StopAsyncIteration
            self._sent = True
            return MessageFinal(text="done")

    class _PlainIterator(MemorylessTestAgent):
        tool_name = "plain_iterator"
        ToolInput = _NoFields

        async def run(self, **_kwargs):  # pragma: no cover - astream is overridden
            raise NotImplementedError

        def astream(self, **_kwargs):
            return _Events()

    terminal = await agent_turn._drive_agent_terminal(_PlainIterator(), {})
    assert terminal == MessageFinal(text="done")
