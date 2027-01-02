"""A session ask's raise: the kind's ``rt.ask``, and the asker a bridge call's acts ask through.

A raise drafts the ask as the session's (``SessionAskPlace``: addressed to the owner, stored toward
``session_answer`` with the session's own identity), logs its ``ask`` event — the session ``waiting`` at a turn's first
pending ask — then persists it — refused where the machinery holds it withdrawn — so no answer reaches an ask the log
does not hold, publishes the event, so a reader the live stream wakes finds the ask answerable, and delivers it to the
address of the route its turn came through where the log holds no end of it by then; an ask withdrawn meanwhile is
never delivered. An ask whose turn or open work ended before its ``ask`` event is written is refused, nothing of it
logged. A raise whose persist or delivery fails withdraws the ask it logged, ``failed``, where the log holds no end of
it yet, and raises. A bridge call's ask waits for its end, handed by the ``answer`` command or by its withdrawal.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastmcp.exceptions import ToolError
from pydantic import BaseModel
from tai42_contract.agent_kinds import AskAnswered, AskExpired, AskExpiryAction, AskOutcome
from tai42_contract.conversations import ConversationRoute, door_channel
from tai42_contract.interactions import AskAnswer
from tai42_contract.retry import FailureState, note_failure_state
from tai42_contract.secrets import SecretValue
from tai42_contract.states import StateContext
from tai42_contract.tools import note_person_waited

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.person_thread import key_address
from tai42_skeleton.interactions.ask.errors import InteractionLimitError, InteractionTimeoutError, no_answer_text
from tai42_skeleton.interactions.ask.prepared import AskDraft
from tai42_skeleton.interactions.ask.shape import AskShape
from tai42_skeleton.interactions.asker_context import AnsweredConversation
from tai42_skeleton.interactions.cancel_response import ask_withdrawn_text
from tai42_skeleton.interactions.media_claims import MediaRefusedError
from tai42_skeleton.interactions.session_ask import (
    AnsweredAddress,
    SessionAskPlace,
    deliver_session_ask,
    draft_session_ask,
)
from tai42_skeleton.interactions.store import AskWithdrawnError
from tai42_skeleton.sessions.act_refusals import ActRefusedError, turn_ended_text, work_not_open_text
from tai42_skeleton.sessions.actor.address_replies import input_address, origin_address
from tai42_skeleton.sessions.actor.ask_ends import new_waiter, signed_message, withdraw_failed_ask
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.kind_events import refuse_unrecordable
from tai42_skeleton.sessions.actor.turn_binds import bound_session_identity, refused_where_unbound, turn_bind
from tai42_skeleton.sessions.inputs import input_of_turn
from tai42_skeleton.sessions.log import LoggedEvent, ask_ended
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.turn_rows import turn_run_id
from tai42_skeleton.sessions.writes import publish_committed

if TYPE_CHECKING:
    from tai42_contract.sessions import SessionRecord

    from tai42_skeleton.sessions.actor.holder import Holder

#: The refusal of the kind's ask of open work that would end it at its expiry.
OPEN_WORK_KILL_REFUSAL = "an ask of open work takes on_expiry resume: the platform ends no work"


@dataclass(frozen=True, slots=True)
class AskSite:
    """What an ask waits on: its turn, the open work and the bridge call it was raised in, and the kind's own words.

    ``frame_id`` and ``on_expiry`` are the kind's, on the kind's ask alone.
    """

    turn: int
    work_id: str | None = None
    call_id: str | None = None
    frame_id: str | None = None
    on_expiry: AskExpiryAction | None = None


@contextmanager
def _refused_by_the_machinery(site: AskSite) -> Iterator[None]:
    """The machinery's refusal of the kind's ask raised as the act's; a bridge call's ask gets the machinery's own."""
    try:
        yield
    except (ValueError, InteractionLimitError, MediaRefusedError) as refusal:
        if site.call_id is not None:
            raise
        raise ActRefusedError(str(refusal)) from refusal


@dataclass(frozen=True, slots=True)
class RaisedAsk:
    """A raised ask: its id, the seconds from its raise to its expiry, and a bridge call's ask's waiter.

    ``waiter`` is the future the raise registered for a bridge call's ask, ``None`` for the kind's.
    """

    ask_id: str
    budget: float
    waiter: asyncio.Future[AskOutcome] | None = None


async def _turn_route(held: HeldSession, turn: int) -> tuple[ConversationRoute, str] | None:
    """The route ``turn`` came through and the address key it came by; ``None`` for a turn no route opened.

    An input's turn is read from the input's ``reply_to``, an engine-originated turn's from the record's ``origin``.
    """
    row = await input_of_turn(held.session_id, turn)
    turn_address = origin_address(held.record) if row is None else input_address(row)
    if turn_address is None:
        return None
    route = await get_conversations_manager().get_route(turn_address.route)
    if route is None:
        raise LookupError(
            f"session {held.session_id}: the route {turn_address.route} its turn {turn} came through is gone"
        )
    return route, turn_address.address


