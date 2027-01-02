"""The worker's seam: every dequeued job's tool run binds once, as its door, through ``backend_fire``.

A schedule's job is fired through the schedule door under its ``runs_as`` pair, a fire that fails recorded
as the schedule's row error and cleared by one that worked; a task's job and the
callback after it are the ``continuation`` door's runs, under the identity and the state context their
submitter had bound. The facade's bind is modelled by :class:`FakeJobInteractions`: ``deployment``
with access control off, the carried key with it on, refused with the one text where it cannot bind.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import CrontabCadence, ScheduleRecord, ScheduleRowError
from tai42_contract.backend.scheduling import SCHEDULE_KIND
from tai42_contract.errors import ErrorKind, FailedCallResultError
from tai42_contract.interactions import (
    CallerAskLanding,
    ChainedResume,
    DeferredBinding,
    RunFollowUp,
    chained_door,
    chained_lineage,
    current_caller_ask_landing,
    current_follow_up,
    current_run_door,
    declare_caller_ask_landing,
    deferred_binding_scope,
    get_chained_resume,
    reset_chained_resume,
    reset_resumed_lineage,
    set_chained_resume,
    set_resumed_lineage,
)
from tai42_contract.ownership import RecordDisabledError, RecordFrame, RecordOutOfReachError, RemovedRecords
from tai42_contract.retry import RetryLevel
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, SessionInput, SessionOrigin, SessionOriginRecord
from tai42_contract.states import StateBinding, StateContext, SubjectCandidates
from tai42_contract.template import TemplatedText
from tai42_contract.tools import DeliveryAddress, RunDelivery, get_run_delivery_id, run_delivery

from tai42_kit.backend import CallbackSchema, callback_execution, fired_kwargs, prepare_backend_kwargs
from tai42_kit.backend.job_run import run_dispatched_tool
from tai42_kit.backend.schedule_tools import schedule_registration
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.testing import StoredTemplates, schedule_store_on
from tai42_kit.backend.waiting_run import waiting_run
from tai42_kit.backend.worker_fire import pop_job_signals
from tai42_kit.time_testing import park_until, wait_reached
from tai42_kit.utils.schedule_subject import (
    FOLLOW_UP_ARG,
    FORWARDED_RECORD_FRAMES_ARG,
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_DOOR_ARG,
    SCHEDULE_INPUT_ARG,
    SCHEDULE_RETRY_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_STATE_BINDING_ARG,
    SCHEDULE_SUBJECT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
    WAITING_RUN_ARG,
)
from tai42_kit.utils.state_context import current_state_context, state_context

from .job_fakes import FakeIdentityBindError, FakeJobInteractions, FakeMissingJobIdentityError, bound_identity
from .surface_fakes import OWNERSHIP, TOOL_ARG, FakeStore, SurfaceOwnership, surface_settings

_SETTINGS = BackendDispatchSettings(task_timeout=90)
_TOOL_NAME_ARG = _SETTINGS.tool_name_arg
_SUBJECT = {"target_kind": "tool", "target_name": "assistant", "kind": "person", "key": "p-1"}
_CONTEXT = StateContext(
    door="api",
    candidates=SubjectCandidates(target_kind="tool", target_name="assistant", by_kind={"person": "p-1", "team": "t-1"}),
    thread="th-1",
    actor="alice",
)
_PAIR = {SCHEDULE_RUNS_AS_ARG: "svc", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"}
_SCHEDULE = "nightly"
#: The id of the job a test runs, as its backend dequeued it.
_JOB_ID = "job-1"
# A schedule's job at a tool, as its store writes it.
_TOOL_SCHEDULE = {
    SCHEDULE_DOOR_ARG: _SCHEDULE,
    SCHEDULE_TARGET_KIND_ARG: "tool",
    SCHEDULE_RETRY_ARG: "never_reached",
}


class _FakeTools:
    def __init__(self) -> None:
        self.calls: list[SimpleNamespace] = []

    async def run_tool(
        self,
        key: str,
        arguments: Any,
        *,
        offload_sync: bool = False,
        extras: Any = None,
        raise_failed_result: bool = False,
        retry: Any = None,
    ) -> Any:
        self.calls.append(
            SimpleNamespace(
                key=key,
                arguments=dict(arguments),
                extras=extras,
                retry=retry,
                context=current_state_context(),
                identity=bound_identity(),
                frames=tai42_app.interactions.current_record_frames(),
                follow_up=current_follow_up(),
                door=current_run_door(),
                landing=current_caller_ask_landing(),
                routing=get_chained_resume(),
                lineage=chained_lineage(),
                waiter=chained_door(),
                end_record=tai42_app.interactions.capture_run_end_record(),
            )
        )
        return {"ran": key}


class _FakeApp:
    def __init__(self, *, gate_on: bool) -> None:
        self.storage = SimpleNamespace(resource_manager=StoredTemplates())
        self.tools = _FakeTools()
        self.interactions = FakeJobInteractions(gate_on=gate_on)
        self.ownership = SurfaceOwnership()
        self.lifecycle = SimpleNamespace(admitted_job=nullcontext)


@pytest.fixture(autouse=True)
def schedules() -> Iterator[FakeStore]:
    """The backend's schedule store, holding the schedule the jobs below fire."""
    store = FakeStore()
    store.seed(_SCHEDULE)
    with schedule_store_on(store, surface_settings):
        yield store


