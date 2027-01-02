"""Whose output stages and state updates run on the end a drive returns.

The end of the run that asked takes the stages and the updates its question captured. The end of any other run comes
as a ``RunEnd``, shaped by that run's own end record before, and takes neither. A run's end record is captured as it
parks, bound around its drive, and settles its end.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from inspect import isawaitable
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    AnswerFormat,
    ChainedResume,
    DeferredBinding,
    InteractionRequest,
    ResumeBuffered,
    RunEnd,
    RunEndRecord,
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
    deferred_binding_scope,
    open_nested_run_face,
    reset_chained_resume,
    reset_resume_continuation_tool,
    set_chained_resume,
    set_resume_continuation_tool,
)
from tai42_contract.presets import PresetParkStages, preset_output_failed_outcome
from tai42_contract.states import ApplyResult, StateAttach, StateBinding, StateUpdate
from tai42_contract.template import TemplatedText
from tai42_contract.tools import DeliveryAddress, RunDelivery, run_delivery, tool_call_frame
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure

from tai42_skeleton.app.facets.interactions import InteractionsFacet
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import giveup_delivery, run_completion
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.run_end import answering_run
from tai42_skeleton.tools.stage_frames import run_stage_scope, stage_frame

from .._fakes.preset_ownership import deployment_presets
from .._fakes.settled_attaches import settled
from .._interactions_store import configure_interactions_store
from ..tools._fake_states_facet import FakeStates, fake_app
from ._continuation_support import bind_identity_without_authentication, make_wired, owe_continuation, seed_due
from ._neutral_driver import neutral_driver, park_seams
from .test_deferred_output_stages import MAP_FAILED, _failing, _mapping, _Tools

pytestmark = pytest.mark.usefixtures("park_drivers_isolated")

ADDRESS = DeliveryAddress(tool="deliver_tool", context=None)
BINDING = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".thread_id"))])
_IN_FORCE = DeferredBinding(attaches=settled(BINDING), run_input={"x": 1}, door_id="door-1", run_delivery_id="rd-1")
#: The stages of the question answered: a map the end of another run must not meet.
OF_THE_QUESTION = PresetParkStages(terminal=[_mapping("{question: .}", "asked")])
OF_THE_WAITER = PresetParkStages(terminal=[_mapping("{waiter: .}", "waiter")])

facet = InteractionsFacet(Mock(spec=TaiMCP))


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    bind_identity_without_authentication(monkeypatch)
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


@pytest.fixture
def updates(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, str]]:
    """The output and the idempotency scope of each apply of a deferred state binding."""
    applied: list[tuple[Any, str]] = []

    async def _apply(
        _app: Any, attaches: Any, run_input: Any, output: Any, door: str, *, idempotency_scope: str
    ) -> None:
        assert (attaches, run_input, door) == (settled(BINDING), {"x": 1}, "door-1")
        applied.append((output, idempotency_scope))

    monkeypatch.setattr(run_completion, "apply_binding_updates", _apply)
    return applied


def _continued_by(monkeypatch: pytest.MonkeyPatch, continuation: Any) -> _Tools:
    """Wire ``continuation``, an async function without arguments, as the tool that resumes the question's run."""

    class _Resuming(_Tools):
        async def run_tool(
            self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain: Any = None
        ) -> Any:
            await super().run_tool(key, arguments)
            return await continuation() if key == "resume_tool" else None

    tools = _Resuming({})
    presets = deployment_presets("p", "asked", "waiter", "outer", "held", "called")
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=tools, interactions=park_seams(), presets=presets))
    return tools


async def _answered(
    wired: SimpleNamespace,
    *,
    receives_outcome: bool = False,
    stages: PresetParkStages | None = OF_THE_QUESTION,
    chain_keys: Sequence[str] = (),
    binding: StateBinding = BINDING,
    binding_run: str = "rd-1",
) -> Any:
    """Drive the question ``iid-1`` of the run ``rd-1``, its stages and state binding captured."""
    await seed_due(wired.store, wired.fake, "iid-1")
    return await continuation_module.drive_and_deliver(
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
        park_asked_by=("main",),
        delivery=ADDRESS,
        run_delivery_id="rd-1",
        candidates=None,
        receives_outcome=receives_outcome,
        deferred_binding=DeferredBinding(
            attaches=settled(binding), run_input={"x": 1}, door_id="door-1", run_delivery_id=binding_run
        ),
        output_stages=stages,
        chain_keys=list(chain_keys),
    )