async def _participant_address(held: HeldSession, turn: int, route: ConversationRoute, key: str) -> str:
    """The participant's address of ``key`` on ``route``: a linked person's is the one they last wrote from there."""
    manager = get_conversations_manager()
    address = await key_address(manager.records, manager.persons, route.route_name, key)
    if address is None:
        raise LookupError(
            f"session {held.session_id}: the route {route.route_name} its turn {turn} came through holds no address "
            f"of {key}"
        )
    return address


async def _answered_conversation(held: HeldSession, turn: int) -> AnsweredConversation | None:
    """The conversation ``turn`` answers, through a route of any door; ``None`` for a turn no route opened."""
    came_through = await _turn_route(held, turn)
    if came_through is None:
        return None
    route, key = came_through
    return AnsweredConversation(route, await _participant_address(held, turn, route, key))


async def _answered_address(held: HeldSession, turn: int) -> AnsweredAddress | None:
    """The participant address of the route ``turn`` came through; ``None`` for a turn through no channel's route."""
    came_through = await _turn_route(held, turn)
    if came_through is None:
        return None
    route, key = came_through
    channel = door_channel(route.door)
    if channel is None:
        return None
    address = await _participant_address(held, turn, route, key)
    return AnsweredAddress(channel, address, route.our_identity, route.route_name)


def _ask_event(draft: AskDraft, site: AskSite, expiry_at: datetime) -> dict[str, Any]:
    """The ``ask`` event's data: the question, its format and its format's payload, its expiry, the call it waits on.

    The open work it waits on is the event's ``work_id``, never a member of its data.
    """
    data: dict[str, Any] = {
        "ask_id": draft.interaction_id,
        "question": draft.shape.question,
        "answer_format": str(draft.validation.fmt),
        "expiry_at": expiry_at.isoformat(),
    }
    format_payload = draft.format_payload or {}
    for name in ("options", "schema", "url"):
        if format_payload.get(name) is not None:
            data[name] = format_payload[name]
    if draft.shape.payload is not None:
        data["payload"] = draft.shape.payload
    if draft.shape.time_zone is not None:
        data["time_zone"] = draft.shape.time_zone
    if site.on_expiry is not None:
        data["on_expiry"] = site.on_expiry
    if site.call_id is not None:
        data["call_id"] = site.call_id
    return data


def _end_before_the_ask(held: HeldSession, record: SessionRecord, site: AskSite) -> str | None:
    """The refusal of an ask whose turn or open work has ended, ``None`` where it goes on; read in the ask's write."""
    if site.work_id is not None:
        return None if site.work_id in record.open_work else work_not_open_text(site.work_id)
    turn = held.turn_before_its_end()
    return None if turn is not None and turn.number == site.turn else turn_ended_text(site.turn)


async def _log_ask(held: HeldSession, site: AskSite, data: dict[str, Any]) -> LoggedEvent:
    """Log the ``ask`` event unpublished, stamped with the open work it waits on.

    A turn's ask sets a running session waiting and pauses the working sign of the message the turn answers, in the
    write, ahead of any end of the ask. An ask whose turn or open work has ended is refused, nothing written.
    """
    logged = None
    async with held.fenced() as write:
        record = await held.reread(write)
        refusal = _end_before_the_ask(held, record, site)
        if refusal is None:
            logged = await write.append(
                held.session_id, site.turn, "ask", data, site.frame_id, work_id=site.work_id, publish=False
            )
            if site.work_id is None:
                working_signal.question_sent(signed_message(held, site.turn), str(data["ask_id"]))
                if record.state == "running":
                    await write.set(held.session_id, state="waiting")
    if logged is None:
        # Raised outside the write, where a failure ends the hold.
        raise ActRefusedError(refusal)
    await held.reread()
    return logged


async def _persist_publish_and_deliver(
    draft: AskDraft, site: AskSite, identity: Any, logged: LoggedEvent, session_id: str
) -> None:
    """Persist the logged ask as ``identity``, publish its event, then deliver it where the log holds no end of it.

    A persist the machinery refuses as withdrawn wrote nothing: the log holds the ask's end, nothing is delivered. An
    ask not persisted needs no publish of its own: its end's event has the readers of the stream read the log.
    """
    try:
        with execution_identity_scope(identity), _refused_by_the_machinery(site):
            prepared = await draft.persist()
    except AskWithdrawnError:
        return
    await publish_committed(session_id, [logged])
    if await ask_ended(logged) is None:
        await deliver_session_ask(prepared, session_id)
    else:
        await prepared.leave_undelivered()


