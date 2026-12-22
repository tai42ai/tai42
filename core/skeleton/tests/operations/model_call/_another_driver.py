"""A run of another driver beside the model call: the bindings it resumes a held model call under, the tool its chained
calls' ends are delivered to, and the held calls it finds."""

from __future__ import annotations

import contextlib
import itertools
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    CallerAskLanding,
    ChainedResume,
    ResumeItem,
    RunEnd,
    SuspendedInteraction,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    get_chained_resume,
    open_nested_run_face,
    reset_chained_resume,
    reset_park_completion,
    reset_resume_continuation_tool,
    set_chained_resume,
    set_park_completion,
    set_resume_continuation_tool,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.interactions.park_adoption import fire_terminal_chain, new_chained_park_key
from tai42_kit.interactions.park_drivers import park_drivers
from tai42_kit.interactions.park_wait import bound_waiter

from tai42_skeleton.interactions.visit import visit
from tai42_skeleton.operations.model_call.names import MODEL_CALL_CHAIN_DELIVERY_TOOL
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._fakes.scripted_chat import ScriptedChatModel
from ...interactions._neutral_driver import NeutralDriver, neutral_driver
from ._asking_platform import AskingPlatform, ask_call, its_run, step, tool_call
from ._rig import DURABLE

DOOR_LANDS = CallerAskLanding(can_land=True, label="chat")
DOOR_ADDRESS = "door_address"
RESUMER_CANNOT_LAND = CallerAskLanding(can_land=False, label="resumer")


def driver_of(name: str) -> NeutralDriver:
    """The park driver of the runs of the driver ``name``, registered on its first use."""
    for driver in park_drivers():
        if isinstance(driver, NeutralDriver) and driver.continuation_tool == f"{name}_resume":
            return driver
    return neutral_driver(f"{name}_resume", namespace=f"{name}:park")


@contextlib.asynccontextmanager
async def a_run_of_another_driver(
    name: str = "other", landing: CallerAskLanding | None = RESUMER_CANNOT_LAND, *, parked: bool = True
) -> AsyncIterator[ChainedResume]:
    """The bindings of a run of the driver ``name`` around a call it chains, declaring ``landing``; the chain's routing.

    Where ``parked``, the run is parked on the chain's key, the run it is nested in waiting for it; else it parks later
    (:meth:`LateParkingRun.park`).
    """
    routing = ChainedResume(delivery_tool=f"{name}_deliver", chain_key=new_chained_park_key(), asked_by=(name,))
    if parked:
        await driver_of(name).park(routing.chain_key, waiter=await bound_waiter(None))
    with its_run(), declare_holder_caller_ask_landing(landing):
        driver, chained = set_resume_continuation_tool(f"{name}_resume"), set_chained_resume(routing)
        try:
            yield routing
        finally:
            reset_chained_resume(chained)
            reset_resume_continuation_tool(driver)


def delivered_to(platform: AskingPlatform, name: str = "other", *, out_of_reach: int = 0) -> list[tuple[str, str, Any]]:
    """Register the delivery tool of the driver ``name``; what the platform admitted to it, in order.

    Each is the chain key fired, the status and the end. The first ``out_of_reach`` fires raise once admitted.
    """
    delivered: list[tuple[str, str, Any]] = []

    async def _deliver(chain_token: str, status: str, result: Any = None) -> str:
        """Take the end of a chained call."""
        await tai42_app.interactions.assert_resume_authorized(chain_token)
        delivered.append((chain_token, status, result))
        if len(delivered) <= out_of_reach:
            raise ConnectionError(f"{name} is out of reach")
        return f"{name} went on"

    platform.app.tools.tool(force=True, name=f"{name}_deliver", meta={TOOL_META_PAUSES: True})(_deliver)
    return delivered


class LateParkingRun:
    """A run of the driver ``name`` that records its park on the call it chained only when :meth:`park` is called;
    ``told`` is what its delivery tool took, in order, each as the status and the end."""

    def __init__(self, platform: AskingPlatform, name: str) -> None:
        self.told: list[tuple[str, Any]] = []
        self._name = name
        platform.app.tools.tool(force=True, name=f"{name}_deliver", meta={TOOL_META_PAUSES: True})(self._deliver)

    async def _deliver(self, chain_token: str, status: str, result: Any = None) -> Any:
        """Take the end of the chained call the run is parked on, and end with it."""
        await tai42_app.interactions.assert_resume_authorized(chain_token)
        self.told.append((status, result))
        return RunEnd(run_delivery_id=f"run-of-{self._name}", result=f"{self._name} went on")

    async def park(self, chain_key: str) -> None:
        """Record the run's park on the call chained under ``chain_key``."""
        await driver_of(self._name).park(chain_key)


@contextlib.contextmanager
def at_door(name: str) -> Iterator[None]:
    """Start what runs inside at the door ``name``, whose end is sent to that door's address."""
    token = set_park_completion(DOOR_ADDRESS, {"door": name})
    try:
        yield
    finally:
        reset_park_completion(token)


