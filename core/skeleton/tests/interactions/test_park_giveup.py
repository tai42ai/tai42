"""The platform's give-up of an abandoned park: the kit gives it up through its driver and tells the run waiting.

Past a continuation-due record's deadline the reaper gives the park up off the record: the kit gives the park up
through the driver whose index holds it, in the frame a receiver-less drive of the park runs in, and tells each run
waiting for the step; the platform delivers the outermost outcome that comes back. With no driver holding the park
the platform delivers the run's FAILED itself. A neutral test-only driver parks the step with a waiting run whose
end a test-only delivery tool returns; no real driver's code takes part. At the give-up's bound the platform closes
the park itself.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    AnswerFormat,
    ChainedResume,
    DeferredBinding,
    DeliveryAddress,
    InteractionRequest,
    ResumeBuffered,
    RunDoor,
    RunFailed,
    current_deferred_binding,
)
from tai42_contract.states import StateAttach, StateBinding, StateContext, SubjectCandidates
from tai42_contract.template import TemplatedText
from tai42_contract.tools import get_run_delivery, get_run_delivery_id
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure
from tai42_kit.interactions.park_index import DriveInProgressError, Waiter

from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.authz.execution_identity import (
    get_execution_identity,
    reset_execution_identity,
    set_execution_identity,
)
from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.interactions import continuation_frame, giveup_delivery, waiter_doors
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions.run_completion import run_completion_id
from tai42_skeleton.interactions.store import ContinuationDue
from tai42_skeleton.runs.chokepoint import get_resume_origin
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.tools.run_value import ToolResultEncodingError

from .._fakes.hooks_manager import RecordingHooksManager
from .._fakes.settled_attaches import settled
from .._interactions_store import configure_interactions_store
from ..states.conftest import FakeStatesPg
from ._continuation_support import make_wired, owe_continuation
from ._neutral_driver import NeutralDriver, neutral_driver, park_seams
from ._owed_record_time import age_owed_record, now_ms, use_one_minute_horizon
from ._states_chokepoint import completed_origins, door_binding, serve_states_chokepoint

ABANDONED = {"tai42:resume_abandoned": True}

# A park that captured a subject and an actor, and the context its give-up runs under.
_CAPTURED = StateContext(
    door="api:tools",
    candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "p-1"}),
    thread=None,
    actor="alice",
)
_GIVEN_UP = _CAPTURED.model_copy(update={"door": continuation_frame.CONTINUATION_DOOR.name})


pytestmark = pytest.mark.usefixtures("park_drivers_isolated", "access_control_off")


def _abandoned(interaction_id: str, *, at_bound: bool = False) -> ParkGiveUpFailure:
    return ParkGiveUpFailure(
        ABANDONED,
        f"Resume of interaction '{interaction_id}' was abandoned: its answer was never driven within the "
        "redelivery horizon",
        "ResumeAbandoned",
        ErrorKind.UNAVAILABLE,
        True,
        answer_abandoned=at_bound,
    )


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


class _Tools:
    """A ``run_tool`` fake that dispatches by name and records each dispatch."""

    def __init__(self, handlers: dict[str, Any]) -> None:
        self.handlers = handlers
        self.calls: list[dict[str, Any]] = []

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain=None):
        self.calls.append(
            {
                "key": key,
                "arguments": dict(arguments),
                "continues_chain": continues_chain,
                "state_context": current_state_context(),
            }
        )
        handler = self.handlers.get(key)
        return None if handler is None else handler(arguments)


@pytest.fixture
def binds(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Bind a stand-in execution identity for each continuation frame naming a key, recording ``(key, fingerprint)``.

    A frame that names none is bound as the platform binds it.
    """
    calls: list[tuple[str, str]] = []

    @asynccontextmanager
    async def _bind(identity: str | None, *, bound_fingerprint: str | None = "", door: str, owner: str | None):
        if identity is None:
            async with bind_execution_identity(None, bound_fingerprint=bound_fingerprint, door=door, owner=owner):
                yield
            return
        calls.append((identity, bound_fingerprint or ""))
        token = set_execution_identity(SimpleNamespace(user_id=identity))  # type: ignore[arg-type]
        try:
            yield
        finally:
            reset_execution_identity(token)

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _bind)
    return calls


