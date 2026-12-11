"""The conversation agent route applies its target config's state binding around the start.

Injections write the agent's run input before the drive, updates evaluate over the run's value
after a clean terminal, a park defers them, and a failed turn applies nothing — the same rule
every door that carries a binding follows. Driven with a neutral agent through the real turn.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.agent.events import MessageFinal, RecursionLimitFinal, StructuredFinal, SuspendedFinal
from tai42_contract.conversations import TargetConversationConfig
from tai42_contract.interactions import (
    RunTerminalFailed,
    VisitOutcome,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.states import StateAttach, StateBinding, StateInjection, StateSubject, StateUpdate
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ResultRefused
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance as app_instance
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import agent_turn as agent_turn_module
from tai42_skeleton.conversations.turn import outcome as outcome_module
from tai42_skeleton.conversations.turn.agent_reply import EMPTY_ANSWER_ERROR
from tai42_skeleton.interactions.ask.park import AsyncParkBinding, resolve_async_continuation
from tai42_skeleton.interactions.run_completion import apply_deferred_binding, run_completion_id
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.tools import turn_budget as turn_budget_module
from tai42_skeleton.tools.state_binding import DeferredBinding, current_deferred_binding

from ..tools._fake_states_facet import FakeResourceManager, FakeStates, fake_storage
from .conftest import (
    _TURN_LOGGER,
    FakeChannel,
    FakeManager,
    ProbeAgent,
    _channel_route,
    _settle,
    _store,
    _wire,
    serve_stores,
)

_THREAD = "bridge:line:+15550002222"
_SUBJECT = TemplatedText(content='{target_kind: "agent", target_name: "echo", kind: "thread", key: "k"}')
_LAST_UPDATE = StateUpdate(
    jq=TemplatedText(content='[{op: "set", path: ["last"], value: {out: ., msg: $input.user_message.content}}]')
)


class _TurnStates(FakeStates):
    """The fake states facet, its ambient context the one the conversation turn deposits."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.read_budget_armed: list[bool] = []

    def context(self):
        return current_state_context()

    async def read(self, state, subject):
        self.read_budget_armed.append(turn_budget_module._turn_budget_armed.get())
        return await super().read(state, subject)


class _Cfg:
    def __init__(self, binding: StateBinding | None) -> None:
        self._binding = binding

    async def get(self, target_kind, target_name):
        return TargetConversationConfig(target_kind=target_kind, target_name=target_name, state_binding=self._binding)


def _binding(**attach: Any) -> StateBinding:
    attach.setdefault("state", "status")
    attach.setdefault("subject_expr", _SUBJECT)
    return StateBinding(states=[StateAttach(**attach)])


def _wire_bound(
    monkeypatch,
    binding: StateBinding | None,
    agent: Any,
    states: _TurnStates | None = None,
    *,
    reply_expr: str | None = None,
) -> tuple[FakeChannel, _TurnStates]:
    states = states if states is not None else _TurnStates(record={"note": "n1"})
    channel = FakeChannel()
    route = _channel_route()
    if reply_expr is not None:
        route = route.model_copy(update={"reply_expr": TemplatedText(content=reply_expr)})
    _wire(monkeypatch, serve_stores(FakeManager(route), target_configs=_Cfg(binding)), channel)
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": agent})
    fake_app = SimpleNamespace(states=states, storage=fake_storage(FakeResourceManager()))
    monkeypatch.setattr(accessors_module, "_app", lambda: fake_app, raising=False)
    return channel, states


async def _turn(text: str = "hi") -> str:
    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        text,
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    return message_id


async def test_an_injection_lands_in_the_agent_input_before_the_run(env, monkeypatch):
    agent = ProbeAgent()
    binding = _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="context")])
    _, states = _wire_bound(monkeypatch, binding, agent)

    await _turn("hello")

    assert len(agent.calls) == 1
    call = agent.calls[0]
    assert call["context"] == "n1"
    assert call["user_message"] == TemplatedText(content="hello")
    assert call["thread_id"] == _THREAD
    assert len(states.read_calls) == 1


