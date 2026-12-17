"""The worker's seam: every dequeued job's tool run binds once, as its door, through ``backend_fire``.

A schedule's job is fired through the schedule door under its ``runs_as`` pair, a refused bind recorded
as the schedule's row error and cleared by a fire that binds; a task's job and the
callback after it are the ``continuation`` door's runs, under the identity and the state context their
submitter had bound. The facade's bind is modelled by :class:`FakeJobInteractions`: ``deployment``
with access control off, the carried key with it on, refused with the one text where it cannot bind.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import CrontabCadence, ScheduleRecord
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.sessions import SessionInput, SessionOrigin, SessionOriginRecord
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.template import TemplatedText

from tai42_kit.backend import CallbackSchema, callback_execution, fired_kwargs, prepare_backend_kwargs, worker_fire
from tai42_kit.backend.job_run import run_dispatched_tool
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.testing import StoredTemplates
from tai42_kit.backend.worker_fire import pop_job_signals, register_schedule_fire_store
from tai42_kit.utils.schedule_subject import (
    FORWARDED_STATE_CONTEXT_ARG,
    SCHEDULE_CONTRACT_ARG,
    SCHEDULE_DOOR_ARG,
    SCHEDULE_INPUT_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_SUBJECT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
)
from tai42_kit.utils.state_context import current_state_context, state_context

from .job_fakes import FakeIdentityBindError, FakeJobInteractions, FakeMissingJobIdentityError, bound_identity
from .surface_fakes import OWNERSHIP, FakeStore, SurfaceOwnership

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
_TOOL_SCHEDULE = {SCHEDULE_DOOR_ARG: _SCHEDULE, SCHEDULE_TARGET_KIND_ARG: "tool"}


class _FakeTools:
    def __init__(self) -> None:
        self.calls: list[SimpleNamespace] = []

    async def run_tool(self, key: str, arguments: Any, *, offload_sync: bool = False, extras: Any = None) -> Any:
        self.calls.append(
            SimpleNamespace(
                key=key,
                arguments=dict(arguments),
                extras=extras,
                context=current_state_context(),
                identity=bound_identity(),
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
def schedules(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    """The backend's schedule store, holding the schedule the jobs below fire."""
    monkeypatch.setattr(worker_fire._FIRE_STORE, "store", None)
    store = FakeStore()
    store.seed(_SCHEDULE)
    register_schedule_fire_store(store)
    return store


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


async def test_a_schedule_fire_that_binds_clears_the_row_error_a_refused_one_left(
    gate_on: _FakeApp, schedules: FakeStore
) -> None:
    with pytest.raises(FakeIdentityBindError):
        await _run_job(**{**_TOOL_SCHEDULE, "m": "hi"})
    assert schedules.schedules[_SCHEDULE].error is not None

    await _run_job(**{**_TOOL_SCHEDULE, **_PAIR, "m": "hi"})

    assert schedules.schedules[_SCHEDULE].error is None
    assert gate_on.tools.calls[0].identity == "svc"


async def test_a_bound_fire_of_a_schedule_with_no_row_error_writes_no_row_error(
    gate_on: _FakeApp, schedules: FakeStore
) -> None:
    await _run_job(**{**_TOOL_SCHEDULE, **_PAIR, "m": "hi"})

    assert schedules.fire_error_writes == []
    assert schedules.schedules[_SCHEDULE].error is None
    assert gate_on.tools.calls[0].identity == "svc"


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
    ],
    ids=["schedule-with-context", "subject-without-schedule", "contract-without-schedule"],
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


async def test_a_schedule_job_at_a_session_with_no_input_is_a_corrupt_job(gate_on: _FakeApp) -> None:
    job = _input_schedule("session")
    del job[SCHEDULE_INPUT_ARG]
    with pytest.raises(TypeError, match="at a session target carries no input"):
        await _run_input_job("s-1", job)
    assert gate_on.interactions.handed_over == []


async def test_a_job_without_the_schedule_door_s_signal_carrying_a_target_kind_is_a_corrupt_job(
    gate_on: _FakeApp,
) -> None:
    with pytest.raises(TypeError, match="carries a schedule's subject, binding, contract, target or input"):
        await _run_job(**{SCHEDULE_TARGET_KIND_ARG: "session"})
