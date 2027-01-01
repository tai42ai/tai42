"""Every platform event topic must be SUBSCRIBABLE: a topic a hook cannot
register on fires into a namespace nobody can occupy (dotted topics
vs the hook door's single-segment charset). The check builds a real
``HookRegister`` on each emitted topic, so an event topic that hooks cannot
subscribe to fails here at introduction, not in production."""

from tai42_contract.hooks.models import HookRegister

from tai42_skeleton.channels.inbound import (
    ANSWER_REJECTED_EVENT_TOPIC,
    CALLBACK_DISCARDED_EVENT_TOPIC,
    INBOUND_UNROUTED_EVENT_TOPIC,
)
from tai42_skeleton.channels.inbound_events import (
    INBOUND_MEDIA_INGESTED_EVENT_TOPIC,
    INBOUND_MEDIA_REJECTED_EVENT_TOPIC,
)
from tai42_skeleton.channels.inbound_rejection import INBOUND_REJECTED_EVENT_TOPIC
from tai42_skeleton.conversations.delivery_events import DELIVERY_STATUS_CHANGED_EVENT_TOPIC
from tai42_skeleton.conversations.manual_inbound import MANUAL_INBOUND_EVENT_TOPIC
from tai42_skeleton.conversations.turn.failed_turn import TURN_FAILED_EVENT_TOPIC
from tai42_skeleton.interactions.ask.delivery import DELIVERY_FAILED_EVENT_TOPIC
from tai42_skeleton.interactions.reaction_failed import REACTION_FAILED_EVENT_TOPIC
from tai42_skeleton.interactions.reaper import (
    ASK_EXPIRED_UNANSWERED_EVENT_TOPIC,
    KILL_ABANDONED_EVENT_TOPIC,
    OUTCOME_DROPPED_UNTAKEN_EVENT_TOPIC,
    RESUME_ABANDONED_EVENT_TOPIC,
)

PLATFORM_EVENT_TOPICS = (
    ANSWER_REJECTED_EVENT_TOPIC,
    CALLBACK_DISCARDED_EVENT_TOPIC,
    INBOUND_UNROUTED_EVENT_TOPIC,
    INBOUND_REJECTED_EVENT_TOPIC,
    INBOUND_MEDIA_INGESTED_EVENT_TOPIC,
    INBOUND_MEDIA_REJECTED_EVENT_TOPIC,
    TURN_FAILED_EVENT_TOPIC,
    MANUAL_INBOUND_EVENT_TOPIC,
    DELIVERY_STATUS_CHANGED_EVENT_TOPIC,
    DELIVERY_FAILED_EVENT_TOPIC,
    REACTION_FAILED_EVENT_TOPIC,
    ASK_EXPIRED_UNANSWERED_EVENT_TOPIC,
    KILL_ABANDONED_EVENT_TOPIC,
    OUTCOME_DROPPED_UNTAKEN_EVENT_TOPIC,
    RESUME_ABANDONED_EVENT_TOPIC,
)


def test_every_platform_event_topic_is_hook_subscribable():
    for topic in PLATFORM_EVENT_TOPICS:
        hook = HookRegister(
            name="watchdog",
            topic=topic,
            target_kind="tool",
            target_name="notify_user",
            tool_kwargs={"message": "x"},
            runs_as="usr-watchdog",
        )
        assert hook.topic == topic