@pytest.mark.parametrize(
    ("answer", "observed"),
    [
        ("the answer", "the answer"),
        ({"k": 1}, {"k": 1}),
        # The run's value reduced as run_tool reduces it on the deferred path.
        ({"at": datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)}, {"at": "2030-01-02T03:04:05Z"}),
    ],
    ids=["message", "structured", "structured-not-json-native"],
)
async def test_updates_evaluate_over_the_runs_value_with_the_input_bound(env, monkeypatch, answer, observed):
    agent = ProbeAgent(answer)
    _, states = _wire_bound(monkeypatch, _binding(updates=[_LAST_UPDATE]), agent)

    await _turn("hello")

    assert len(states.enqueue_batch_calls) == 1
    (write,) = states.enqueue_batch_calls[0]
    assert write.ops == [{"op": "set", "path": ["last"], "value": {"out": observed, "msg": "hello"}}]
    assert write.origin.consumer == "door:echo"


async def test_a_recursion_limit_outcome_is_observed_as_its_json(env, monkeypatch):
    final = RecursionLimitFinal(limit=3)

    class _Capped(ProbeAgent):
        async def astream(self, **kwargs):  # type: ignore[override]
            self.calls.append(kwargs)
            yield final

    _, states = _wire_bound(monkeypatch, _binding(updates=[_LAST_UPDATE]), _Capped())

    await _turn("hello")

    (write,) = states.enqueue_batch_calls[0]
    assert write.ops == [
        {"op": "set", "path": ["last"], "value": {"out": final.model_dump(mode="json"), "msg": "hello"}}
    ]


async def test_an_omitted_subject_resolves_the_turns_thread(env, monkeypatch):
    agent = ProbeAgent()
    binding = StateBinding(
        states=[
            StateAttach(
                state="status", input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="context")]
            )
        ]
    )
    _, states = _wire_bound(monkeypatch, binding, agent)

    await _turn()

    assert states.read_calls == [
        ("status", StateSubject(target_kind="agent", target_name="echo", kind="thread", key=_THREAD))
    ]


async def test_the_binding_is_deposited_for_the_drive(env, monkeypatch):
    seen: dict[str, Any] = {}

    class _Deposit(ProbeAgent):
        async def astream(self, **kwargs):  # type: ignore[override]
            seen["deferred"] = current_deferred_binding()
            async for event in super().astream(**kwargs):
                yield event

    binding = _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="context")])
    _wire_bound(monkeypatch, binding, _Deposit())

    await _turn("hello")

    assert seen["deferred"] == DeferredBinding(binding, {"user_message": {"content": "hello"}, "context": "n1"}, "echo")
    assert current_deferred_binding() is None