async def _given_up(wired: SimpleNamespace, binding: StateBinding = BINDING, binding_run: str = "rd-1") -> None:
    """Give up on a question of the run ``rd-1``, its stages and state binding captured."""
    now = datetime.now(UTC)
    request = InteractionRequest(
        interaction_id="iid-1",
        group_id="g",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to="reply:iid-1",
        created_at=now,
        timeout_at=now + timedelta(hours=1),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=now + timedelta(hours=1),
        run_delivery_id="rd-1",
        delivery=ADDRESS,
        deferred_output_stages=OF_THE_QUESTION,
        deferred_binding=DeferredBinding(
            attaches=settled(binding), run_input={"x": 1}, door_id="door-1", run_delivery_id=binding_run
        ),
    )
    await giveup_delivery.deliver_park_giveup(wired.store, await owe_continuation(wired, request), at_bound=False)


async def _end_of(
    door: str, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, returned: Any, binding: StateBinding = BINDING
) -> Any:
    """The end the receiver of ``door`` gets where the question's driver hands back ``returned``.

    An awaitable ``returned`` is awaited inside the drive.
    """

    async def _returned() -> Any:
        return await returned if isawaitable(returned) else returned

    async def _handled(_interaction_id: str, _failure: ParkGiveUpFailure) -> Any:
        return await _returned()

    tools = _continued_by(monkeypatch, _returned)
    if door == "live":
        return await _answered(wired, receives_outcome=True, binding=binding)
    if door == "delivered":
        await _answered(wired, binding=binding)
    else:
        await neutral_driver(give_up_with=_handled).park("iid-1")
        await _given_up(wired, binding)
    [fire] = tools.arguments_of("deliver_tool")
    assert fire["status"] == PARK_COMPLETION_SUCCEEDED
    return fire["result"]


_EVERY_DOOR = pytest.mark.parametrize("door", ["live", "delivered", "give-up"])


@_EVERY_DOOR
@pytest.mark.parametrize("run", ["rd-2", None])
async def test_the_end_of_another_run_takes_no_stage_and_no_state_update_of_the_question(
    wired, monkeypatch, updates, door: str, run: str | None
) -> None:
    end = await _end_of(door, wired, monkeypatch, RunEnd(run_delivery_id=run, result={"waiter": 3}))

    assert end == {"waiter": 3}
    assert updates == []


@_EVERY_DOOR
async def test_a_settled_end_of_the_questions_own_run_takes_no_stage_and_no_state_update_of_the_platform(
    wired, monkeypatch, updates, door: str
) -> None:
    end = await _end_of(door, wired, monkeypatch, RunEnd(run_delivery_id="rd-1", result={"question": 3}))

    assert end == {"question": 3}
    assert updates == []


class _WrittenStates(FakeStates):
    """The fake states facet over one record, which an applied write changes at once."""

    def __init__(self) -> None:
        self.record: dict[str, Any] = {}
        super().__init__(record=self.record)

    async def apply(self, state, subject, ops, *, op_id, origin, conn=None) -> ApplyResult:
        self.record.update({op["path"][0]: op["value"] for op in ops})
        return await super().apply(state, subject, ops, op_id=op_id, origin=origin, conn=conn)


@_EVERY_DOOR
async def test_state_updates_that_read_the_record_they_write_run_once_for_a_settled_end(
    wired, monkeypatch, door: str
) -> None:
    states = _WrittenStates()
    monkeypatch.setattr("tai42_skeleton.app.instance._app", fake_app(states))
    closes = 'if $record.closed then error("closed already") else [{op: "set", path: ["closed"], value: .}] end'
    subject = '{target_kind: "agent", target_name: "assistant", kind: "thread", key: "t"}'
    closing = StateAttach(
        state="status",
        subject_expr=TemplatedText(content=subject),
        updates=[StateUpdate(jq=TemplatedText(content=closes))],
    )

    async def _settled() -> Any:
        return RunEnd(run_delivery_id="rd-1", result=await facet.settle_run_end(3))

    end = await _end_of(door, wired, monkeypatch, _settled(), StateBinding(states=[closing]))

    assert end == {"question": 3}
    assert (states.record, len(states.apply_calls)) == ({"closed": {"question": 3}}, 1)


