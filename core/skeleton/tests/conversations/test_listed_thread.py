"""A thread a route lists stands for the conversation its people write in now.

A hold set or read, an operator's message and an event on a listed thread act on that conversation, whether a link
gathered its address into a person, a link absorbed its person, or an unlink left the person one address. The stores
run the real script text on ``fakeredis[lua]``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.conversations import ConversationEvent, ConversationEventSubmission, TargetConversationConfig

from tai42_skeleton.conversations.mode import effective_mode
from tai42_skeleton.conversations.thread_ids import person_thread_id, route_thread_id
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import operator_send as operator_send_module
from tai42_skeleton.conversations.turn.api_wait import ApiSubmitResult
from tai42_skeleton.conversations.turn.errors import ThreadNotFoundError
from tai42_skeleton.conversations.turn.event_door import submit_event
from tai42_skeleton.conversations.turn.routing import resolve_thread_id
from tai42_skeleton.operations import conversations as ops
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError

from .._fakes.access_control_gate import set_access_control
from .._fakes.conversation_operations import resolve_operations_caller
from .conftest import _connected
from .linked_erase import (
    CHAT,
    LINE,
    LINE_B,
    TARGET,
    api_address,
    channel_address,
    person,
    scheduled,
    states_pg,
    world,
)

pytestmark = pytest.mark.usefixtures(world.__name__, states_pg.__name__, scheduled.__name__)

_P, _Q = "p0000001", "q0000001"
_A, _B, _C = "+15550003001", "+15550003002", "+15550003003"
_ALICE, _BOB = "alice/user-7", "bob/user-7"


@pytest.fixture(autouse=True)
def _reader(monkeypatch):
    """The deployment's own principal reads every route: access control off for the ownership rule."""
    set_access_control(monkeypatch, enable=False)

    async def _caller():
        return SimpleNamespace(principal="op-1")

    resolve_operations_caller(monkeypatch, _caller)


@pytest.fixture
def sent(monkeypatch) -> list[tuple[str, str, str]]:
    """The ``(route, thread, address)`` of each operator message handed to the turn; none is delivered."""
    calls: list[tuple[str, str, str]] = []

    async def _send(*, route, thread_id, client_address, **_):
        calls.append((route.route_name, thread_id, client_address))
        return "msg-1"

    monkeypatch.setattr(operator_send_module, "operator_send", _send)
    return calls


def _keyed(address: str, route=LINE) -> str:
    return route_thread_id(route.route_name, address)


async def _linked(world) -> tuple[str, str]:
    """``_A`` and ``_B`` each wrote on ``line``, then linked; the older row of ``_A`` and the person's thread."""
    await world.routes(LINE, LINE_B)
    await world.seed(person(_P, channel_address(LINE, _A), age_days=1))
    await world.seed(person(_Q, channel_address(LINE, _B)))
    await world.record("from-a", LINE, _keyed(_A), _A)
    await world.record("from-b", LINE, _keyed(_B), _B)
    assert (await world.link(_P, _Q)).person_id == _P
    return _keyed(_A), person_thread_id(_P)


async def _absorbed(world) -> tuple[str, str]:
    """Two persons of two addresses each, linked; the absorbed person's row and the survivor's thread."""
    await world.routes(LINE, LINE_B)
    await world.seed(person(_P, channel_address(LINE, _A), channel_address(LINE_B, _A), age_days=1))
    await world.seed(person(_Q, channel_address(LINE, _B), channel_address(LINE, _C)))
    await world.record("from-c", LINE, person_thread_id(_Q), _C)
    assert (await world.link(_P, _Q)).person_id == _P
    return person_thread_id(_Q), person_thread_id(_P)


async def _unlinked(world) -> tuple[str, str]:
    """A person of two addresses on ``line`` that unlinked ``_B``; their old thread and the one ``_A`` writes in."""
    await world.routes(LINE, LINE_B)
    await world.seed(person(_P, channel_address(LINE, _A), channel_address(LINE, _B)))
    await world.record("from-a", LINE, person_thread_id(_P), _A)
    await world.persons.detach(_P, door=LINE.door, our_identity=LINE.our_identity, address=_B)
    return person_thread_id(_P), _keyed(_A)