@pytest.fixture
def gate_off() -> Iterator[_FakeApp]:
    fake = _FakeApp(gate_on=False)
    with tai42_app.bound(fake):
        yield fake


@pytest.fixture
def gate_on() -> Iterator[_FakeApp]:
    fake = _FakeApp(gate_on=True)
    with tai42_app.bound(fake):
        yield fake


@pytest.fixture(params=[False, True], ids=["gate-off", "gate-on"])
def either_gate(request: pytest.FixtureRequest) -> Iterator[_FakeApp]:
    fake = _FakeApp(gate_on=request.param)
    with tai42_app.bound(fake):
        yield fake


async def _run_job(**kwargs: Any) -> Any:
    """Run a dequeued job's body over ``kwargs``, the tool ``greet``."""
    job = {_TOOL_NAME_ARG: "greet", **kwargs}
    return await run_dispatched_tool(job, job_id=_JOB_ID, settings=_SETTINGS)


def _forwarded(context: StateContext | None = _CONTEXT, pair: dict[str, str] | None = None) -> dict[str, Any]:
    """The kwargs a task's job carries from its submitter."""
    carried: dict[str, Any] = dict(pair or {})
    if context is not None:
        carried[FORWARDED_STATE_CONTEXT_ARG] = context.model_dump(mode="json")
    return carried


async def _run_callback(carried: dict[str, Any]) -> Any:
    callback = CallbackSchema(tool="follow", carried_kwargs={**carried})
    return await callback_execution({"r": 1}, callback, settings=_SETTINGS)


# -- a job carries the run that waits for it ------------------------------------------------------------

_DELIVERY = DeliveryAddress(tool="deliver", context={"to": "p-1"})
_ROUTING = ChainedResume("resume", "chain-1", ("assistant",))
_DEFERRED = DeferredBinding(attaches=[], run_input={"m": "hi"}, door_id="assistant", run_delivery_id="run-1")


def _waiting(routing: ChainedResume | None = None, *, deferred: DeferredBinding | None = _DEFERRED) -> dict[str, Any]:
    """The kwarg the job of a waited call carries of the run ``run-1``, which dispatched it under ``routing``."""
    with (
        run_delivery(RunDelivery("run-1", _DELIVERY)),
        declare_caller_ask_landing(CallerAskLanding(can_land=False, label="line")),
        deferred_binding_scope(deferred),
    ):
        lineage = set_resumed_lineage(("outer-1",))
        token = set_chained_resume(routing) if routing is not None else None
        try:
            with tai42_app.bound(_FakeApp(gate_on=False)):
                waiting = waiting_run()
        finally:
            if token is not None:
                reset_chained_resume(token)
            reset_resumed_lineage(lineage)
    assert waiting is not None
    return {WAITING_RUN_ARG: waiting.model_dump(mode="json")}


async def test_a_waited_job_runs_under_the_door_of_the_run_that_waits(either_gate: _FakeApp) -> None:
    await _run_job(**_forwarded(pair=_PAIR), **_waiting(), m="hi")

    run = either_gate.tools.calls[0]
    assert run.arguments == {"m": "hi"}
    assert (run.door.run_delivery_id, run.door.delivery, run.door.deferred_binding) == ("run-1", _DELIVERY, _DEFERRED)
    assert run.landing == CallerAskLanding(can_land=False, label="line")
    assert (run.routing, run.end_record.run_delivery_id) == (None, "run-1")
    assert get_run_delivery_id() is None


async def test_a_waited_job_dispatched_under_a_routing_ends_as_the_call_it_names(either_gate: _FakeApp) -> None:
    follow_up = RunFollowUp(tool="next", context={})
    carried = {**_CARRIED_FRAMES, FOLLOW_UP_ARG: follow_up.model_dump(mode="json")}
    await _run_job(**_forwarded(pair=_PAIR), **_waiting(_ROUTING), **carried, m="hi")

    run = either_gate.tools.calls[0]
    assert (run.routing, run.lineage) == (_ROUTING, ("outer-1",))
    assert (run.waiter.run_delivery_id, run.waiter.record_frames, run.waiter.follow_up) == ("run-1", (), None)
    assert (run.end_record.run_delivery_id, run.end_record.nested) == ("chain-1", True)
    assert run.follow_up == follow_up.model_copy(update={"run_delivery_id": "chain-1"})
    assert run.frames == _FRAMES
    assert get_chained_resume() is None


async def test_a_task_s_job_nobody_waits_for_runs_as_its_own(either_gate: _FakeApp) -> None:
    await _run_job(**_forwarded(pair=_PAIR), m="hi")
    assert (either_gate.tools.calls[0].door, either_gate.tools.calls[0].routing) == (None, None)


# -- the record frames a job carries are in force for its run -----------------------------------------

_FRAMES = (RecordFrame(kind="preset", name="outer"), RecordFrame(kind="preset", name="inner"))
_CARRIED_FRAMES = {FORWARDED_RECORD_FRAMES_ARG: [frame.model_dump(mode="json") for frame in _FRAMES]}


@pytest.mark.parametrize("context", [None, _CONTEXT], ids=["no-context", "context"])
async def test_a_task_s_job_runs_under_the_record_frames_it_carries(
    either_gate: _FakeApp, context: StateContext | None
) -> None:
    await _run_job(**_forwarded(context, _PAIR), **_CARRIED_FRAMES, m="hi")
    run = either_gate.tools.calls[0]
    assert (run.frames, run.arguments) == (_FRAMES, {"m": "hi"})
    assert either_gate.interactions.current_record_frames() == ()


