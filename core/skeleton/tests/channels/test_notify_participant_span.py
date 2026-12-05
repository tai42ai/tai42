"""The best-effort answer-rejected participant notice seam (``_notify_participant``), wrapped in the
tier-1 send span.

In the inbound-webhook context there is no ambient trace, so the span is a gated
no-op — the notice is covered honestly without fabricating a rootless span, and a notify
failure is still swallowed (best-effort). Under an active trace the failure is recorded.
"""

from __future__ import annotations

from tai42_contract.channels import ChannelNotification, SendOutcome
from tests._fakes.addressing_channels import AddressingChannel, NotifyRecordingChannel

from tai42_skeleton.channels.inbound import InboundBridge, _notify_participant


class _FailingChannel(AddressingChannel):
    async def notify(self, notification: ChannelNotification) -> SendOutcome:
        raise RuntimeError("provider unreachable")


def _bridge() -> InboundBridge:
    return InboundBridge(
        channel_id="fakechan",
        our_identity="op-1",
        client_address="+15550001111",
        cap_key="+15550001111",
        provider_message_id="prov-msg-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        bridge_text="hello there",
    )


async def test_notice_sends_and_span_no_ops_without_a_trace(recording_monitoring, register_channel):
    recording_monitoring.writer.active_trace_id = None  # webhook context: no ambient trace
    channel = register_channel("fakechan", NotifyRecordingChannel())

    await _notify_participant(_bridge(), "your answer could not be accepted")

    assert channel.notifications == [
        ChannelNotification(
            message="your answer could not be accepted", recipient="+15550001111", sender_identity="op-1"
        )
    ]
    assert recording_monitoring.writer.spans == []  # gated no-op


async def test_notify_failure_is_swallowed_and_recorded_under_a_trace(recording_monitoring, register_channel):
    recording_monitoring.writer.active_trace_id = "trace-1"
    register_channel("fakechan", _FailingChannel())

    # Best-effort: the failure never propagates out of the notice.
    await _notify_participant(_bridge(), "closed")

    (update,) = recording_monitoring.writer.spans[0]["span"].updates
    assert update["level"].value == "ERROR"