async def test_an_end_settled_again_is_the_same_end_its_updates_written_once(monkeypatch) -> None:
    states = _WrittenStates()
    monkeypatch.setattr("tai42_skeleton.app.instance._app", fake_app(states))
    closes = 'if $record.closed then error("closed already") else [{op: "set", path: ["closed"], value: .}] end'
    subject = '{target_kind: "agent", target_name: "assistant", kind: "thread", key: "t"}'
    closing = StateAttach(
        state="status",
        subject_expr=TemplatedText(content=subject),
        updates=[StateUpdate(jq=TemplatedText(content=closes))],
    )
    in_force = DeferredBinding(
        attaches=settled(StateBinding(states=[closing])), run_input={}, door_id="door-1", run_delivery_id="rd-1"
    )

    async def _settled() -> Any:
        with answering_run(), deferred_binding_scope(in_force):
            return await facet.settle_run_end("done")

    assert [await _settled(), await _settled()] == ["done", "done"]
    assert (states.record, len(states.apply_calls)) == ({"closed": "done"}, 1)


@_EVERY_DOOR
async def test_an_end_handed_back_bare_takes_the_stages_and_the_state_updates_of_the_question(
    wired, monkeypatch, updates, door: str
) -> None:
    end = await _end_of(door, wired, monkeypatch, 3)

    assert end == {"question": 3}
    assert [output for output, _scope in updates] == [{"question": 3}]


@_EVERY_DOOR
async def test_the_state_updates_of_a_bare_end_are_keyed_on_the_run_their_binding_names(
    wired, monkeypatch, updates, door: str
) -> None:
    async def _bare() -> Any:
        return 3

    async def _handled(_interaction_id: str, _failure: ParkGiveUpFailure) -> Any:
        return 3

    _continued_by(monkeypatch, _bare)
    if door == "give-up":
        await neutral_driver(give_up_with=_handled).park("iid-1")
        await _given_up(wired, binding_run="rd-asker")
    else:
        await _answered(wired, receives_outcome=door == "live", binding_run="rd-asker")

    assert updates == [({"question": 3}, "rd-asker")]


@pytest.mark.parametrize("door", ["delivered", "give-up"])
@pytest.mark.parametrize(
    ("returned", "run"),
    [
        (RunEnd(run_delivery_id="rd-2", result=3), "rd-2"),
        (RunEnd(run_delivery_id="rd-1", result=3), "rd-1"),
        (3, "rd-1"),
    ],
    ids=["another-run", "own-run", "bare"],
)
async def test_an_end_is_delivered_under_the_id_of_the_run_it_is_of(
    wired, monkeypatch, updates, door: str, returned: Any, run: str
) -> None:
    async def _returned() -> Any:
        return returned

    async def _handled(_interaction_id: str, _failure: ParkGiveUpFailure) -> Any:
        return returned

    tools = _continued_by(monkeypatch, _returned)
    if door == "delivered":
        await _answered(wired)
    else:
        await neutral_driver(give_up_with=_handled).park("iid-1")
        await _given_up(wired)

    [fire] = tools.arguments_of("deliver_tool")
    assert fire["completion_id"] == run_completion.run_completion_id(run)


_FAILED = {"reason": "down"}


def _raising(end: Any) -> Any:
    """A continuation that raises ``end``'s failure, as a resume face does."""

    async def _raised() -> Any:
        raise RunTerminalFailed(end.outcome, reply=end.reply, run_delivery_id=end.run_delivery_id)

    return _raised


@pytest.mark.parametrize(("named", "run"), [("rd-2", "rd-2"), (None, "rd-1")], ids=["another-run", "own-run"])
@pytest.mark.parametrize("door", ["raised", "refused-answer", "give-up"])
async def test_a_failed_end_is_delivered_under_the_id_of_the_run_it_is_of(
    wired, monkeypatch, updates, door: str, named: str | None, run: str
) -> None:
    end = RunFailed(outcome=_FAILED, reply="Sorry.", run_delivery_id=named)

    async def _handled(_interaction_id: str, _failure: ParkGiveUpFailure) -> Any:
        return end

    tools = _continued_by(monkeypatch, _raising(end))
    await neutral_driver(give_up_with=_handled).park("iid-1")
    if door == "give-up":
        await _given_up(wired)
    else:
        refuses = PresetParkStages(answer=[_failing()]) if door == "refused-answer" else OF_THE_QUESTION
        await _answered(wired, stages=refuses)

    [fire] = tools.arguments_of("deliver_tool")
    assert (fire["status"], fire["result"]) == (PARK_COMPLETION_FAILED, _FAILED)
    assert fire["completion_id"] == run_completion.run_completion_id(run)
    assert updates == []


