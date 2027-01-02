"""Whose end a door's state updates are evaluated over, where a live run answers another run's question.

The run ``held`` asks, the run ``holder`` answers that question itself and waits for the outcome, and ``held`` asks
again: its second question is stored under the holder's id. Each run's door holds a state binding of its own, which
names the run it belongs to; its updates read that run's end alone, once, and each run ends under its own id.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    DeferredBinding,
    InteractionRequest,
    RunEnd,
    RunEndRecord,
    RunFailed,
    SuspendedInteraction,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.states import StateAttach, StateBinding, StateSubject, StateUpdate
from tai42_contract.template import TemplatedText
from tai42_contract.tools import DeliveryAddress, RunDelivery, run_delivery, tool_call_frame

from tai42_skeleton.app.facets.interactions import InteractionsFacet
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions.ask.park import resolve_async_continuation
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.run_completion import run_completion_id
from tai42_skeleton.tools.door_run import door_run
from tai42_skeleton.tools.state_binding import run_attaches

from .._fakes.jq_owner_views import serve_owner_views
from .._fakes.settled_attaches import settled
from .._interactions_store import configure_interactions_store
from ..tools._fake_states_facet import fake_app
from ._continuation_support import bind_identity_without_authentication, make_wired, seed_due
from .test_deferred_output_stages import _Tools
from .test_run_end import _WrittenStates

HELD, HOLDER = "held", "holder"

facet = InteractionsFacet(Mock(spec=TaiMCP))


_SUBJECT = StateSubject(target_kind="agent", target_name="assistant", kind="thread", key="t")


def _closes(run: str) -> StateBinding:
    """A binding that closes ``run`` with the end it reads, and refuses one that is closed."""
    program = f'if $record.{run} then error("closed already") else [{{op: "set", path: ["{run}"], value: .}}] end'
    return StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=_SUBJECT.model_dump_json()),
                updates=[StateUpdate(jq=TemplatedText(content=program))],
            )
        ]
    )


class _Runs:
    """The two runs over the real question store and drive, and the record their doors' updates write."""

    def __init__(self, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
        self.wired = wired
        self.states = _WrittenStates()
        self.app = fake_app(self.states)
        self.resumed: Callable[[], Awaitable[Any]] | None = None
        runs = self

        class _Resuming(_Tools):
            async def run_tool(
                self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, continues_chain: Any = None
            ) -> Any:
                await super().run_tool(key, arguments)
                if key != "resume_tool":
                    return None
                assert runs.resumed is not None
                return await runs.resumed()

        self.tools = _Resuming({})
        monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=self.tools, interactions=facet))
        monkeypatch.setattr("tai42_skeleton.app.instance._app", self.app)

    @property
    def writes(self) -> list[tuple[str | None, Any]]:
        """Each state write: the door that made it and the value it set."""
        return [(origin.consumer, ops[0]["value"]) for _state, _subject, ops, _op_id, origin in self.states.apply_calls]

    @property
    def delivered(self) -> list[tuple[str, Any]]:
        """Each end fired at an address: its completion id and its value."""
        return [(fire["completion_id"], fire["result"]) for fire in self.tools.arguments_of("deliver_tool")]

    async def ask(self) -> tuple[RunEndRecord, InteractionRequest]:
        """Ask as the run in force: the record its park keeps and the question as it is stored."""
        identity = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
        driver = set_resume_continuation_tool("resume_tool")
        try:
            record = facet.capture_run_end_record()
            parked = await ask("more?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1))
        finally:
            reset_resume_continuation_tool(driver)
            reset_execution_identity(identity)
        assert isinstance(parked, SuspendedInteraction)
        state = await self.wired.store.get_state(self.wired.fake, parked.interaction_id)
        assert state is not None
        return record, state.request

    async def started(self, run: str, binding: StateBinding | None, body: Callable[[], Awaitable[Any]]) -> Any:
        """Start ``run`` at a door of its own holding ``binding``; its ``body`` parks."""
        with tool_call_frame(), run_delivery(RunDelivery(run, DeliveryAddress(tool="deliver_tool", context=None))):
            async with door_run(self.app, run_attaches(binding, owner="alice"), {}, run, run_delivery_id=run) as door:
                result = await body()
                door.observe_park()
        return result

    async def answered(
        self, question: InteractionRequest, resumed: Callable[[], Awaitable[Any]], *, live: bool = False
    ) -> Any:
        """Answer ``question``, its run's continuation being ``resumed``; ``live`` says the answerer waits."""
        self.resumed = resumed
        await seed_due(self.wired.store, self.wired.fake, question.interaction_id)
        return await continuation_module.drive_and_deliver(
            self.wired.store,
            identity="svc-key",
            fingerprint="fp-1",
            tool="resume_tool",
            interaction_id=question.interaction_id,
            answer="go",
            answered_by="alice",
            reply_to_medium_message_id=None,
            params=None,
            park_context=None,
            resumer_context=None,
            park_asked_by=("main",),
            delivery=question.delivery,
            run_delivery_id=question.run_delivery_id,
            candidates=None,
            receives_outcome=live,
            deferred_binding=question.deferred_binding,
        )

    async def ended(self, record: RunEndRecord, result: Any) -> Any:
        """``result``, the end of the run of ``record``, settled as that run's."""
        with facet.run_end_record_bound(record):
            return await facet.settle_run_end(result)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> _Runs:
    configure_interactions_store(monkeypatch)
    bind_identity_without_authentication(monkeypatch)
    return _Runs(make_wired(monkeypatch, fake_redis, fake_client_ctx), monkeypatch)


async def _answered_live(
    runs: _Runs, held_binding: StateBinding | None, *, binds_a_record: bool = True
) -> tuple[RunEndRecord, RunEndRecord, InteractionRequest]:
    """The records of the held run and its holder, and the question the held run asks once its holder answered it."""
    record, first = await runs.started(HELD, held_binding, runs.ask)
    asked: list[tuple[RunEndRecord, InteractionRequest]] = []

    async def _asks_again() -> Any:
        if binds_a_record:
            with facet.run_end_record_bound(record):
                asked.append(await runs.ask())
        else:
            asked.append(await runs.ask())
        return SuspendedInteraction(interaction_id=asked[0][1].interaction_id)

    async def _holds() -> RunEndRecord:
        await runs.answered(first, _asks_again, live=True)
        driver = set_resume_continuation_tool("resume_tool")
        try:
            return facet.capture_run_end_record()
        finally:
            reset_resume_continuation_tool(driver)

    of_the_holder = await runs.started(HOLDER, _closes(HOLDER), _holds)
    [(again, second)] = asked
    return again, of_the_holder, second


async def test_a_held_run_s_updates_read_its_own_end_and_never_its_holders(runs: _Runs) -> None:
    held, holder, question = await _answered_live(runs, _closes(HELD))

    async def _both_end() -> Any:
        end = await runs.ended(held, "held's end")
        return RunEnd(run_delivery_id=HOLDER, result=await runs.ended(holder, f"holder read {end}"))

    await runs.answered(question, _both_end)

    assert runs.writes == [(f"door:{HELD}", "held's end")]
    assert runs.delivered == [(run_completion_id(HOLDER), "holder read held's end")]


async def test_a_held_run_that_fails_has_no_update_made_from_its_holders_end(runs: _Runs) -> None:
    held, holder, question = await _answered_live(runs, _closes(HELD))

    async def _the_holder_goes_on() -> Any:
        failed = await runs.ended(held, RunFailed(outcome={"why": "no"}))
        assert isinstance(failed, RunFailed)
        return RunEnd(run_delivery_id=HOLDER, result=await runs.ended(holder, "handled"))

    await runs.answered(question, _the_holder_goes_on)

    assert runs.writes == []


@pytest.mark.parametrize("binds_a_record", [True, False], ids=["by-its-record", "by-no-record"])
async def test_a_held_run_whose_door_has_no_binding_makes_none_of_its_holders_updates(
    runs: _Runs, binds_a_record: bool
) -> None:
    held, _holder, question = await _answered_live(runs, None, binds_a_record=binds_a_record)

    async def _ends() -> Any:
        if not binds_a_record:
            return "held's end"
        return RunEnd(run_delivery_id=held.run_delivery_id, result=await runs.ended(held, "held's end"))

    await runs.answered(question, _ends)

    assert question.deferred_binding is None
    assert runs.writes == []


async def test_a_bare_end_of_a_held_run_is_written_once_under_the_run_its_binding_names(runs: _Runs) -> None:
    """The end is settled by its record and, delivered again, handed back bare for the platform to settle."""
    held, _holder, question = await _answered_live(runs, _closes(HELD))

    async def _settled() -> Any:
        return RunEnd(run_delivery_id=HELD, result=await runs.ended(held, "held's end"))

    async def _bare() -> Any:
        return "held's end"

    await runs.answered(question, _settled)
    await runs.answered(question, _bare)

    assert question.run_delivery_id == HOLDER
    assert runs.writes == [(f"door:{HELD}", "held's end")]


async def test_a_held_run_its_holder_leaves_ends_under_its_own_id(runs: _Runs) -> None:
    record, first = await runs.started(HELD, _closes(HELD), runs.ask)
    asked: list[tuple[RunEndRecord, InteractionRequest]] = []

    async def _asks_again() -> Any:
        with facet.run_end_record_bound(record):
            asked.append(await runs.ask())
        return SuspendedInteraction(interaction_id=asked[0][1].interaction_id)

    async def _leaves_it_and_asks() -> None:
        await runs.answered(first, _asks_again, live=True)
        asked.append(await runs.ask())

    await runs.started(HOLDER, _closes(HOLDER), _leaves_it_and_asks)

    for (own, question), end in zip(asked, ("held's end", "holder's end"), strict=True):

        async def _ends(own: RunEndRecord = own, end: str = end) -> Any:
            return RunEnd(run_delivery_id=own.run_delivery_id, result=await runs.ended(own, end))

        await runs.answered(question, _ends)

    assert runs.delivered == [
        (run_completion_id(HELD), "held's end"),
        (run_completion_id(HOLDER), "holder's end"),
    ]
    assert runs.writes == [(f"door:{HELD}", "held's end"), (f"door:{HOLDER}", "holder's end")]


@pytest.mark.parametrize("settles_by_its_record", [True, False], ids=["settled", "bare"])
@pytest.mark.parametrize("asks_twice", [False, True], ids=["once", "twice"])
async def test_a_call_of_a_held_run_driven_with_no_record_bound_is_recorded_as_that_run_s(
    runs: _Runs, asks_twice: bool, settles_by_its_record: bool
) -> None:
    """The held run goes on after the takeover with no record bound; a call it makes asks, driven by its own record."""
    held, first = await runs.started(HELD, _closes(HELD), runs.ask)
    calls: list[tuple[RunEndRecord, InteractionRequest]] = []

    async def _the_call_asks() -> Any:
        calls.append(await runs.ask())
        return SuspendedInteraction(interaction_id=calls[-1][1].interaction_id)

    async def _the_call_asks_again() -> Any:
        with facet.run_end_record_bound(calls[0][0]):
            return await _the_call_asks()

    async def _holds() -> None:
        await runs.answered(first, _the_call_asks, live=True)

    async def _ends() -> Any:
        if not settles_by_its_record:
            return "held's end"
        return RunEnd(run_delivery_id=HELD, result=await runs.ended(held, "held's end"))

    await runs.started(HOLDER, None, _holds)
    if asks_twice:
        await runs.answered(calls[0][1], _the_call_asks_again)
    await runs.answered(calls[-1][1], _ends)

    assert {record.run_delivery_id for record, _question in calls} == {HELD}
    assert calls[0][1].run_delivery_id == HOLDER
    assert [question.deferred_binding for _record, question in calls] == [
        DeferredBinding(attaches=settled(_closes(HELD), _SUBJECT), run_input={}, door_id=HELD, run_delivery_id=HELD)
    ] * len(calls)
    assert runs.writes == [(f"door:{HELD}", "held's end")]


async def test_a_waiting_run_s_updates_compose_in_the_view_of_the_owner_it_started_under(runs: _Runs) -> None:
    serve_owner_views(alice='def whose: "alice";')
    program = '[{op: "set", path: ["whose"], value: whose}]'
    [attach] = _closes(HELD).states
    names_its_owner = StateBinding(
        states=[attach.model_copy(update={"updates": [StateUpdate(jq=TemplatedText(content=program))]})]
    )
    _record, question = await runs.started(HELD, names_its_owner, runs.ask)

    async def _ends() -> str:
        return "the end"

    await runs.answered(question, _ends)

    assert runs.writes == [(f"door:{HELD}", "alice")]


async def test_the_updates_read_the_input_as_it_stood_at_the_ask(runs: _Runs) -> None:
    """The dispatch takes the argument that chooses a connection out of the input once the door's span is open."""
    program = '[{op: "set", path: ["read"], value: $input}]'
    [attach] = _closes(HELD).states
    reads = StateBinding(
        states=[attach.model_copy(update={"updates": [StateUpdate(jq=TemplatedText(content=program))]})]
    )
    run_input: dict[str, Any] = {"x": 1, "connection": "c-1"}
    with tool_call_frame(), run_delivery(RunDelivery(HELD, None)):
        async with door_run(
            runs.app, run_attaches(reads, owner="alice"), run_input, HELD, run_delivery_id=HELD
        ) as door:
            del run_input["connection"]
            _record, question = await runs.ask()
            run_input["x"] = 2
            door.observe_park()

    async def _ends() -> str:
        return "the end"

    await runs.answered(question, _ends)

    assert runs.states.record == {"read": {"x": 1}}


async def test_the_input_an_ask_captured_is_its_own_before_the_question_is_stored(runs: _Runs) -> None:
    run_input: dict[str, Any] = {"x": 1}
    identity = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
    driver = set_resume_continuation_tool("resume_tool")
    try:
        with tool_call_frame(), run_delivery(RunDelivery(HELD, None)):
            async with door_run(
                runs.app, run_attaches(_closes(HELD), owner="alice"), run_input, HELD, run_delivery_id=HELD
            ) as door:
                captured = resolve_async_continuation().deferred_binding
                run_input["x"] = 2
                door.observe_park()
    finally:
        reset_resume_continuation_tool(driver)
        reset_execution_identity(identity)

    assert captured is not None
    assert captured.run_input == {"x": 1}


async def test_an_ask_under_an_input_json_cannot_hold_is_refused(runs: _Runs) -> None:
    run_input: dict[str, Any] = {}
    with tool_call_frame(), run_delivery(RunDelivery(HELD, None)):
        async with door_run(
            runs.app, run_attaches(_closes(HELD), owner="alice"), run_input, HELD, run_delivery_id=HELD
        ) as door:
            run_input["at"] = datetime.now(UTC)
            with pytest.raises(TypeError, match="datetime is not JSON serializable"):
                await runs.ask()
            door.observe_park()


async def test_a_door_with_no_run_applies_its_updates_live_and_an_ask_below_it_is_a_run_of_its_own(runs: _Runs) -> None:
    """A door that continues an empty call chain starts no run; a dispatch below it starts one."""
    with tool_call_frame(name="reacts", continues_chain=()):
        async with door_run(
            runs.app, run_attaches(_closes(HOLDER), owner="alice"), {}, HOLDER, run_delivery_id=None
        ) as door:
            with tool_call_frame(name="asks"):
                _record, question = await runs.ask()
            door.observe("reacted")
    assert question.deferred_binding is None
    resumed: list[str] = []

    async def _ends() -> str:
        resumed.append("asks")
        return "the end"

    await runs.answered(question, _ends)

    assert resumed == ["asks"]
    assert runs.states.record == {HOLDER: "reacted"}
