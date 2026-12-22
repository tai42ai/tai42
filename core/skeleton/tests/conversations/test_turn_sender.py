"""Whether the participant sent the turn a record answers, for every record the platform keeps of a conversation."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.turn_sender import answers_participant_turn

_OPERATOR = {"origin": "operator", "caller_principal": "svc", "inbound_text": ""}


@pytest.mark.parametrize(
    ("fields", "sent"),
    [
        pytest.param({"inbound_text": "hi"}, True, id="a message"),
        pytest.param(
            {"inbound_kind": "event", "inbound_event": {"event_id": "e-1"}, "inbound_text": ""}, False, id="an event"
        ),
        pytest.param(_OPERATOR, True, id="the late reply or session reply to a message"),
        pytest.param(_OPERATOR | {"inbound_kind": "event"}, False, id="the late reply or session reply to an event"),
        pytest.param(_OPERATOR | {"engine_originated": True}, False, id="the reply of a turn the engine opened"),
        pytest.param(_OPERATOR | {"operator_send": True}, False, id="an operator's hand send"),
        pytest.param({"origin": "send", "sent_by": "notice", "inbound_text": ""}, False, id="a send record"),
    ],
)
def test_only_a_reply_to_the_participant_s_own_message_answers_a_turn_they_sent(
    fields: dict[str, Any], sent: bool
) -> None:
    record = ConversationRecord(
        **{
            "message_id": "m-1",
            "route_name": "line",
            "door": "channel:twilio",
            "thread_id": "bridge:line:+1",
            "client_address": "+1",
            "our_identity": "+2",
            "origin": "client",
            "answer_status": "answered",
            "answer": "the answer",
            "delivery_status": DeliveryStatus.PENDING_DELIVERY,
            "created_at": 1.0,
            "updated_at": 1.0,
        }
        | fields
    )

    assert answers_participant_turn(record) is sent