def _wire_tools(monkeypatch: pytest.MonkeyPatch, handlers: dict[str, Any]) -> _Tools:
    tools = _Tools(handlers)
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=tools, interactions=park_seams()))
    return tools


def _request(interaction_id: str = "iid-g", **overrides: Any) -> InteractionRequest:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "interaction_id": interaction_id,
        "group_id": "gg",
        "question": "?",
        "answer_format": AnswerFormat.TEXT,
        "reply_to": f"reply:{interaction_id}",
        "created_at": now,
        "timeout_at": now + timedelta(hours=1),
        "mode": "async",
        "continuation_tool": "resume_tool",
        "continuation_identity": "svc-key",
        "expiry_at": now + timedelta(hours=1),
        "run_delivery_id": "rd-g",
        "delivery": DeliveryAddress(tool="door_address", context=None),
    }
    fields.update(overrides)
    return InteractionRequest(**fields)


async def _owed_still(wired: SimpleNamespace, interaction_id: str) -> bool:
    """Whether ``interaction_id``'s continuation-due record stands."""
    return await wired.store.continuation_due_present(wired.fake, interaction_id)


def _serve_reaper(monkeypatch: pytest.MonkeyPatch, wired: SimpleNamespace) -> None:
    monkeypatch.setattr(reaper_module, "InteractionStore", lambda _prefix: wired.store)


def _door_fires(tools: _Tools) -> list[dict[str, Any]]:
    return [call["arguments"] for call in tools.calls if call["key"] == "door_address"]


#: The run that waits for the probe's park, and the tool its end is delivered to.
_CALLER = ChainedResume(delivery_tool="probe_chain_deliver", chain_key="probe-caller-key", asked_by=("caller",))


@dataclass
class _Probe:
    """A neutral driver holding the park ``iid-g`` that a run of the park's door waits for; each give-up's frame, and
    what the waiting run was fired."""

    driver: NeutralDriver
    calls: list[dict[str, Any]]
    fired: dict[str, Any]


async def _gave_up_in_frame(calls: list[dict[str, Any]], interaction_id: str, failure: ParkGiveUpFailure) -> RunFailed:
    calls.append(
        {
            "interaction_id": interaction_id,
            "failure": failure,
            "identity": getattr(get_execution_identity(), "user_id", None),
            "origin": get_resume_origin(),
            "run_delivery_id": get_run_delivery_id(),
            "run_delivery": get_run_delivery(),
            "state_context": current_state_context(),
            "deferred_binding": current_deferred_binding(),
        }
    )
    return RunFailed(outcome=dict(failure.outcome))


def _door(**over: Any) -> RunDoor:
    """The door of the run that waits for the probe's park: the one the park's own run was started at."""
    delivery = DeliveryAddress(tool="door_address", context=None)
    return RunDoor(
        run_delivery_id="rd-g",
        delivery=delivery,
        identity=None,
        fingerprint=None,
        deferred_binding=None,
        state_context=None,
        caller_ask_landing=None,
        record_frames=(),
        follow_up=None,
    ).model_copy(update=over)


async def _probe(tools: _Tools, reply: Any, **door: Any) -> _Probe:
    """Park ``iid-g`` on a neutral driver with a waiting run whose delivery tool, on ``tools``, comes to ``reply``."""
    calls: list[dict[str, Any]] = []
    fired: dict[str, Any] = {}

    async def _give_up(interaction_id: str, failure: ParkGiveUpFailure) -> RunFailed:
        return await _gave_up_in_frame(calls, interaction_id, failure)

    def probe_chain_deliver(arguments: dict[str, Any]) -> Any:
        fired.update(arguments)
        return reply

    tools.handlers[_CALLER.delivery_tool] = probe_chain_deliver
    driver = neutral_driver(give_up_with=_give_up)
    await driver.park(_CALLER.chain_key)
    await driver.park("iid-g", waiter=Waiter(_CALLER, "rd-g"))
    await waiter_doors.record_waiter(_CALLER.chain_key, _door(**door), until=None)
    return _Probe(driver, calls, fired)