async def _left_for_another_route(world) -> str:
    """A person whose thread ``line`` lists and whose one address left is on ``line-b``."""
    await world.routes(LINE, LINE_B)
    await world.seed(person(_P, channel_address(LINE, _A), channel_address(LINE_B, _B)))
    await world.record("from-a", LINE, person_thread_id(_P), _A)
    await world.persons.detach(_P, door=LINE.door, our_identity=LINE.our_identity, address=_A)
    return person_thread_id(_P)


_BECAME = pytest.mark.parametrize("became", [_linked, _absorbed, _unlinked])


def _event(**named: Any) -> ConversationEventSubmission:
    return ConversationEventSubmission(event=ConversationEvent(event_id="evt-1", kind="ping"), **named)


# -- the hold ----------------------------------------------------------------------------------------


@_BECAME
async def test_a_hold_set_on_a_listed_row_holds_the_conversation_and_every_row_reports_it(world, became):
    row, conversation = await became(world)

    result = await ops.set_conversation_thread_mode("line", row, "manual")

    assert result == {"route_name": "line", "thread_id": conversation, "mode": "manual", "source": "thread"}
    assert await effective_mode(LINE, await resolve_thread_id(LINE, _A)) == "manual"
    for listed in (row, conversation):
        read = await ops.get_conversation_thread_mode("line", listed)
        assert read == {"thread_id": conversation, "mode": "manual", "source": "thread"}


async def test_the_default_mode_of_a_row_is_its_conversations(world):
    await world.routes(LINE, LINE_B.model_copy(update={"initial_mode": "manual"}))
    await world.seed(person(_P, channel_address(LINE, _A), channel_address(LINE_B, _B)))

    read = await ops.get_conversation_thread_mode("line", _keyed(_A))

    assert read == {"thread_id": person_thread_id(_P), "mode": "manual", "source": "route"}


async def test_a_row_whose_conversation_is_on_another_route_is_not_found(world, sent):
    row = await _left_for_another_route(world)

    for act in (
        ops.get_conversation_thread_mode("line", row),
        ops.set_conversation_thread_mode("line", row, "manual"),
        ops.send_conversation_thread_message("line", row, "hello"),
    ):
        with pytest.raises(NotFoundError, match="conversation thread not found"):
            await act
    assert sent == []


# -- the operator's message --------------------------------------------------------------------------


@pytest.mark.parametrize(("became", "address"), [(_linked, _A), (_absorbed, _C), (_unlinked, _A)])
async def test_an_operators_message_into_a_listed_row_lands_in_the_conversation(world, sent, became, address):
    row, conversation = await became(world)

    result = await ops.send_conversation_thread_message("line", row, "hello")

    assert result["thread_id"] == conversation
    assert sent == [("line", conversation, address)]


async def test_an_operators_message_goes_where_the_person_wrote_from_last(world, sent):
    row, conversation = await _linked(world)
    await world.record("from-b-linked", LINE, conversation, _B)

    await ops.send_conversation_thread_message("line", row, "hello")

    assert sent == [("line", conversation, _B)]


@pytest.mark.parametrize("named", [LINE, LINE_B], ids=lambda route: route.route_name)
async def test_an_address_the_person_holds_on_two_routes_is_written_from_the_named_one(world, sent, named):
    await world.routes(LINE, LINE_B)
    await world.seed(person(_P, channel_address(LINE, _A), channel_address(LINE_B, _A)))

    await ops.send_conversation_thread_message(named.route_name, person_thread_id(_P), "hello", address=_A)

    assert sent == [(named.route_name, person_thread_id(_P), _A)]


async def test_an_address_the_unlinked_person_no_longer_holds_is_refused(world, sent):
    row, _ = await _unlinked(world)

    with pytest.raises(BadRequestError, match="is not the address of thread"):
        await ops.send_conversation_thread_message("line", row, "hello", address=_B)
    assert sent == []


@pytest.fixture(autouse=True)
def _no_answer_awaited(monkeypatch):
    """An api route's event answers its ack at once: no turn runs whose answer it would wait for."""

    async def _ack(_completed, message_id, thread_id, *_):
        return ApiSubmitResult(message_id=message_id, thread_id=thread_id, answer=None)

    monkeypatch.setattr(event_door_module, "_api_wait_or_callback", _ack)


