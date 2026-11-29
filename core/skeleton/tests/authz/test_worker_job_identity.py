"""A worker job's identity: captured at enqueue through the interactions facade, rebound at the worker.

A task's job carries its submitter's bound identity as the ``(runs_as, fingerprint)`` pair and is
rebound as the ``continuation`` door's run; a schedule's job binds its ``runs_as`` pair as the
``schedule`` door. With access control off every job runs as ``deployment``; with it on a pair that
cannot be rebuilt refuses the job with the door's one text, and a task's job carrying none fails as an
internal error. A job's secret-read capability is the bound identity's own admin verdict, a
callback's follow-up included.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM, caller_may_read_secrets
from tai42_contract.app import tai42_app
from tai42_contract.backend import IntervalCadence, ScheduleOwnership, ScheduleRowError, StoredSchedule
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_kit.backend import (
    CallbackSchema,
    callback_execution,
    carry_forwarded_fire,
    prepare_backend_kwargs,
    worker_fire,
)
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.worker_fire import backend_fire, pop_job_signals
from tai42_kit.utils.schedule_subject import SCHEDULE_DOOR_ARG, SCHEDULE_RUNS_AS_ARG, SCHEDULE_RUNS_AS_FINGERPRINT_ARG
from tai42_kit.utils.state_context import current_state_context

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app.facets.interactions import InteractionsFacet
from tai42_skeleton.authz.execution import IdentityBindError, MissingJobIdentityError, execution_identity_scope
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY

from .._fakes.ownership_check import set_ownership_gate

_CONTEXT = StateContext(
    door="api",
    candidates=SubjectCandidates(target_kind="tool", target_name="assistant", by_kind={"person": "p-1"}),
    thread="th-1",
    actor="alice",
)


def _gate(monkeypatch: pytest.MonkeyPatch, *, enable: bool) -> None:
    from tai42_skeleton.authz import execution as execution_module

    monkeypatch.setattr(execution_module, "access_control_settings", lambda: AccessControlSettings(enable=enable))

    set_ownership_gate(monkeypatch, enable=enable)


class _Tools:
    def __init__(self) -> None:
        self.runs: list[tuple[str, Any, Any]] = []
        self.secret_capability_seen: list[bool] = []

    async def run_tool(self, name: str, arguments: Any, *, offload_sync: bool = False) -> str:
        self.runs.append((name, get_execution_identity(), current_state_context()))
        self.secret_capability_seen.append(caller_may_read_secrets())
        return "ran"


@pytest.fixture
def worker_app(bound_app) -> Any:
    """The app the kit's enqueue and worker reach: the skeleton's interactions facade, a recording tool runner."""
    app = SimpleNamespace(
        interactions=InteractionsFacet(bound_app),
        tools=_Tools(),
        storage=bound_app.storage,
        lifecycle=SimpleNamespace(admitted_job=nullcontext),
    )
    with tai42_app.bound(app):
        yield app


async def _greet(m: str) -> None: ...


def test_a_job_forwarded_under_the_gate_off_identity_is_rebound_as_deployment(
    monkeypatch: pytest.MonkeyPatch, worker_app
) -> None:
    _gate(monkeypatch, enable=False)

    async def run() -> None:
        with execution_identity_scope(DEPLOYMENT_IDENTITY):
            kwargs = await prepare_backend_kwargs(_greet, "backend_tool_name", "greet", {"m": "hi"})
        kwargs.pop("backend_tool_name")
        signals = pop_job_signals(kwargs)
        assert (signals.runs_as, signals.fingerprint) == ("deployment", "")
        assert await backend_fire("greet", kwargs, signals) == "ran"

    asyncio.run(run())
    ((name, identity, context),) = worker_app.tools.runs
    assert (name, identity, context) == ("greet", DEPLOYMENT_IDENTITY, None)


def test_with_no_identity_bound_a_task_s_enqueue_carries_none(worker_app) -> None:
    async def run() -> dict[str, Any]:
        return await prepare_backend_kwargs(_greet, "backend_tool_name", "greet", {"m": "hi"})

    assert pop_job_signals(asyncio.run(run())).runs_as is None


def test_gate_on_the_continuation_frame_rebinds_the_key_on_its_carried_context(
    monkeypatch: pytest.MonkeyPatch, ac_env, worker_app
) -> None:
    _gate(monkeypatch, enable=True)
    ac_env.add_policy("svc", scopes=["tools"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-1"})

    async def run() -> None:
        async with worker_app.interactions.continuation_job_frame("svc", "fp-1", _CONTEXT):
            identity = get_execution_identity()
            assert identity is not None
            assert (identity.user_id, identity.key_fingerprint) == ("svc", "fp-1")
            assert current_state_context() == _CONTEXT.model_copy(update={"door": "continuation"})
        assert get_execution_identity() is None
        assert current_state_context() is None

    asyncio.run(run())


def test_gate_on_a_task_s_pair_that_cannot_be_rebuilt_is_refused_as_the_continuation_door(
    monkeypatch: pytest.MonkeyPatch, ac_env, worker_app
) -> None:
    _gate(monkeypatch, enable=True)
    ac_env.add_policy("svc", scopes=["tools"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-2"})

    async def run() -> None:
        with pytest.raises(IdentityBindError, match=r"^the continuation door's identity cannot be bound: "):
            async with worker_app.interactions.continuation_job_frame("svc", "fp-1", _CONTEXT):
                pytest.fail("the job must not run")  # pragma: no cover

    asyncio.run(run())


def test_gate_on_a_task_s_job_carrying_no_identity_fails_as_an_internal_error_and_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, worker_app
) -> None:
    _gate(monkeypatch, enable=True)

    async def run() -> None:
        kwargs = await prepare_backend_kwargs(_greet, "backend_tool_name", "greet", {"m": "hi"})
        kwargs.pop("backend_tool_name")
        signals = pop_job_signals(kwargs)
        with pytest.raises(MissingJobIdentityError) as failed:
            await backend_fire("greet", kwargs, signals)
        assert str(failed.value) == (
            "a continuation door's job carries no identity with access control on: "
            "its code path bypassed the enqueue that captures one"
        )
        assert error_kind(failed.value) is ErrorKind.UNKNOWN

    asyncio.run(run())
    assert worker_app.tools.runs == []


@pytest.mark.parametrize(("scopes", "may_read_secrets"), [(["*"], True), (["tools"], False)])
def test_gate_on_a_callback_s_follow_up_reads_the_secret_capability_of_the_key_its_task_ran_as(
    monkeypatch: pytest.MonkeyPatch, ac_env, worker_app, scopes: list[str], may_read_secrets: bool
) -> None:
    _gate(monkeypatch, enable=True)
    ac_env.add_policy("svc", scopes=scopes, policy_data={KEY_FINGERPRINT_CLAIM: "fp-1"})
    callback = CallbackSchema(tool="next")
    carry_forwarded_fire(callback, {SCHEDULE_RUNS_AS_ARG: "svc", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"})

    asyncio.run(callback_execution({"value": 1}, callback, settings=BackendDispatchSettings(task_timeout=90)))
    assert worker_app.tools.secret_capability_seen == [may_read_secrets]
    assert caller_may_read_secrets() is False


class _RecordingSchedules:
    def __init__(self) -> None:
        self.fire_errors: list[tuple[str, ScheduleRowError | None]] = []

    async def read(self, name: str) -> StoredSchedule:
        return StoredSchedule(
            name=name,
            cadence=IntervalCadence(every=60),
            paused=False,
            ownership=ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None),
        )

    async def set_fire_error(self, name: str, error: ScheduleRowError | None) -> bool:
        self.fire_errors.append((name, error))
        return True


def test_gate_on_a_schedule_job_with_no_pair_is_refused_as_the_schedule_door_onto_its_row(
    monkeypatch: pytest.MonkeyPatch, worker_app
) -> None:
    _gate(monkeypatch, enable=True)
    schedules = _RecordingSchedules()
    monkeypatch.setattr(worker_fire._FIRE_STORE, "store", schedules)
    kwargs: dict[str, Any] = {SCHEDULE_DOOR_ARG: "nightly", "m": "hi"}

    async def run() -> None:
        with pytest.raises(IdentityBindError) as refused:
            await backend_fire("greet", kwargs, pop_job_signals(kwargs))
        assert str(refused.value) == "the schedule door's identity cannot be bound: it names no key"

    asyncio.run(run())
    assert worker_app.tools.runs == []
    ((name, error),) = schedules.fire_errors
    assert name == "nightly"
    assert error is not None
    assert error.message == "the schedule door's identity cannot be bound: it names no key"
