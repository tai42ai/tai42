"""The route's turn around a session's turn on a message the route delivered: the unseen, its programs, its binding.

A session's turn on a route's message runs in the session's holder, after the route's turn recorded the session
that took the message. Before that turn starts the route owes the session what it owes a tool target's turn, in this
order: the thread's lines the session has not seen since its last turn there, read as a tool's ``turn.unseen`` is,
less what still waits on the session's queue; then its start program, which reads the document a tool target's turn
is dispatched from and builds the whole input ``{text, attachments, unseen}`` — or none, and the input is dropped; then
its state binding, whose injections write that input under the route's conversation state context. The input each
leaves is admitted as the input act admits one, claiming no media. The reply window and the parked questions are read
only for a start program. The handing is the route record's: from it the record reads ``target_action`` ``"started"``,
so the session's next turn stops there. The binding's updates apply at the turn's end under the context stored with the
input, whichever holder ends it; what they hold for the reply's outcome is settled on the replies that name the turn.
The message's working sign runs from the opened turn's own step to the turn's end or its take-back, from which its
record owes no reply. The route's conversion lines and its owner are read with the route; the opening converts nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tai42_contract.conversations import ConversationRoute, Person, door_channel
from tai42_contract.media_formats import ConversionLine
from tai42_contract.states import StateContext
from tai42_kit.interactions.door_contract import parked_entries_for_jq
from tai42_kit.interactions.start_program import evaluate_start_program, raised_as_start_program_error
from tai42_kit.utils.data.jq_library_provider import bound_view

from tai42_skeleton.conversations import cache, working_signal
from tai42_skeleton.conversations.language import conversation_locales
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.outcome_settle import settle_replied_turn_writes
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn.context import _conversation_attribution, _conversation_state_context
from tai42_skeleton.conversations.turn.hand_over import hand_turn, take_back_turn
from tai42_skeleton.conversations.turn.overlap import Batch, delivered_batch, turn_attachments
from tai42_skeleton.conversations.turn.payload import turn_payload
from tai42_skeleton.conversations.turn.reply_window import read_turn_reply_window
from tai42_skeleton.conversations.turn.routing import _multichannel_context, _resolve_existing_person
from tai42_skeleton.conversations.turn.unseen import ThreadUnseen, read_session_unseen
from tai42_skeleton.interactions.parked_runs import list_parked_for
from tai42_skeleton.sessions.input_binding import InputBinding, bind_input
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine, program_built_input
from tai42_skeleton.sessions.input_step_refusal import refused_as_binding_failure, refused_as_start_program_failure
from tai42_skeleton.sessions.route_turn import RouteTurnOpening


class _OpenedRouteTurn:
    """A route's turn opened on a session's turn.

    It holds the input it shaped, the binding it runs under, the thread's lines it read, and the route's conversion
    lines and owner.
    """

    def __init__(
        self,
        *,
        route: ConversationRoute,
        record: ConversationRecord,
        shaped: ShapedInput,
        shaped_by_route: bool,
        binding: InputBinding | None,
        unseen: ThreadUnseen,
    ) -> None:
        self._route = route
        self._record = record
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

    @property
    def route_name(self) -> str:
        return self._route.route_name

    @property
    def conversions(self) -> Sequence[ConversionLine]:
        return self._route.conversions

    @property
    def route_owner(self) -> str:
        return self._route.owner

    def start_sign(self) -> None:
        working_signal.start_turn(self._record, self._route)

    async def hand(self) -> None:
        await hand_turn(self._record.message_id, self._unseen, self._unseen.waiting)


async def _end_answering(message_id: str) -> None:
    """End the working sign of ``message_id``'s message and the reply its record owes; a record gone owes none."""
    working_signal.stop(message_id)
    await cache.get_conversations_manager().records.end_session_turn(message_id)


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
    """The scope of the turn on a record's message, as a tool's turn has it.

    Its person, the conversation's languages and the route's conversation state context.
    """

    person: Person | None
    locales: tuple[str, ...]
    context: StateContext


async def _turn_scope(route: ConversationRoute, record: ConversationRecord) -> _TurnScope:
    """The scope of the turn on ``record``'s message, as its route's turn deposits it."""
    multichannel = await _multichannel_context(route, address=record.client_address, accountable=record.client_address)
    person = await _resolve_existing_person(record.thread_id, multichannel)
    attribution = _conversation_attribution(route, record, person)
    locales = await conversation_locales(
        route, thread_id=record.thread_id, person=person, inbound_locale=record.inbound_locale
    )
    context = _conversation_state_context(route, record, person, locales=locales, actor=attribution.user_id)
    return _TurnScope(person, locales, context)


