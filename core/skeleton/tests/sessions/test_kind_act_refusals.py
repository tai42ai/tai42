"""A kind's act the platform refuses beneath its runtime: the kind reads the contract's refusal with the one text.

A turn whose identity can no longer be bound is refused with the bind's text, ``the <door> door's identity cannot be
bound: <cause>``; a tool outside the reach with its own; an ask the interactions machinery refuses, for its arguments
or at its open-asks cap, with the machinery's. An error of the ask's raise that is no refusal reaches the kind as it is.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.agent_kinds import BridgeCallResult, RuntimeRefused
from tai42_contract.interactions.models.formats import AnswerFormat
from tai42_contract.tools import RetryLevel

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.interactions.ask.errors import InteractionLimitError
from tai42_skeleton.interactions.ask.prepared import AskShape
from tai42_skeleton.interactions.media_claims import media_refusal
from tai42_skeleton.sessions.act_refusals import ActRefusedError
from tai42_skeleton.sessions.actor import asks, turn_binds, turns
from tai42_skeleton.sessions.actor import bridge as bridge_module
from tai42_skeleton.sessions.actor import holder as holder_module
from tai42_skeleton.sessions.actor.held import Hold, TurnBind
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.inputs import InputRecord

from .conftest import held_session, running_turn

pytestmark = pytest.mark.usefixtures("execution_gate_on", "bound_app")

_UNBOUND = "the engine door's identity cannot be bound: its key is disabled"


@pytest.fixture
def holder(ac_env: Any, monkeypatch: pytest.MonkeyPatch) -> Holder:
    """A holder of session ``s-1``, opened as the disabled key ``k-open``, whose engine turn 1 runs unbound.

    The turn has no input; its bridge calls write nothing and find nothing on the log.
    """
    ac_env.add_policy("k-open", scopes=["sessions"], policy_data={"disabled": True, KEY_FINGERPRINT_CLAIM: "fp-open"})

    async def no_input(session_id: str, number: int) -> None:
        return None

    async def nothing_logged(holder: Holder, call_id: str) -> None:
        return None

    def writes_nothing(*args: Any) -> Any:
        async def written(*args: Any, **kwargs: Any) -> None:
            return None

        return written

    monkeypatch.setattr(turn_binds, "input_of_turn", no_input)
    monkeypatch.setattr(turns, "logged_bridge_result", nothing_logged)
    monkeypatch.setattr(turns, "bridge_event_writer", writes_nothing)
    monkeypatch.setattr(turns, "bridge_end_writer", writes_nothing)
    held = held_session(Hold("token-s-1"), record=SimpleNamespace(key="k-open", owner="usr-alice", agent="notes"))
    held.turn = running_turn(input_id=None, door="engine")
    return Holder(held, continued=True)


async def test_an_ask_whose_session_identity_cannot_be_bound_is_refused_with_the_bind_s_text(holder: Holder) -> None:
    holder.held.turn_binds[1] = TurnBind(door="engine", identity=object(), reach=[], retry=RetryLevel.NEVER_REACHED)
    with pytest.raises(RuntimeRefused, match=rf"^{_UNBOUND}$"):
        await holder.runtime.ask("which?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-1")


async def test_a_bridge_list_through_a_turn_that_cannot_be_bound_is_refused_with_the_bind_s_text(
    holder: Holder,
) -> None:
    with pytest.raises(RuntimeRefused, match=rf"^{_UNBOUND}$"):
        await holder.runtime.bridge.list()


async def test_a_bridge_list_through_an_input_s_turn_whose_key_cannot_be_bound_is_refused_in_the_input_s_door(
    holder: Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = InputRecord("in-1", "s-1", datetime.now(UTC), "hi", [], "api", "k-open", None, 1)

    async def the_input(session_id: str, number: int) -> InputRecord:
        return row

    monkeypatch.setattr(turn_binds, "input_of_turn", the_input)
    with pytest.raises(RuntimeRefused, match=r"^the api door's identity cannot be bound: its key is disabled$"):
        await holder.runtime.bridge.list()


async def test_a_bridge_call_through_a_turn_that_cannot_be_bound_answers_the_bind_s_text(holder: Holder) -> None:
    result = await holder.runtime.bridge.call("c-1", "notes", {})
    assert result == BridgeCallResult(ok=False, error=_UNBOUND)


async def test_a_describe_of_a_tool_outside_the_reach_is_refused_naming_the_tool(
    holder: Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_tools() -> dict[str, Any]:
        return {}

    monkeypatch.setattr(bridge_module, "tai42_app", SimpleNamespace(tools=SimpleNamespace(get_tools=no_tools)))
    holder.held.turn_binds[1] = TurnBind(door="engine", identity=object(), reach=[], retry=RetryLevel.NEVER_REACHED)
    with pytest.raises(RuntimeRefused, match=r"^tool notes is not in the session's reach$"):
        await holder.runtime.bridge.describe("notes")


@pytest.fixture
def bound_holder(ac_env: Any, monkeypatch: pytest.MonkeyPatch) -> Holder:
    """A holder of session ``s-1``, opened as the live key ``k-live``, whose engine turn 1 runs bound, with no input."""
    ac_env.add_policy("k-live", scopes=["sessions"], policy_data={KEY_FINGERPRINT_CLAIM: "fp-live"})

    async def no_input(session_id: str, number: int) -> None:
        return None

    monkeypatch.setattr(turn_binds, "input_of_turn", no_input)
    monkeypatch.setattr(asks, "input_of_turn", no_input)
    held = held_session(
        Hold("token-s-1"), record=SimpleNamespace(key="k-live", owner="usr-alice", agent="notes", origin=None)
    )
    held.turn = running_turn(input_id=None, door="engine")
    bound = Holder(held, continued=True)
    bound.held.turn_binds[1] = TurnBind(
        door="engine", identity=DEPLOYMENT_IDENTITY, reach=[], retry=RetryLevel.NEVER_REACHED
    )
    return bound


@pytest.mark.parametrize(
    ("answer_format", "options", "text"),
    [
        (
            AnswerFormat.EXTERNAL,
            None,
            "answer_format 'external' in a session requires a link: "
            "pass link, the session's channel stands in for none",
        ),
        (AnswerFormat.FREE, ["a", "b"], "options are not valid with answer_format 'free'"),
    ],
    ids=["external without a link", "options on free"],
)
async def test_an_ask_the_machinery_refuses_for_its_arguments_is_refused_with_the_machinery_s_text(
    bound_holder: Holder, answer_format: AnswerFormat, options: list[str] | None, text: str
) -> None:
    with pytest.raises(RuntimeRefused) as refused:
        await bound_holder.runtime.ask("which?", answer_format, options=options, on_expiry="resume", frame_id="f-1")
    assert str(refused.value) == text
    act_refusal = refused.value.__cause__
    assert type(act_refusal) is ActRefusedError
    assert str(act_refusal) == text
    assert type(act_refusal.__cause__) is ValueError
    assert str(act_refusal.__cause__) == text


async def test_a_raise_of_the_session_s_ask_that_is_no_refusal_reaches_the_kind_as_it_is(
    bound_holder: Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    broke = RuntimeError("the store broke")

    async def store_broke(*args: Any, **kwargs: Any) -> Any:
        raise broke

    monkeypatch.setattr(holder_module, "raise_session_ask", store_broke)
    with pytest.raises(RuntimeError) as raised:
        await bound_holder.runtime.ask("which?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-1")
    assert raised.value is broke


class _Row(BaseModel):
    state: int


def _invalid_row() -> ValidationError:
    try:
        _Row.model_validate({"state": "not-a-number"})
    except ValidationError as invalid:
        return invalid
    raise AssertionError("the row validated")


async def test_a_stored_row_the_raise_cannot_read_reaches_the_kind_as_it_is(
    bound_holder: Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    unreadable = _invalid_row()

    async def unreadable_route(*args: Any, **kwargs: Any) -> Any:
        raise unreadable

    monkeypatch.setattr(asks, "_answered_address", unreadable_route)
    with pytest.raises(ValidationError) as raised:
        await bound_holder.runtime.ask("which?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-1")
    assert raised.value is unreadable


def _draft(persist: Any) -> Any:
    return SimpleNamespace(persist=persist)


_LOGGED: Any = SimpleNamespace()


@pytest.mark.parametrize(
    "refusal",
    [InteractionLimitError("ask refused: already at the max_concurrent limit (1000)"), media_refusal("m1")],
    ids=["the open asks cap", "a media it may not name"],
)
async def test_a_kind_s_ask_refused_at_its_persist_is_raised_as_the_act_s_refusal(refusal: Exception) -> None:
    async def refused() -> Any:
        raise refusal

    with pytest.raises(ActRefusedError) as raised:
        await asks._persist_publish_and_deliver(
            _draft(refused), asks.AskSite(turn=1), DEPLOYMENT_IDENTITY, _LOGGED, "s-1"
        )
    assert str(raised.value) == str(refusal)
    assert raised.value.__cause__ is refusal


async def test_a_persist_of_the_kind_s_ask_the_machinery_refuses_is_raised_as_the_act_s_refusal() -> None:
    invalid = _invalid_row()

    async def refused() -> Any:
        raise invalid

    with pytest.raises(ActRefusedError) as raised:
        await asks._persist_publish_and_deliver(
            _draft(refused), asks.AskSite(turn=1), DEPLOYMENT_IDENTITY, _LOGGED, "s-1"
        )
    assert str(raised.value) == str(invalid)
    assert raised.value.__cause__ is invalid


async def test_a_persist_of_a_bridge_call_s_ask_the_machinery_refuses_raises_the_machinery_s_own() -> None:
    invalid = _invalid_row()

    async def refused() -> Any:
        raise invalid

    site = asks.AskSite(turn=1, call_id="c-1")
    with pytest.raises(ValidationError) as raised:
        await asks._persist_publish_and_deliver(_draft(refused), site, DEPLOYMENT_IDENTITY, _LOGGED, "s-1")
    assert raised.value is invalid


async def test_a_delivery_s_value_error_escapes_the_raise_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    broke = ValueError("the channel broke")

    async def persisted() -> Any:
        return SimpleNamespace()

    async def published(session_id: str, events: Any) -> None:
        return None

    async def not_ended(logged: Any) -> None:
        return None

    async def delivery_broke(prepared: Any, session_id: str) -> None:
        raise broke

    monkeypatch.setattr(asks, "publish_committed", published)
    monkeypatch.setattr(asks, "ask_ended", not_ended)
    monkeypatch.setattr(asks, "deliver_session_ask", delivery_broke)
    with pytest.raises(ValueError, match=r"^the channel broke$") as raised:
        await asks._persist_publish_and_deliver(
            _draft(persisted), asks.AskSite(turn=1), DEPLOYMENT_IDENTITY, _LOGGED, "s-1"
        )
    assert raised.value is broke


async def test_a_bridge_call_s_ask_the_machinery_refuses_raises_the_machinery_s_value_error(
    bound_holder: Holder,
) -> None:
    asker = asks.CallAsker(holder=bound_holder, turn=1, work_id=None, call_id="c-1")
    with pytest.raises(ValueError, match=r"^options are not valid with answer_format 'free'$") as raised:
        await asker.ask(
            AskShape(question="which?", options=["a", "b"]),
            answer_format="free",
            schema=None,
            verifier=None,
            expiry_at=None,
        )
    assert type(raised.value) is ValueError
