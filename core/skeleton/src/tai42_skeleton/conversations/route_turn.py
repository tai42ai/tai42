"""The route's turn around a session's turn on a message the route delivered: the unseen, its programs, its binding.

A session's turn on a route's message runs in the session's holder, after the route's turn recorded the session
that took the message. Before that turn starts the route owes the session what it owes a tool target's turn, in this
order: the thread's lines the session has not seen since its last turn there, read as a tool's ``turn.unseen`` is,
less what still waits on the session's queue; then its start program, which reads the document a tool target's turn
is dispatched from and builds the whole input ``{text, attachments, unseen}`` — or none, and the input is dropped; then
its state binding, whose injections write that input under the route's conversation state context. The input each
leaves is admitted as the input act admits one, binding no media. The reply window and the parked questions are read
only for a start program. The handing is the route record's: from it the record reads ``target_action`` ``"started"``,
so the session's next turn stops there. The binding's updates apply at the turn's end under the context stored with the
input, whichever holder ends it; what they hold for the reply's outcome is settled on the replies that name the turn.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast

from pydantic import ValidationError
from tai42_contract.conversations import ConversationRoute, Person, door_channel
from tai42_contract.interactions import served_media_id
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateContext
from tai42_kit.interactions.door_contract import evaluate_door_contract, parked_entries_for_jq

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.outcome_settle import settle_replied_turn_writes
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn.context import _conversation_attribution, _conversation_state_context
from tai42_skeleton.conversations.turn.hand_over import hand_turn, take_back_turn
from tai42_skeleton.conversations.turn.overlap import delivered_batch, turn_attachments
from tai42_skeleton.conversations.turn.payload import turn_payload
from tai42_skeleton.conversations.turn.reply_window import read_turn_reply_window
from tai42_skeleton.conversations.turn.routing import _multichannel_context
from tai42_skeleton.conversations.turn.target import _resolve_existing_person
from tai42_skeleton.conversations.turn.unseen import ThreadUnseen, read_session_unseen
from tai42_skeleton.interactions.parked_runs import list_parked_for
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.input_binding import InputBinding, InputBindingError, bind_input
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.route_turn import RouteTurnOpening, StartProgramError


class _OpenedRouteTurn:
    """A route's turn opened on a session's turn: the input it shaped, the binding it runs under, the lines it read."""

    def __init__(
        self,
        *,
        message_id: str,
        shaped: ShapedInput,
        shaped_by_route: bool,
        binding: InputBinding | None,
        unseen: ThreadUnseen,
    ) -> None:
        self._message_id = message_id
        self._input = shaped
        self._shaped_by_route = shaped_by_route
        self._binding = binding
        self._unseen = unseen

    @property
    def input(self) -> ShapedInput:
        return self._input

    @property
    def shaped(self) -> ShapedInput | None:
        return self._input if self._shaped_by_route else None

    @property
    def binding(self) -> InputBinding | None:
        return self._binding

    async def hand(self) -> None:
        await hand_turn(self._message_id, self._unseen, self._unseen.waiting)


async def _turn_replies(message_id: str, reply_ids: Sequence[str]) -> list[ConversationRecord]:
    """The records of ``reply_ids`` that name the turn on ``message_id``'s message: a silenced reply names none."""
    replies = await cache.get_conversations_manager().records.load_records(list(reply_ids))
    return [reply for reply in replies if reply.turn_message_id == message_id]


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


@dataclass(frozen=True, slots=True)
class _TurnScope:
    """The person of the turn on a record's message and the route's conversation state context, as a tool's turn."""

    person: Person | None
    context: StateContext


async def _turn_scope(route: ConversationRoute, record: ConversationRecord) -> _TurnScope:
    """The scope of the turn on ``record``'s message, as its route's turn deposits it."""
    multichannel = await _multichannel_context(route, address=record.client_address, accountable=record.client_address)
    person = await _resolve_existing_person(route, record, multichannel)
    attribution = _conversation_attribution(route, record, person)
    return _TurnScope(person, _conversation_state_context(route, record, person, actor=attribution.user_id))


def _media_id(ref: object) -> object:
    """A built attachment as a media id: a served reference read as the id it serves, anything else as it is."""
    if isinstance(ref, str):
        return served_media_id(ref) or ref
    return ref


def _with_media_ids(member: object) -> object:
    """``member`` (the built input or one of its lines) with each attachment of a list of them read as a media id."""
    if not isinstance(member, dict):
        return member
    fields = cast("dict[str, object]", member)
    attachments = fields.get("attachments")
    if not isinstance(attachments, list):
        return fields
    return fields | {"attachments": [_media_id(ref) for ref in cast("list[object]", attachments)]}


