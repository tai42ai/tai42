"""A session ask's end: the ``answer`` command executed, and a pending ask withdrawn with what it waited on.

The ``answer`` command takes the one order every send takes: the ask's end is written in the fenced write that takes
the command — ``ask.answered {ask_id, by}``, ``ask.expired {ask_id, on_expiry?}`` or ``ask.withdrawn {ask_id, cause}``,
read off the command's ``answered_by`` alone — then handed — to the kind's ``answer``, or to the bridge call waiting on
it, or, for the kind's ask that expired with ``kill``, as the stop of its turn — and the command marked done after the
hand-off, the done releasing the answer from its payload. A command taken and not done was taken by a lost hold that
wrote the end: it is handed again. One that finds its ask ended by another is done and hands nothing.

An ask's end is logged under the ask's turn and stamped with the open work it waited on, as the ask is.

A withdrawal is written to the log in the write that ends what the ask waited on, with one
``withdraw {ask_id, cause, expiry_at}`` command per ask: executed when read, it hands a bridge call waiting on the ask
the withdrawal and has the machinery close the interaction. A close that failed or was lost leaves the command not
done, and the next holder executes it. A close that finds no ask to close marks it withdrawn in the machinery until
its expiry, so a persist that lands after the close is refused. A raise that fails withdraws its ask only where the
log holds no end of it, so an ask ends once. A take-over withdraws, ``worker lost``, the asks a lost holder logged and
never persisted: no interaction and no ``answer`` command holds them, so nothing else ends them.

An ask that ends while its turn goes on — answered, expired, or withdrawn — sets a waiting session running again where
it was the turn's last pending ask; the asks a turn's end withdraws leave the state to that end. The working sign of the
message the turn answers waits on the turn's asks the same way.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from tai42_contract.agent_kinds import AskAnswered, AskExpired, AskOutcome, AskWithdrawn, WithdrawCause
from tai42_contract.interactions import AskAnswer

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.interactions.cancel_response import CANCEL_ANSWERED_BY, CANCELLED_CAUSE
from tai42_skeleton.interactions.continuation_dispatch import EXPIRY_ANSWERED_BY
from tai42_skeleton.interactions.withdrawal import withdraw_session_ask
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.turn_stop import stop_turn
from tai42_skeleton.sessions.ask_end_events import ASK_ANSWERED_EVENT, ASK_EXPIRED_EVENT, ASK_WITHDRAWN_EVENT
from tai42_skeleton.sessions.log import LoggedEvent, ask_ended, ask_raised, pending_turn_asks
from tai42_skeleton.sessions.queue import Command, answer_command_written
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

#: The cause a ``turn.ended`` names where the expiry of the kind's ask with ``kill`` stopped the turn.
ASK_EXPIRED_STOP_CAUSE = "ask expired"


def answer_outcome(answer: Any, answered_by: str) -> AskOutcome:
    """The ask's end an ``answer`` command carries, read off ``answered_by`` alone, never off the value."""
    if answered_by == EXPIRY_ANSWERED_BY:
        return AskExpired()
    if answered_by == CANCEL_ANSWERED_BY:
        return AskWithdrawn(cause=CANCELLED_CAUSE)
    return AskAnswered(answer=AskAnswer.model_validate(answer))


def _end_event(asked: LoggedEvent, outcome: AskOutcome, answered_by: str) -> tuple[str, dict[str, Any]]:
    ask_id = asked.data["ask_id"]
    if isinstance(outcome, AskAnswered):
        return ASK_ANSWERED_EVENT, {"ask_id": ask_id, "by": answered_by}
    if isinstance(outcome, AskExpired):
        on_expiry = asked.data.get("on_expiry")
        return ASK_EXPIRED_EVENT, {"ask_id": ask_id} if on_expiry is None else {
            "ask_id": ask_id,
            "on_expiry": on_expiry,
        }
    return ASK_WITHDRAWN_EVENT, {"ask_id": ask_id, "cause": outcome.cause}


def _is_turn_ask(asked: LoggedEvent) -> bool:
    """Whether the ask is pending on its turn: raised by no open work."""
    return asked.work_id is None