async def test_a_give_up_off_its_record_with_the_state_gone_delivers_the_runs_failed_and_clears_it(
    wired, monkeypatch, binds
) -> None:
    tools = _wire_tools(monkeypatch, {})
    due = await owe_continuation(wired, _request(), fingerprint="fp-g")
    assert await wired.store.get_state(wired.fake, "iid-g") is None

    await giveup_delivery.deliver_park_giveup(wired.store, due, at_bound=False)

    (fire,) = _door_fires(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == ABANDONED
    assert fire["completion_id"] == run_completion_id("rd-g")
    assert not await _owed_still(wired, "iid-g")


async def test_the_owning_driver_tells_its_captured_caller_inside_the_parks_frame(wired, monkeypatch, binds) -> None:
    tools = _wire_tools(monkeypatch, {})
    probe = await _probe(tools, RunFailed(outcome={"caller": "failed too"}))

    await giveup_delivery.deliver_park_giveup(
        wired.store, await owe_continuation(wired, _request(), fingerprint="fp-g"), at_bound=False
    )

    (call,) = probe.calls
    assert call["interaction_id"] == "iid-g"
    assert call["failure"] == _abandoned("iid-g")
    assert call["identity"] == "svc-key"
    assert binds == [("svc-key", "fp-g")]
    assert call["origin"] == "iid-g"
    assert call["run_delivery_id"] == "rd-g"
    assert call["run_delivery"] == DeliveryAddress(tool="door_address", context=None)
    # The waiting run is told, along the routing it waits under.
    assert probe.fired["chain_token"] == "probe-caller-key"
    assert probe.fired["status"] == PARK_COMPLETION_FAILED
    probe_call = next(c for c in tools.calls if c["key"] == "probe_chain_deliver")
    assert probe_call["continues_chain"] == ("caller",)
    # The waiting run's RunFailed reaches the run's address as FAILED with its outcome.
    (fire,) = _door_fires(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == {"caller": "failed too"}


async def test_a_handled_answer_is_delivered_succeeded_with_the_deferred_binding_applied(
    wired, monkeypatch, binds
) -> None:
    tools = _wire_tools(monkeypatch, {})
    applied: list[tuple[Any, Any]] = []

    async def _apply(deferred: Any, output: Any) -> None:
        applied.append((deferred, output))

    monkeypatch.setattr(delivery_ladder_module, "apply_deferred_binding", _apply)
    binding = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".thread_id"))])
    request = _request(
        deferred_binding=DeferredBinding(
            attaches=settled(binding), run_input={"k": "v"}, door_id="door-1", run_delivery_id="rd-g"
        )
    )
    probe = await _probe(tools, "the caller's on_error answer", deferred_binding=request.deferred_binding)

    await giveup_delivery.deliver_park_giveup(wired.store, await owe_continuation(wired, request), at_bound=False)

    seen_binding = [call["deferred_binding"] for call in probe.calls]
    assert seen_binding == [
        DeferredBinding(attaches=settled(binding), run_input={"k": "v"}, door_id="door-1", run_delivery_id="rd-g")
    ]
    assert applied == [(seen_binding[0], "the caller's on_error answer")]
    (fire,) = _door_fires(tools)
    assert fire["status"] == PARK_COMPLETION_SUCCEEDED
    assert fire["result"] == "the caller's on_error answer"


async def test_the_driver_and_the_runs_delivery_run_as_the_parks_run(wired, monkeypatch, binds) -> None:
    tools = _wire_tools(monkeypatch, {})
    probe = await _probe(tools, RunFailed(outcome={"caller": "failed too"}), state_context=_CAPTURED)

    await giveup_delivery.deliver_park_giveup(
        wired.store,
        await owe_continuation(wired, _request(continuation_state_context=_CAPTURED), fingerprint="fp-g"),
        at_bound=False,
    )

    assert [call["state_context"] for call in probe.calls] == [_GIVEN_UP]
    assert [(call["key"], call["state_context"]) for call in tools.calls] == [
        ("probe_chain_deliver", _GIVEN_UP),
        ("door_address", _GIVEN_UP),
    ]


async def test_with_no_driver_holding_the_park_the_run_failed_is_delivered_as_the_parks_run(
    wired, monkeypatch, binds
) -> None:
    tools = _wire_tools(monkeypatch, {})
    await giveup_delivery.deliver_park_giveup(
        wired.store,
        await owe_continuation(wired, _request(continuation_state_context=_CAPTURED), fingerprint="fp-g"),
        at_bound=False,
    )
    assert [(call["key"], call["state_context"]) for call in tools.calls] == [("door_address", _GIVEN_UP)]