def sent_to_doors(platform: AskingPlatform) -> list[tuple[str, str, Any]]:
    """Register the address of every door (:func:`at_door`); what it is sent, in order: the door, the status, the end.

    An end sent again under one completion id is taken once.
    """
    sent: list[tuple[str, str, Any]] = []
    completed: set[str] = set()

    async def _address(door: str, result: Any, status: str, completion_id: str, thread_id: str | None = None) -> None:
        """Take a run's end."""
        tai42_app.interactions.assert_delivery_authorized(completion_id)
        if completion_id not in completed:
            completed.add(completion_id)
            sent.append((door, status, result))

    platform.app.tools.tool(force=True, name=DOOR_ADDRESS)(_address)
    return sent


async def held_call_paused_on(
    platform: AskingPlatform,
    *asked: str,
    output_map: str | None = None,
    holders_map: str | None = None,
    tools: Sequence[str] = ("ask",),
) -> list[str]:
    """A call on thread ``t``, on a door a caller ask lands on, holding a call on ``n`` paused on one step's questions,
    one to each of ``asked``; the questions, in that order.

    Both are saved calls, the held one's result reshaped by ``output_map`` and the holder's by ``holders_map``, where
    one is given. The held one reaches ``tools``.
    """
    fixed = {"tools": list(tools), "thread": "n", "checkpoint_provider": DURABLE}
    await platform.app.preset_manager.register("nested", "model_call", fixed, [], "A call.", output_map=output_map)
    holding = {"tools": ["nested", "ask"], "thread": "t", "checkpoint_provider": DURABLE}
    await platform.app.preset_manager.register(
        "holding", "model_call", holding, [], "A call that holds one.", output_map=holders_map
    )
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    platform.stores.script(step(*(ask_call(f"n{place}", to=to) for place, to in enumerate(asked, 1))))
    with declare_caller_ask_landing(DOOR_LANDS):
        paused = await platform.run("holding", input={"text": "go"})
    assert isinstance(paused, SuspendedInteraction)
    return await questions_of(platform, *(f"n{place}?" for place, _to in enumerate(asked, 1)))


async def register_ask_that_refuses_red(platform: AskingPlatform) -> None:
    """Register the saved ask ``picky``, whose output map refuses the answer ``red``."""
    refuses_red = 'if .answer == "red" then error("no red") else . end'
    await platform.app.preset_manager.register("picky", "ask", {}, [], "Ask.", output_map=refuses_red)