def signed_message(held: HeldSession, turn: int) -> str | None:
    """The route's message whose working sign the held turn ``turn`` runs; ``None`` for a turn that answers none."""
    running = held.held_turn()
    if running is None or running.number != turn or running.address is None:
        return None
    return running.address.message_id


async def _turn_goes_on(held: HeldSession, write: SessionWrite, ended: Sequence[LoggedEvent]) -> None:
    """Set a waiting session running again in ``write`` where ``ended`` were their turn's last pending asks.

    The asks ``ended`` ended with their turn going on, its message's working sign waiting on them no more; an ask of
    open work moves no state and no sign.
    """
    of_turns = [asked for asked in ended if _is_turn_ask(asked)]
    if not of_turns:
        return
    for asked in of_turns:
        working_signal.question_withdrawn(signed_message(held, asked.turn), str(asked.data["ask_id"]))
    turns = {asked.turn for asked in of_turns}
    record = await held.reread(write)
    if record.state != "waiting":
        return
    for turn in turns:
        pending = await pending_turn_asks(held.session_id, turn, conn=write.conn)
        if any(_is_turn_ask(asked) for asked in pending):
            return
    await write.set(held.session_id, state="running")


async def _log_withdrawals(
    held: HeldSession, write: SessionWrite, asks: Sequence[LoggedEvent], cause: WithdrawCause
) -> None:
    """Log each of ``asks`` withdrawn for ``cause`` in ``write``, each with the ``withdraw`` command that closes it.

    The command carries the ask's expiry, which bounds the mark of an ask not persisted yet.
    """
    for asked in asks:
        data = {"ask_id": asked.data["ask_id"], "cause": cause}
        await write.append(held.session_id, asked.turn, ASK_WITHDRAWN_EVENT, data, work_id=asked.work_id)
        await write.write_command(held.session_id, "withdraw", {**data, "expiry_at": asked.data["expiry_at"]})


async def _withdraw_asks(
    held: HeldSession, write: SessionWrite, asks: Sequence[LoggedEvent], cause: WithdrawCause
) -> None:
    """Withdraw ``asks`` for ``cause`` in ``write`` while what they waited on ends and their turn goes on."""
    await _log_withdrawals(held, write, asks, cause)
    await _turn_goes_on(held, write, asks)


async def withdraw_failed_ask(held: HeldSession, write: SessionWrite, asked: LoggedEvent) -> None:
    """Withdraw, in ``write``, the ask a raise logged and could not persist or deliver, ``failed``, unless it ended."""
    if await ask_ended(asked, conn=write.conn) is None:
        await _withdraw_asks(held, write, [asked], "failed")


async def withdraw_turn_asks(held: HeldSession, write: SessionWrite, turn: int, cause: WithdrawCause) -> None:
    """Withdraw, in ``write``, every ask pending on ``turn`` itself as the turn ends, for ``cause``."""
    pending = await pending_turn_asks(held.session_id, turn, conn=write.conn)
    await _log_withdrawals(held, write, [asked for asked in pending if _is_turn_ask(asked)], cause)


async def withdraw_unheld_asks(held: HeldSession, write: SessionWrite, asks: Sequence[LoggedEvent]) -> None:
    """Withdraw, in ``write``, ``worker lost``, those of ``asks`` still pending that no ``answer`` command awaits.

    ``asks`` are the kind's asks the machinery was found not to hold: their raise died with the lost holder between
    its log and its persist.
    """
    unheld = [
        asked
        for asked in asks
        if await ask_ended(asked, conn=write.conn) is None
        and not await answer_command_written(write, held.session_id, str(asked.data["ask_id"]))
    ]
    await _withdraw_asks(held, write, unheld, "worker lost")


async def withdraw_work_asks(held: HeldSession, write: SessionWrite, works: Mapping[str, int]) -> None:
    """Withdraw, in ``write``, every ask pending on the ending works ``works``, each by its turn: ``work ended``."""
    ending: list[LoggedEvent] = []
    for turn in sorted(set(works.values())):
        pending = await pending_turn_asks(held.session_id, turn, conn=write.conn)
        ending.extend(asked for asked in pending if asked.work_id in works)
    await _withdraw_asks(held, write, ending, "work ended")