async def test_a_handled_answers_deferred_binding_writes_through_the_states_chokepoint_as_the_parks_run(
    wired,
    monkeypatch,
    binds,
    states_pg: FakeStatesPg,
) -> None:
    await serve_states_chokepoint(monkeypatch, states_pg)
    request = _request(
        continuation_state_context=_CAPTURED,
        deferred_binding=DeferredBinding(
            attaches=settled(door_binding()), run_input={}, door_id="door-1", run_delivery_id="rd-g"
        ),
    )
    door = {"deferred_binding": request.deferred_binding, "state_context": _CAPTURED}
    await _probe(_wire_tools(monkeypatch, {}), {"ok": 7}, **door)

    await giveup_delivery.deliver_park_giveup(wired.store, await owe_continuation(wired, request), at_bound=False)

    assert [(origin["door"], origin["actor"]) for origin in completed_origins(states_pg)] == [
        (continuation_frame.CONTINUATION_DOOR.name, "alice")
    ]


async def test_a_re_park_the_waiting_run_comes_to_delivers_nothing(wired, monkeypatch, binds) -> None:
    tools = _wire_tools(monkeypatch, {})
    await _probe(tools, ResumeBuffered(remaining_ids=["sibling"]))
    await giveup_delivery.deliver_park_giveup(wired.store, await owe_continuation(wired, _request()), at_bound=False)
    assert _door_fires(tools) == []


async def test_a_raising_give_up_delivers_nothing_the_record_stands_and_the_next_pass_delivers_once(
    wired, monkeypatch, binds, caplog
) -> None:
    tools = _wire_tools(monkeypatch, {})
    raising = {"on": True}

    async def broken(interaction_id: str, failure: ParkGiveUpFailure) -> RunFailed:
        if raising["on"]:
            raise RuntimeError("lease held")
        return RunFailed(outcome=dict(failure.outcome))

    await neutral_driver(give_up_with=broken).park("iid-g")
    _serve_reaper(monkeypatch, wired)
    past = now_ms() - 1000
    await owe_continuation(wired, _request(), fingerprint="fp-g", deadline_ms=past)
    caplog.set_level(logging.ERROR)

    await reaper_module.redeliver_due_continuations_once()

    assert _door_fires(tools) == []
    assert await _owed_still(wired, "iid-g")
    assert any("iid-g" in r.getMessage() for r in caplog.records)

    raising["on"] = False
    await wired.fake.zadd(wired.store.continuation_due_index_key, {"iid-g": 0})
    await reaper_module.redeliver_due_continuations_once()
    await wired.fake.zadd(wired.store.continuation_due_index_key, {"iid-g": 0})
    await reaper_module.redeliver_due_continuations_once()

    (fire,) = _door_fires(tools)
    assert fire["status"] == PARK_COMPLETION_FAILED
    assert fire["result"] == ABANDONED
    assert not await _owed_still(wired, "iid-g")


@pytest.mark.parametrize(
    ("value", "path"),
    [
        pytest.param({"text": "a\ud800b"}, "$.text", id="lone surrogate"),
    ],
)
async def test_a_handled_value_a_drive_would_refuse_is_raised_with_nothing_delivered(
    wired, monkeypatch, binds, value, path
) -> None:
    tools = _wire_tools(monkeypatch, {})

    async def _give_up(interaction_id: str, failure: ParkGiveUpFailure) -> Any:
        return value

    await neutral_driver(give_up_with=_give_up).park("iid-g")
    with pytest.raises(ToolResultEncodingError) as raised:
        await giveup_delivery.deliver_park_giveup(
            wired.store, await owe_continuation(wired, _request()), at_bound=False
        )
    assert (raised.value.tool_name, raised.value.json_path) == ("resume_tool", path)
    assert _door_fires(tools) == []
    assert await _owed_still(wired, "iid-g")


