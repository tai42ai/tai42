"""The output stages a park captured, applied where each preset's result reappears after the resume.

An answer stage maps the answer before the driver's continuation receives it; its refusal ends the
park through the give-up of the driver holding it, or FAILED with none. A terminal stage maps the resumed
drive's terminal before the deferred binding reads it and before it is delivered; its refusal is
the run's FAILED. A chained stage settles a chained run's terminal before it fires along its
routing. The stages ride the stored request, the answer claim and the continuation-due record, so
every door that drives a park applies them once.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    EXPIRY_ANSWER,
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    AnswerFormat,
    DeferredBinding,
    InteractionRequest,
    InteractionResponse,
    RunFailed,
    RunFollowUp,
    RunTerminalFailed,
    SuspendedInteraction,
    current_follow_up,
    follow_up_scope,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PresetOutputStage, PresetParkStages, preset_output_failed_outcome
from tai42_contract.tools import DeliveryAddress, RunDelivery, run_delivery, tool_call_frame
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure

from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_dispatch as continuation_dispatch_module
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import giveup_delivery
from tai42_skeleton.interactions.continuation_timing import continuation_due_timing
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.run_completion import run_completion_id
from tai42_skeleton.interactions.store import ContinuationDue
from tai42_skeleton.tools.run_value import ToolResultEncodingError
from tai42_skeleton.tools.stage_frames import (
    current_record_frames,
    drive_output_stages,
    record_frames_bound,
    run_stage_scope,
    settle_chained_terminal,
    stage_frame,
)

from .._fakes.preset_ownership import deployment_presets
from .._fakes.settled_attaches import settled
from .._interactions_store import configure_interactions_store
from ._continuation_support import (
    await_continuation_tasks,
    bind_identity_without_authentication,
    make_wired,
    owe_continuation,
    seed_due,
)
from ._neutral_driver import neutral_driver, park_seams

KEY = "tai42:chained-park:k"
MAP_FAILED = "preset 'p' output map failed"
MAP_TOO_DEEP = f"preset 'p' output map made a result that cannot be JSON-encoded at ${'[0]' * 251}"
ADDRESS = DeliveryAddress(tool="deliver_tool", context=None)


pytestmark = pytest.mark.usefixtures("park_drivers_isolated")


def _failing(preset: str = "p") -> PresetOutputStage:
    return PresetOutputStage(preset=preset, output_map='error("no")')


def _nesting(levels: int) -> PresetOutputStage:
    """A stage whose output map makes ``levels`` lists, one in the next."""
    return _mapping(f"reduce range({levels}) as $i (1; [.])")


def _mapping(output_map: str, preset: str = "p") -> PresetOutputStage:
    return PresetOutputStage(preset=preset, output_map=output_map)


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    w = make_wired(monkeypatch, fake_redis, fake_client_ctx)
    bind_identity_without_authentication(monkeypatch)
    return w


class _Tools:
    """A ``run_tool`` fake that dispatches by name and records each dispatch."""

    def __init__(self, handlers: dict[str, Any]) -> None:
        self.handlers = handlers
        self.calls: list[dict[str, Any]] = []

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain=None):
        self.calls.append({"key": key, "arguments": dict(arguments)})
        handler = self.handlers.get(key)
        return None if handler is None else handler(arguments)

    def arguments_of(self, key: str) -> list[dict[str, Any]]:
        return [call["arguments"] for call in self.calls if call["key"] == key]


def _wire_tools(monkeypatch: pytest.MonkeyPatch, handlers: dict[str, Any]) -> _Tools:
    tools = _Tools({"deliver_tool": lambda _a: None, **handlers})
    monkeypatch.setattr(
        tai42_app,
        "_impl",
        SimpleNamespace(tools=tools, interactions=park_seams(), presets=deployment_presets("p", "door")),
    )
    return tools


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _apply(deferred: Any, output: Any) -> None:
        calls.append({"deferred": deferred, "output": output})

    monkeypatch.setattr(continuation_module, "apply_deferred_binding", _apply)
    monkeypatch.setattr(delivery_ladder_module, "apply_deferred_binding", _apply)
    return calls


async def _drive(
    wired: SimpleNamespace,
    stages: PresetParkStages | None,
    *,
    answer: Any = None,
    receives_outcome: bool = False,
    follow_up: RunFollowUp | None = None,
) -> Any:
    """Drive the run over ``answer``, ``{"a": 1}`` where none is given."""
    if not receives_outcome:
        await seed_due(wired.store, wired.fake, "iid-1")
    return await continuation_module.drive_and_deliver(
        wired.store,
        identity="svc-key",
        fingerprint="fp-1",
        tool="resume_tool",
        interaction_id="iid-1",
        answer={"a": 1} if answer is None else answer,
        answered_by="alice",
        reply_to_medium_message_id=None,
        params=None,
        park_context=None,
        resumer_context=None,
        park_asked_by=("main",),
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-1",
        candidates=None,
        receives_outcome=receives_outcome,
        deferred_binding=None,
        output_stages=stages,
        follow_up=follow_up,
    )


def _delivered(tools: _Tools) -> dict[str, Any]:
    (fire,) = tools.arguments_of("deliver_tool")
    return fire


# --- the answer stage ------------------------------------------------------------------------------


async def test_an_answer_stage_maps_the_ask_result_the_continuation_receives(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda a: a["ask_result"]})
    await _drive(wired, PresetParkStages(answer=[_mapping(".answer.a")]))
    assert tools.arguments_of("resume_tool")[0]["ask_result"] == 1
    assert _delivered(tools)["result"] == 1


async def test_an_answer_stage_skips_the_expiry_answer(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda a: "expired"})
    await _drive(wired, PresetParkStages(answer=[_failing()]), answer=EXPIRY_ANSWER)
    assert tools.arguments_of("resume_tool")[0]["ask_result"] == {
        "answer": EXPIRY_ANSWER,
        "reply_to": None,
        "params": None,
    }


async def test_an_answer_stage_refusal_with_no_driver_holding_the_park_delivers_failed(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda a: "never"})
    await _drive(wired, PresetParkStages(answer=[_failing()]))
    assert tools.arguments_of("resume_tool") == []
    fire = _delivered(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == preset_output_failed_outcome("p", MAP_FAILED)
    assert "reply" not in fire


async def test_an_answer_stage_that_makes_a_value_no_door_can_write_is_a_refusal(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda a: "never"})
    await _drive(wired, PresetParkStages(answer=[_nesting(252)]))
    assert tools.arguments_of("resume_tool") == []
    fire = _delivered(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == preset_output_failed_outcome("p", MAP_TOO_DEEP)


async def test_an_answer_stage_refusal_hands_the_driver_the_typed_failure(wired, monkeypatch) -> None:
    _wire_tools(monkeypatch, {})
    seen: list[ParkGiveUpFailure] = []

    async def _handler(interaction_id: str, failure: ParkGiveUpFailure) -> Any:
        seen.append(failure)
        return RunFailed(outcome=dict(failure.outcome))

    await neutral_driver(give_up_with=_handler).park("iid-1")
    await _drive(wired, PresetParkStages(answer=[_failing()]))
    assert seen == [
        ParkGiveUpFailure(
            preset_output_failed_outcome("p", MAP_FAILED),
            MAP_FAILED,
            "PresetOutputError",
            ErrorKind.UPSTREAM_ERROR,
            False,
            answer_abandoned=False,
        )
    ]


async def _replying_driver() -> None:
    async def _handler(interaction_id: str, failure: ParkGiveUpFailure) -> Any:
        return RunFailed(outcome={"handled": True}, reply="The run could not go on.")

    await neutral_driver(give_up_with=_handler).park("iid-1")


async def test_a_drivers_failure_reaches_a_live_receiver_with_its_reply_and_no_deferred_binding(
    wired, monkeypatch, applied
) -> None:
    _wire_tools(monkeypatch, {})
    await _replying_driver()
    with pytest.raises(RunTerminalFailed) as raised:
        await _drive(wired, PresetParkStages(answer=[_failing()]), receives_outcome=True)
    assert raised.value.outcome == {"handled": True}
    assert raised.value.reply == "The run could not go on."
    assert applied == []


async def test_a_drivers_failure_is_delivered_failed_with_its_reply_without_a_receiver(
    wired, monkeypatch, applied
) -> None:
    tools = _wire_tools(monkeypatch, {})
    await _replying_driver()
    await _drive(wired, PresetParkStages(answer=[_failing()]))
    fire = _delivered(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == {"handled": True}
    assert fire["reply"] == "The run could not go on."
    assert applied == []


async def test_a_drivers_success_after_an_answer_stage_refusal_passes_the_terminal_stage(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {})

    async def _handler(interaction_id: str, failure: ParkGiveUpFailure) -> Any:
        return "recovered"

    await neutral_driver(give_up_with=_handler).park("iid-1")
    await _drive(wired, PresetParkStages(answer=[_failing()], terminal=[_mapping("{v: .}", "door")]))
    fire = _delivered(tools)
    assert fire["status"] == PARK_COMPLETION_SUCCEEDED
    assert fire["result"] == {"v": "recovered"}


async def _ending_of(wired: SimpleNamespace, tools: _Tools, stages: PresetParkStages, receives_outcome: bool) -> Any:
    """How a drive ends: its raise, what it delivered and whether its continuation-due record stands."""
    with pytest.raises(ToolResultEncodingError) as raised:
        await _drive(wired, stages, receives_outcome=receives_outcome)
    due_stands = bool(await wired.fake.exists(wired.store.continuation_due_key("iid-1")))
    return str(raised.value), tools.arguments_of("deliver_tool"), due_stands


@pytest.mark.parametrize("receives_outcome", [False, True], ids=["receiver-less", "live receiver"])
async def test_a_drivers_value_a_drive_would_refuse_ends_the_park_as_the_refused_drive_does(
    wired, monkeypatch, receives_outcome
) -> None:
    def _refused_drive(_arguments: dict[str, Any]) -> Any:
        raise ToolResultEncodingError("resume_tool", "$.text")

    drive_tools = _wire_tools(monkeypatch, {"resume_tool": _refused_drive})
    refused_drive = await _ending_of(wired, drive_tools, PresetParkStages(), receives_outcome)

    async def _handler(interaction_id: str, failure: ParkGiveUpFailure) -> Any:
        return {"text": "a\ud800b"}

    await neutral_driver(give_up_with=_handler).park("iid-1")
    giveup_tools = _wire_tools(monkeypatch, {})
    refused_giveup = await _ending_of(wired, giveup_tools, PresetParkStages(answer=[_failing()]), receives_outcome)

    assert refused_giveup == refused_drive
    assert refused_giveup[1] == []


# --- the terminal stage ----------------------------------------------------------------------------


async def test_a_mapped_terminal_reaches_the_deferred_binding_and_the_delivery(wired, monkeypatch, applied) -> None:
    from tai42_contract.states import StateAttach, StateBinding
    from tai42_contract.template import TemplatedText

    tools = _wire_tools(monkeypatch, {"resume_tool": lambda a: {"raw": 3}})
    binding = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".thread_id"))])
    await seed_due(wired.store, wired.fake, "iid-1")
    await continuation_module.drive_and_deliver(
        wired.store,
        identity="svc-key",
        fingerprint="fp-1",
        tool="resume_tool",
        interaction_id="iid-1",
        answer="go",
        answered_by="alice",
        reply_to_medium_message_id=None,
        params=None,
        park_context=None,
        resumer_context=None,
        park_asked_by=(),
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        run_delivery_id="rd-1",
        candidates=None,
        receives_outcome=False,
        deferred_binding=DeferredBinding(
            attaches=settled(binding), run_input={"k": "v"}, door_id="door-1", run_delivery_id="rd-1"
        ),
        output_stages=PresetParkStages(terminal=[_mapping("{mapped: .raw}")]),
    )
    assert [call["output"] for call in applied] == [{"mapped": 3}]
    assert _delivered(tools)["result"] == {"mapped": 3}


async def test_a_terminal_stage_refusal_is_failed_for_a_live_receiver(wired, monkeypatch, applied) -> None:
    _wire_tools(monkeypatch, {"resume_tool": lambda a: "done"})
    with pytest.raises(RunTerminalFailed) as raised:
        await _drive(wired, PresetParkStages(terminal=[_failing()]), receives_outcome=True)
    assert raised.value.outcome == preset_output_failed_outcome("p", MAP_FAILED)
    assert raised.value.reply is None
    assert applied == []


async def test_a_terminal_stage_refusal_is_delivered_failed_without_a_receiver(wired, monkeypatch, applied) -> None:
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda a: "done"})
    await _drive(wired, PresetParkStages(terminal=[_failing()]))
    fire = _delivered(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == preset_output_failed_outcome("p", MAP_FAILED)
    assert applied == []
    assert not await wired.fake.hgetall(wired.store.continuation_due_key("iid-1"))


async def test_a_terminal_stage_that_makes_a_value_no_door_can_write_is_failed(wired, monkeypatch, applied) -> None:
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda a: "done"})
    stages = PresetParkStages(terminal=[_nesting(252)])
    with pytest.raises(RunTerminalFailed) as raised:
        await _drive(wired, stages, receives_outcome=True)
    assert raised.value.outcome == preset_output_failed_outcome("p", MAP_TOO_DEEP)
    await _drive(wired, stages)
    fire = _delivered(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == preset_output_failed_outcome("p", MAP_TOO_DEEP)
    assert applied == []


async def test_an_end_too_deep_for_a_schema_that_refers_to_itself_is_failed(wired, monkeypatch, applied) -> None:
    end: dict[str, Any] = {}
    for _ in range(250):
        end = {"next": end}
    linked = {"type": "object", "properties": {"next": {"anyOf": [{"$ref": "#"}, {"type": "null"}]}}}
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda a: end})
    await _drive(wired, PresetParkStages(terminal=[PresetOutputStage(preset="p", output_schema=linked)]))
    fire = _delivered(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == preset_output_failed_outcome(
        "p", "preset 'p' output does not match its output_schema: value nests too deeply to check against the schema"
    )
    assert applied == []
    assert not await wired.fake.hgetall(wired.store.continuation_due_key("iid-1"))


async def test_a_re_park_passes_the_terminal_stage_untouched(wired, monkeypatch) -> None:
    parked = SuspendedInteraction(interaction_id="iid-next")
    _wire_tools(monkeypatch, {"resume_tool": lambda a: parked})
    result = await _drive(wired, PresetParkStages(terminal=[_failing()]), receives_outcome=True)
    assert result is parked


# --- the chained stage -----------------------------------------------------------------------------


async def test_settle_applies_the_stages_of_its_own_chain_key() -> None:
    stages = PresetParkStages(chained={KEY: [_mapping("{wrapped: .}")]})
    with drive_output_stages(stages):
        assert await settle_chained_terminal(KEY, 5) == {"wrapped": 5}
        assert await settle_chained_terminal("tai42:chained-park:other", 5) == 5
    assert await settle_chained_terminal(KEY, 5) == 5


async def test_settle_passes_a_run_failed_through_and_turns_a_refusal_into_one() -> None:
    failed = RunFailed(outcome={"x": 1})
    with drive_output_stages(PresetParkStages(chained={KEY: [_failing()]})):
        assert await settle_chained_terminal(KEY, failed) is failed
        refused = await settle_chained_terminal(KEY, "done")
    assert refused == RunFailed(outcome=preset_output_failed_outcome("p", MAP_FAILED))


async def test_settle_turns_a_mapped_value_no_door_can_write_into_a_run_failed() -> None:
    with drive_output_stages(PresetParkStages(chained={KEY: [_nesting(252)]})):
        refused = await settle_chained_terminal(KEY, "done")
    assert refused == RunFailed(outcome=preset_output_failed_outcome("p", MAP_TOO_DEEP))


async def test_settle_passes_a_failure_of_any_depth_through() -> None:
    outcome: dict[str, Any] = {}
    for _ in range(300):
        outcome = {"d": outcome}
    failed = RunFailed(outcome=outcome)
    with drive_output_stages(PresetParkStages(chained={KEY: [_mapping(".")]})):
        assert await settle_chained_terminal(KEY, failed) is failed


async def test_the_interactions_facet_settles_through_the_drive_stages() -> None:
    from tai42_skeleton.app.instance import app

    with drive_output_stages(PresetParkStages(chained={KEY: [_mapping(". + 1")]})):
        assert await app.interactions.settle_chained_terminal(KEY, 1) == 2


async def test_a_chained_fire_inside_a_drive_is_settled_by_that_drives_stages(wired, monkeypatch) -> None:
    seen: list[Any] = []

    async def _run_tool(key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain=None):
        if key == "resume_tool":
            seen.append(await settle_chained_terminal(KEY, 1))
            return "done"
        return None

    monkeypatch.setattr(
        tai42_app, "_impl", SimpleNamespace(tools=SimpleNamespace(run_tool=_run_tool), presets=deployment_presets("p"))
    )
    await _drive(wired, PresetParkStages(chained={KEY: [_mapping(". * 10")]}))
    assert seen == [10]


# --- the give-up path ------------------------------------------------------------------------------


def _request(stages: PresetParkStages | None) -> InteractionRequest:
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id="iid-g",
        group_id="gg",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to="reply:iid-g",
        created_at=now,
        timeout_at=now + timedelta(hours=1),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=now + timedelta(hours=1),
        run_delivery_id="rd-g",
        delivery=DeliveryAddress(tool="deliver_tool", context=None),
        deferred_output_stages=stages,
    )


async def test_a_give_up_success_passes_the_terminal_stage(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {})

    async def _handler(interaction_id: str, failure: ParkGiveUpFailure) -> Any:
        return "the caller's answer"

    await neutral_driver(give_up_with=_handler).park("iid-g")
    stages = PresetParkStages(terminal=[_mapping("{v: .}")])
    await giveup_delivery.deliver_park_giveup(
        wired.store, await owe_continuation(wired, _request(stages)), at_bound=False
    )
    fire = _delivered(tools)
    assert fire["status"] == PARK_COMPLETION_SUCCEEDED
    assert fire["result"] == {"v": "the caller's answer"}


async def test_a_give_up_success_the_terminal_stage_refuses_is_delivered_failed(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {})

    async def _handler(interaction_id: str, failure: ParkGiveUpFailure) -> Any:
        return "the caller's answer"

    await neutral_driver(give_up_with=_handler).park("iid-g")
    await giveup_delivery.deliver_park_giveup(
        wired.store, await owe_continuation(wired, _request(PresetParkStages(terminal=[_failing()]))), at_bound=False
    )
    fire = _delivered(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == preset_output_failed_outcome("p", MAP_FAILED)


async def test_a_drivers_give_up_reads_the_chained_stages_of_the_park(wired, monkeypatch) -> None:
    _wire_tools(monkeypatch, {})
    seen: list[Any] = []

    async def _handler(interaction_id: str, failure: ParkGiveUpFailure) -> Any:
        seen.append(await settle_chained_terminal(KEY, RunFailed(outcome=dict(failure.outcome))))
        return seen[-1]

    await neutral_driver(give_up_with=_handler).park("iid-g")
    stages = PresetParkStages(chained={KEY: [_mapping("{v: .}")]})
    await giveup_delivery.deliver_park_giveup(
        wired.store, await owe_continuation(wired, _request(stages)), at_bound=False
    )
    assert seen == [RunFailed(outcome={"tai42:resume_abandoned": True})]


# --- the stored stages ride every door -------------------------------------------------------------


async def _park_under(wired: SimpleNamespace, stage: PresetOutputStage) -> SuspendedInteraction:
    """Park an ask under a door preset's frame: a terminal stage."""
    id_token = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
    try:
        with tool_call_frame(), run_delivery(RunDelivery("rd-p", ADDRESS)), run_stage_scope(), stage_frame(stage):
            tool_token = set_resume_continuation_tool("resume_tool")
            try:
                parked = await ask("proceed?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1))
            finally:
                reset_resume_continuation_tool(tool_token)
    finally:
        reset_execution_identity(id_token)
    assert isinstance(parked, SuspendedInteraction)
    return parked


async def _answer(wired: SimpleNamespace, interaction_id: str, group_id: str) -> None:
    due_horizon, first_attempt_ms = continuation_due_timing(wired.settings)
    claimed = await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id=interaction_id, answer=1, answered_by="u-1", answered_at=datetime.now(UTC)),
        group_id,
        3600,
        continuation_horizon=due_horizon,
        continuation_first_attempt_at_ms=first_attempt_ms,
    )
    assert claimed