async def withdraw_call_asks(
    held: HeldSession, write: SessionWrite, turn: int, call_id: str, cause: WithdrawCause
) -> None:
    """Withdraw, in ``write``, every ask pending on the bridge call ``call_id`` of ``turn``, for ``cause``."""
    pending = await pending_turn_asks(held.session_id, turn, conn=write.conn)
    await _withdraw_asks(held, write, [asked for asked in pending if asked.data.get("call_id") == call_id], cause)


async def execute_answer(holder: Holder, command: Command) -> None:
    """Write the ask's end in the write that takes the command, hand it, then mark the command done."""
    held = holder.held
    payload = command.payload
    ask_id = str(payload["ask_id"])
    answered_by = str(payload["answered_by"])
    outcome = answer_outcome(payload["answer"], answered_by)
    asked = await ask_raised(held.session_id, ask_id)
    if asked is None:
        raise LookupError(f"session {held.session_id}: the answer command {command.id} names no ask {ask_id}")
    if command.taken_at is None:
        async with held.fenced() as write:
            ended = await ask_ended(asked, conn=write.conn)
            await write.take(command.id, held.token)
            if ended is not None:
                await write.done_answer(command.id)
                return
            event, data = _end_event(asked, outcome, answered_by)
            await write.append(held.session_id, asked.turn, event, data, work_id=asked.work_id)
            await _turn_goes_on(held, write, [asked])
        await held.reread()
    await _hand(holder, asked, outcome)
    async with held.fenced() as write:
        await write.done_answer(command.id)


async def execute_withdraw(holder: Holder, command: Command) -> None:
    """Take the command, hand the withdrawn ask's waiting call its withdrawal, close the ask, then mark it done.

    A close that finds no ask to close marks it withdrawn in the machinery until its expiry: a persist that lands
    after the close is refused by the mark; an ask resolved or gone meanwhile is left as it is. The machinery's close
    is idempotent: a ``withdraw`` a lost hold left not done is executed again.
    """
    held = holder.held
    ask_id = str(command.payload["ask_id"])
    cause: WithdrawCause = command.payload["cause"]
    expiry_at = datetime.fromisoformat(str(command.payload["expiry_at"]))
    if command.taken_at is None:
        async with held.fenced() as write:
            await write.take(command.id, held.token)
    waiter = held.ask_waiters.pop(ask_id, None)
    if waiter is not None and not waiter.done():
        waiter.set_result(AskWithdrawn(cause=cause))
    await withdraw_session_ask(ask_id, cause, expiry_at=expiry_at)
    async with held.fenced() as write:
        await write.done(command.id)


async def _hand(holder: Holder, asked: LoggedEvent, outcome: AskOutcome) -> None:
    """Hand the ask's end where the ask waits: its bridge call, its turn's stop, or the kind."""
    held = holder.held
    ask_id = str(asked.data["ask_id"])
    if asked.data.get("call_id") is not None:
        waiter = held.ask_waiters.pop(ask_id, None)
        # No waiter: the call was lost with an earlier hold, and the take-over withdrew what it waited on.
        if waiter is not None and not waiter.done():
            waiter.set_result(outcome)
        return
    if isinstance(outcome, AskExpired) and asked.data.get("on_expiry") == "kill":
        turn = held.turn
        if turn is not None and turn.number == asked.turn and not turn.stopped:
            await stop_turn(holder, turn, ended_cause=ASK_EXPIRED_STOP_CAUSE)
        return
    await held.kind.answer(holder.runtime, ask_id, outcome)


def new_waiter() -> asyncio.Future[AskOutcome]:
    """The future a bridge call's pending ask is waited on through."""
    return asyncio.get_running_loop().create_future()


__all__ = [
    "ASK_EXPIRED_STOP_CAUSE",
    "answer_outcome",
    "execute_answer",
    "execute_withdraw",
    "new_waiter",
    "signed_message",
    "withdraw_call_asks",
    "withdraw_failed_ask",
    "withdraw_turn_asks",
    "withdraw_unheld_asks",
    "withdraw_work_asks",
]