async def test_a_park_applies_nothing_live_and_captures_a_binding_that_applies_once_on_the_turns_thread(
    env, monkeypatch
):
    """The park defers the update; what it captured applies it once on the turn's thread, keyed on the run.

    The deferred apply is called directly with the captured fields; the real resume and the stored
    round trip are covered by the interactions and bridge suites.
    """
    parks: list[AsyncParkBinding] = []

    class _Parks(ProbeAgent):
        async def astream(self, **kwargs):  # type: ignore[override]
            # The resume driver and the identity an agent's async ask binds before it parks.
            tool_token = set_resume_continuation_tool("resume_tool")
            id_token = set_execution_identity(CallerIdentity(user_id="svc-key", execution_key_fingerprint="fp-1"))
            try:
                parks.append(resolve_async_continuation())
            finally:
                reset_execution_identity(id_token)
                reset_resume_continuation_tool(tool_token)
            yield SuspendedFinal(interaction_ids=["i1"], thread_id=_THREAD, expiry_at="2030-01-01T00:00:00+00:00")

    binding = StateBinding(states=[StateAttach(state="status", updates=[_LAST_UPDATE])])
    channel, states = _wire_bound(monkeypatch, binding, _Parks())

    message_id = await _turn("hello")

    # The park applied nothing live and the turn stays silent.
    assert states.enqueue_batch_calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert channel.sends == []
    # The park request carries the binding, the run input and the door id.
    (park,) = parks
    assert park.deferred_binding == binding
    assert park.run_input == {"user_message": {"content": "hello"}}
    assert park.door_id == "echo"
    assert park.run_delivery_id is not None
    assert park.continuation_state_context is not None

    # Applied from what the park captured, the update lands once on the turn's thread, keyed on the run.
    monkeypatch.setattr(app_instance, "build_app", accessors_module._app)

    async def _apply_captured() -> None:
        await apply_deferred_binding(
            deferred_binding=park.deferred_binding,
            run_input=park.run_input,
            door_id=park.door_id,
            output="resumed answer",
            run_delivery_id=park.run_delivery_id,
            park_context=park.continuation_state_context,
        )

    await _apply_captured()
    (write,) = states.enqueue_batch_calls[0]
    assert write.subject == StateSubject(target_kind="agent", target_name="echo", kind="thread", key=_THREAD)
    assert write.ops == [{"op": "set", "path": ["last"], "value": {"out": "resumed answer", "msg": "hello"}}]
    assert write.op_id == f"tai42:park-binding:{run_completion_id(park.run_delivery_id)}:0"
    # Applying the same terminal again replays the same op id.
    await _apply_captured()
    assert [w.op_id for w in states.enqueue_batch_calls[1]] == [write.op_id]


@pytest.mark.parametrize("failure", ["terminal_failed", "interrupt"])
async def test_a_failed_run_applies_nothing(env, monkeypatch, failure):
    from tai42_contract.agent.events import InterruptFinal

    class _Fails(ProbeAgent):
        async def astream(self, **kwargs):  # type: ignore[override]
            if failure == "terminal_failed":
                raise RunTerminalFailed({"error": "boom"})
            yield InterruptFinal(interrupt_id="int-1", payload={})

    _, states = _wire_bound(monkeypatch, _binding(updates=[_LAST_UPDATE]), _Fails())

    message_id = await _turn()

    assert states.enqueue_batch_calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert current_deferred_binding() is None


async def test_a_denied_turn_applies_nothing(env, monkeypatch):
    agent = ProbeAgent()
    _, states = _wire_bound(monkeypatch, _binding(updates=[_LAST_UPDATE]), agent)

    async def _deny(identity, agent_name, **kwargs):
        raise PermissionDeniedError("no run grant")

    monkeypatch.setattr(agent_turn_module, "authorize_execution_agent_run", _deny)

    await _turn()

    assert agent.calls == []
    assert states.enqueue_batch_calls == []
    assert states.read_calls == []


async def test_an_injection_failure_never_drives_the_agent(env, monkeypatch, caplog):
    class _ReadFails(_TurnStates):
        async def read(self, state, subject):
            raise RuntimeError("state read failed")

    agent = ProbeAgent()
    binding = _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="context")])
    _wire_bound(monkeypatch, binding, agent, _ReadFails(record={}))

    with caplog.at_level(logging.ERROR, logger=_TURN_LOGGER):
        message_id = await _turn()

    assert agent.calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert "state read failed" in record.error
    assert any(r.exc_info for r in caplog.records if r.name == _TURN_LOGGER)


async def test_an_update_failure_fails_the_turn_and_sends_no_reply(env, monkeypatch):
    class _EnqueueFails(_TurnStates):
        async def enqueue_batch(self, writes):
            raise RuntimeError("enqueue failed")

    agent = ProbeAgent("the answer")
    channel, _ = _wire_bound(monkeypatch, _binding(updates=[_LAST_UPDATE]), agent, _EnqueueFails(record={}))

    message_id = await _turn()

    assert len(agent.calls) == 1
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert "enqueue failed" in record.error
    assert all(send.message != "the answer" for send in channel.sends)


async def test_an_injection_into_the_route_owned_thread_is_a_start_error(env, monkeypatch):
    agent = ProbeAgent()
    binding = _binding(input_injections=[StateInjection(jq=TemplatedText(content='"other"'), into="thread_id")])
    _wire_bound(monkeypatch, binding, agent)

    message_id = await _turn()

    assert agent.calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.error is not None
    assert "start error:" in record.error
    assert "route-owned key(s) ['thread_id']" in record.error