async def test_the_stages_ride_the_request_the_claim_and_the_due_record(wired, monkeypatch) -> None:
    _wire_tools(monkeypatch, {})
    stage = _mapping(". + 1")
    parked = await _park_under(wired, stage)
    state = await wired.store.get_state(wired.fake, parked.interaction_id)
    assert state is not None
    assert state.request.deferred_output_stages == PresetParkStages(terminal=[stage])
    await _answer(wired, parked.interaction_id, state.group_id)
    due = await wired.store.claim_continuation_retry(
        wired.fake, parked.interaction_id, datetime.now(UTC) + timedelta(hours=2), 1000, 60000
    )
    assert isinstance(due, ContinuationDue)
    assert due.deferred_output_stages == PresetParkStages(terminal=[stage])


async def test_a_park_under_no_stage_stores_no_stage_field(wired, monkeypatch) -> None:
    _wire_tools(monkeypatch, {})
    id_token = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
    tool_token = set_resume_continuation_tool("resume_tool")
    try:
        with tool_call_frame():
            parked = await ask("proceed?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1))
    finally:
        reset_resume_continuation_tool(tool_token)
        reset_execution_identity(id_token)
    assert isinstance(parked, SuspendedInteraction)
    state_key = wired.store.state_key(parked.interaction_id)
    assert await wired.fake.hget(state_key, "deferred_output_stages") is None
    state = await wired.store.get_state(wired.fake, parked.interaction_id)
    assert state is not None
    await _answer(wired, parked.interaction_id, state.group_id)
    due = await wired.store.claim_continuation_retry(
        wired.fake, parked.interaction_id, datetime.now(UTC) + timedelta(hours=2), 1000, 60000
    )
    assert isinstance(due, ContinuationDue)
    assert due.deferred_output_stages is None


async def test_the_reapers_redelivery_applies_the_stage_once(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda a: a["ask_result"]["answer"]})
    parked = await _park_under(wired, _mapping(". + 1"))
    state = await wired.store.get_state(wired.fake, parked.interaction_id)
    assert state is not None
    await _answer(wired, parked.interaction_id, state.group_id)
    due = await wired.store.claim_continuation_retry(
        wired.fake, parked.interaction_id, datetime.now(UTC) + timedelta(hours=2), 1000, 60000
    )
    assert isinstance(due, ContinuationDue)
    continuation_dispatch_module.redeliver_continuation(wired.store, due)
    await await_continuation_tasks()
    assert [call["ask_result"]["answer"] for call in tools.arguments_of("resume_tool")] == [1]
    assert [call["result"] for call in tools.arguments_of("deliver_tool")] == [2]


