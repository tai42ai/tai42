"""The route's turn around a session's turn on a message the route delivered: the unseen and its state binding.

A session's turn on a route's message runs in the session's holder, after the route's turn recorded the session
that took the message. Before that turn starts the route owes the session what it owes a tool target's turn, in this
order: the thread's lines the session has not seen since its last turn there, read as a tool's ``turn.unseen`` is,
less what still waits on the session's queue; then its state binding, whose injections write the whole input
``{text, attachments, unseen}`` under the route's conversation state context. The handing is the route record's: from
it the record reads ``target_action`` ``"started"``, so the session's next turn stops there. The binding's updates
apply at the turn's end under the context stored with the input, whichever holder ends it; what they hold for the
reply's outcome is settled on the turn's replies.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from tai42_contract.agent_kinds import MemoryRole
from tai42_contract.conversations import ConversationRoute
from tai42_contract.states import StateContext

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord, MemoryAppended
from tai42_skeleton.conversations.outcome_settle import settle_replied_turn_writes
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn.context import _conversation_attribution, _conversation_state_context
from tai42_skeleton.conversations.turn.routing import _multichannel_context
from tai42_skeleton.conversations.turn.target import _resolve_existing_person
from tai42_skeleton.conversations.turn.unseen import MemoryLine, read_session_unseen
from tai42_skeleton.conversations.turn_handing import TurnHanding
from tai42_skeleton.sessions.input_binding import InputBinding, bind_input
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.route_turn import RouteTurnOpening

logger = logging.getLogger(__name__)


class _OpenedRouteTurn:
    """A route's turn opened on a session's turn: the input it shaped, the binding it runs under, the lines it read."""

    def __init__(
        self,
        *,
        message_id: str,
        session_id: str,
        shaped: ShapedInput,
        binding: InputBinding | None,
        pending: Sequence[str],
        stamped: Sequence[MemoryLine],
    ) -> None:
        self._message_id = message_id
        self._session_id = session_id
        self._input = shaped
        self._binding = binding
        self._pending = list(pending)
        self._stamped = list(stamped)

    @property
    def input(self) -> ShapedInput:
        return self._input

    @property
    def shaped(self) -> ShapedInput | None:
        return self._input if self._binding is not None else None

    @property
    def binding(self) -> InputBinding | None:
        return self._binding

    async def hand(self) -> None:
        lines: dict[str, list[MemoryRole]] = {}
        for line in self._stamped:
            lines.setdefault(line.record_id, []).append(line.role)
        stamp = MemoryAppended(target_kind="session", target_name=self._session_id, lines=lines) if lines else None
        await cache.get_conversations_manager().records.mark_turn_handed(
            self._message_id,
            TurnHanding(target=("session", self._session_id), unseen_pending=self._pending, memory_appended=stamp),
        )


async def _loaded_replies(reply_ids: Sequence[str]) -> list[ConversationRecord]:
    return await cache.get_conversations_manager().records.load_records(list(reply_ids))


async def _route_and_record(
    route_name: str, message_id: str, session_id: str
) -> tuple[ConversationRoute, ConversationRecord]:
    manager = cache.get_conversations_manager()
    route = await manager.get_route(route_name)
    if route is None:
        raise LookupError(f"route {route_name!r} of session {session_id}'s input no longer exists")
    record = await manager.records.get_record(message_id)
    if record is None:
        raise LookupError(f"record {message_id!r} of session {session_id}'s input no longer exists")
    return route, record


async def _turn_state_context(route: ConversationRoute, record: ConversationRecord) -> StateContext:
    """The route's conversation state context of the turn on ``record``'s message, as its route's turn deposits it."""
    multichannel = await _multichannel_context(route, address=record.client_address, accountable=record.client_address)
    person = await _resolve_existing_person(route, record, multichannel)
    attribution = _conversation_attribution(route, record, person)
    return _conversation_state_context(route, record, person, actor=attribution.user_id)


class RouteTurns:
    """The conversations bridge's side of a session's turn on a route-delivered message."""

    async def open(self, opening: RouteTurnOpening) -> _OpenedRouteTurn:
        """Read the route and its record and the unseen, then run the route's binding over the whole input."""
        route, record = await _route_and_record(opening.route_name, opening.message_id, opening.session_id)
        unseen = await read_session_unseen(
            route.route_name,
            record.thread_id,
            session_id=opening.session_id,
            own=record,
            read_queued=opening.read_queued,
        )
        written = ShapedInput(
            text=opening.body.text,
            attachments=opening.body.attachments,
            unseen=[ShapedLine(role=line.role, content=line.content) for line in unseen.memory_lines()],
        )
        config = await cache.get_conversations_manager().target_configs.get(route.target_kind, route.target_name)
        state_binding = config.state_binding if config is not None else None
        binding = None
        shaped = written
        if state_binding is not None:
            context = await _turn_state_context(route, record)
            shaped = await bind_input(accessors._app(), state_binding, context, written)
            binding = InputBinding(state_binding=state_binding, state_context=context)
        return _OpenedRouteTurn(
            message_id=record.message_id,
            session_id=opening.session_id,
            shaped=shaped,
            binding=binding,
            pending=unseen.waiting,
            stamped=unseen.read_lines(),
        )

    async def settle(self, message_id: str, reply_ids: Sequence[str]) -> None:
        """Settle, on its replies, what the turn on ``message_id``'s message held for its reply's outcome."""
        await settle_replied_turn_writes(message_id, lambda: _loaded_replies(reply_ids))

    async def take_back(self, message_id: str) -> None:
        """Take back the handing of ``message_id``'s message; a record that is gone hands nothing again."""
        if not await cache.get_conversations_manager().records.take_back_turn_handed(message_id):
            logger.warning(
                "conversations: record %s is gone, so the handing of its message is not taken back",
                message_id,
            )


__all__ = ["RouteTurns"]
