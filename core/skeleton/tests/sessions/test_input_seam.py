"""The input seam's refusals before any write: no door context, a door the registry does not hold, an empty input."""

from __future__ import annotations

import pytest
from tai42_contract.doors import MissingDoorContextError
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateContext

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import input_seam
from tai42_skeleton.operations.sessions.input_seam import InputDoorNotHeldError, deliver_input
from tai42_skeleton.states.context import state_context

_ID = "0b9e4c7e-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _no_session_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(session_id: str, *, delivering: bool = False) -> None:
        raise AssertionError("the seam read the session before its door refusal")

    monkeypatch.setattr(input_seam, "reached_session", _never)


async def test_an_input_under_no_door_context_is_an_internal_error_of_the_bypass_class() -> None:
    with pytest.raises(MissingDoorContextError):
        await deliver_input(_ID, SessionInput(text="hi"))


async def test_an_input_through_a_door_the_registry_does_not_hold_is_refused_in_the_route_form() -> None:
    with (
        state_context(StateContext(door="api:nowhere", candidates=None, thread=None)),
        pytest.raises(InputDoorNotHeldError) as raised,
    ):
        await deliver_input(_ID, SessionInput(text="hi"))
    assert raised.value.status == 500
    assert str(raised.value) == "input through door api:nowhere, which the registry does not hold"


async def test_an_empty_input_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(input_seam, "lookup_door", lambda name: None)
    with (
        state_context(StateContext(door="api:sessions", candidates=None, thread=None)),
        pytest.raises(BadRequestError, match=r"^empty input$"),
    ):
        await deliver_input(_ID, SessionInput())