# --- the records a run is dispatched under, and what follows it -------------------------------------

_NEXT = RunFollowUp(tool="next_tool", context={"to": "there"}, run_delivery_id="rd-1")
_FRAMES = (RecordFrame(kind="presets", name="outer"), RecordFrame(kind="agents", name="template"))


async def test_a_park_keeps_its_runs_records_and_follow_up_and_goes_on_under_them(wired, monkeypatch) -> None:
    seen: list[Any] = []

    def _resumed(_arguments: dict[str, Any]) -> str:
        seen.append((current_record_frames(), current_follow_up()))
        return "done"

    tools = _wire_tools(monkeypatch, {"resume_tool": _resumed})
    with record_frames_bound(_FRAMES), follow_up_scope(RunFollowUp(tool="next_tool", context={"to": "there"})):
        parked = await _park_under(wired, _mapping("."))
    kept = _NEXT.model_copy(update={"run_delivery_id": "rd-p"})
    state = await wired.store.get_state(wired.fake, parked.interaction_id)
    assert state is not None
    assert (state.request.record_frames, state.request.follow_up) == (_FRAMES, kept)

    await _answer(wired, parked.interaction_id, state.group_id)
    due = await wired.store.claim_continuation_retry(
        wired.fake, parked.interaction_id, datetime.now(UTC) + timedelta(hours=2), 1000, 60000
    )
    assert isinstance(due, ContinuationDue)
    assert (due.record_frames, due.follow_up) == (_FRAMES, kept)

    continuation_dispatch_module.redeliver_continuation(wired.store, due)
    await await_continuation_tasks()

    assert seen == [(_FRAMES, kept)]
    assert tools.arguments_of("next_tool") == [
        {"to": "there", "result": "done", "completion_id": run_completion_id("rd-p")}
    ]