async def test_the_caller_ask_fail_fast_reads_the_injected_tool_set(env, monkeypatch):
    from pydantic import BaseModel

    class _ToolsInput(BaseModel):
        user_message: TemplatedText | None = None
        tool_names: list[str] | None = None

    class _ToolsAgent(ProbeAgent):
        ToolInput = _ToolsInput

    agent = _ToolsAgent()
    binding = _binding(input_injections=[StateInjection(jq=TemplatedText(content='["ask"]'), into="tool_names")])
    _wire_bound(monkeypatch, binding, agent)

    message_id = await _turn()

    assert agent.calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"


async def test_a_start_with_no_binding_drives_the_turn_text_and_thread_only(env, monkeypatch):
    agent = ProbeAgent()
    _, states = _wire_bound(monkeypatch, None, agent)

    await _turn("hello")

    assert agent.calls == [{"user_message": TemplatedText(content="hello"), "thread_id": _THREAD}]
    assert states.read_calls == []
    assert states.enqueue_batch_calls == []


async def test_the_binding_work_runs_under_the_turn_budget(env, monkeypatch):
    monkeypatch.setenv("TAI_TURN_TIMEOUT_SECONDS", "30")
    reset_all_settings()
    agent = ProbeAgent()
    binding = _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="context")])
    _, states = _wire_bound(monkeypatch, binding, agent)

    await _turn()

    assert states.read_budget_armed == [True]


# --- the route's check of the run's value ----------------------------------------------------------


async def _failed_turn(message_id: str) -> str:
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    return record.error