async def test_the_reaper_gives_up_off_the_record_past_its_deadline(wired, monkeypatch) -> None:
    await owe_continuation(wired, _request("iid-r"), fingerprint="fp-stored", deadline_ms=now_ms() - 1000)
    _serve_reaper(monkeypatch, wired)
    seen: list[tuple[str, str | None, bool]] = []

    async def _giveup(store: Any, due: ContinuationDue, *, at_bound: bool) -> None:
        seen.append((due.interaction_id, due.fingerprint, at_bound))

    monkeypatch.setattr(reaper_module, "deliver_park_giveup", _giveup)
    assert await reaper_module.redeliver_due_continuations_once() == 0
    assert seen == [("iid-r", "fp-stored", False)]


# --- the give-up's bound: the resume's dead letter ------------------------------------------


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> RecordingHooksManager:
    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    return hooks


def _past_the_bound(wired: SimpleNamespace) -> int:
    """A resume deadline one horizon and a second past: the give-up's bound has passed."""
    return now_ms() - wired.settings.idle_ttl_seconds * 1000 - 1000


async def test_at_the_give_ups_bound_a_raising_give_up_is_logged_and_the_runs_failed_is_delivered_once(
    wired, monkeypatch, binds, events, caplog
) -> None:
    tools = _wire_tools(monkeypatch, {})
    given: list[ParkGiveUpFailure] = []

    async def _never(interaction_id: str, failure: ParkGiveUpFailure) -> RunFailed:
        given.append(failure)
        raise RuntimeError("the give-up never completes")

    await neutral_driver(give_up_with=_never).park("iid-g")
    _serve_reaper(monkeypatch, wired)
    await owe_continuation(wired, _request(), deadline_ms=_past_the_bound(wired))
    caplog.set_level(logging.ERROR)

    await reaper_module.redeliver_due_continuations_once()

    assert given == [_abandoned("iid-g", at_bound=True)]
    (fire,) = _door_fires(tools)
    assert (fire["status"], fire["result"]) == (PARK_COMPLETION_FAILED, ABANDONED)
    assert fire["completion_id"] == run_completion_id("rd-g")
    assert [(e.topic, e.payload) for e in events.events] == [
        (reaper_module.RESUME_ABANDONED_EVENT_TOPIC, {"interaction_id": "iid-g", "run_delivery_id": "rd-g"})
    ]
    assert any("the give-up never completes" in str(r.exc_info[1]) for r in caplog.records if r.exc_info)
    assert any("abandoned at its bound" in r.getMessage() for r in caplog.records)
    assert not await _owed_still(wired, "iid-g")
    assert "iid-g" not in await wired.store.run_members(wired.fake, "rd-g")


async def test_at_the_give_ups_bound_a_raising_delivery_of_the_runs_failed_leaves_the_record_and_the_member(
    wired, monkeypatch, binds, events, caplog
) -> None:
    def _out_of_reach(arguments: dict[str, Any]) -> None:
        raise ConnectionError("the address is out of reach")

    _wire_tools(monkeypatch, {"door_address": _out_of_reach})

    async def _never(interaction_id: str, failure: ParkGiveUpFailure) -> RunFailed:
        raise RuntimeError("the give-up never completes")

    await neutral_driver(give_up_with=_never).park("iid-g")
    _serve_reaper(monkeypatch, wired)
    await owe_continuation(wired, _request(), deadline_ms=_past_the_bound(wired))
    caplog.set_level(logging.ERROR)

    await reaper_module.redeliver_due_continuations_once()

    assert events.events == []
    assert any("skipping it this pass" in r.getMessage() for r in caplog.records)
    assert await _owed_still(wired, "iid-g")
    assert "iid-g" in await wired.store.run_members(wired.fake, "rd-g")


async def test_a_close_at_the_give_ups_bound_that_failed_is_made_again_by_the_next_pass(
    wired, monkeypatch, binds, events
) -> None:
    reachable: list[bool] = [False, True]

    def _address(arguments: dict[str, Any]) -> None:
        if not reachable.pop(0):
            raise ConnectionError("the address is out of reach")

    tools = _wire_tools(monkeypatch, {"door_address": _address})
    _serve_reaper(monkeypatch, wired)
    await owe_continuation(wired, _request(), deadline_ms=_past_the_bound(wired))

    await reaper_module.redeliver_due_continuations_once()
    assert await _owed_still(wired, "iid-g")
    await reaper_module.redeliver_due_continuations_once()

    assert [fire["status"] for fire in _door_fires(tools)] == [PARK_COMPLETION_FAILED] * 2
    assert [event.topic for event in events.events] == [reaper_module.RESUME_ABANDONED_EVENT_TOPIC]
    assert not await _owed_still(wired, "iid-g")