def _built_input(built: dict[str, object]) -> ShapedInput:
    """The input a start program ``built``; another shape raises."""
    lines = built.get("unseen")
    if isinstance(lines, list):
        built = built | {"unseen": [_with_media_ids(line) for line in cast("list[object]", lines)]}
    try:
        shaped = ShapedInput.model_validate(_with_media_ids(built))
    except ValidationError as exc:
        raise StartProgramError(f"start_expr built an input of another shape: {exc}") from exc
    return shaped


async def _admit_input(opening: RouteTurnOpening, shaped: ShapedInput, admitted: Sequence[str]) -> None:
    """Admit ``shaped`` as the input act admits an input; a refusal raises the act's ``BadRequestError``.

    It holds a text or an attachment, and each media it carries that neither the written input nor ``admitted`` holds
    is admitted to the input.
    """
    if SessionInput(text=shaped.text, attachments=shaped.attachments).is_empty:
        raise BadRequestError("empty input")
    added = [media_id for media_id in shaped.attachments if media_id not in (*opening.body.attachments, *admitted)]
    if added:
        await opening.admit_media(added)


async def _start_program_input(
    route: ConversationRoute,
    record: ConversationRecord,
    opening: RouteTurnOpening,
    unseen: ThreadUnseen,
    scope: _TurnScope,
) -> ShapedInput | None:
    """The input the route's start program builds over the turn's payload; ``None`` where it builds none.

    The payload is a tool target's, its ``params`` read from the route's record of the message and the messages the
    turn gathered read back from the thread. A failure, or an input the session does not take, raises
    :class:`StartProgramError`.
    """
    window = await read_turn_reply_window(door_channel(record.door), record.our_identity, record.client_address)
    parked = parked_entries_for_jq(await list_parked_for(scope.context))
    batch = await delivered_batch(route, record)
    payload = turn_payload(
        route,
        opening.body.text or "",
        record.client_address,
        record.thread_id,
        record=record,
        batch=batch,
        person=scope.person,
        params=record.inbound_params,
        form=record.inbound_form,
        form_tag=record.inbound_form_tag,
        attachments=turn_attachments(route, batch, record.inbound_attachments),
        location=record.inbound_location,
        reply_window=window,
        unseen=unseen,
    )
    try:
        contract = await evaluate_door_contract(route, payload, parked)
    except Exception as exc:
        raise StartProgramError(f"start_expr error: {exc}") from exc
    start = cast("dict[str, object] | None", contract.start)
    if start is None:
        return None
    built = _built_input(start)
    try:
        await _admit_input(opening, built, ())
    except BadRequestError as exc:
        raise StartProgramError(f"start_expr built an input the session does not take: {exc}") from exc
    return built


class RouteTurns:
    """The conversations bridge's side of a session's turn on a route-delivered message."""

    async def open(self, opening: RouteTurnOpening) -> _OpenedRouteTurn | None:
        """Read the route, its record and the unseen, run the start program, then the binding over its input.

        ``None`` where the start program built no input.
        """
        route, record = await _route_and_record(opening.route_name, opening.message_id, opening.session_id)
        unseen = await read_session_unseen(
            route.route_name,
            record.thread_id,
            session_id=opening.session_id,
            own=record,
            read_queued=opening.read_queued,
        )
        shaped = ShapedInput(
            text=opening.body.text,
            attachments=opening.body.attachments,
            unseen=[
                ShapedLine(role=line.role, content=line.content, attachments=list(line.attachments))
                for line in unseen.memory_lines()
            ],
        )
        config = await cache.get_conversations_manager().target_configs.get(route.target_kind, route.target_name)
        state_binding = config.state_binding if config is not None else None
        scope = await _turn_scope(route, record) if route.start_expr is not None or state_binding is not None else None
        if route.start_expr is not None and scope is not None:
            built = await _start_program_input(route, record, opening, unseen, scope)
            if built is None:
                return None
            shaped = built
        binding = None
        if state_binding is not None and scope is not None:
            bound = await bind_input(accessors._app(), state_binding, scope.context, shaped)
            try:
                await _admit_input(opening, bound, shaped.attachments)
            except BadRequestError as exc:
                raise InputBindingError(f"state binding left an input the session does not take: {exc}") from exc
            shaped = bound
            binding = InputBinding(state_binding=state_binding, state_context=scope.context)
        return _OpenedRouteTurn(
            message_id=record.message_id,
            shaped=shaped,
            shaped_by_route=scope is not None,
            binding=binding,
            unseen=unseen,
        )

    async def settle(self, message_id: str, reply_ids: Sequence[str]) -> None:
        """Settle, on the replies of ``reply_ids`` that name it, what the turn on ``message_id``'s message held."""
        await settle_replied_turn_writes(message_id, lambda: _turn_replies(message_id, reply_ids))

    async def take_back(self, message_id: str) -> None:
        """Take back the handing of ``message_id``'s message; a record that is gone hands nothing again."""
        await take_back_turn(message_id)


__all__ = ["RouteTurns"]