async def test_a_callback_s_job_runs_under_the_record_frames_its_task_carried(either_gate: _FakeApp) -> None:
    await _run_callback({**_PAIR, **_CARRIED_FRAMES})
    assert either_gate.tools.calls[0].frames == _FRAMES


async def test_a_task_s_job_carrying_no_frames_runs_under_none(either_gate: _FakeApp) -> None:
    either_gate.interactions.record_frames = _FRAMES
    await _run_job(**_forwarded(pair=_PAIR), m="hi")
    assert either_gate.tools.calls[0].frames == ()


#: What a run of a tool answers for a failed call.
_FAILED_CALL = {"content": [{"type": "text", "text": "the relay is down"}], "isError": True}


@pytest.mark.parametrize("waited", [False, True], ids=["nobody-waits", "a-run-waits"])
async def test_a_job_whose_tool_answers_a_failed_call_s_result_hands_it_on_and_runs_no_callback(
    either_gate: _FakeApp, monkeypatch: pytest.MonkeyPatch, waited: bool
) -> None:
    ran: list[str] = []

    async def answers_an_error(key: str, _arguments: Any, **_: Any) -> Any:
        ran.append(key)
        return _FAILED_CALL

    monkeypatch.setattr(either_gate.tools, "run_tool", answers_an_error)
    end = await _run_job(**_forwarded(pair=_PAIR), **(_waiting() if waited else {}), m="hi")
    assert end == _FAILED_CALL

    callback = CallbackSchema(tool="follow", carried_kwargs={**_forwarded(pair=_PAIR)})
    assert await callback_execution(end, callback, settings=_SETTINGS) is None
    assert ran == ["greet"]


async def test_a_task_s_run_knows_what_follows_it(either_gate: _FakeApp) -> None:
    follow_up = RunFollowUp(tool="next", context={"a": 1})
    await _run_job(**_forwarded(pair=_PAIR), **{FOLLOW_UP_ARG: follow_up.model_dump(mode="json")}, m="hi")
    run = either_gate.tools.calls[0]
    assert run.arguments == {"m": "hi"}
    assert run.follow_up is not None
    assert (run.follow_up.tool, run.follow_up.context) == ("next", {"a": 1})
    assert current_follow_up() is None


@pytest.mark.parametrize(
    "carried",
    [_CARRIED_FRAMES, {FOLLOW_UP_ARG: {"tool": "next", "context": {}}}, _forwarded(), _waiting()],
    ids=["frames", "follow-up", "context", "waiting run"],
)
def test_a_schedule_s_job_carrying_a_task_s_signal_is_refused(carried: dict[str, Any]) -> None:
    with pytest.raises(TypeError, match="only a task's job carries one"):
        pop_job_signals({**_TOOL_SCHEDULE, **carried})


# -- with access control off every job runs as ``deployment`` --------------------------------------


async def test_gate_off_a_schedule_job_carrying_no_identity_binds_deployment(gate_off: _FakeApp) -> None:
    await _run_job(**{**_TOOL_SCHEDULE, SCHEDULE_SUBJECT_ARG: _SUBJECT, "m": "hi"})
    assert gate_off.interactions.binds == [("schedule", None, None)]
    run = gate_off.tools.calls[0]
    assert (run.identity, run.context.door, run.arguments) == ("deployment", "schedule", {"m": "hi"})


async def test_gate_off_a_task_job_carrying_no_identity_binds_deployment(gate_off: _FakeApp) -> None:
    await _run_job(**_forwarded(), m="hi")
    assert gate_off.interactions.binds == [("continuation", None, None)]
    assert gate_off.tools.calls[0].identity == "deployment"


async def test_gate_off_a_callback_job_carrying_no_identity_binds_deployment(gate_off: _FakeApp) -> None:
    await _run_callback(_forwarded())
    assert gate_off.interactions.binds == [("continuation", None, None)]
    assert gate_off.tools.calls[0].identity == "deployment"


# -- with access control on the job's carried pair binds, or the job is refused ---------------------


async def test_gate_on_a_schedule_job_with_no_pair_is_refused_and_its_fire_not_run(
    gate_on: _FakeApp, schedules: FakeStore
) -> None:
    with pytest.raises(FakeIdentityBindError, match=r"^the schedule door's identity cannot be bound: ") as refused:
        await _run_job(**{**_TOOL_SCHEDULE, SCHEDULE_SUBJECT_ARG: _SUBJECT, "m": "hi"})
    assert gate_on.tools.calls == []
    assert gate_on.interactions.visit_calls == []
    assert gate_on.interactions.parked_contexts == []
    # The refusal is the schedule's row error: the backend's last scheduling failure, timestamped.
    error = schedules.schedules[_SCHEDULE].error
    assert error is not None
    assert error.message == str(refused.value)
    assert error.at_iso is not None


async def test_a_schedule_fire_that_works_clears_the_row_error_a_refused_one_left(
    gate_on: _FakeApp, schedules: FakeStore
) -> None:
    with pytest.raises(FakeIdentityBindError):
        await _run_job(**{**_TOOL_SCHEDULE, "m": "hi"})
    assert schedules.schedules[_SCHEDULE].error is not None

    await _run_job(**{**_TOOL_SCHEDULE, **_PAIR, "m": "hi"})

    assert schedules.schedules[_SCHEDULE].error is None
    assert gate_on.tools.calls[0].identity == "svc"


