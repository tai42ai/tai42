"""The kind's report that the engine up under its holder ended, and the one rule's decision on an engine found gone.

The report makes the holder's fact that the engine is up false. Inside a turn it is kept on the turn, nothing written at
the call; between turns the loss and the session's one ``error`` are written at the report, in one fenced write, which
ends the step serving a turn before its ``turn.started`` where one runs. During ``attach`` the report is kept for the
take-over, which reads it as ``attach``'s answer ``gone``. A report during the kind's ``start`` is refused; one during
or after the holder's ``shutdown``, a second report of one end and one on a session that failed change nothing. Once
no turn runs after the report, or after a take-over wrote a ``worker lost`` end or an engine's loss, the engine is
brought up again with ``keep_running``, or ``kind.shutdown`` is called where no work is open and no turn is about to
run.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tai42_contract.agent_kinds import SessionRuntimeRefusedError

from tai42_skeleton.sessions.actor.endings import shutdown_engine_between_turns
from tai42_skeleton.sessions.actor.engine import start_engine
from tai42_skeleton.sessions.actor.failure import close_open_work, nothing_more
from tai42_skeleton.sessions.actor.turn_stop import ENGINE_GONE_CAUSE
from tai42_skeleton.sessions.ended import has_ended
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.held import HeldSession
    from tai42_skeleton.sessions.actor.holder import Holder

#: The code of the session's one ``error`` of an engine's end.
ENGINE_GONE_CODE = "engine_gone"

#: Why an engine turn's command is not applied where its engine ended before the turn opened.
ENGINE_ENDED_BEFORE_TURN = "engine ended before the turn opened"

#: The refusal of a report made while the kind's ``start`` runs.
REPORTED_DURING_START = "engine_gone during start: an engine that ends before start returns is the start's failure"


async def write_engine_loss(held: HeldSession, write: SessionWrite, message: str) -> None:
    """Write in ``write`` the loss of an engine's end, ``message`` the session's ``error`` of it.

    Each open work is closed as lost ``engine gone``, then ``error {code: "engine_gone", message}`` is written at
    turn ``0``.
    """
    await close_open_work(held, write, ENGINE_GONE_CAUSE)
    await write.append(held.session_id, 0, "error", {"code": ENGINE_GONE_CODE, "message": message})


async def report_engine_gone(held: HeldSession, message: str) -> None:
    """Take the kind's report that its engine ended, ``message`` the cause a person reads.

    Refused, raising and writing nothing, once the hold has ended, and while the kind's ``start`` runs. During
    ``attach`` the first report's ``message`` is kept, nothing written. A report of an engine the holder does not hold
    up, or made during its ``shutdown``, changes nothing. Between turns the report's write ends the step serving a
    turn, where one runs.
    """
    held.require_hold()
    if held.engine_call == "start":
        raise SessionRuntimeRefusedError(REPORTED_DURING_START)
    if held.engine_call == "attach":
        if held.engine_gone_at_attach is None:
            held.engine_gone_at_attach = message
        return
    if held.engine_call == "shutdown" or not held.engine_up:
        return
    held.engine_up = False
    held.engine_found_gone = True
    if _kept_on_the_turn(held, message):
        return
    async with held.fenced() as write:
        if _kept_on_the_turn(held, message):
            return
        record = await held.reread(write)
        if record.state != "failed":
            await write_engine_loss(held, write, message)
            if held.turn_step is not None:
                await held.turn_step.end_at_engine_end(write)


def _kept_on_the_turn(held: HeldSession, message: str) -> bool:
    """Keep ``message`` on the turn that runs, or that the serving step's ``turn.started`` opened, before its end write.

    Read again in the report's write: a ``turn.started`` committed while the report waited on it makes it the turn's.
    """
    turn = held.turn
    if turn is None and held.turn_step is not None:
        turn = held.turn_step.turn
    if turn is None or turn.end_writing:
        return False
    turn.engine_gone_message = message
    return True


async def decide_engine_found_gone(holder: Holder, *, turn_due: bool) -> None:
    """The one rule after an engine found gone, once no turn runs.

    The record is read in a fenced write, so the decision follows the loss's own write. On a session that has not
    ended whose compute is up: the engine started again with ``keep_running``; else, with no work open and no turn
    about to run (``turn_due``), ``kind.shutdown`` called, its result read by the one predicate.
    """
    held = holder.held
    held.engine_found_gone = False
    async with held.fenced() as write:
        record = await held.reread(write)
    if held.sandbox is None or record.state == "failed" or has_ended(record, datetime.now(UTC)):
        return
    if record.keep_running:
        await start_engine(held, holder.runtime, nothing_more)
    elif not record.open_work and not turn_due:
        await shutdown_engine_between_turns(holder, nothing_more)


__all__ = [
    "ENGINE_ENDED_BEFORE_TURN",
    "ENGINE_GONE_CODE",
    "REPORTED_DURING_START",
    "decide_engine_found_gone",
    "report_engine_gone",
    "write_engine_loss",
]
