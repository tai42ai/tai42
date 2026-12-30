"""A hook subscribed to ``conversations_delivery_status_changed`` acts on the delivery outcome it names.

A neutral consumer — a ``relay`` tool fed the message and thread ids — subscribes with a condition on
``status`` and receives the acceptance of one message, not the failure of another.
"""

from __future__ import annotations

import time

from tai42_contract.conversations import channel_door
from tai42_contract.hooks import HookParams
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations.delivery_events import (
    DELIVERY_STATUS_CHANGED_EVENT_TOPIC,
    announce_delivery_status,
    delivery_status_payload,
)
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.send_models import SentMessage
from tai42_skeleton.hooks import cache as hooks_cache
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings


def _landed(message_id: str, status: DeliveryStatus, **update) -> ConversationRecord:
    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="chat-line",
        door=channel_door("chat-line"),
        thread_id="bridge:chat-line:+15550002222",
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="client",
        inbound_text="hi",
        answer_status="answered",
        answer="hello",
        delivery_status=status,
        created_at=now,
        updated_at=now,
        **update,
    )


async def test_a_hook_on_the_topic_relays_the_accepted_message_and_not_the_failed_one(hook_runs, make_app, monkeypatch):
    app = make_app()
    manager = hook_runs.use(InMemoryHooksManager(HooksSettings()))
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: manager)
    await manager.register(
        HookParams(
            name="relay",
            topic=DELIVERY_STATUS_CHANGED_EVENT_TOPIC,
            target_kind="tool",
            target_name="relay",
            owner="k-relay",
            runs_as="k-relay",
            runs_as_fingerprint="fp-relay",
            condition=TemplatedText(content='.status == "provisional"'),
            start_expr=TemplatedText(content="{message: .message_id, thread: .thread_id, ids: .provider_message_ids}"),
        )
    )

    accepted = _landed(
        "m-1",
        DeliveryStatus.PROVISIONAL,
        sends=[SentMessage(part=0, chars=5, provider_message_ids=["w-1"])],
    )
    await announce_delivery_status(delivery_status_payload(accepted))
    await announce_delivery_status(
        delivery_status_payload(_landed("m-2", DeliveryStatus.FAILED, error="the medium refused the send"))
    )
    await hook_runs.drain()

    assert app.tools.runs == [("relay", {"message": "m-1", "thread": "bridge:chat-line:+15550002222", "ids": ["w-1"]})]