# -- the event ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("became", "address"), [(_linked, _A), (_absorbed, _C), (_unlinked, _A)])
async def test_an_event_by_a_listed_rows_id_enters_the_conversation(world, scheduled, became, address):
    row, conversation = await became(world)

    result = await submit_event("line", _event(thread_id=row), "svc", client_connected=_connected)

    assert result.thread_id == conversation
    assert [(intake.thread_id, intake.client_address) for intake in scheduled] == [(conversation, address)]


async def test_an_event_by_the_id_of_a_row_whose_conversation_is_on_another_route_is_not_found(world, scheduled):
    row = await _left_for_another_route(world)

    with pytest.raises(ThreadNotFoundError):
        await submit_event("line", _event(thread_id=row), "svc", client_connected=_connected)
    assert scheduled == []


async def test_an_event_by_address_reaches_the_person_from_the_link(world, scheduled):
    _, conversation = await _linked(world)

    result = await submit_event("line", _event(address=f" {_B} "), "svc", client_connected=_connected)

    assert result.thread_id == conversation
    assert [intake.client_address for intake in scheduled] == [_B]


async def test_an_event_by_an_address_the_person_never_wrote_from_on_the_route_is_not_found(world, scheduled):
    await world.routes(CHAT, CHAT.model_copy(update={"route_name": "chat-2"}))
    await world.seed(person(_P, api_address(_ALICE, CHAT), api_address(_BOB, CHAT)))

    with pytest.raises(ThreadNotFoundError):
        await submit_event("chat-2", _event(address=_ALICE), "svc", client_connected=_connected)
    assert scheduled == []


async def _api_thread(world, address: str) -> str:
    """A conversation of ``address`` on the api route, an operator's message its newest record; its thread."""
    await world.routes(CHAT)
    thread = _keyed(address, CHAT)
    await world.record("asked", CHAT, thread, address, caller_principal="alice")
    await world.record("by-hand", CHAT, thread, address, caller_principal="op-1", origin="operator", operator_send=True)
    return thread


@pytest.mark.parametrize("address", [_ALICE, "alice/ user 7 "])
@pytest.mark.parametrize("by", ["address", "thread_id"])
async def test_an_event_on_an_api_route_takes_the_listed_address_and_names_its_principal(world, scheduled, by, address):
    thread = await _api_thread(world, address)
    [listed] = (await world.lua_env.store.list_route_threads("chat", limit=5))[0].threads
    named = {"address": listed.client_address} if by == "address" else {"thread_id": listed.thread_id}

    result = await submit_event("chat", _event(**named), "bob", client_connected=_connected)

    assert result.thread_id == thread
    [intake] = scheduled
    assert (intake.client_address, intake.caller_principal, intake.submitted_by) == (address, "alice", "bob")


async def test_an_event_by_the_bare_end_user_id_joins_no_principal_to_it(world, scheduled):
    await _api_thread(world, _ALICE)

    with pytest.raises(ThreadNotFoundError):
        await submit_event("chat", _event(address="user-7"), "alice", client_connected=_connected)
    assert scheduled == []


@pytest.mark.parametrize("multichannel", [True, False])
async def test_an_events_record_states_whether_its_target_has_multichannel_on(world, scheduled, multichannel):
    await world.routes(LINE)
    await world.lua_env.manager.target_configs.upsert(
        TargetConversationConfig(
            target_kind=TARGET.target_kind, target_name=TARGET.target_name, multichannel=multichannel
        )
    )
    await world.record("from-a", LINE, _keyed(_A), _A)

    await submit_event("line", _event(address=_A), "svc", client_connected=_connected)

    assert [(intake.multichannel, intake.pairing) for intake in scheduled] == [(multichannel, False)]


# -- the delete --------------------------------------------------------------------------------------


@pytest.mark.usefixtures("door_context")
async def test_an_absorbed_persons_listed_thread_is_forgotten_and_the_survivors_stands(world):
    row, conversation = await _absorbed(world)
    await world.record("from-a-linked", LINE, conversation, _A)

    result = await ops.delete_conversation_thread("line", row)

    assert (result["thread_id"], result["removed"]) == (row, 1)
    assert await world.lua_env.store.thread_exists("line", row) is False
    assert await world.lua_env.store.thread_exists("line", conversation) is True