async def _admit_input(opening: RouteTurnOpening, shaped: ShapedInput, admitted: Sequence[str]) -> None:
    """Admit ``shaped`` through the input act's admission; a refusal raises the act's ``BadRequestError``.

    A media the written input or ``admitted`` holds was admitted before.
    """
    await opening.admit_input(shaped, (*opening.body.attachments, *admitted))


async def _start_program_input(
    route: ConversationRoute,
    record: ConversationRecord,
    batch: Batch,
    opening: RouteTurnOpening,
    unseen: ThreadUnseen,
    scope: _TurnScope,
) -> ShapedInput | None:
    """The input the route's start program builds over the turn's payload; ``None`` where it builds none.

    The payload is a tool target's, its ``params`` read from the route's record of the message and the messages the
    turn gathered read back from the thread; the program composes in the route owner's view of the jq library. A
    failure of the program, or an input the session does not take, raises
    :class:`~tai42_kit.interactions.start_program.StartProgramError`; any other failure of its run propagates as itself.
    """
    window = await read_turn_reply_window(door_channel(route.door), route.our_identity, record.client_address)
    parked = parked_entries_for_jq(await list_parked_for(scope.context))
    payload = turn_payload(
        route,
        opening.body.text or "",
        record.client_address,
        record.thread_id,
        record=record,
        batch=batch,
        person=scope.person,
        locales=scope.locales,
        params=record.inbound_params,
        form=record.inbound_form,
        form_tag=record.inbound_form_tag,
        attachments=turn_attachments(route, batch, record.inbound_attachments),
        location=record.inbound_location,
        reply_window=window,
        unseen=unseen,
    )
    with raised_as_start_program_error():
        async with bound_view(route.owner):
            contract = await evaluate_start_program(route, payload, parked)
    start = contract.start
    if start is None:
        return None
    built = program_built_input(start)
    with refused_as_start_program_failure():
        await _admit_input(opening, built, ())
    return built


class RouteTurns:
    """The conversations bridge's side of a session's turn on a route-delivered message."""

    async def open(self, opening: RouteTurnOpening) -> _OpenedRouteTurn | None:
        """Read the route, its record and the unseen, run the start program, then the binding over its input.

        ``None`` where the start program built no input.
        """
        route, record = await _route_and_record(opening.route_name, opening.message_id, opening.session_id)
        batch = await delivered_batch(route, record)
        unseen = await read_session_unseen(
            route.route_name,
            record.thread_id,
            session_id=opening.session_id,
            own=record,
            skip=frozenset(carried.message_id for carried in [*batch.members, *batch.superseded]),
            read_queued=opening.read_queued,
        )
        shaped = ShapedInput(
            text=opening.body.text,
            attachments=opening.body.attachments,
            unseen=[
                ShapedLine(role=line.role, content=line.content, attachments=list(line.attachments))
                for line in unseen.lines
            ],
        )
        config = await cache.get_conversations_manager().target_configs.get(route.target_kind, route.target_name)
        state_binding = config.state_binding if config is not None else None
        scope = await _turn_scope(route, record) if route.start_expr is not None or state_binding is not None else None
        if route.start_expr is not None and scope is not None:
            built = await _start_program_input(route, record, batch, opening, unseen, scope)
            if built is None:
                return None
            shaped = built
        binding = None
        if state_binding is not None and scope is not None:
            bound = await bind_input(accessors._app(), state_binding, scope.context, shaped, owner=route.owner)
            with refused_as_binding_failure():
                await _admit_input(opening, bound.shaped, shaped.attachments)
            shaped, binding = bound.shaped, bound.binding
        return _OpenedRouteTurn(
            route=route,
            record=record,
            shaped=shaped,
            shaped_by_route=scope is not None,
            binding=binding,
            unseen=unseen,
        )

    async def settle(self, message_id: str, reply_ids: Sequence[str]) -> None:
        """End the turn on ``message_id``'s message; what it held is settled on the ``reply_ids`` that name it."""
        await _end_answering(message_id)
        await settle_replied_turn_writes(message_id, lambda: _turn_replies(message_id, reply_ids))

    async def take_back(self, message_id: str) -> None:
        """Take back the handing of ``message_id``'s message, no reply owed; a record gone hands nothing again."""
        await _end_answering(message_id)
        await take_back_turn(message_id)


__all__ = ["RouteTurns"]