async def test_a_reply_the_route_cannot_map_applies_no_updates(env, monkeypatch):
    agent = ProbeAgent("the answer")
    channel, states = _wire_bound(monkeypatch, _binding(updates=[_LAST_UPDATE]), agent, reply_expr="[]")

    message_id = await _turn("hello")

    assert len(agent.calls) == 1
    assert states.enqueue_batch_calls == []
    error = await _failed_turn(message_id)
    assert "reply_expr error: a tool reply array must carry at least one message" in error
    assert [send.message for send in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


class _NoTerminal(ProbeAgent):
    async def astream(self, **kwargs):  # type: ignore[override]
        self.calls.append(kwargs)
        return
        yield


@pytest.mark.parametrize(("agent", "label"), [(ProbeAgent("  "), "blank"), (_NoTerminal(), "no-terminal")])
async def test_a_run_with_no_answer_applies_no_updates(env, monkeypatch, agent, label):
    channel, states = _wire_bound(monkeypatch, _binding(updates=[_LAST_UPDATE]), agent)

    message_id = await _turn("hello")

    assert len(agent.calls) == 1, label
    assert states.enqueue_batch_calls == []
    assert "agent produced an empty answer" in await _failed_turn(message_id)
    assert [send.message for send in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


async def test_a_passing_check_applies_the_updates_once_and_delivers_the_mapped_reply(env, monkeypatch):
    agent = ProbeAgent("the answer")
    channel, states = _wire_bound(monkeypatch, _binding(updates=[_LAST_UPDATE]), agent, reply_expr='"mapped: " + .')

    await _turn("hello")

    (writes,) = states.enqueue_batch_calls
    (write,) = writes
    assert write.ops == [{"op": "set", "path": ["last"], "value": {"out": "the answer", "msg": "hello"}}]
    assert [send.message for send in channel.sends] == ["mapped: the answer"]


async def test_a_live_start_with_a_null_structured_answer_observes_null(env, monkeypatch):
    class _NullAnswer(ProbeAgent):
        async def astream(self, **kwargs):  # type: ignore[override]
            self.calls.append(kwargs)
            yield StructuredFinal(data=None)

    channel, states = _wire_bound(
        monkeypatch, _binding(updates=[_LAST_UPDATE]), _NullAnswer(), reply_expr='"mapped: " + (. | tojson)'
    )

    await _turn("hello")

    # `.` is the run's null value, as a resume of the same run reads it.
    (writes,) = states.enqueue_batch_calls
    (write,) = writes
    assert write.ops == [{"op": "set", "path": ["last"], "value": {"out": None, "msg": "hello"}}]
    assert [send.message for send in channel.sends] == ["mapped: null"]


async def test_a_live_start_answers_with_the_structured_final_its_message_final_precedes(env, monkeypatch):
    class _TextThenData(ProbeAgent):
        async def astream(self, **kwargs):  # type: ignore[override]
            self.calls.append(kwargs)
            yield MessageFinal(text="the text")
            yield StructuredFinal(data={"x": 1})

    channel, states = _wire_bound(
        monkeypatch, _binding(updates=[_LAST_UPDATE]), _TextThenData(), reply_expr='"mapped: " + (.x | tostring)'
    )

    await _turn("hello")

    # The run's answer is its structured data, as every other door drains it.
    (writes,) = states.enqueue_batch_calls
    (write,) = writes
    assert write.ops == [{"op": "set", "path": ["last"], "value": {"out": {"x": 1}, "msg": "hello"}}]
    assert [send.message for send in channel.sends] == ["mapped: 1"]


async def test_a_live_start_that_parks_after_a_preamble_parks(env, monkeypatch):
    class _PreambleThenPark(ProbeAgent):
        async def astream(self, **kwargs):  # type: ignore[override]
            self.calls.append(kwargs)
            yield MessageFinal(text="one moment")
            yield SuspendedFinal(interaction_ids=["i1"], thread_id=_THREAD, expiry_at="2030-01-01T00:00:00+00:00")

    channel, states = _wire_bound(monkeypatch, _binding(updates=[_LAST_UPDATE]), _PreambleThenPark())

    message_id = await _turn("hello")

    # The park wins over the text before it: nothing applies live and the turn stays silent.
    assert states.enqueue_batch_calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert channel.sends == []


async def test_a_reply_mapping_fault_is_the_turns_error_outcome(env, monkeypatch):
    agent = ProbeAgent("the answer")
    channel, _ = _wire_bound(monkeypatch, None, agent, reply_expr='error("no reply")')

    message_id = await _turn("hello")

    assert "reply_expr error: no reply" in await _failed_turn(message_id)
    assert [send.message for send in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


async def test_the_visit_carries_the_routes_check_for_a_live_resume(env, monkeypatch):
    checks: list[Any] = []

    async def _visit(**kwargs: Any) -> VisitOutcome:
        checks.append(kwargs["result_check"])
        return VisitOutcome(action="resumed", kind="result", result="the resumed answer")

    channel, _ = _wire_bound(monkeypatch, None, ProbeAgent(), reply_expr='"mapped: " + .')
    monkeypatch.setattr(agent_turn_module, "visit", _visit)

    await _turn("hello")

    (check,) = checks
    await check("the resumed answer")
    with pytest.raises(ResultRefused) as caught:
        await check({"not": "a string"})
    assert caught.value.reason.startswith("reply_expr error: ")
    assert [send.message for send in channel.sends] == ["mapped: the resumed answer"]


async def test_a_live_resume_with_no_answer_is_refused_as_the_turn_fails_it(env, monkeypatch):
    checks: list[Any] = []

    async def _visit(**kwargs: Any) -> VisitOutcome:
        checks.append(kwargs["result_check"])
        return VisitOutcome(action="resumed", kind="result", result=None)

    _wire_bound(monkeypatch, None, ProbeAgent())
    monkeypatch.setattr(agent_turn_module, "visit", _visit)

    message_id = await _turn("hello")

    # The check judges the resumed value as the reply reads it: no answer is the empty-answer failure.
    (check,) = checks
    with pytest.raises(ResultRefused) as caught:
        await check(None)
    assert caught.value.reason == EMPTY_ANSWER_ERROR
    assert EMPTY_ANSWER_ERROR in await _failed_turn(message_id)
