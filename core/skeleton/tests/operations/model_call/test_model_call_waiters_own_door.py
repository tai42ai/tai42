"""Each run that waited for a held call goes on as itself once it is told the end: its end goes to its own door, once,
its caller's questions land as the run holding it declared, and it is about whom its own door says."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    CallerAskLanding,
    DeferredBinding,
    RunFailed,
    RunIdentityUnboundError,
    SuspendedInteraction,
    current_caller_ask_landing,
    declare_caller_ask_landing,
    deferred_binding_scope,
)
from tai42_contract.states.binding import StateBinding
from tai42_contract.tools import TOOL_META_PAUSES, tool_call_frame
from tai42_kit.interactions.park_index import ParkIndex
from tai42_kit.interactions.park_waited import open_questions_behind
from tai42_kit.utils.state_context import current_state_context
from tests.tools._answer_cases import nested_lists

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.authz.execution_identity import capture_fire_identity
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.interactions import waiter_frame as waiter_frame_module
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.utils.finite_json import UnstorableJsonError

from ..._fakes.access_control_gate import set_access_control
from ..._fakes.scripted_chat import ScriptedChatModel, answer
from ..._fakes.settled_attaches import settled
from ._another_driver import (
    DOOR_LANDS,
    LateParkingRun,
    a_run_of_another_driver,
    at_door,
    delivered_to,
    held_call_paused_on,
    questions_of,
    sent_to_doors,
)
from ._asking_platform import PERSON, AskingPlatform, ask_call, asking_platform, step, subject_context, tool_call
from ._rig import DURABLE

_HOLDER_LANDS = CallerAskLanding(can_land=True, label="holder")
_NAMES_NO_KEY = "the continuation door's identity cannot be bound: it names no key"

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _wait_beside(platform: AskingPlatform, question: str, name: str, door: str) -> None:
    """A run of the driver ``name`` started at ``door`` answers ``question`` and waits for the call that asked it."""
    with at_door(door):
        async with a_run_of_another_driver(name):
            await platform.resume(question, "blue")


@pytest.mark.parametrize("out_of_reach", [0, 1], ids=["told-at-once", "one-told-again"])
async def test_every_run_that_waited_ends_at_its_own_door_once(platform: AskingPlatform, out_of_reach: int) -> None:
    sent = sent_to_doors(platform)
    delivered_to(platform, "first")
    second = delivered_to(platform, "second", out_of_reach=out_of_reach)
    with at_door("holders"):
        one, two, persons = await held_call_paused_on(platform, "caller", "caller", "user")
    await _wait_beside(platform, one, "first", "ones")
    await _wait_beside(platform, two, "second", "twos")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("holder's own end"))

    if not out_of_reach:
        await platform.answer(persons, "round")
    else:
        with pytest.raises(ConnectionError):
            await platform.answer(persons, "round")
        assert ("twos", "succeeded", "second went on") not in sent
        await platform.redeliver_resume(persons)

    assert len(second) == 1 + out_of_reach
    assert sorted(sent) == [
        ("holders", "succeeded", "holder's own end"),
        ("ones", "succeeded", "first went on"),
        ("twos", "succeeded", "second went on"),
    ]


async def test_a_run_whose_door_the_store_cannot_read_back_is_refused_as_it_would_wait_and_the_call_goes_on(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    told = delivered_to(platform, "first")
    with at_door("holders"):
        one, persons = await held_call_paused_on(platform, "caller", "user")
    deep = DeferredBinding(
        attaches=settled(StateBinding.model_validate({"states": [{"state": "s"}]})),
        run_input={"x": nested_lists(230)},
        door_id="ones",
        run_delivery_id="run-of-first",
    )

    with (
        deferred_binding_scope(deep),
        pytest.raises(UnstorableJsonError, match=r"^the door of the run that waits on '.*' cannot be stored and read"),
    ):
        await _wait_beside(platform, one, "first", "ones")
    assert len(await platform.waiting_on(persons)) == 1

    await platform.redeliver_resume(one)
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("holder's own end"))
    await platform.answer(persons, "round")

    assert (told, sent) == ([], [("holders", "succeeded", "holder's own end")])


async def test_a_waiter_whose_identity_is_refused_ends_failed_where_it_is_about_and_its_address_hears_nothing(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = sent_to_doors(platform)
    with at_door("starters"):
        [persons] = await held_call_paused_on(platform, "user")
    holder = platform.stores.script(answer("nested done"))

    def _refused(*_args: Any) -> Any:
        raise IdentityBindError(door="continuation", cause="its key is gone")

    monkeypatch.setattr(waiter_frame_module, "continuation_frame", _refused)
    await platform.answer(persons, "blue")

    text = "the continuation door's identity cannot be bound: its key is gone"
    assert await platform.waiting_outcomes() == [("failed", {"tai42:identity_unbound": text})]
    assert (sent, await platform.live_steps("t"), len(holder.sent)) == ([], [], 1)
    assert not await platform.store.continuation_due_present(platform.redis, persons)
    await platform.redeliver_due()
    assert len(await platform.ends("t")) == 1


def _look(platform: AskingPlatform, **registration: Any) -> list[str | None]:
    """Register the tool ``look``; who each run of it acts as, in order."""
    ran_as: list[str | None] = []

    def look() -> str:
        """Note who the run acts as."""
        ran_as.append(capture_fire_identity()[0])
        return "seen"

    platform.app.tools.tool(force=True, name="look", **registration)(look)
    return ran_as


async def _woken_without_identity(platform: AskingPlatform, *, door_held: bool) -> tuple[str, ScriptedChatModel]:
    """A call on ``t`` waiting for a held call paused on a person's question, whose door is gone, or where
    ``door_held`` names no identity; the question, and the model the call goes on with: it looks, then asks."""
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1")))
    with at_door("starters"), declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(
            input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested", "ask", "look"]
        )
    [persons] = await questions_of(platform, "n1?")
    [waiter] = await platform.waiting_on(persons)
    door = await platform.store.read_waiter_door(platform.redis, waiter.chain_key)
    assert door is not None
    await platform.store.drop_waiter_door(platform.redis, waiter.chain_key)
    if door_held:
        nobodys = door.model_copy(update={"identity": None, "fingerprint": None})
        await platform.store.add_waiter_door(platform.redis, waiter.chain_key, nobodys, 900)
    platform.stores.script(answer("nested done"))
    return persons, platform.stores.script(step(tool_call("look")), step(ask_call("late")))


@pytest.mark.parametrize("door_held", [False, True], ids=["no-door", "door-without-identity"])
async def test_a_waiter_that_names_no_identity_ends_failed_and_runs_nothing_with_access_control_on(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, door_held: bool
) -> None:
    sent = sent_to_doors(platform)
    ran_as = _look(platform)
    persons, model = await _woken_without_identity(platform, door_held=door_held)

    set_access_control(monkeypatch, enable=True)
    await platform.answer(persons, "blue")
    set_access_control(monkeypatch, enable=False)

    assert (model.sent, ran_as, sent) == ([], [], [])
    [end] = await platform.ends("t")
    assert isinstance(end.value, RunFailed)
    assert end.value.outcome["error"] == _NAMES_NO_KEY
    failed = [("failed", {"tai42:identity_unbound": _NAMES_NO_KEY})]
    assert await platform.waiting_outcomes() == (failed if door_held else [])
    assert (await platform.live_steps("t"), await platform.standing()) == ([], [])


@pytest.mark.parametrize("door_held", [False, True], ids=["no-door", "door-without-identity"])
async def test_a_waiter_that_names_no_identity_goes_on_as_the_deployment_and_asks_with_access_control_off(
    platform: AskingPlatform, door_held: bool
) -> None:
    ran_as = _look(platform)
    persons, _model = await _woken_without_identity(platform, door_held=door_held)

    await platform.answer(persons, "blue")

    assert ran_as == [DEPLOYMENT_IDENTITY.user_id]
    assert await questions_of(platform, "late?") == await platform.standing()
    [end] = await platform.ends("t")
    assert isinstance(end.value, SuspendedInteraction)


@pytest.mark.parametrize(
    ("tool", "arguments", "registration"),
    [
        ("look", {}, {}),
        ("look", {}, {"tier": "fenced"}),
        ("model_call", {"input": {"text": "go"}}, {}),
    ],
    ids=["plain-tool", "fenced-tool", "model-call"],
)
async def test_nothing_a_run_with_no_door_starts_is_run_with_access_control_on(
    platform: AskingPlatform,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    arguments: dict[str, Any],
    registration: dict[str, Any],
) -> None:
    ran_as = _look(platform, **registration)
    model = platform.stores.script(answer("done"))
    set_access_control(monkeypatch, enable=True)

    with subject_context(), tool_call_frame(), pytest.raises(RunIdentityUnboundError, match="it names no key"):
        async with waiter_frame_module.door_frame(None):
            await platform.app.tools.run_tool(tool, arguments)

    assert (ran_as, model.sent) == ([], [])


async def test_an_end_a_receiver_took_is_told_a_late_waiter_and_not_the_door_of_the_call(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    late = LateParkingRun(platform, "late")
    platform.stores.script(step(ask_call("q1", to="caller"), ask_call("q2", to="caller")))
    with at_door("starters"), declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="c", checkpoint_provider=DURABLE, tools=["ask"])
    one, two = await questions_of(platform, "q1?", "q2?")
    with at_door("ones"):
        async with a_run_of_another_driver("late", parked=False) as routing:
            await platform.resume(one, "blue")
    platform.stores.script(answer("the call's end"))

    with at_door("receivers"):
        outcome = await platform.resume(two, "round")
    assert (outcome.kind, outcome.result) == ("result", "the call's end")
    await late.park(routing.chain_key)
    await platform.redeliver_due()

    assert late.told == [("succeeded", "the call's end")]
    assert sent == [("ones", "succeeded", "late went on")]
    assert not await platform.store.continuation_due_present(platform.redis, two)


@pytest.mark.parametrize("holders", [_HOLDER_LANDS, None], ids=["holder-declared", "none-declared"])
async def test_a_held_run_told_its_end_asks_its_caller_as_its_holder_declared_else_as_its_door(
    platform: AskingPlatform, holders: CallerAskLanding | None
) -> None:
    delivered = delivered_to(platform, "outer")
    landings: list[CallerAskLanding | None] = []

    def look() -> str:
        """Note where a caller ask would land."""
        landings.append(current_caller_ask_landing())
        return "seen"

    platform.app.tools.tool(force=True, name="look")(look)
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1")))
    async with a_run_of_another_driver("outer", holders):
        with declare_caller_ask_landing(DOOR_LANDS):
            await platform.run(
                input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested", "ask", "look"]
            )
    [persons] = await questions_of(platform, "n1?")
    platform.stores.script(answer("nested done"))
    platform.stores.script(step(tool_call("look")), step(ask_call("late", to="caller")))

    await platform.answer(persons, "blue")

    assert landings == [holders or DOOR_LANDS]
    assert await questions_of(platform, "late?") == await platform.standing()
    assert delivered == []


async def test_a_run_merged_while_it_waits_is_about_the_person_it_was_merged_into(platform: AskingPlatform) -> None:
    with at_door("holders"):
        callers, persons = await held_call_paused_on(platform, "caller", "user")
    sent_to_doors(platform)
    about: list[Any] = []

    async def _about(chain_token: str, status: str, result: Any = None) -> str:
        """Note whom the run is about."""
        await tai42_app.interactions.assert_resume_authorized(chain_token)
        context = current_state_context()
        assert context is not None
        assert context.candidates is not None
        about.append(context.candidates.by_kind["person"])
        return "went on"

    platform.app.tools.tool(force=True, name="other_deliver", meta={TOOL_META_PAUSES: True})(_about)
    async with a_run_of_another_driver():
        await platform.resume(callers, "blue")
    await platform.store.rekey_subject(platform.redis, kind="person", old_key=PERSON, new_key="merged")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("holder's own end"))

    await platform.answer(persons, "round")

    assert about == ["merged"]


async def test_the_open_question_behind_a_waiting_call_is_the_one_its_held_run_asks_now(
    platform: AskingPlatform,
) -> None:
    later = datetime.now(UTC) + timedelta(hours=9)
    [first] = await held_call_paused_on(platform, "user")
    [holder] = await platform.waiting_on(first)
    entry = await pause_index().read_entry(holder.chain_key)
    assert entry is not None
    waiting = ParkIndex.entry_coordinates(entry)
    assert (await open_questions_behind(pause_index(), *waiting)).ids == (first,)
    platform.stores.script(step(ask_call("again", expiry_at=later)))

    await platform.answer(first, "blue")

    [again] = await questions_of(platform, "again?")
    behind = await open_questions_behind(pause_index(), *waiting)
    assert behind.ids == (again,)
    assert behind.deadline == later