async def test_a_fire_that_works_of_a_schedule_with_no_row_error_writes_no_row_error(
    gate_on: _FakeApp, schedules: FakeStore
) -> None:
    await _run_job(**{**_TOOL_SCHEDULE, **_PAIR, "m": "hi"})

    assert schedules.fire_error_writes == []
    assert gate_on.ownership.holds == []
    assert schedules.schedules[_SCHEDULE].error is None
    assert gate_on.tools.calls[0].identity == "svc"


@pytest.mark.parametrize("target_kind", ["tool", "session", "agent"])
async def test_a_fire_that_fails_replaces_the_row_error_with_its_own_and_never_clears_it(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch, target_kind: str
) -> None:
    earlier = ScheduleRowError(message="earlier")
    schedules.schedules[_SCHEDULE] = schedules.schedules[_SCHEDULE].model_copy(update={"error": earlier})
    seen: list[ScheduleRowError | None] = []

    async def fail(*_args: Any, **_kwargs: Any) -> None:
        seen.append(schedules.schedules[_SCHEDULE].error)
        raise RuntimeError("the target is down")

    monkeypatch.setattr(gate_on.tools, "run_tool", fail)
    monkeypatch.setattr(gate_on.interactions, "hand_over_record_input", fail)
    job = {**_TOOL_SCHEDULE, **_PAIR} if target_kind == "tool" else _input_schedule(target_kind)

    with pytest.raises(RuntimeError, match="the target is down"):
        await _run_job(**job)

    assert seen == [earlier]
    assert schedules.fire_error_writes == [_SCHEDULE]
    error = schedules.schedules[_SCHEDULE].error
    assert error is not None
    assert error.message == "the target is down"
    assert gate_on.ownership.holds == [(SCHEDULE_KIND.key, _SCHEDULE)]


