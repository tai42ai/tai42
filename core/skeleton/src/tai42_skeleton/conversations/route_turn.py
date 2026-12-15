"""The route's turn around a session's turn on a message the route delivered: its state binding and the unseen.

A session's turn on a route's message runs in the session's holder, after the route's turn recorded the session
that took the message. Around it the route owes the session what it owes a tool target's turn, under the route's
conversation state context: its state binding — injections into the input before the turn, the input they leave
still a session's input, updates over the turn's value after a clean end — and the thread's lines the session has
not seen since its last turn there, read as a tool's ``turn.unseen`` is and handed once. The handing is the route
record's: from it the record reads ``target_action`` ``"started"``, so the session's next turn stops there.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

from pydantic import JsonValue, ValidationError
from tai42_contract.agent_kinds import MemoryLine, MemoryRole
from tai42_contract.conversations import ConversationRoute
from tai42_contract.sessions import SessionInput

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord, MemoryAppended
from tai42_skeleton.conversations.outcome_settle import settle_replied_turn_writes
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn.context import _conversation_attribution, _conversation_state_context
from tai42_skeleton.conversations.turn.routing import _multichannel_context
from tai42_skeleton.conversations.turn.target import _resolve_existing_person
from tai42_skeleton.conversations.turn.unseen import ThreadUnseen, read_unseen
from tai42_skeleton.sessions.route_turn import OpenedRouteTurn, RouteBindingError, RouteTurnOpening
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.door_run import DoorRun, door_run
from tai42_skeleton.tools.run_value import serialize_tool_result

if TYPE_CHECKING:
    from tai42_contract.states import StateBinding

logger = logging.getLogger(__name__)


class _OpenedRouteTurn:
    """A route's turn open around a session's turn: the scope it holds until :meth:`close`."""

    def __init__(
        self,
        *,
        scope: AsyncExitStack,
        run: DoorRun,
        binding: StateBinding | None,
        record: ConversationRecord,
        session_id: str,
        body: SessionInput,
        unseen: ThreadUnseen,
    ) -> None:
        self._scope = scope
        self._run = run
        self._binding = binding
        self._record = record
        self._session_id = session_id
        self._body = body
        self._unseen = unseen
        self._lines = unseen.memory_lines()

    @property
    def input(self) -> SessionInput:
        return self._body

    @property
    def unseen(self) -> list[MemoryLine]:
        return self._lines

    async def hand(self) -> None:
        handed: dict[str, list[MemoryRole]] = {}
        for line in self._lines:
            handed.setdefault(line.record_id, []).append(line.role)
        stamp = MemoryAppended(target_kind="session", target_name=self._session_id, lines=handed) if handed else None
        await cache.get_conversations_manager().records.mark_turn_handed(
            self._record.message_id,
            target=("session", self._session_id),
            unseen_pending=self._unseen.pending_ids,
            memory_appended=stamp,
        )

    async def close(self, value: JsonValue | None, reply_ids: Sequence[str]) -> None:
        updating = self._binding is not None and value is not None
        if value is not None:
            self._run.observe(serialize_tool_result(value))
        try:
            await self._scope.aclose()
        except Exception as exc:
            raise RouteBindingError(f"state binding update failed: {exc}") from exc
        finally:
            if updating:
                replies = await cache.get_conversations_manager().records.load_records(list(reply_ids))
                await settle_replied_turn_writes(self._record.message_id, replies)


async def _opened_record(opening: RouteTurnOpening) -> tuple[ConversationRoute, ConversationRecord]:
    manager = cache.get_conversations_manager()
    route = await manager.get_route(opening.route_name)
    if route is None:
        raise LookupError(f"route {opening.route_name!r} of session {opening.session_id}'s input no longer exists")
    record = await manager.records.get_record(opening.message_id)
    if record is None:
        raise LookupError(f"record {opening.message_id!r} of session {opening.session_id}'s input no longer exists")
    return route, record


class RouteTurns:
    """The conversations bridge's side of a session's turn on a route-delivered message."""

    async def open(self, opening: RouteTurnOpening) -> OpenedRouteTurn:
        """Read the route and its record, apply the binding's injections, read the unseen; the scope stays open."""
        route, record = await _opened_record(opening)
        multichannel = await _multichannel_context(
            route, address=record.client_address, accountable=record.client_address
        )
        person = await _resolve_existing_person(route, record, multichannel)
        attribution = _conversation_attribution(route, record, person)
        context = _conversation_state_context(route, record, person, actor=attribution.user_id)
        config = await cache.get_conversations_manager().target_configs.get(route.target_kind, route.target_name)
        binding = config.state_binding if config is not None else None
        run_input: dict[str, Any] = opening.body.model_dump(mode="json")
        scope = AsyncExitStack()
        try:
            scope.enter_context(state_context(context))
            try:
                run = await scope.enter_async_context(door_run(accessors._app(), binding, run_input, route.target_name))
            except Exception as exc:
                raise RouteBindingError(f"state binding injection failed: {exc}") from exc
            try:
                body = SessionInput.model_validate(run_input) if binding is not None else opening.body
            except ValidationError as exc:
                raise RouteBindingError(f"state binding left no session input: {exc}") from exc
            unseen = await read_unseen(
                route.route_name,
                record.thread_id,
                target=("session", opening.session_id),
                skip=frozenset({record.message_id}),
                after=(record.created_at, record.message_id),
            )
        except BaseException:
            await scope.aclose()
            raise
        return _OpenedRouteTurn(
            scope=scope,
            run=run,
            binding=binding,
            record=record,
            session_id=opening.session_id,
            body=body,
            unseen=unseen,
        )

    async def take_back(self, message_id: str) -> None:
        """Take back the handing of ``message_id``'s message; a record that is gone hands nothing again."""
        if not await cache.get_conversations_manager().records.take_back_turn_handed(message_id):
            logger.warning(
                "conversations: record %s is gone, so the handing of its message to a lost turn is not taken back",
                message_id,
            )


__all__ = ["RouteTurns"]