@pytest.mark.parametrize("receives_outcome", [False, True], ids=["receiver-less", "live receiver"])
async def test_what_follows_a_run_starts_once_over_its_shaped_end(wired, monkeypatch, receives_outcome) -> None:
    tools = _wire_tools(monkeypatch, {"resume_tool": lambda _a: 3, "next_tool": lambda _a: current_follow_up()})
    await _drive(
        wired, PresetParkStages(terminal=[_mapping("{v: .}")]), receives_outcome=receives_outcome, follow_up=_NEXT
    )
    assert tools.arguments_of("next_tool") == [
        {"to": "there", "result": {"v": 3}, "completion_id": run_completion_id("rd-1")}
    ]


def _fails(_arguments: dict[str, Any]) -> Any:
    raise RunTerminalFailed({"why": "no"})


def _asks_again(_arguments: dict[str, Any]) -> SuspendedInteraction:
    return SuspendedInteraction(interaction_id="again", interaction_ids=["again"])


@pytest.mark.parametrize("resumed", [_fails, _asks_again], ids=["a failure", "a question"])
async def test_what_follows_a_run_does_not_start_where_it_failed_or_asked_again(wired, monkeypatch, resumed) -> None:
    tools = _wire_tools(monkeypatch, {"resume_tool": resumed})
    await _drive(wired, None, follow_up=_NEXT)
    assert tools.arguments_of("next_tool") == []


async def test_a_run_whose_follow_up_could_not_start_keeps_its_due_record(wired, monkeypatch) -> None:
    def _out_of_reach(_arguments: dict[str, Any]) -> Any:
        raise ConnectionError("the queue is out of reach")

    _wire_tools(monkeypatch, {"resume_tool": lambda _a: 3, "next_tool": _out_of_reach})
    with pytest.raises(ConnectionError, match="the queue is out of reach"):
        await _drive(wired, None, follow_up=_NEXT)
    assert await wired.store.continuation_due_present(wired.fake, "iid-1")