async def test_a_fire_whose_tool_answers_a_failed_call_s_result_fails_with_the_result_s_text(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def answers_an_error(key: str, _arguments: Any, *, raise_failed_result: bool = False, **_: Any) -> Any:
        if raise_failed_result:
            raise FailedCallResultError(key, "the relay is down", ErrorKind.UNAVAILABLE)
        return _FAILED_CALL

    monkeypatch.setattr(gate_on.tools, "run_tool", answers_an_error)
    with pytest.raises(FailedCallResultError, match=r"^the relay is down$"):
        await _run_job(**_TOOL_SCHEDULE, **_PAIR)

    error = schedules.schedules[_SCHEDULE].error
    assert error is not None
    assert error.message == "the relay is down"


@pytest.mark.parametrize("fails", [False, True], ids=["works", "fails"])
async def test_a_fire_leaves_what_was_written_on_its_row_while_it_ran(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    schedules.schedules[_SCHEDULE] = schedules.schedules[_SCHEDULE].model_copy(
        update={"error": ScheduleRowError(message="earlier")}
    )
    gone = ScheduleRowError(message="tool greet does not exist (deleted)")

    async def target_removed_meanwhile(*_args: Any, **_kwargs: Any) -> str:
        await schedules.set_paused(_SCHEDULE, True)
        await schedules.set_fire_error(_SCHEDULE, gone)
        if fails:
            raise RuntimeError("the target is down")
        return "done"

    monkeypatch.setattr(gate_on.tools, "run_tool", target_removed_meanwhile)
    with pytest.raises(RuntimeError, match="the target is down") if fails else nullcontext():
        await _run_job(**{**_TOOL_SCHEDULE, **_PAIR})

    row = schedules.schedules[_SCHEDULE]
    assert (row.paused, row.error) == (True, gone)
    assert gate_on.ownership.holds == [(SCHEDULE_KIND.key, _SCHEDULE)]


@pytest.mark.parametrize("fails", [False, True], ids=["works", "fails"])
async def test_a_fire_s_outcome_lands_where_an_older_error_is_uncovered_while_it_ran(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    older = ScheduleRowError(message="older", at_iso="2026-01-01T00:00:00+00:00")
    newer = ScheduleRowError(message="newer", at_iso="2026-01-02T00:00:00+00:00")
    schedules.schedules[_SCHEDULE] = schedules.schedules[_SCHEDULE].model_copy(update={"error": newer})

    async def newer_cleared_meanwhile(*_args: Any, **_kwargs: Any) -> str:
        schedules.schedules[_SCHEDULE] = schedules.schedules[_SCHEDULE].model_copy(update={"error": older})
        if fails:
            raise RuntimeError("the target is down")
        return "done"

    monkeypatch.setattr(gate_on.tools, "run_tool", newer_cleared_meanwhile)
    with pytest.raises(RuntimeError, match="the target is down") if fails else nullcontext():
        await _run_job(**{**_TOOL_SCHEDULE, **_PAIR})

    error = schedules.schedules[_SCHEDULE].error
    assert (error and error.message) == ("the target is down" if fails else None)
    assert gate_on.ownership.holds == [(SCHEDULE_KIND.key, _SCHEDULE)]


@pytest.mark.parametrize("fails", [False, True], ids=["works", "fails"])
async def test_a_fire_hands_its_store_the_error_it_read_before_the_run(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    before = ScheduleRowError(message="before the run", at_iso="2026-01-01T00:00:00+00:00")
    schedules.schedules[_SCHEDULE] = schedules.schedules[_SCHEDULE].model_copy(update={"error": before})

    async def written_meanwhile(*_args: Any, **_kwargs: Any) -> str:
        await schedules.set_fire_error(_SCHEDULE, ScheduleRowError(message="meanwhile"))
        if fails:
            raise RuntimeError("the target is down")
        return "done"

    monkeypatch.setattr(gate_on.tools, "run_tool", written_meanwhile)
    with pytest.raises(RuntimeError, match="the target is down") if fails else nullcontext():
        await _run_job(**{**_TOOL_SCHEDULE, **_PAIR})

    assert schedules.fire_outcome_reads == [(_SCHEDULE, before)]


async def test_a_fire_that_fails_after_an_overlapping_one_cleared_the_row_records_its_failure(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    schedules.schedules[_SCHEDULE] = schedules.schedules[_SCHEDULE].model_copy(
        update={"error": ScheduleRowError(message="earlier")}
    )
    slow_runs, quick_done = asyncio.Event(), asyncio.Event()

    async def run(_key: str, arguments: dict[str, Any], **_kwargs: Any) -> str:
        if arguments["m"] == "slow":
            slow_runs.set()
            await park_until(quick_done)
            raise RuntimeError("the slow fire failed")
        return "done"

    monkeypatch.setattr(gate_on.tools, "run_tool", run)
    slow = asyncio.create_task(_run_job(**{**_TOOL_SCHEDULE, **_PAIR, "m": "slow"}))
    await wait_reached(slow_runs, "the slow fire's run")
    await _run_job(**{**_TOOL_SCHEDULE, **_PAIR, "m": "quick"})
    assert schedules.schedules[_SCHEDULE].error is None
    quick_done.set()
    with pytest.raises(RuntimeError, match="the slow fire failed"):
        await slow

    error = schedules.schedules[_SCHEDULE].error
    assert error is not None
    assert error.message == "the slow fire failed"


async def test_a_fire_that_fails_with_no_text_of_its_own_records_its_type_s_name(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*_args: Any, **_kwargs: Any) -> None:
        raise TimeoutError

    monkeypatch.setattr(gate_on.tools, "run_tool", fail)
    with pytest.raises(TimeoutError):
        await _run_job(**{**_TOOL_SCHEDULE, **_PAIR})
    error = schedules.schedules[_SCHEDULE].error
    assert error is not None
    assert error.message == "TimeoutError"


async def test_a_schedule_s_tool_cut_at_its_time_budget_records_it_on_its_row(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(gate_on.tools, "run_tool", hang)
    job = {_TOOL_NAME_ARG: "greet", **_TOOL_SCHEDULE, **_PAIR}
    with pytest.raises(TimeoutError, match="the run exceeded its 1s time budget"):
        await run_dispatched_tool(job, job_id=_JOB_ID, settings=BackendDispatchSettings(task_timeout=1))
    error = schedules.schedules[_SCHEDULE].error
    assert error is not None
    assert error.message == "the fire was cut at the job's 1s time budget"


async def test_a_fire_of_a_schedule_no_longer_stored_binds_nothing_records_nothing_and_fails(
    gate_on: _FakeApp, schedules: FakeStore
) -> None:
    with pytest.raises(RecordOutOfReachError, match=r"^schedule gone is not yours or does not exist$"):
        await _run_job(**{SCHEDULE_DOOR_ARG: "gone", SCHEDULE_TARGET_KIND_ARG: "tool", **_PAIR, "m": "hi"})
    assert "gone" not in schedules.schedules
    assert gate_on.interactions.binds == []
    assert gate_on.tools.calls == []


async def test_a_schedule_fire_binds_the_key_of_the_schedule_s_owner_as_it_is_at_the_fire(
    gate_on: _FakeApp, schedules: FakeStore
) -> None:
    schedules.schedules[_SCHEDULE] = schedules.schedules[_SCHEDULE].model_copy(
        update={"ownership": OWNERSHIP.model_copy(update={"owner": "bob"})}
    )
    gate_on.ownership.acting = "bob"
    await _run_job(**{**_TOOL_SCHEDULE, **_PAIR, "m": "hi"})
    assert gate_on.interactions.fire_owners == ["bob"]


async def test_a_disabled_schedule_s_fire_is_refused_on_its_row_and_runs_nothing(
    either_gate: _FakeApp, schedules: FakeStore
) -> None:
    either_gate.ownership.acting = "deployment" if not either_gate.interactions.gate_on else "alice"
    disabled = OWNERSHIP.model_copy(update={"owner": either_gate.ownership.acting, "enabled": False})
    schedules.schedules[_SCHEDULE] = schedules.schedules[_SCHEDULE].model_copy(update={"ownership": disabled})
    with pytest.raises(RecordDisabledError, match=rf"^schedule {_SCHEDULE} is disabled$"):
        await _run_job(**{**_TOOL_SCHEDULE, **_PAIR, "m": "hi"})
    assert either_gate.tools.calls == []
    error = schedules.schedules[_SCHEDULE].error
    assert error is not None
    assert error.message == f"schedule {_SCHEDULE} is disabled"


async def test_gate_on_a_schedule_job_binds_its_pair_and_fires_through_the_door(gate_on: _FakeApp) -> None:
    await _run_job(
        **{
            **_TOOL_SCHEDULE,
            SCHEDULE_SUBJECT_ARG: _SUBJECT,
            SCHEDULE_CONTRACT_ARG: {"start_expr": {"content": "{greeting: .m}"}},
            **_PAIR,
            "m": "hi",
        }
    )
    assert gate_on.interactions.binds == [("schedule", "svc", "fp-1")]
    run = gate_on.tools.calls[0]
    assert (run.identity, run.context.door, run.arguments) == ("svc", "schedule", {"greeting": "hi"})
    assert gate_on.interactions.visit_calls[0].receives_outcome is False


@pytest.mark.parametrize("level", list(RetryLevel))
async def test_a_schedule_s_job_fires_at_its_stored_retry_choice(either_gate: _FakeApp, level: RetryLevel) -> None:
    await _run_job(**{**_TOOL_SCHEDULE, SCHEDULE_RETRY_ARG: level.value, **_PAIR, "m": "hi"})
    (run,) = either_gate.tools.calls
    assert (run.retry, run.arguments) == (level, {"m": "hi"})


async def test_a_schedule_s_job_at_a_tool_without_its_retry_choice_fires_nothing(either_gate: _FakeApp) -> None:
    job = {name: value for name, value in _TOOL_SCHEDULE.items() if name != SCHEDULE_RETRY_ARG}
    with pytest.raises(TypeError, match="carries no retry choice"):
        await _run_job(**{**job, **_PAIR, "m": "hi"})
    assert either_gate.tools.calls == []


async def test_a_task_s_job_runs_its_tool_at_the_default_retry_choice(either_gate: _FakeApp) -> None:
    await _run_job(**_forwarded(pair=_PAIR), m="hi")
    assert [run.retry for run in either_gate.tools.calls] == [RetryLevel.NEVER_REACHED]


async def test_gate_on_a_task_job_runs_as_its_pair_on_its_carried_context(gate_on: _FakeApp) -> None:
    result = await _run_job(**_forwarded(pair=_PAIR), m="hi")
    assert result == {"ran": "greet"}
    assert gate_on.interactions.binds == [("continuation", "svc", "fp-1")]
    run = gate_on.tools.calls[0]
    assert run.identity == "svc"
    assert run.arguments == {"m": "hi"}
    # The carried context whole, under the ``continuation`` door: the run's writes carry it.
    assert run.context == _CONTEXT.model_copy(update={"door": "continuation"})
    visit = gate_on.interactions.visit_calls[0]
    assert (visit.target_name, visit.cancel, visit.resume, visit.receives_outcome) == ("greet", [], [], False)


async def test_gate_on_a_callback_job_runs_as_the_pair_carried_from_its_task(gate_on: _FakeApp) -> None:
    await _run_callback(_forwarded(pair=_PAIR))
    assert gate_on.interactions.binds == [("continuation", "svc", "fp-1")]
    run = gate_on.tools.calls[0]
    assert (run.key, run.identity, run.arguments) == ("follow", "svc", {})
    assert run.context == _CONTEXT.model_copy(update={"door": "continuation"})
    assert gate_on.interactions.visit_calls[0].receives_outcome is False


async def test_gate_on_a_task_job_whose_pair_cannot_be_rebuilt_fails_with_the_continuation_text(
    gate_on: _FakeApp,
) -> None:
    gate_on.interactions.unbindable.add("svc")
    with pytest.raises(FakeIdentityBindError, match=r"^the continuation door's identity cannot be bound: "):
        await _run_job(**_forwarded(pair=_PAIR), m="hi")
    assert gate_on.tools.calls == []


async def test_gate_on_a_task_job_carrying_no_pair_fails_with_the_frame_s_internal_error_unrun(
    gate_on: _FakeApp,
) -> None:
    with pytest.raises(FakeMissingJobIdentityError):
        await _run_job(**_forwarded(), m="hi")
    assert gate_on.tools.calls == []


async def test_a_task_job_and_a_callback_job_never_pass_through_the_schedule_door(either_gate: _FakeApp) -> None:
    await _run_job(**_forwarded(pair=_PAIR), m="hi")
    await _run_callback(_forwarded(pair=_PAIR))
    assert [door for door, _, _ in either_gate.interactions.binds] == ["continuation", "continuation"]
    assert either_gate.interactions.parked_contexts == []
    assert [run.context.door for run in either_gate.tools.calls] == ["continuation", "continuation"]


async def test_a_job_carrying_no_context_goes_to_run_tool_with_no_deposit(either_gate: _FakeApp) -> None:
    await _run_job(**_PAIR, m="hi")
    await _run_callback(dict(_PAIR))
    assert [(run.key, run.context, run.extras) for run in either_gate.tools.calls] == [
        ("greet", None, None),
        ("follow", None, None),
    ]
    assert either_gate.interactions.visit_calls == []


async def test_a_callback_s_jq_output_is_never_read_for_a_signal(gate_on: _FakeApp) -> None:
    callback = CallbackSchema(
        tool="follow",
        expr=TemplatedText(content="{backend_schedule_door: true}"),
        carried_kwargs={**_forwarded(pair=_PAIR)},
    )
    await callback_execution({"r": 1}, callback, settings=_SETTINGS)
    assert gate_on.interactions.binds == [("continuation", "svc", "fp-1")]
    assert gate_on.tools.calls[0].arguments == {SCHEDULE_DOOR_ARG: True}


# -- the signals a job carries -------------------------------------------------------------------


async def test_a_written_schedule_s_job_carries_its_name_as_the_schedule_door_s_signal(gate_off: _FakeApp) -> None:
    record = ScheduleRecord(
        name=_SCHEDULE,
        target_kind="tool",
        target_name="greet",
        kwargs={"m": "hi"},
        cadence=CrontabCadence(),
        paused=False,
        ownership=OWNERSHIP,
    )
    kwargs = fired_kwargs(record, _TOOL_NAME_ARG)
    signals = pop_job_signals(kwargs)
    assert (signals.schedule, signals.target_kind) == (_SCHEDULE, "tool")
    assert kwargs == {"m": "hi", _TOOL_NAME_ARG: "greet"}


async def test_a_task_job_carries_its_submitter_s_identity_and_context_each_on_its_own(gate_off: _FakeApp) -> None:
    async def greet(m: str) -> None: ...

    with state_context(_CONTEXT):
        with_context = await prepare_backend_kwargs(greet, _TOOL_NAME_ARG, "greet", {"m": "hi"})
    gate_off.interactions.fire_identity = ("deployment", "")
    with_identity = await prepare_backend_kwargs(greet, _TOOL_NAME_ARG, "greet", {"m": "hi"})

    # A multi-key context rides whole; no identity bound, none stamped.
    assert StateContext.model_validate(with_context[FORWARDED_STATE_CONTEXT_ARG]) == _CONTEXT
    assert SCHEDULE_RUNS_AS_ARG not in with_context
    # An identity with no context deposited rides alone.
    assert (with_identity[SCHEDULE_RUNS_AS_ARG], with_identity[SCHEDULE_RUNS_AS_FINGERPRINT_ARG]) == ("deployment", "")
    assert FORWARDED_STATE_CONTEXT_ARG not in with_identity


@pytest.mark.parametrize(
    "kwargs",
    [
        {SCHEDULE_DOOR_ARG: _SCHEDULE, FORWARDED_STATE_CONTEXT_ARG: _CONTEXT.model_dump(mode="json")},
        {SCHEDULE_SUBJECT_ARG: _SUBJECT},
        {SCHEDULE_CONTRACT_ARG: {}},
        {SCHEDULE_RETRY_ARG: "not_known"},
    ],
    ids=[
        "schedule-with-context",
        "subject-without-schedule",
        "contract-without-schedule",
        "retry-without-schedule",
    ],
)
def test_a_job_mixing_the_schedule_s_signals_with_a_task_s_is_refused(kwargs: dict[str, Any]) -> None:
    with pytest.raises(TypeError):
        pop_job_signals(dict(kwargs))


# -- a schedule's job at a session or an agent ------------------------------------------------------

_INPUT = {"text": "the nightly digest", "attachments": []}


def _input_schedule(target_kind: str, **stamps: Any) -> dict[str, Any]:
    """A schedule's job at a session or an agent, as its store writes it: no tool argument, its input stamped."""
    return {
        SCHEDULE_DOOR_ARG: _SCHEDULE,
        SCHEDULE_TARGET_KIND_ARG: target_kind,
        SCHEDULE_INPUT_ARG: _INPUT,
        **_PAIR,
        **stamps,
    }


async def _run_input_job(target_name: str, job: dict[str, Any], *, job_id: str = _JOB_ID) -> Any:
    return await run_dispatched_tool({_TOOL_NAME_ARG: target_name, **job}, job_id=job_id, settings=_SETTINGS)


async def test_a_schedule_job_at_an_agent_hands_its_stored_input_over_keyed_by_the_schedule_s_name(
    gate_on: _FakeApp,
) -> None:
    answer = await _run_input_job("helper", _input_schedule("agent", **{SCHEDULE_SUBJECT_ARG: _SUBJECT}))

    assert gate_on.tools.calls == []
    assert gate_on.interactions.visit_calls == []
    assert gate_on.interactions.binds == [("schedule", "svc", "fp-1")]
    ((fire, context),) = gate_on.interactions.handed_over
    assert (fire.target_kind, fire.target_name, fire.built, fire.state_binding) == ("agent", "helper", None, None)
    assert fire.origin == SessionOrigin(record=SessionOriginRecord(kind="schedule", name=_SCHEDULE), key=_SCHEDULE)
    assert fire.default_input == SessionInput(text="the nightly digest")
    assert context.door == "schedule"
    assert fire.state_context == context
    assert answer == {"session_id": "helper", "input_id": fire.input_id, "turn": None}
    # No program is set: the run's parked interactions are not read.
    assert gate_on.interactions.parked_contexts == []


async def test_a_schedule_job_s_binding_is_handed_with_the_schedule_s_owner(gate_on: _FakeApp) -> None:
    held = {"states": [{"state": "status"}]}

    await _run_input_job("helper", _input_schedule("agent", **{SCHEDULE_STATE_BINDING_ARG: held}))
    await run_dispatched_tool(
        {
            _TOOL_NAME_ARG: "greet",
            SCHEDULE_DOOR_ARG: _SCHEDULE,
            SCHEDULE_TARGET_KIND_ARG: "tool",
            SCHEDULE_RETRY_ARG: "never_reached",
            SCHEDULE_STATE_BINDING_ARG: held,
            **_PAIR,
        },
        job_id=_JOB_ID,
        settings=_SETTINGS,
    )

    binding = StateBinding.model_validate(held)
    ((fire, _context),) = gate_on.interactions.handed_over
    assert (fire.state_binding, fire.binding_owner) == (binding, OWNERSHIP.owner)
    (handed,) = gate_on.interactions.tool_hand_overs
    (visit,) = gate_on.interactions.visit_calls
    assert (handed.state_binding, handed.binding_owner) == (binding, OWNERSHIP.owner)
    assert (visit.state_binding, visit.binding_owner) == (binding, OWNERSHIP.owner)


async def test_a_schedule_job_s_input_id_is_the_id_of_the_job_that_runs_the_fire(gate_on: _FakeApp) -> None:
    job = _input_schedule("agent")
    await _run_input_job("helper", dict(job))
    await _run_input_job("helper", dict(job))
    await _run_input_job("helper", dict(job), job_id="job-2")

    # A job run again hands its one input over again; another job's fire is another input.
    assert [fire.input_id for fire, _ in gate_on.interactions.handed_over] == [_JOB_ID, _JOB_ID, "job-2"]


async def test_a_schedule_job_at_a_session_hands_over_what_its_start_program_builds(gate_on: _FakeApp) -> None:
    contract = {"start_expr": {"content": '{text: ("digest: " + .text)}'}}
    await _run_input_job("s-1", _input_schedule("session", **{SCHEDULE_CONTRACT_ARG: contract}))

    ((fire, _),) = gate_on.interactions.handed_over
    assert (fire.target_kind, fire.target_name) == ("session", "s-1")
    assert fire.origin == SessionOrigin(record=SessionOriginRecord(kind="schedule", name=_SCHEDULE), key=_SCHEDULE)
    assert fire.built == {"text": "digest: the nightly digest"}


async def test_a_schedule_job_whose_start_program_builds_null_hands_nothing_over(gate_on: _FakeApp) -> None:
    contract = {"start_expr": {"content": "null"}}
    assert await _run_input_job("s-1", _input_schedule("session", **{SCHEDULE_CONTRACT_ARG: contract})) is None
    assert gate_on.interactions.handed_over == []


async def test_a_schedule_job_at_a_session_whose_hand_over_fails_records_it_on_its_row(
    gate_on: _FakeApp, schedules: FakeStore
) -> None:
    gate_on.interactions.hand_over_failure = RuntimeError("session s-1 has ended")
    with pytest.raises(RuntimeError, match="session s-1 has ended"):
        await _run_input_job("s-1", _input_schedule("session"))
    error = schedules.schedules[_SCHEDULE].error
    assert error is not None
    assert error.message == "session s-1 has ended"


async def test_on_a_store_holding_no_paused_schedule_a_fire_at_a_removed_agent_records_its_words_again(
    gate_on: _FakeApp, schedules: FakeStore
) -> None:
    schedules.holds_paused = False
    schedules.seed(_SCHEDULE, target_kind="agent", target_name="helper")
    told = schedule_registration(schedules, lambda: BackendDispatchSettings(tool_name_arg=TOOL_ARG)).told
    assert told is not None

    async def lock(_names: Collection[str]) -> None:
        return None

    await told(RemovedRecords(kind=AGENT_TEMPLATE_KIND, names=("helper",)), lock)
    words = "agent helper does not exist (deleted)"
    recorded = schedules.schedules[_SCHEDULE].error
    assert recorded is not None
    assert recorded.message == words

    gate_on.interactions.hand_over_failure = FileNotFoundError(words)
    with pytest.raises(FileNotFoundError):
        await _run_input_job("helper", _input_schedule("agent"))

    again = schedules.schedules[_SCHEDULE].error
    assert again is not None
    assert (again.message, again.at_iso != recorded.at_iso) == (words, True)


async def _hang_hand_over(fire: Any) -> None:
    await asyncio.sleep(30)


async def test_a_schedule_job_at_a_session_cut_at_its_time_budget_records_it_on_its_row(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate_on.interactions, "hand_over_record_input", _hang_hand_over)
    job = {_TOOL_NAME_ARG: "s-1", **_input_schedule("session")}
    with pytest.raises(TimeoutError, match="the run exceeded its 1s time budget"):
        await run_dispatched_tool(job, job_id=_JOB_ID, settings=BackendDispatchSettings(task_timeout=1))
    error = schedules.schedules[_SCHEDULE].error
    assert error is not None
    assert error.message == "the fire was cut at the job's 1s time budget"


async def test_a_schedule_job_at_a_session_cancelled_by_its_worker_s_stop_records_no_failure(
    gate_on: _FakeApp, schedules: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate_on.interactions, "hand_over_record_input", _hang_hand_over)
    running = asyncio.create_task(_run_input_job("s-1", _input_schedule("session")))
    await asyncio.sleep(0.05)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert schedules.schedules[_SCHEDULE].error is None


async def test_a_schedule_job_at_a_session_with_no_input_is_a_corrupt_job(gate_on: _FakeApp) -> None:
    job = _input_schedule("session")
    del job[SCHEDULE_INPUT_ARG]
    with pytest.raises(TypeError, match="at a session target carries no input"):
        await _run_input_job("s-1", job)
    assert gate_on.interactions.handed_over == []


async def test_a_job_without_the_schedule_door_s_signal_carrying_a_target_kind_is_a_corrupt_job(
    gate_on: _FakeApp,
) -> None:
    with pytest.raises(TypeError, match="binding, contract, target, input or retry choice"):
        await _run_job(**{SCHEDULE_TARGET_KIND_ARG: "session"})