async def test_at_the_give_ups_bound_a_give_up_raising_after_its_delivery_lands_the_runs_failed_once(
    wired, monkeypatch, binds, events
) -> None:
    _wire_tools(monkeypatch, {})
    request = _request(delivery=None, continuation_state_context=_CAPTURED)

    async def _delivered_then_raising(interaction_id: str, failure: ParkGiveUpFailure) -> RunFailed:
        await delivery_ladder_module.deliver_terminal(
            wired.store,
            interaction_id=interaction_id,
            outcome=dict(failure.outcome),
            status=PARK_COMPLETION_FAILED,
            delivery=None,
            run_delivery_id="rd-g",
            candidates=_CAPTURED.addressed_subjects(),
        )
        raise RuntimeError("the give-up fails after its delivery")

    await neutral_driver(give_up_with=_delivered_then_raising).park("iid-g")
    _serve_reaper(monkeypatch, wired)
    await owe_continuation(wired, request, deadline_ms=_past_the_bound(wired))

    await reaper_module.redeliver_due_continuations_once()

    taken = await wired.store.claim_outcome(wired.fake, run_completion_id("rd-g"))
    assert taken is not None
    assert (taken.status, taken.result) == ("failed", ABANDONED)
    assert await wired.store.claim_outcome(wired.fake, run_completion_id("rd-g")) is None
    assert len(events.events) == 1
    assert not await _owed_still(wired, "iid-g")


async def test_at_the_give_ups_bound_a_park_no_driver_holds_delivers_the_runs_failed_once_and_closes(
    wired, monkeypatch, binds, events
) -> None:
    tools = _wire_tools(monkeypatch, {})
    _serve_reaper(monkeypatch, wired)
    await owe_continuation(wired, _request(), deadline_ms=_past_the_bound(wired))

    await reaper_module.redeliver_due_continuations_once()

    (fire,) = _door_fires(tools)
    assert (fire["status"], fire["result"]) == (PARK_COMPLETION_FAILED, ABANDONED)
    assert len(events.events) == 1
    assert not await _owed_still(wired, "iid-g")


async def test_a_park_with_no_run_stands_through_every_give_up_and_closes_at_its_bound(
    wired, monkeypatch, binds, events, caplog
) -> None:
    tools = _wire_tools(monkeypatch, {})
    _serve_reaper(monkeypatch, wired)
    await owe_continuation(
        wired, _request(run_delivery_id=None, delivery=None, session="s-1"), deadline_ms=now_ms() - 1000
    )
    caplog.set_level(logging.ERROR)

    await reaper_module.redeliver_due_continuations_once()
    assert await _owed_still(wired, "iid-g")
    assert events.events == []

    await wired.fake.hset(wired.store.continuation_due_key("iid-g"), "deadline_ms", str(_past_the_bound(wired)))
    await wired.fake.zadd(wired.store.continuation_due_index_key, {"iid-g": 0})
    await reaper_module.redeliver_due_continuations_once()

    assert tools.calls == []
    assert [(e.topic, e.payload) for e in events.events] == [
        (reaper_module.RESUME_ABANDONED_EVENT_TOPIC, {"interaction_id": "iid-g", "run_delivery_id": None})
    ]
    assert any("abandoned at its bound" in r.getMessage() for r in caplog.records)
    assert not any("skipping it this pass" in r.getMessage() for r in caplog.records)
    assert not await _owed_still(wired, "iid-g")


async def _age_resume_past_one_horizon(wired: SimpleNamespace) -> None:
    """Let just over one horizon pass for ``iid-g``'s continuation-due record, the most its deadline lies ahead."""
    await age_owed_record(
        wired,
        wired.store.continuation_due_key("iid-g"),
        wired.store.continuation_due_index_key,
        "iid-g",
        wired.settings.idle_ttl_seconds + 1,
    )


async def _resume_deadline(wired: SimpleNamespace) -> int:
    return int(await wired.fake.hget(wired.store.continuation_due_key("iid-g"), "deadline_ms"))