async def held_call_paused_on_an_ask_that_refuses_red(platform: AskingPlatform, to: str, *others: str) -> list[str]:
    """A call on ``t``, on a door a caller ask lands on, holding a call on ``n`` paused on one step's questions: one to
    ``to``, whose output map refuses the answer ``red``, and one to each of ``others``; the questions, in that order."""
    await register_ask_that_refuses_red(platform)
    await platform.saved_call("nested", tools=["picky", "ask"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    plain = [ask_call(f"n{place}", to=other) for place, other in enumerate(others, 2)]
    platform.stores.script(step({**ask_call("n1", to=to), "name": "picky"}, *plain))
    with declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested"])
    return await questions_of(platform, *(f"n{place}?" for place, _to in enumerate((to, *others), 1)))


def holder_out_of_reach(platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, times: int | None = None) -> None:
    """The first ``times`` fires at a model call that holds another raise, every one for ``None``."""
    run_tool, fired = platform.app.tools.run_tool, itertools.count(1)

    async def _run_tool(tool: str, *arguments: Any, **named: Any) -> Any:
        if tool == MODEL_CALL_CHAIN_DELIVERY_TOOL and (times is None or next(fired) <= times):
            raise ConnectionError("the holder is out of reach")
        return await run_tool(tool, *arguments, **named)

    monkeypatch.setattr(platform.app.tools, "run_tool", _run_tool)


async def questions_of(platform: AskingPlatform, *texts: str) -> list[str]:
    """The ids of the questions stored under ``texts``, in that order."""
    stored: dict[str, str] = {}
    for question in await platform.questions():
        state = await platform.store.get_state(platform.redis, question)
        if state is not None:
            stored[state.request.question] = question
    return [stored[text] for text in texts]


class NestedRun:
    """A run of the driver ``other`` two chained calls deep: a call on ``top`` calls a saved call on ``mid``, which
    calls it. It asks a person ``d?``; resumed, it answers ``held``, a held call's question, and waits for that call."""

    def __init__(self, platform: AskingPlatform, held: str) -> None:
        self._platform, self._held = platform, held
        self._captured: ChainedResume | None = None
        for tool in (self.other, self.other_resume, self.other_deliver):
            platform.app.tools.tool(force=True, name=tool.__name__, meta={TOOL_META_PAUSES: True})(tool)

    async def other(self) -> Any:
        """Start the run: it asks."""
        self._captured = get_chained_resume()
        driver = set_resume_continuation_tool("other_resume")
        try:
            return await tai42_app.interactions.ask(
                "d?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1)
            )
        finally:
            reset_resume_continuation_tool(driver)

    async def other_resume(self, interaction_id: str, ask_result: Any, answered_by: str) -> Any:
        """Go on from the answer: answer the held call's question, and wait for the call."""
        captured = set_chained_resume(self._captured)
        try:
            async with a_run_of_another_driver():
                outcome = await visit(
                    target_name="model_call",
                    cancel=[],
                    resume=[ResumeItem(id=self._held, payload="blue")],
                    start=None,
                    extras={},
                )
        finally:
            reset_chained_resume(captured)
        return outcome.suspended

    async def other_deliver(self, chain_token: str, status: str, result: Any = None) -> Any:
        """Take the held call's end, and end with it."""
        await tai42_app.interactions.assert_resume_authorized(chain_token)
        assert self._captured is not None
        return await fire_terminal_chain(self._captured, f"read {result}")

    async def start(self, *, mid_map: str | None = None, top_map: str | None = None) -> str:
        """Start the three runs, each call's result reshaped by its map where given; the question the innermost asks."""
        presets = self._platform.app.preset_manager
        mid = {"tools": ["other"], "thread": "mid", "checkpoint_provider": DURABLE}
        await presets.register("mid", "model_call", mid, [], "The middle call.", output_map=mid_map)
        top = {"tools": ["mid", "ask"], "thread": "top", "checkpoint_provider": DURABLE}
        await presets.register("top", "model_call", top, [], "The outermost call.", output_map=top_map)
        self._platform.stores.script(step(tool_call("mid", input={"text": "go"})))
        self._platform.stores.script(step(tool_call("other")))
        paused = await self._platform.run("top", input={"text": "go"})
        assert isinstance(paused, SuspendedInteraction)
        [question] = await questions_of(self._platform, "d?")
        return question


async def a_starter_left(
    platform: AskingPlatform, *, asks: str, released: bool, delivery_tool: str = "holder_deliver"
) -> str:
    """A run at the door ``starters`` starts a run whose chained calls' ends go to ``delivery_tool``, which holds a call
    paused on one question to ``asks``; the question. Where ``released``, the starter goes on without that run and asks
    a person ``s?``, and a model call that holds the call has released it."""
    holding = ChainedResume(delivery_tool=delivery_tool, chain_key=new_chained_park_key(), asked_by=("holder",))

    async def starter() -> Any:
        """Start the run that holds the call."""
        driver = set_resume_continuation_tool("starter_resume")
        try:
            face = open_nested_run_face()
            chained = set_chained_resume(holding)
            try:
                held = await tai42_app.tools.run_tool("nested", {"input": {"text": "ask"}})
            finally:
                reset_chained_resume(chained)
                reset_resume_continuation_tool(face)
            if not released:
                return held
            if delivery_tool == MODEL_CALL_CHAIN_DELIVERY_TOOL:
                await pause_index().detach([holding.chain_key], expiry_ats=[held.expiry_at])
            later = datetime.now(UTC) + timedelta(days=5)
            return await tai42_app.interactions.ask("s?", mode="async", expiry_at=later)
        finally:
            reset_resume_continuation_tool(driver)

    async def starter_resume(interaction_id: str, ask_result: Any, answered_by: str) -> str:
        """End the starter."""
        return "starter's own end"

    for tool in (starter, starter_resume):
        platform.app.tools.tool(force=True, name=tool.__name__, meta={TOOL_META_PAUSES: True})(tool)
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(ask_call("n1", to=asks)))
    with at_door("starters"), declare_caller_ask_landing(DOOR_LANDS):
        assert isinstance(await platform.run("starter"), SuspendedInteraction)
    [question] = await questions_of(platform, "n1?")
    return question


async def the_starter_ends(platform: AskingPlatform) -> None:
    """Answer the question of the starter that went on (:func:`a_starter_left`), which ends it."""
    [persons] = await questions_of(platform, "s?")
    await platform.answer(persons, "yes")


def read_by(model: ScriptedChatModel) -> tuple[str, Any]:
    """The status and the content of the one tool result the model's first request was sent."""
    [line] = [message for message in model.sent[0] if isinstance(message, ToolMessage)]
    return line.status, line.content


__all__ = [
    "DOOR_LANDS",
    "RESUMER_CANNOT_LAND",
    "LateParkingRun",
    "NestedRun",
    "a_run_of_another_driver",
    "a_starter_left",
    "at_door",
    "delivered_to",
    "driver_of",
    "held_call_paused_on",
    "held_call_paused_on_an_ask_that_refuses_red",
    "holder_out_of_reach",
    "questions_of",
    "read_by",
    "register_ask_that_refuses_red",
    "sent_to_doors",
    "the_starter_ends",
]
