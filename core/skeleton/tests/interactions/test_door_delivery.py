"""The end of a run that waited for another run's end, delivered to the door that run was started at."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    ChainedResume,
    DeferredBinding,
    DeliveryAddress,
    RunDoor,
    RunEnd,
    RunFailed,
    RunFollowUp,
    SuspendedInteraction,
    current_deferred_binding,
    deferred_binding_scope,
)
from tai42_contract.states import StateAttach, StateBinding, StateContext, SubjectCandidates
from tai42_contract.template import TemplatedText
from tai42_contract.tools import RunDelivery, get_run_delivery_id, run_delivery

from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import delivery_ladder, waiter_doors
from tai42_skeleton.interactions.door_delivery import deliver_run_end
from tai42_skeleton.interactions.run_completion import run_completion_id
from tai42_skeleton.interactions.waiter_frame import waiter_frame
from tai42_skeleton.runs.chokepoint import resume_origin
from tai42_skeleton.states.context import current_state_context, state_context

from .._fakes.settled_attaches import settled
from .._interactions_store import configure_interactions_store
from ._continuation_support import bind_identity_without_authentication, make_wired, seed_due
from ._neutral_driver import neutral_driver, park_seams

_ABOUT = SubjectCandidates(target_kind="tool", target_name="waiting", by_kind={"person": "p-1"})
_BINDING = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".c"))])
_FIRING = StateContext(door="continuation", candidates=None, thread="firing")


class _Tools:
    """A ``run_tool`` that records each dispatch, the run and the binding it runs under, and answers by name."""

    def __init__(self) -> None:
        self.fires: list[dict[str, Any]] = []
        self.under: list[tuple[str | None, DeferredBinding | None, StateContext | None]] = []
        self.replies: dict[str, Any] = {}

    async def run_tool(self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain=None):
        self.fires.append({"tool": key, **arguments})
        self.under.append((get_run_delivery_id(), current_deferred_binding(), current_state_context()))
        reply = self.replies.get(key)
        return reply(arguments) if callable(reply) else reply

    def ends(self, tool: str) -> list[tuple[str, Any, str]]:
        """What the address ``tool`` was sent, in order: the status, the result and the completion id."""
        fires = [fire for fire in self.fires if fire["tool"] == tool]
        return [(fire["status"], fire["result"], fire["completion_id"]) for fire in fires]


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    bind_identity_without_authentication(monkeypatch)
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> _Tools:
    fake = _Tools()
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=fake, interactions=park_seams()))
    return fake


@pytest.fixture
def updated(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """The door of each deferred binding applied, and the end it was applied over."""
    applied: list[tuple[str, Any]] = []

    async def _apply(deferred: DeferredBinding | None, output: Any) -> None:
        if deferred is not None:
            applied.append((deferred.door_id, output))

    monkeypatch.setattr(delivery_ladder, "apply_deferred_binding", _apply)
    return applied


async def _end_at(end: Any, door: RunDoor | None) -> None:
    """The run of ``door``, waiting under ``k-1``, ends with ``end`` in its own frame, its door held by the platform."""
    if door is not None:
        await waiter_doors.record_waiter("k-1", door, until=None)
    async with waiter_frame("k-1"):
        await deliver_run_end(end, "k-1")
    await waiter_doors.forget_waiter("k-1")


@pytest.fixture
def driving() -> Iterator[None]:
    """The platform's drive of another run's question ``iid-1``."""
    theirs = DeferredBinding(attaches=settled(_BINDING), run_input={}, door_id="firing", run_delivery_id="rd-firing")
    with (
        resume_origin("iid-1"),
        run_delivery(RunDelivery("rd-firing", DeliveryAddress(tool="firing_address", context=None))),
        deferred_binding_scope(theirs),
        state_context(_FIRING),
    ):
        yield


def _door(name: str = "waiting", *, address: bool = True, bound_as: str | None = None, about: Any = _ABOUT) -> RunDoor:
    """The door ``name``: its run ``rd-<name>``, its address where it has one, and the binding of run ``bound_as``."""
    binding = DeferredBinding(attaches=settled(_BINDING), run_input={}, door_id=name, run_delivery_id=bound_as or "")
    return RunDoor(
        run_delivery_id=f"rd-{name}",
        delivery=DeliveryAddress(tool=f"{name}_address", context=None) if address else None,
        deferred_binding=binding if bound_as else None,
        identity="waiting-key",
        fingerprint="fp-w",
        state_context=StateContext(door="api:tools", candidates=about, thread=None, actor="alice"),
        caller_ask_landing=None,
        record_frames=(),
        follow_up=None,
    )


@pytest.mark.usefixtures("driving", "wired")
async def test_a_bare_end_goes_to_the_doors_address_under_the_doors_run_with_its_binding_applied(
    tools: _Tools, updated: list[tuple[str, Any]]
) -> None:
    await _end_at("done", _door(bound_as="rd-waiting"))

    assert tools.ends("waiting_address") == [(PARK_COMPLETION_SUCCEEDED, "done", run_completion_id("rd-waiting"))]
    assert updated == [("waiting", "done")]
    [(run, binding, about)] = tools.under
    assert (run, binding) == ("rd-waiting", None)
    assert about is not None
    assert (about.door, about.candidates, about.actor) == ("continuation", _ABOUT, "alice")
    assert get_run_delivery_id() == "rd-firing"


@pytest.mark.usefixtures("driving", "wired")
async def test_an_end_that_names_its_run_goes_out_under_that_run_with_no_binding_applied(
    tools: _Tools, updated: list[tuple[str, Any]]
) -> None:
    door = _door(bound_as="rd-waiting")
    await _end_at(RunEnd(run_delivery_id="rd-named", result="done"), door)
    await _end_at(RunFailed(outcome={"why": "no"}, reply="It failed.", run_delivery_id="rd-other"), door)

    assert tools.ends("waiting_address") == [
        (PARK_COMPLETION_SUCCEEDED, "done", run_completion_id("rd-named")),
        (PARK_COMPLETION_FAILED, {"why": "no"}, run_completion_id("rd-other")),
    ]
    assert tools.fires[1]["reply"] == "It failed."
    assert updated == []


@pytest.mark.usefixtures("driving", "wired")
async def test_what_follows_the_doors_run_starts_once_its_good_end_is_sent_and_after_no_other(tools: _Tools) -> None:
    follow_up = RunFollowUp(tool="next_tool", context={"to": "there"}, run_delivery_id="rd-waiting")
    door = _door().model_copy(update={"follow_up": follow_up})

    await _end_at(RunFailed(outcome={"why": "no"}), door)
    await _end_at(RunEnd(run_delivery_id="rd-named", result="another's"), door)
    await _end_at(SuspendedInteraction(interaction_id="asks", interaction_ids=["asks"]), door)
    assert [fire for fire in tools.fires if fire["tool"] == "next_tool"] == []

    await _end_at("done", door)
    assert tools.fires[-1] == {
        "tool": "next_tool",
        "to": "there",
        "result": "done",
        "completion_id": run_completion_id("rd-waiting"),
    }


@pytest.mark.usefixtures("driving", "wired")
async def test_the_binding_of_another_run_is_not_applied_over_the_doors_own_end(
    tools: _Tools, updated: list[tuple[str, Any]]
) -> None:
    await _end_at("done", _door(bound_as="rd-answered"))

    assert len(tools.ends("waiting_address")) == 1
    assert updated == []


@pytest.mark.usefixtures("driving")
async def test_an_end_at_a_door_with_no_address_waits_once_on_the_doors_subject(
    wired: SimpleNamespace, tools: _Tools
) -> None:
    door = _door(address=False)
    await _end_at("done", door)
    await _end_at("done", door)

    entries = await wired.store.list_parked_for(wired.fake, _ABOUT)
    assert [(entry["status"], entry["result"]) for entry in entries] == [("finished", "done")]
    assert tools.fires == []


@pytest.mark.usefixtures("driving", "wired", "access_control_off")
async def test_an_end_of_a_run_started_at_no_door_is_logged_and_dropped(
    tools: _Tools, caplog: pytest.LogCaptureFixture
) -> None:
    await _end_at(RunFailed(outcome={"why": "no"}, run_delivery_id="rd-lost"), None)

    assert tools.fires == []
    [line] = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert "rd-lost" in line.getMessage()


@pytest.mark.usefixtures("driving")
async def test_an_end_of_a_run_taken_down_meanwhile_is_delivered_nothing(wired: SimpleNamespace, tools: _Tools) -> None:
    await wired.fake.set(wired.store.run_killed_key("rd-waiting"), "1")

    await _end_at("done", _door())

    assert tools.fires == []


async def _deliver_the_answer(wired: SimpleNamespace, tools: _Tools) -> None:
    """The platform's drive of the answer to ``iid-1``, whose driver replays the end it recorded."""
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
        park_asked_by=("main",),
        delivery=DeliveryAddress(tool="asked_address", context=None),
        run_delivery_id="rd-asked",
        candidates=None,
        receives_outcome=False,
        deferred_binding=None,
        output_stages=None,
    )