async def test_a_live_drive_moves_the_resume_deadline_and_the_give_up_at_the_bound_closes_it_once(
    wired, monkeypatch, binds, events, caplog
) -> None:
    use_one_minute_horizon(monkeypatch, wired)
    tools = _wire_tools(monkeypatch, {})
    holding = {"on": True}

    async def _held_then_failing(interaction_id: str, failure: ParkGiveUpFailure) -> RunFailed:
        if holding["on"]:
            raise DriveInProgressError("thread-1", interaction_id)
        raise RuntimeError("the give-up never completes")

    await neutral_driver(give_up_with=_held_then_failing).park("iid-g")
    _serve_reaper(monkeypatch, wired)
    await owe_continuation(wired, _request())
    caplog.set_level(logging.ERROR)

    # Past the resume's deadline a live drive turns the give-up away: the deadline moves one horizon on.
    await _age_resume_past_one_horizon(wired)
    first_deadline = await _resume_deadline(wired)
    await reaper_module.redeliver_due_continuations_once()
    assert await _resume_deadline(wired) > first_deadline

    # The give-up opens again past the moved deadline and fails; past the bound it fails again and the resume closes.
    holding["on"] = False
    await _age_resume_past_one_horizon(wired)
    await reaper_module.redeliver_due_continuations_once()
    assert await _owed_still(wired, "iid-g")
    await _age_resume_past_one_horizon(wired)
    await reaper_module.redeliver_due_continuations_once()

    (fire,) = _door_fires(tools)
    assert (fire["status"], fire["result"]) == (PARK_COMPLETION_FAILED, ABANDONED)
    assert [(e.topic, e.payload) for e in events.events] == [
        (reaper_module.RESUME_ABANDONED_EVENT_TOPIC, {"interaction_id": "iid-g", "run_delivery_id": "rd-g"})
    ]
    assert not await _owed_still(wired, "iid-g")

    await _age_resume_past_one_horizon(wired)
    await reaper_module.redeliver_due_continuations_once()
    assert not any("aged out" in r.getMessage() for r in caplog.records)
    assert len(events.events) == 1


async def test_the_identity_refusal_at_the_give_up_clears_the_record_and_the_member(wired, monkeypatch) -> None:
    tools = _wire_tools(monkeypatch, {})

    @asynccontextmanager
    async def _refuse(identity: str, *, bound_fingerprint: str = "", door: str, owner: str | None):
        raise IdentityBindError(door="continuation", cause="the key is disabled")
        yield

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _refuse)
    due = await owe_continuation(wired, _request())

    await giveup_delivery.deliver_park_giveup(wired.store, due, at_bound=False)

    assert _door_fires(tools) == []
    assert not await _owed_still(wired, "iid-g")
    assert "iid-g" not in await wired.store.run_members(wired.fake, "rd-g")


async def test_the_identity_refusal_at_the_give_ups_bound_is_cleared_by_the_close_alone(
    wired, monkeypatch, events
) -> None:
    tools = _wire_tools(monkeypatch, {})

    @asynccontextmanager
    async def _refuse(identity: str, *, bound_fingerprint: str = "", door: str, owner: str | None):
        raise IdentityBindError(door="continuation", cause="the key is disabled")
        yield

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _refuse)
    _serve_reaper(monkeypatch, wired)
    await owe_continuation(wired, _request(), deadline_ms=_past_the_bound(wired))
    clears: list[str] = []
    clear_continuation_due = wired.store.clear_continuation_due

    async def _counted_clear(r: Any, interaction_id: str) -> None:
        clears.append(interaction_id)
        await clear_continuation_due(r, interaction_id)

    monkeypatch.setattr(wired.store, "clear_continuation_due", _counted_clear)

    await reaper_module.redeliver_due_continuations_once()

    assert clears == ["iid-g"]
    assert _door_fires(tools) == []
    assert [(e.topic, e.payload) for e in events.events] == [
        (reaper_module.RESUME_ABANDONED_EVENT_TOPIC, {"interaction_id": "iid-g", "run_delivery_id": "rd-g"})
    ]
    assert not await _owed_still(wired, "iid-g")
    assert "iid-g" not in await wired.store.run_members(wired.fake, "rd-g")