async def raise_session_ask(
    holder: Holder,
    site: AskSite,
    shape: AskShape,
    *,
    answer_format: str,
    schema: type[BaseModel] | dict[str, Any] | None,
    verifier: Any,
    expiry_at: datetime | None,
) -> RaisedAsk:
    """Raise the ask as the session's: logged, persisted, published and delivered.

    A bridge call's ask has its waiter registered under its id before the log holds it. The machinery's refusal of the
    kind's ask, at its draft or its persist, is raised as the act's refusal; a bridge call's ask raises the machinery's
    own. An ask the log cannot hold is refused to whoever asked, nothing of it written.
    """
    held = holder.held
    if site.work_id is not None and site.on_expiry == "kill":
        raise ActRefusedError(OPEN_WORK_KILL_REFUSAL)
    expires = expiry_at or datetime.now(UTC) + timedelta(seconds=sessions_settings().ask_expiry_seconds)
    bind = await turn_bind(holder, site.turn)
    with refused_where_unbound():
        identity = await bound_session_identity(held.record)
    place = SessionAskPlace(
        session_id=held.session_id,
        owner=held.record.owner,
        identity=identity.user_id,
        fingerprint=identity.key_fingerprint or "",
        state_context=StateContext(
            door=bind.door, candidates=None, thread=held.session_id, run=turn_run_id(held.session_id, site.turn)
        ),
        address=await _answered_address(held, site.turn),
    )
    with execution_identity_scope(bind.identity), _refused_by_the_machinery(site):
        draft = await draft_session_ask(
            place, shape, answer_format=answer_format, schema=schema, verifier=verifier, expiry_at=expires
        )
    asked = _ask_event(draft, site, expires)
    refuse_unrecordable("the ask", [site.frame_id, asked])
    ask_id = draft.interaction_id
    waiter = None if site.call_id is None else new_waiter()
    if waiter is not None:
        held.ask_waiters[ask_id] = waiter
    try:
        logged = await _log_ask(held, site, asked)
        try:
            await _persist_publish_and_deliver(draft, site, bind.identity, logged, held.session_id)
        except Exception:
            async with held.fenced() as write:
                await withdraw_failed_ask(held, write, logged)
            raise
    except BaseException:
        held.ask_waiters.pop(ask_id, None)
        raise
    return RaisedAsk(ask_id=ask_id, budget=draft.window.budget, waiter=waiter)


def call_answer(ask_id: str, outcome: AskOutcome, budget: float, *, sensitive: bool) -> AskAnswer:
    """What a bridge call's ask returns for its end: the answer, wrapped where ``sensitive``; else it raises.

    An expiry raises the machinery's timeout, a withdrawal its refusal.
    """
    if isinstance(outcome, AskAnswered):
        if sensitive:
            return outcome.answer.model_copy(update={"answer": SecretValue(outcome.answer.answer)})
        return outcome.answer
    if isinstance(outcome, AskExpired):
        # Its kind says nobody answered, but the tool ran: it asked.
        note_failure_state(FailureState.RAN)
        raise InteractionTimeoutError(no_answer_text(budget, ask_id))
    raise ToolError(ask_withdrawn_text(ask_id, outcome.cause))


@dataclass(frozen=True)
class CallAsker:
    """The asker a bridge call's acts ask through: each ask the session's, the call waiting for its end."""

    holder: Holder
    turn: int
    work_id: str | None
    call_id: str

    @property
    def session_id(self) -> str:
        """The session the call belongs to."""
        return self.holder.held.session_id

    @property
    def owner(self) -> str:
        """The session owner's principal."""
        return self.holder.held.record.owner

    async def answered_conversation(self) -> AnsweredConversation | None:
        """The conversation the call's turn answers."""
        return await _answered_conversation(self.holder.held, self.turn)

    async def ask(
        self,
        shape: AskShape,
        *,
        answer_format: str,
        schema: type[BaseModel] | dict[str, Any] | None,
        verifier: Any,
        expiry_at: datetime | None,
    ) -> AskAnswer:
        """Raise the ask as the session's and wait for its end, through the waiter its raise registered."""
        held = self.holder.held
        site = AskSite(turn=self.turn, work_id=self.work_id, call_id=self.call_id)
        raised = await raise_session_ask(
            self.holder, site, shape, answer_format=answer_format, schema=schema, verifier=verifier, expiry_at=expiry_at
        )
        if raised.waiter is None:
            raise AssertionError(f"the bridge call {self.call_id}'s ask {raised.ask_id} was raised with no waiter")
        try:
            await note_person_waited()
            outcome = await raised.waiter
        finally:
            held.ask_waiters.pop(raised.ask_id, None)
        return call_answer(raised.ask_id, outcome, raised.budget, sensitive=shape.sensitive)


__all__ = [
    "OPEN_WORK_KILL_REFUSAL",
    "AskSite",
    "CallAsker",
    "RaisedAsk",
    "call_answer",
    "raise_session_ask",
]