@pytest.mark.usefixtures("park_drivers_isolated")
async def test_two_runs_of_two_doors_that_waited_for_one_call_each_end_at_their_own_door_whichever_fire_raised(
    wired: SimpleNamespace, tools: _Tools
) -> None:
    from tai42_kit.interactions.park_index import Waiter
    from tai42_kit.interactions.park_wait import deliver_end

    driver = neutral_driver()
    waiting = [ChainedResume(f"{name}_deliver", f"{name}:waiting", (name,)) for name in ("first", "second")]
    for name, routing in zip(("first", "second"), waiting, strict=True):
        await waiter_doors.record_waiter(routing.chain_key, _door(name), until=None)
        await driver.park(routing.chain_key)
    await driver.park("iid-1", waiter=Waiter(waiting[0], "rd-first"))
    async with driver.index.claim("iid-1", "iid-1") as lease:
        await driver.index.buffer("iid-1", "iid-1", "iid-1", "go", waiter=Waiter(waiting[1], "rd-second"))
        barrier = await driver.index.read_barrier("iid-1", "iid-1")
        assert barrier is not None
        await driver.index.finalize(
            lease, member_ids=["iid-1"], resolution="terminal", value="done", fields_read=barrier.fields_read()
        )
    out_of_reach = [True]

    def _second_deliver(_arguments: dict[str, Any]) -> str:
        if out_of_reach.pop():
            out_of_reach.append(False)
            raise ConnectionError("the second run is out of reach")
        return "second went on"

    async def _replay(_arguments: dict[str, Any]) -> Any:
        record = await driver.index.read_resolution("iid-1", "iid-1")
        assert record is not None
        return await deliver_end(driver.index, record)

    tools.replies = {"first_deliver": "first went on", "second_deliver": _second_deliver}
    run_tool = tools.run_tool

    async def _run_tool(key: str, arguments: dict[str, Any], **named: Any) -> Any:
        return await _replay(arguments) if key == "resume_tool" else await run_tool(key, arguments, **named)

    tools.run_tool = _run_tool  # type: ignore[method-assign]
    await seed_due(wired.store, wired.fake, "iid-1")

    with pytest.raises(ConnectionError, match="the second run is out of reach"):
        await _deliver_the_answer(wired, tools)
    assert len(tools.ends("first_address")) == 1
    assert await wired.store.continuation_due_present(wired.fake, "iid-1")
    await _deliver_the_answer(wired, tools)

    assert tools.ends("first_address") == [(PARK_COMPLETION_SUCCEEDED, "first went on", run_completion_id("rd-first"))]
    assert tools.ends("second_address") == [
        (PARK_COMPLETION_SUCCEEDED, "second went on", run_completion_id("rd-second"))
    ]
    assert tools.ends("asked_address") == []
    assert [await waiter_doors.waiter_door(routing.chain_key) for routing in waiting] == [None, None]
    assert not await wired.store.continuation_due_present(wired.fake, "iid-1")
