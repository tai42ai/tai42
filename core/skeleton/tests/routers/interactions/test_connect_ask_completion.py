"""The connect-ask completion: a connect flow reads a session's connect ask through the answer door's gates, runs the
connect-ask steps, and answers the ask with the connection through the door's one admission past its ``external``
refusal — held where a step holds, open where a step asks the person's word until they say yes, closed where the ask
ended, the request failed where a step faults."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.access_control import acting_principal
from tai42_contract.connectors import ConnectAsk, ConnectAskConfirm, ConnectAskHold, ConnectionRecord
from tai42_contract.connectors.errors import ConnectorOutOfReachError
from tai42_contract.interactions import AnswerFormat, InteractionRequest

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.connectors import connect_ask_steps
from tai42_skeleton.connectors.providers import connectable, registry
from tai42_skeleton.connectors.service.connection_service import connect_ask as completion
from tai42_skeleton.interactions import InteractionStore
from tai42_skeleton.interactions import withdrawal as withdrawal_module
from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PermissionDeniedError,
)
from tai42_skeleton.operations import interactions as ops

from ..._fakes.caller_identity import caller_identity
from ...connectors.conftest import CID, install, make_form_record, make_form_stdio_descriptor
from ._harness import _async_park, _identity, _seed_addressed

ASK = "ca1"
CONNECTOR = "widgets"
PERSON = "alice"


def _connect_ask(store: Any, *, iid: str = ASK, connector_id: str = CONNECTOR) -> InteractionRequest:
    asked = _async_park(
        store,
        iid=iid,
        gid="cg",
        question="Connect Widgets",
        continuation_tool=SESSION_ANSWER_TOOL,
        on_expiry="resume",
        session="s-1",
        audience=PERSON,
    )
    link = f"https://cb.example/connectors/{connector_id}?connect=1&ask={iid}"
    return asked.model_copy(update={"answer_format": AnswerFormat.EXTERNAL, "format_payload": {"url": link}})


@pytest.fixture
def fired(wired: Any) -> list[tuple[str, Any]]:
    """Each continuation an answer or a withdrawal fired: the ask and its answer."""
    fires: list[tuple[str, Any]] = []

    async def fire(r: Any, store: Any, request: InteractionRequest, response: Any) -> None:
        fires.append((request.interaction_id, response.answer))

    def dispatch(store: Any, request: InteractionRequest, fingerprint: str | None, response: Any) -> None:
        fires.append((request.interaction_id, response.answer))

    settings = wired.settings
    wired.monkeypatch.setattr(ops, "fire_continuation_after_claim", fire)
    wired.monkeypatch.setattr(withdrawal_module, "dispatch_continuation", dispatch)
    wired.monkeypatch.setattr(withdrawal_module, "interactions_settings", lambda: settings)
    return fires


@pytest.fixture
def owners_rebuilt(wired: Any) -> list[str]:
    """Each principal the completion rebuilds, rebuilt as an account acting as itself."""
    rebuilt: list[str] = []

    async def rebuild(principal: str) -> CallerIdentity:
        rebuilt.append(principal)
        return caller_identity(principal)

    wired.monkeypatch.setattr(completion, "rebuild_execution_identity", rebuild)
    return rebuilt


@pytest.fixture
def as_the_person(wired: Any, fired: list[tuple[str, Any]], owners_rebuilt: list[str]) -> Iterator[None]:
    """No step registered, and ``PERSON``, whom the connect ask is addressed to, bound as the caller."""
    with connect_ask_steps.registrations_fresh(), _identity(user_id=PERSON):
        yield


async def _seeded(wired: Any, request: InteractionRequest) -> None:
    await wired.store.add(wired.fake, request, idle_ttl=86400)


def _record() -> ConnectionRecord:
    return make_form_record(connector_id=CONNECTOR, owner=PERSON)


async def _status(wired: Any, iid: str = ASK) -> str:
    state = await wired.store.get_state(wired.fake, iid)
    assert state is not None
    return state.status


async def test_with_no_step_the_ask_is_answered_with_the_connection_and_the_outcome_names_it_alone(
    wired: Any, fired: list[tuple[str, Any]], as_the_person: None
) -> None:
    await _seeded(wired, _connect_ask(wired.store))
    outcome = await completion.complete_connect_ask(_record(), ASK)
    assert outcome.model_dump(exclude_none=True) == {"ask": ASK}
    state = await wired.store.get_state(wired.fake, ASK)
    assert state is not None
    assert state.status == "answered"
    assert state.response is not None
    assert (state.response.answer, state.response.answered_by) == ({"connection_id": CID}, PERSON)
    assert fired == [(ASK, {"connection_id": CID})]


async def test_a_completion_called_under_another_identity_runs_the_steps_and_answers_as_the_connection_s_owner(
    wired: Any, fired: list[tuple[str, Any]], as_the_person: None, owners_rebuilt: list[str]
) -> None:
    stepped_as: list[str | None] = []

    async def step(record: ConnectionRecord, ask: ConnectAsk) -> None:
        stepped_as.append(acting_principal())

    connect_ask_steps.register_connect_ask_step(step)
    await _seeded(wired, _connect_ask(wired.store))
    with _identity(user_id="bob"):
        outcome = await completion.complete_connect_ask(_record(), ASK)
        assert acting_principal() == "bob"
    assert outcome.model_dump(exclude_none=True) == {"ask": ASK}
    assert owners_rebuilt == [PERSON]
    assert stepped_as == [PERSON]
    state = await wired.store.get_state(wired.fake, ASK)
    assert state is not None
    assert state.response is not None
    assert state.response.answered_by == PERSON
    assert fired == [(ASK, {"connection_id": CID})]


async def test_an_owner_who_can_no_longer_be_bound_fails_the_completion_before_the_ask_is_read(
    wired: Any, as_the_person: None
) -> None:
    async def unbound(principal: str) -> None:
        return None

    reads = _counting_reads(wired)
    wired.monkeypatch.setattr(completion, "rebuild_execution_identity", unbound)
    await _seeded(wired, _connect_ask(wired.store))
    with pytest.raises(PermissionDeniedError, match="principal standing changed during the request"):
        await completion.complete_connect_ask(_record(), ASK)
    assert reads == []
    assert await _status(wired) == "pending"


async def test_a_flow_that_named_no_ask_completes_nothing(wired: Any, as_the_person: None) -> None:
    async def step(record: ConnectionRecord, ask: ConnectAsk) -> None:
        raise AssertionError("no step runs for a flow that named no ask")

    connect_ask_steps.register_connect_ask_step(step)
    assert (await completion.complete_connect_ask(_record(), None)).model_dump(exclude_none=True) == {}


async def test_each_step_runs_in_registration_order_with_the_connection_and_the_ask(
    wired: Any, as_the_person: None
) -> None:
    seen: list[tuple[str, str, ConnectAsk]] = []

    async def first(record: ConnectionRecord, ask: ConnectAsk) -> None:
        seen.append(("first", record.connection_id, ask))

    async def second(record: ConnectionRecord, ask: ConnectAsk) -> None:
        seen.append(("second", record.connection_id, ask))

    connect_ask_steps.register_connect_ask_step(first)
    connect_ask_steps.register_connect_ask_step(second)
    await _seeded(wired, _connect_ask(wired.store))
    await completion.complete_connect_ask(_record(), ASK)
    ask = ConnectAsk(ask_id=ASK, session_id="s-1", addressee=PERSON)
    assert seen == [("first", CID, ask), ("second", CID, ask)]


async def test_the_first_hold_ends_the_steps_and_leaves_the_ask_open_with_its_text(
    wired: Any, fired: list[tuple[str, Any]], as_the_person: None
) -> None:
    ran: list[str] = []

    async def holding(record: ConnectionRecord, ask: ConnectAsk) -> None:
        ran.append("holding")
        raise ConnectAskHold("bind the account to the session first")

    async def after(record: ConnectionRecord, ask: ConnectAsk) -> None:
        ran.append("after")

    connect_ask_steps.register_connect_ask_step(holding)
    connect_ask_steps.register_connect_ask_step(after)
    await _seeded(wired, _connect_ask(wired.store))
    outcome = await completion.complete_connect_ask(_record(), ASK)
    assert outcome.model_dump(exclude_none=True) == {"ask": ASK, "ask_held": "bind the account to the session first"}
    assert ran == ["holding"]
    assert await _status(wired) == "pending"
    assert fired == []


QUESTION = "bind the account to this session?"


async def _asking(record: ConnectionRecord, ask: ConnectAsk) -> None:
    if not ask.confirm:
        raise ConnectAskConfirm(QUESTION)


@pytest.fixture
def widgets_installed() -> Iterator[None]:
    install(make_form_stdio_descriptor(connector_id=CONNECTOR))
    yield
    registry.reset_registry()


async def test_the_first_question_ends_the_steps_and_leaves_the_ask_open_with_its_text(
    wired: Any, fired: list[tuple[str, Any]], as_the_person: None
) -> None:
    async def after(record: ConnectionRecord, ask: ConnectAsk) -> None:
        raise AssertionError("no step runs after a question")

    connect_ask_steps.register_connect_ask_step(_asking)
    connect_ask_steps.register_connect_ask_step(after)
    await _seeded(wired, _connect_ask(wired.store))
    outcome = await completion.complete_connect_ask(_record(), ASK)
    assert outcome.model_dump(exclude_none=True) == {"ask": ASK, "ask_confirm": QUESTION}
    assert await _status(wired) == "pending"
    assert fired == []


async def test_the_person_s_yes_runs_every_step_again_with_confirm_set_and_answers_the_ask(
    wired: Any, fired: list[tuple[str, Any]], as_the_person: None, widgets_installed: None, owners_rebuilt: list[str]
) -> None:
    seen: list[tuple[str, ConnectAsk]] = []

    async def first(record: ConnectionRecord, ask: ConnectAsk) -> None:
        seen.append((record.connection_id, ask))

    connect_ask_steps.register_connect_ask_step(first)
    connect_ask_steps.register_connect_ask_step(_asking)
    await _seeded(wired, _connect_ask(wired.store))
    await completion.complete_connect_ask(_record(), ASK)
    outcome = await completion.confirm_connect_ask(_record(), ASK)
    assert outcome.model_dump(exclude_none=True) == {"ask": ASK}
    unsaid = ConnectAsk(ask_id=ASK, session_id="s-1", addressee=PERSON)
    said = ConnectAsk(ask_id=ASK, session_id="s-1", addressee=PERSON, confirm=True)
    assert seen == [(CID, unsaid), (CID, said)]
    assert owners_rebuilt == [PERSON, PERSON]
    assert await _status(wired) == "answered"
    assert fired == [(ASK, {"connection_id": CID})]


async def test_a_step_may_still_hold_the_ask_after_the_person_s_yes(
    wired: Any, as_the_person: None, widgets_installed: None
) -> None:
    async def holding(record: ConnectionRecord, ask: ConnectAsk) -> None:
        raise ConnectAskHold("the account is bound elsewhere")

    connect_ask_steps.register_connect_ask_step(_asking)
    connect_ask_steps.register_connect_ask_step(holding)
    await _seeded(wired, _connect_ask(wired.store))
    outcome = await completion.confirm_connect_ask(_record(), ASK)
    assert outcome.model_dump(exclude_none=True) == {"ask": ASK, "ask_held": "the account is bound elsewhere"}
    assert await _status(wired) == "pending"


async def test_a_yes_from_someone_the_ask_is_not_addressed_to_is_refused_and_no_step_runs(
    wired: Any, as_the_person: None, widgets_installed: None, owners_rebuilt: list[str]
) -> None:
    await _seeded(wired, _connect_ask(wired.store))
    with _identity(user_id="bob"), pytest.raises(ForbiddenError, match="interaction is addressed to another identity"):
        await completion.confirm_connect_ask(_record(), ASK)
    assert owners_rebuilt == []
    assert await _status(wired) == "pending"


async def test_a_yes_to_an_ask_of_another_connector_or_to_an_ended_one_is_refused(
    wired: Any, as_the_person: None, widgets_installed: None
) -> None:
    await _seeded(wired, _connect_ask(wired.store, connector_id="other"))
    with pytest.raises(BadRequestError) as refused:
        await completion.confirm_connect_ask(_record(), ASK)
    assert refused.value.message == f"ask {ASK} is not a connect ask of {CONNECTOR}"
    await _seeded(wired, _connect_ask(wired.store, iid="ca2"))
    await ops.cancel_interaction("ca2")
    with pytest.raises(ConflictError, match="ask ca2 was withdrawn"):
        await completion.confirm_connect_ask(_record(), "ca2")


async def test_a_yes_over_a_connector_the_person_may_not_use_is_refused_before_the_ask_is_read(
    wired: Any, as_the_person: None, widgets_installed: None
) -> None:
    asked_for: list[str | None] = []

    async def usable(principal: str | None) -> dict[str, registry.ConnectorEntry]:
        asked_for.append(principal)
        return {}

    async def through_nothing(*_args: Any) -> set[str]:
        return set()

    wired.monkeypatch.setattr(registry, "everyones_connectors", dict)
    wired.monkeypatch.setattr(registry, "connectors_usable", usable)
    wired.monkeypatch.setattr(connectable, "connectors_through_things", through_nothing)
    reads = _counting_reads(wired)
    await _seeded(wired, _connect_ask(wired.store))
    with pytest.raises(ConnectorOutOfReachError):
        await completion.confirm_connect_ask(_record(), ASK)
    assert asked_for == [PERSON]
    assert reads == []


@pytest.mark.parametrize("raised", [ValueError("boom"), ConflictError("a step's own words")], ids=["fault", "typed"])
async def test_any_other_raise_of_a_step_fails_the_request_and_leaves_the_ask_open(
    wired: Any, as_the_person: None, raised: Exception
) -> None:
    async def faulting(record: ConnectionRecord, ask: ConnectAsk) -> None:
        raise raised

    connect_ask_steps.register_connect_ask_step(faulting)
    await _seeded(wired, _connect_ask(wired.store))
    with pytest.raises(completion.ConnectAskStepError) as failed:
        await completion.complete_connect_ask(_record(), ASK)
    assert failed.value.__cause__ is raised
    assert await _status(wired) == "pending"


async def test_an_ask_withdrawn_before_the_completion_s_read_is_closed_with_the_door_s_text_and_no_step_runs(
    wired: Any, as_the_person: None
) -> None:
    async def step(record: ConnectionRecord, ask: ConnectAsk) -> None:
        raise AssertionError("no step runs on an ended ask")

    connect_ask_steps.register_connect_ask_step(step)
    await _seeded(wired, _connect_ask(wired.store))
    await ops.cancel_interaction(ASK)
    outcome = await completion.complete_connect_ask(_record(), ASK)
    assert outcome.model_dump(exclude_none=True) == {"ask": ASK, "ask_closed": f"ask {ASK} was withdrawn (cancelled)"}


async def test_an_ask_withdrawn_between_the_read_and_the_answer_is_closed_with_the_door_s_text(
    wired: Any, as_the_person: None
) -> None:
    async def withdrawing(record: ConnectionRecord, ask: ConnectAsk) -> None:
        await ops.cancel_interaction(ask.ask_id)

    connect_ask_steps.register_connect_ask_step(withdrawing)
    await _seeded(wired, _connect_ask(wired.store))
    outcome = await completion.complete_connect_ask(_record(), ASK)
    assert outcome.model_dump(exclude_none=True) == {"ask": ASK, "ask_closed": f"ask {ASK} was withdrawn (cancelled)"}


async def test_an_ask_gone_is_closed_with_the_door_s_text(wired: Any, as_the_person: None) -> None:
    outcome = await completion.complete_connect_ask(_record(), "ghost")
    assert outcome.model_dump(exclude_none=True) == {"ask": "ghost", "ask_closed": "Interaction not found"}


async def test_the_read_answers_the_ask_its_session_and_its_addressee_and_answers_nothing(
    wired: Any, as_the_person: None
) -> None:
    await _seeded(wired, _connect_ask(wired.store))
    ask = await completion.read_connect_ask(ASK, CONNECTOR)
    assert ask == ConnectAsk(ask_id=ASK, session_id="s-1", addressee=PERSON)
    assert await _status(wired) == "pending"


@pytest.mark.parametrize(
    "request_of",
    [
        lambda store: _connect_ask(store, connector_id="other"),
        lambda store: _connect_ask(store).model_copy(update={"session": None}),
        lambda store: _connect_ask(store).model_copy(
            update={"answer_format": AnswerFormat.TEXT, "format_payload": None}
        ),
    ],
    ids=["another-connector-s", "no-session-s", "not-external"],
)
async def test_an_ask_that_is_no_connect_ask_of_the_connector_is_refused(
    wired: Any, as_the_person: None, request_of: Any
) -> None:
    await _seeded(wired, request_of(wired.store))
    with pytest.raises(BadRequestError) as refused:
        await completion.read_connect_ask(ASK, CONNECTOR)
    assert refused.value.message == f"ask {ASK} is not a connect ask of {CONNECTOR}"


async def test_the_read_holds_the_door_s_gates(wired: Any, as_the_person: None) -> None:
    await _seeded(wired, _connect_ask(wired.store))
    with _identity(user_id="bob"), pytest.raises(ForbiddenError) as refused:
        await completion.read_connect_ask(ASK, CONNECTOR)
    assert refused.value.message == "interaction is addressed to another identity"
    with pytest.raises(NotFoundError, match="Interaction not found"):
        await completion.read_connect_ask("ghost", CONNECTOR)


async def test_the_door_s_own_route_still_refuses_the_connect_ask(wired: Any, as_the_person: None) -> None:
    await _seeded(wired, _connect_ask(wired.store))
    with pytest.raises(BadRequestError, match="external interactions are answered via their callback URL"):
        await ops.answer_interaction(ASK, {"connection_id": CID})


async def test_the_admission_answers_an_answered_ask_with_the_door_s_conflict(wired: Any, as_the_person: None) -> None:
    await _seed_addressed(wired, "p1", "pg", PERSON)
    await ops.answer_interaction("p1", "go")
    with pytest.raises(ConflictError, match="Interaction already answered"):
        await ops.answer_open_interaction("p1", "again")
    with pytest.raises(ConflictError, match="Interaction already answered"):
        await ops.read_open_interaction("p1")


def _counting_reads(wired: Any) -> list[str]:
    """Each read of an ask's record the store answers, by the id read."""
    reads: list[str] = []
    get_state = wired.store.get_state

    async def counted(r: Any, interaction_id: str) -> Any:
        reads.append(interaction_id)
        return await get_state(r, interaction_id)

    wired.monkeypatch.setattr(InteractionStore, "get_state", lambda self, r, iid: counted(r, iid))
    return reads


async def test_the_door_s_answer_reads_the_ask_once_before_its_write(wired: Any, as_the_person: None) -> None:
    await _seed_addressed(wired, "p1", "pg", PERSON)
    reads = _counting_reads(wired)
    await ops.answer_interaction("p1", "go")
    assert reads == ["p1"]


async def test_the_completion_reads_the_ask_once_and_answers_it_with_the_door_s_one_read(
    wired: Any, as_the_person: None
) -> None:
    await _seeded(wired, _connect_ask(wired.store))
    reads = _counting_reads(wired)
    await completion.complete_connect_ask(_record(), ASK)
    assert reads == [ASK, ASK]
