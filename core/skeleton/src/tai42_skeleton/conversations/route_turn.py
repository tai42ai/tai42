"""The route's turn around a session's turn on a message the route delivered: its state binding and the unseen.

A session's turn on a route's message runs in the session's holder, after the route's turn recorded the session
that took the message. Around it the route owes the session what it owes a tool target's turn, under the route's
conversation state context: its state binding — injections into the input before the turn, the input they leave
still a session's input, updates over the turn's value after a clean end — and the thread's lines the session has
not seen since its last turn there, read as a tool's ``turn.unseen`` is, less what still waits on the session's
queue, and handed once. The handing is the route
record's: from it the record reads ``target_action`` ``"started"``, so the session's next turn stops there.

A session's turn may end under another holder than the one that started it, so the binding's updates are deferred
as a parked run's are: the handing records the binding with the input its injections left, and the turn's end
applies the updates over its value, under the holder that opened the route's turn or the one that resumed it.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import AsyncExitStack
from typing import Any

from pydantic import JsonValue, ValidationError
from tai42_contract.agent_kinds import MemoryRole, UnseenLine
from tai42_contract.conversations import ConversationRoute
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateContext

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord, MemoryAppended
from tai42_skeleton.conversations.outcome_settle import settle_replied_turn_writes
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn.context import _conversation_attribution, _conversation_state_context
from tai42_skeleton.conversations.turn.routing import _multichannel_context
from tai42_skeleton.conversations.turn.target import _resolve_existing_person
from tai42_skeleton.conversations.turn.unseen import ThreadUnseen, read_session_unseen
from tai42_skeleton.conversations.turn_handing import HandedBinding, TurnHanding
from tai42_skeleton.sessions.route_turn import (
    OpenedRouteTurn,
    RouteBindingError,
    RouteTurn,
    RouteTurnOpening,
    RouteTurnResuming,
)
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.door_run import door_run
from tai42_skeleton.tools.run_value import serialize_tool_result
from tai42_skeleton.tools.state_binding import apply_binding_updates, deferred_binding_scope

logger = logging.getLogger(__name__)


class _RouteTurnSpan:
    """A route's turn open around a session's turn: the scope it holds until :meth:`close`, the binding it applies."""

    def __init__(self, *, scope: AsyncExitStack, message_id: str, binding: HandedBinding | None) -> None:
        self._scope = scope
        self._message_id = message_id
        self._binding = binding

    async def close(self, value: JsonValue | None, reply_ids: Sequence[str]) -> None:
        binding = self._binding if value is not None else None
        try:
            try:
                if binding is not None:
                    await apply_binding_updates(
                        accessors._app(),
                        binding.binding,
                        dict(binding.run_input),
                        serialize_tool_result(value),
                        binding.door_id,
                    )
            except Exception as exc:
                raise RouteBindingError(f"state binding update failed: {exc}") from exc
            finally:
                await self._scope.aclose()
        finally:
            if binding is not None:
                await _settle_held(self._message_id, binding, reply_ids)


class _OpenedRouteTurn(_RouteTurnSpan):
    """A route's turn opened on a session's turn: the input its binding left and the lines the session is owed."""

    def __init__(
        self,
        *,
        scope: AsyncExitStack,
        message_id: str,
        binding: HandedBinding | None,
        session_id: str,
        body: SessionInput,
        unseen: ThreadUnseen,
    ) -> None:
        super().__init__(scope=scope, message_id=message_id, binding=binding)
        self._session_id = session_id
        self._input = body
        self._pending = list(unseen.waiting)
        self._unseen = [UnseenLine(role=line.role, content=line.content) for line in unseen.memory_lines()]
        self._stamped = unseen.read_lines()

    @property
    def input(self) -> SessionInput:
        return self._input

    @property
    def unseen(self) -> list[UnseenLine]:
        return self._unseen

    async def hand(self) -> None:
        lines: dict[str, list[MemoryRole]] = {}
        for line in self._stamped:
            lines.setdefault(line.record_id, []).append(line.role)
        stamp = MemoryAppended(target_kind="session", target_name=self._session_id, lines=lines) if lines else None
        await cache.get_conversations_manager().records.mark_turn_handed(
            self._message_id,
            TurnHanding(
                target=("session", self._session_id),
                unseen_pending=self._pending,
                memory_appended=stamp,
                binding=self._binding,
            ),
        )


async def _loaded_replies(reply_ids: Sequence[str]) -> list[ConversationRecord]:
    return await cache.get_conversations_manager().records.load_records(list(reply_ids))


async def _settle_held(message_id: str, binding: HandedBinding, reply_ids: Sequence[str]) -> None:
    """Settle, on its replies, what the turn on ``message_id``'s message held: only an update ``on: outcome`` holds."""
    held = any(update.on == "outcome" for attach in binding.binding.states for update in attach.updates)
    if held:
        await settle_replied_turn_writes(message_id, lambda: _loaded_replies(reply_ids))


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

    async def open(self, opening: RouteTurnOpening) -> OpenedRouteTurn:
        """Read the route and its record, apply the binding's injections, read the unseen; the scope stays open.

        The door's run parks for the turn: its updates are the route's turn's end's, over the turn's value.
        """
        route, record = await _route_and_record(opening.route_name, opening.message_id, opening.session_id)
        config = await cache.get_conversations_manager().target_configs.get(route.target_kind, route.target_name)
        binding = config.state_binding if config is not None else None
        run_input: dict[str, Any] = opening.body.model_dump(mode="json")
        scope = AsyncExitStack()
        try:
            scope.enter_context(state_context(await _turn_state_context(route, record)))
            try:
                run = await scope.enter_async_context(door_run(accessors._app(), binding, run_input, route.target_name))
            except Exception as exc:
                raise RouteBindingError(f"state binding injection failed: {exc}") from exc
            run.observe_park()
            try:
                body = SessionInput.model_validate(run_input) if binding is not None else opening.body
            except ValidationError as exc:
                raise RouteBindingError(f"state binding left no session input: {exc}") from exc
            handed = (
                None
                if binding is None
                else HandedBinding(binding=binding, run_input=run_input, door_id=route.target_name)
            )
            unseen = await read_session_unseen(
                route.route_name,
                record.thread_id,
                session_id=opening.session_id,
                own=record,
                read_queued=opening.read_queued,
            )
        except BaseException:
            await scope.aclose()
            raise
        return _OpenedRouteTurn(
            scope=scope,
            message_id=record.message_id,
            binding=handed,
            session_id=opening.session_id,
            body=body,
            unseen=unseen,
        )

    async def resume(self, resuming: RouteTurnResuming) -> RouteTurn:
        """Open again, for the turn's end, the route's turn its handing recorded; a message never handed raises."""
        route, record = await _route_and_record(resuming.route_name, resuming.message_id, resuming.session_id)
        handing = await cache.get_conversations_manager().records.turn_handing(resuming.message_id)
        if handing is None:
            raise LookupError(
                f"record {resuming.message_id!r} of session {resuming.session_id}'s input was never handed to its turn"
            )
        scope = AsyncExitStack()
        try:
            scope.enter_context(state_context(await _turn_state_context(route, record)))
            await scope.enter_async_context(door_run(accessors._app(), None, {}, route.target_name))
            if handing.binding is not None:
                handed = handing.binding
                scope.enter_context(deferred_binding_scope(handed.binding, dict(handed.run_input), handed.door_id))
        except BaseException:
            await scope.aclose()
            raise
        return _RouteTurnSpan(scope=scope, message_id=record.message_id, binding=handing.binding)

    async def settle(self, message_id: str, reply_ids: Sequence[str]) -> None:
        """Settle what the turn its handing recorded held, on its replies; a message never handed held nothing."""
        handing = await cache.get_conversations_manager().records.turn_handing(message_id)
        if handing is not None and handing.binding is not None:
            await _settle_held(message_id, handing.binding, reply_ids)

    async def take_back(self, message_id: str) -> None:
        """Take back the handing of ``message_id``'s message; a record that is gone hands nothing again."""
        if not await cache.get_conversations_manager().records.take_back_turn_handed(message_id):
            logger.warning(
                "conversations: record %s is gone, so the handing of its message is not taken back",
                message_id,
            )


__all__ = ["RouteTurns"]
