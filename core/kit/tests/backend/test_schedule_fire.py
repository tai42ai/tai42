"""The schedule door: ``fire_schedule_door``, the one mechanism every scheduled fire drives through.

The fire's subject context is deposited around the run, the fire is handed to its tool through the hand-over, and
the door-layer binding is handed to ``visit`` (never an ambient deposit).
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.interactions import ParkedEntry
from tai42_contract.interactions.door_contract import ParkableDoorMixin
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateSubject
from tai42_contract.template import TemplatedText
from tai42_contract.tools import RetryLevel

from tai42_kit.backend import fire_schedule_door, fire_schedule_input
from tai42_kit.backend.schedule_fire import ScheduleExpressionError
from tai42_kit.backend.testing import StoredTemplates
from tai42_kit.interactions.start_program import StartProgramError
from tai42_kit.utils.data import JqEvaluationError
from tai42_kit.utils.data.jq_library_provider import current_library
from tai42_kit.utils.data.jq_library_testing import BrokenLibrary, OwnerViews, provider_bound
from tai42_kit.utils.state_context import current_state_context

from .job_fakes import FakeJobInteractions

_SUBJECT = {"target_kind": "tool", "target_name": "assistant", "kind": "person", "key": "p-1"}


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
                offload_sync=offload_sync,
                extras=dict(extras or {}),
                raise_failed_result=raise_failed_result,
                context=current_state_context(),
            )
        )
        return {"ran": key}


class _FakeApp:
    def __init__(self) -> None:
        self.storage = SimpleNamespace(resource_manager=StoredTemplates())
        self.tools = _FakeTools()
        self.interactions = FakeJobInteractions()


@pytest.fixture
def app() -> Iterator[_FakeApp]:
    fake = _FakeApp()
    with tai42_app.bound(fake):
        yield fake


async def test_fire_schedule_door_hands_the_fire_to_its_tool_through_the_hand_over(app: _FakeApp) -> None:
    subject = StateSubject.model_validate(_SUBJECT)
    outcome = await fire_schedule_door(
        "greet",
        {"m": "hi"},
        subject=subject,
        state_binding=None,
        binding_owner=None,
        contract=None,
        retry=RetryLevel.NEVER_REACHED,
        receives_outcome=True,
    )
    assert outcome.kind == "result"
    assert [(fire.target_name, fire.receives_outcome) for fire in app.interactions.tool_hand_overs] == [("greet", True)]
    call = app.interactions.visit_calls[0]
    assert call.target_name == "greet"
    assert call.receives_outcome is True
    # The base arguments are dispatched, under the deposited schedule subject context.
    run = app.tools.calls[0]
    assert run.key == "greet"
    assert run.arguments == {"m": "hi"}
    assert run.context is not None
    assert run.context.door == "schedule"
    assert run.context.thread is None
    assert run.context.candidates.by_kind == {"person": "p-1"}


@pytest.mark.parametrize("receives_outcome", [False, True], ids=["worker-fire", "run-once-create"])
async def test_only_a_fire_no_live_receiver_reads_has_a_failed_call_s_result_raised(
    app: _FakeApp, receives_outcome: bool
) -> None:
    await fire_schedule_door(
        "greet",
        {"m": "hi"},
        subject=None,
        state_binding=None,
        binding_owner=None,
        contract=None,
        retry=RetryLevel.NEVER_REACHED,
        receives_outcome=receives_outcome,
    )
    assert [run.raise_failed_result for run in app.tools.calls] == [not receives_outcome]


async def test_fire_schedule_door_start_expr_replaces_kwargs(app: _FakeApp) -> None:
    subject = StateSubject.model_validate(_SUBJECT)
    contract = ParkableDoorMixin(start_expr=TemplatedText(content="{greeting: .m}"))
    await fire_schedule_door(
        "greet",
        {"m": "hi"},
        subject=subject,
        state_binding=None,
        binding_owner=None,
        contract=contract,
        retry=RetryLevel.NEVER_REACHED,
        receives_outcome=False,
    )
    assert app.tools.calls[0].arguments == {"greeting": "hi"}
    assert app.interactions.visit_calls[0].receives_outcome is False


async def test_fire_schedule_door_binds_parked_with_no_null_keys(app: _FakeApp) -> None:
    # A parked entry's unset optional fields are ABSENT from ``$parked``, never null-valued keys:
    # the door binds the one compact shape.
    async def _parked(context: Any) -> list[Any]:
        return [ParkedEntry(id="i-1", status="asking")]

    app.interactions.list_parked_for = _parked  # type: ignore[method-assign]
    subject = StateSubject.model_validate(_SUBJECT)
    contract = ParkableDoorMixin(
        start_expr=TemplatedText(content="{nulls: [$parked[0] | to_entries[] | select(.value == null) | .key]}")
    )
    await fire_schedule_door(
        "greet",
        {"m": "hi"},
        subject=subject,
        state_binding=None,
        binding_owner=None,
        contract=contract,
        retry=RetryLevel.NEVER_REACHED,
        receives_outcome=False,
    )
    assert app.tools.calls[0].arguments == {"nulls": []}


@pytest.mark.parametrize(
    ("program", "words"),
    [('"text"', "start_expr must yield an object or null, got str"), ('error("boom")', "boom"), ("{", "syntax error")],
    ids=["another-shape", "raises", "does-not-compile"],
)
async def test_a_schedule_s_own_failing_expression_is_the_schedule_s_failure_with_nothing_started(
    app: _FakeApp, program: str, words: str
) -> None:
    contract = ParkableDoorMixin(start_expr=TemplatedText(content=program))
    with pytest.raises(ScheduleExpressionError, match=words) as caught:
        await fire_schedule_door(
            "greet",
            {"m": "hi"},
            subject=None,
            state_binding=None,
            binding_owner=None,
            contract=contract,
            retry=RetryLevel.NEVER_REACHED,
            receives_outcome=True,
        )
    assert error_kind(caught.value) is ErrorKind.BAD_INPUT
    assert app.tools.calls == []


async def test_a_tool_s_own_failing_expression_propagates_as_the_tool_raised_it(
    app: _FakeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _failing(key: str, arguments: Any, **kwargs: Any) -> Any:
        raise JqEvaluationError("the tool's own")

    monkeypatch.setattr(app.tools, "run_tool", _failing)
    with pytest.raises(JqEvaluationError, match="the tool's own"):
        await fire_schedule_door(
            "greet",
            {"m": "hi"},
            subject=None,
            state_binding=None,
            binding_owner=None,
            contract=None,
            retry=RetryLevel.NEVER_REACHED,
            receives_outcome=True,
        )


# -- the view of the jq library a fire's programs compose in -------------------------------------------

_CONTRACT = ParkableDoorMixin(start_expr=TemplatedText(content="{text: whose}"))
_VIEWS = {"alice": 'def whose: "alice\'s";', "bob": 'def whose: "bob\'s";'}


async def _fire_tool(binding_owner: str | None, contract: ParkableDoorMixin | None = _CONTRACT) -> None:
    await fire_schedule_door(
        "greet",
        {"m": "hi"},
        subject=None,
        state_binding=None,
        binding_owner=binding_owner,
        contract=contract,
        retry=RetryLevel.NEVER_REACHED,
        receives_outcome=True,
    )


async def _fire_input(binding_owner: str | None, contract: ParkableDoorMixin | None = _CONTRACT) -> None:
    await fire_schedule_input(
        "agent",
        "helper",
        SessionInput(text="hi"),
        schedule=None,
        input_id="i-1",
        subject=None,
        state_binding=None,
        binding_owner=binding_owner,
        contract=contract,
    )


@pytest.mark.parametrize(
    ("binding_owner", "whose"), [("alice", "alice's"), (None, "bob's")], ids=["the-schedule-s-owner", "the-caller"]
)
@pytest.mark.usefixtures("acting_bob")
async def test_a_fire_s_programs_compose_in_the_view_of_whose_they_are(
    app: _FakeApp, binding_owner: str | None, whose: str
) -> None:
    with provider_bound(OwnerViews(**_VIEWS)):
        await _fire_tool(binding_owner)
        await _fire_input(binding_owner)
    assert app.tools.calls[0].arguments == {"text": whose}
    assert app.interactions.handed_over[0][0].built == {"text": whose}


@pytest.mark.usefixtures("acting_bob")
async def test_a_started_tool_runs_in_no_view_of_the_schedule_s(app: _FakeApp, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _composing(key: str, arguments: Any, **kwargs: Any) -> Any:
        await current_library()

    monkeypatch.setattr(app.tools, "run_tool", _composing)
    with provider_bound(OwnerViews(**_VIEWS)), pytest.raises(RuntimeError, match="no view of the jq library is bound"):
        await _fire_tool("alice")


@pytest.mark.parametrize("contract", [None, ParkableDoorMixin()], ids=["no-contract", "no-program"])
async def test_a_library_that_does_not_build_fails_only_the_fires_that_run_a_program(
    app: _FakeApp, contract: ParkableDoorMixin | None
) -> None:
    with provider_bound(BrokenLibrary()):
        await _fire_tool("alice", contract)
        await _fire_input("alice", contract)
        with pytest.raises(ScheduleExpressionError, match="in a cycle"):
            await _fire_tool("alice")
        with pytest.raises(StartProgramError, match="in a cycle"):
            await _fire_input("alice")
    assert (len(app.tools.calls), len(app.interactions.handed_over)) == (1, 1)


def test_the_schedule_door_declaration() -> None:
    from tai42_kit.backend.schedule_fire import SCHEDULE_DOOR

    assert SCHEDULE_DOOR.model_dump(mode="json") == {
        "name": "schedule",
        "identity": "record",
        "thread": "session",
        "may_start": ["tool-run", "model-call"],
        "studio_page": "scheduling",
        "owner": "tai42_kit.backend.schedule_fire",
    }
