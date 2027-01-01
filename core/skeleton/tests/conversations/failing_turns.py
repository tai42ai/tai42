"""The failing target, the turns and the event submissions the target-failure tests drive."""

from __future__ import annotations

from tai42_contract.conversations import ConversationEvent, ConversationEventSubmission
from tai42_contract.interactions import RunTerminalFailed

from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.runs.chokepoint import delivery_fire

from .conftest import FakeChannel, _settle, _wire_tool
from .fake_record_redis import FakeRecordRedis

#: The reply text a route sets for a failed turn.
ROUTE_TEXT = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
#: A run's failed terminal outcome, its error carrying a detail no participant may see.
OUTCOME = {"status": "error", "error": "upstream 503: internal stack detail"}


async def accept_turn() -> str:
    """Accept one twilio message on ``line`` and let its turn run; answers the record id."""
    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    return message_id


def raising(failure: RunTerminalFailed):
    """A tool function that raises ``failure``."""

    def _fn(_kw):
        raise failure

    return _fn


def event_submission(*, address: str, event_id: str = "evt-1", wait_seconds: int = 0) -> ConversationEventSubmission:
    """A ``provider.update`` event submitted for ``address``."""
    return ConversationEventSubmission(
        address=address,
        event=ConversationEvent(event_id=event_id, kind="provider.update", payload={}),
        wait_seconds=wait_seconds,
    )


async def open_channel_thread(env: FakeRecordRedis, monkeypatch, channel: FakeChannel) -> None:
    """Open the ``tool-line`` thread with one ordinary message turn; the caller re-wires its tool."""
    env.seed_route("tool-line")
    _wire_tool(monkeypatch, lambda _kw: "seed")
    await accept_turn()
    channel.sends.clear()


async def fire_in_delivery(tool, **kw):
    """Call ``tool`` inside the delivery fire of its ``completion_id``."""
    with delivery_fire(kw["completion_id"]):
        return await tool(**kw)
