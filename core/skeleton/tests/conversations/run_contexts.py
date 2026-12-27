"""What a conversation's tool run carries: in its turn, and in a resume out of any turn."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from tai42_contract.conversations import ConversationTurnRef, reset_conversation_turn, set_conversation_turn
from tai42_contract.interactions import DeliveryAddress
from tai42_contract.states import StateContext
from tai42_contract.tools import RunDelivery, run_delivery

from tai42_skeleton.conversations.turn.completion_delivery import DELIVER_TOOL_COMPLETION_NAME
from tai42_skeleton.states.context import state_context


@contextmanager
def conversation_run(thread_id: str, client_address: str) -> Iterator[None]:
    """The run ``client_address`` started on ``thread_id`` through the ``line`` route, out of any turn."""
    address = DeliveryAddress(
        tool=DELIVER_TOOL_COMPLETION_NAME,
        context={"route_name": "line", "client_address": client_address, "message_id": "lead"},
    )
    context = StateContext(door="channel:twilio", candidates=None, thread=thread_id, turn_id="lead")
    with state_context(context), run_delivery(RunDelivery("rd-1", address)):
        yield


@contextmanager
def conversation_turn(thread_id: str, client_address: str, message_id: str) -> Iterator[None]:
    """The run ``client_address`` started on ``thread_id``, inside the turn of their message ``message_id``."""
    token = set_conversation_turn(ConversationTurnRef(message_id=message_id, route_name="line"))
    try:
        with conversation_run(thread_id, client_address):
            yield
    finally:
        reset_conversation_turn(token)