# --- the record: captured, bound, settled -------------------------------------------------------------


async def _asked() -> InteractionRequest:
    """Ask a question as the run in force, and read it back as it is stored."""
    tool = set_resume_continuation_tool("resume_tool")
    try:
        parked = await ask("proceed?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1))
    finally:
        reset_resume_continuation_tool(tool)
    assert isinstance(parked, SuspendedInteraction)
    return await _STORED[0](parked.interaction_id)


_STORED: list[Any] = []


@pytest.fixture
def stored(wired: SimpleNamespace) -> Any:
    """Let :func:`_asked` read what it stored."""

    async def _read(interaction_id: str) -> InteractionRequest:
        state = await wired.store.get_state(wired.fake, interaction_id)
        assert state is not None
        return state.request

    _STORED.append(_read)
    yield
    _STORED.clear()


async def test_a_run_captures_its_id_and_the_stages_it_was_started_through() -> None:
    stage = _mapping(".a")
    with tool_call_frame(), run_delivery(RunDelivery("rd-w", ADDRESS)), run_stage_scope(), stage_frame(stage):
        tool = set_resume_continuation_tool("resume_tool")
        try:
            record = facet.capture_run_end_record()
        finally:
            reset_resume_continuation_tool(tool)

    assert record == RunEndRecord(run_delivery_id="rd-w", nested=False, stages=PresetParkStages(terminal=[stage]))


_OUTER, _HELD, _CROSSED = (f"tai42:chained-park:{name}" for name in ("outer", "held", "crossed"))


@contextmanager
def _called_under(key: str) -> Iterator[None]:
    """Bind the routing of a chained call around it."""
    routing = set_chained_resume(ChainedResume(delivery_tool="deliver_chained", chain_key=key, asked_by=()))
    try:
        yield
    finally:
        reset_chained_resume(routing)


@contextmanager
def _driven_by(tool: str) -> Iterator[None]:
    """Run as the driver whose resume tool is ``tool``."""
    driver = set_resume_continuation_tool(tool)
    try:
        yield
    finally:
        reset_resume_continuation_tool(driver)


@pytest.mark.parametrize("taken_over", [False, True], ids=["resumed-by-the-platform", "by-a-waiting-resumer"])
async def test_a_record_and_a_question_of_one_run_keep_the_stages_of_the_same_chained_calls(
    wired, stored, monkeypatch, taken_over: bool
) -> None:
    """A run held two calls deep is resumed and calls another, which parks."""
    kept = {_OUTER: [_mapping("{outer: .}", "outer")], _HELD: [_mapping("{held: .}", "held")]}
    called = _mapping("{called: .}", "called")
    records: list[RunEndRecord] = []
    asked: list[InteractionRequest] = []

    async def _continuation() -> Any:
        identity = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
        rebound = "tai42:chained-park:resumers" if taken_over else _HELD
        try:
            with _called_under(rebound), _driven_by("resume_tool"), _called_under(_CROSSED), stage_frame(called):
                with _driven_by("called_resume"):
                    records.append(facet.capture_run_end_record())
                asked.append(await _asked())
        finally:
            reset_execution_identity(identity)
        return SuspendedInteraction(interaction_id="i-2")

    _continued_by(monkeypatch, _continuation)
    with tool_call_frame(), run_delivery(RunDelivery("rd-1", ADDRESS)):
        await _answered(
            wired, receives_outcome=taken_over, chain_keys=[_OUTER, _HELD], stages=PresetParkStages(chained=kept)
        )

    assert records[0].stages == PresetParkStages(chained={**kept, _CROSSED: [called]})
    assert asked[0].deferred_output_stages == records[0].stages


async def test_a_run_a_waiting_resumer_answers_keeps_its_own_record_at_its_next_question(wired, monkeypatch) -> None:
    """The resumer's continuation stays in force, and the resumed run opens its face under it."""
    own = RunEndRecord(run_delivery_id="rd-1", nested=False, stages=OF_THE_QUESTION)
    captured: list[RunEndRecord] = []

    async def _continuation() -> Any:
        with facet.run_end_record_bound(own):
            face = open_nested_run_face()
            try:
                captured.append(facet.capture_run_end_record())
            finally:
                reset_resume_continuation_tool(face)
        return SuspendedInteraction(interaction_id="i-2")

    _continued_by(monkeypatch, _continuation)
    with tool_call_frame(), run_delivery(RunDelivery("rd-1", ADDRESS)), _driven_by("resume_tool"):
        await _answered(wired, receives_outcome=True)

    assert captured == [own]


async def test_a_run_driven_for_another_runs_question_keeps_every_chained_call_of_its_own_record(
    wired, monkeypatch
) -> None:
    own = RunEndRecord(
        run_delivery_id="rd-2", nested=False, stages=PresetParkStages(chained={_HELD: [_mapping("{held: .}")]})
    )
    captured: list[RunEndRecord] = []

    async def _continuation() -> Any:
        with facet.run_end_record_bound(own):
            captured.append(facet.capture_run_end_record())
        return ResumeBuffered(remaining_ids=["i-9"])

    _continued_by(monkeypatch, _continuation)
    await _answered(wired)

    assert captured == [own]


async def test_a_run_started_through_no_preset_captures_no_stage() -> None:
    with tool_call_frame(), run_delivery(RunDelivery("rd-w", None)):
        assert facet.capture_run_end_record() == RunEndRecord(
            run_delivery_id="rd-w", nested=False, stages=PresetParkStages()
        )


@pytest.mark.parametrize(
    ("run", "bound"), [("rd-2", False), (None, False), ("rd-1", True)], ids=["another-run", "no-run", "own-run"]
)
async def test_a_question_asked_under_a_bound_record_keeps_that_runs_stages_and_only_its_own_state_binding(
    wired, stored, monkeypatch, run: str | None, bound: bool
) -> None:
    asked: list[InteractionRequest] = []

    async def _continuation() -> Any:
        identity = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
        try:
            with facet.run_end_record_bound(RunEndRecord(run_delivery_id=run, nested=False, stages=OF_THE_WAITER)):
                asked.append(await _asked())
            asked.append(await _asked())
        finally:
            reset_execution_identity(identity)
        return SuspendedInteraction(interaction_id=asked[0].interaction_id)

    _continued_by(monkeypatch, _continuation)
    await _answered(wired)

    [under_the_record, after] = asked
    assert under_the_record.deferred_output_stages == OF_THE_WAITER
    assert under_the_record.deferred_binding == (_IN_FORCE if bound else None)
    assert (after.deferred_output_stages, after.deferred_binding) == (OF_THE_QUESTION, _IN_FORCE)


async def _settled_under(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, record: RunEndRecord | None, result: Any
) -> Any:
    """What ``result`` settles to inside a drive of the question, under ``record`` where one is given."""
    settled: list[Any] = []

    async def _continuation() -> Any:
        if record is None:
            settled.append(await facet.settle_run_end(result))
        else:
            with facet.run_end_record_bound(record):
                settled.append(await facet.settle_run_end(result))
        return ResumeBuffered(remaining_ids=["i-9"])

    _continued_by(monkeypatch, _continuation)
    await _answered(wired)
    return settled[0]


async def test_the_end_of_a_bound_run_settles_by_that_runs_stages_alone(wired, monkeypatch, updates) -> None:
    record = RunEndRecord(run_delivery_id="rd-2", nested=False, stages=OF_THE_WAITER)

    assert await _settled_under(wired, monkeypatch, record, 3) == {"waiter": 3}
    assert updates == []


@pytest.mark.parametrize(
    "record",
    [RunEndRecord(run_delivery_id="rd-1", nested=False, stages=OF_THE_QUESTION), None],
    ids=["bound", "unbound"],
)
async def test_the_end_of_the_questions_run_settles_by_its_stages_then_its_state_updates_under_one_key(
    wired, monkeypatch, updates, record: RunEndRecord | None
) -> None:
    for _delivery in range(2):
        assert await _settled_under(wired, monkeypatch, record, 3) == {"question": 3}

    assert updates == [({"question": 3}, "rd-1")] * 2


async def test_an_end_a_stage_refuses_settles_to_the_presets_failure_with_no_state_update(
    wired, monkeypatch, updates
) -> None:
    record = RunEndRecord(run_delivery_id="rd-1", nested=False, stages=PresetParkStages(terminal=[_failing()]))

    refused = await _settled_under(wired, monkeypatch, record, 3)

    assert refused == RunFailed(outcome=preset_output_failed_outcome("p", MAP_FAILED))
    assert updates == []


@pytest.mark.parametrize(
    "result", [RunFailed(outcome={"x": 1}), SuspendedInteraction(interaction_id="i-2")], ids=["failed", "parked"]
)
async def test_a_failed_end_and_a_pause_settle_to_themselves(wired, monkeypatch, updates, result: Any) -> None:
    record = RunEndRecord(run_delivery_id="rd-1", nested=False, stages=OF_THE_QUESTION)

    assert await _settled_under(wired, monkeypatch, record, result) is result
    assert updates == []


async def test_a_run_driven_for_no_question_settles_by_its_record_with_no_update_of_the_door(
    updates,
) -> None:
    record = RunEndRecord(run_delivery_id=None, nested=False, stages=OF_THE_WAITER)
    app = SimpleNamespace(presets=deployment_presets("waiter"))
    with tai42_app.bound(app), deferred_binding_scope(_IN_FORCE), facet.run_end_record_bound(record):
        assert await facet.settle_run_end(3) == {"waiter": 3}

    assert updates == []


async def test_a_run_captured_again_keeps_its_own_id_and_its_next_question_is_stored_under_the_receivers(
    wired, stored, monkeypatch
) -> None:
    """A live receiver takes the question's run over; that run and one that waited on it stay the runs they are."""
    captured: list[RunEndRecord] = []
    asked: list[InteractionRequest] = []

    async def _continuation() -> Any:
        identity = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
        try:
            for run in ("rd-1", "rd-2"):
                with facet.run_end_record_bound(RunEndRecord(run_delivery_id=run, nested=False, stages=OF_THE_WAITER)):
                    captured.append(facet.capture_run_end_record())
                    asked.append(await _asked())
        finally:
            reset_execution_identity(identity)
        return SuspendedInteraction(interaction_id=asked[0].interaction_id)

    _continued_by(monkeypatch, _continuation)
    with tool_call_frame(), run_delivery(RunDelivery("rd-receiver", ADDRESS)):
        await _answered(wired, receives_outcome=True)

    assert captured == [
        RunEndRecord(run_delivery_id="rd-1", nested=False, stages=OF_THE_WAITER),
        RunEndRecord(run_delivery_id="rd-2", nested=False, stages=OF_THE_WAITER),
    ]
    assert [(request.run_delivery_id, request.deferred_binding) for request in asked] == [
        ("rd-receiver", _IN_FORCE),
        ("rd-receiver", None),
    ]


async def test_an_end_settled_outside_a_drive_stands_as_it_is(updates) -> None:
    with deferred_binding_scope(_IN_FORCE):
        assert await facet.settle_run_end(3) == 3

    assert updates == []


def _captured_by_a_nested_run() -> RunEndRecord:
    """The record of a run that the run ``rd-1`` started under its own continuation."""
    with tool_call_frame(), run_delivery(RunDelivery("rd-1", ADDRESS)), run_stage_scope():
        driver = set_resume_continuation_tool("resume_tool")
        nested = open_nested_run_face()
        try:
            return facet.capture_run_end_record()
        finally:
            reset_resume_continuation_tool(nested)
            reset_resume_continuation_tool(driver)


@pytest.mark.parametrize("nested_ends_first", [True, False])
@pytest.mark.parametrize("nested_fails", [True, False])
async def test_a_nested_run_its_starter_left_and_the_starter_are_delivered_as_two_runs(
    wired, monkeypatch, updates, nested_ends_first: bool, nested_fails: bool
) -> None:
    """The questions of both are stored under the starter's id; each end is handed back twice."""
    own = _captured_by_a_nested_run().run_delivery_id
    assert own is not None
    assert own != "rd-1"
    nested = RunFailed(outcome={"x": 1}, run_delivery_id=own) if nested_fails else RunEnd(run_delivery_id=own, result=3)
    ends: list[Any] = [nested, nested, 4, 4] if nested_ends_first else [4, 4, nested, nested]

    async def _next() -> Any:
        return ends.pop(0)

    tools = _continued_by(monkeypatch, _next)
    for _drive in range(4):
        await _answered(wired)

    told = {(fire["completion_id"], fire["status"]) for fire in tools.arguments_of("deliver_tool")}
    assert told == {
        (run_completion.run_completion_id(own), PARK_COMPLETION_FAILED if nested_fails else PARK_COMPLETION_SUCCEEDED),
        (run_completion.run_completion_id("rd-1"), PARK_COMPLETION_SUCCEEDED),
    }
