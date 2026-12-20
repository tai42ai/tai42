"""The one end of a turn: its ``turn.ended``, the session's state, its command done and its row's terminal.

A turn that answers to an address leaves its command for what it owes the address: done once that is sent.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tai42_contract.agent_kinds import WithdrawCause
from tai42_contract.monitoring import TokenUsage

from tai42_skeleton.runs.models import RunOutcome
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor.ask_ends import withdraw_turn_asks
from tai42_skeleton.sessions.actor.engine_gone import write_engine_loss
from tai42_skeleton.sessions.actor.failure import Ending
from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn
from tai42_skeleton.sessions.log import newest_event, newest_turn_failure
from tai42_skeleton.sessions.turn_runs import turn_runs_or_waits


@dataclass(frozen=True, slots=True)
class TurnEnd:
    """How a turn ended: its ``turn.ended`` data, its command, and its row's outcome, error, usage and connections.

    ``error`` is the text of the ``error`` event a failed turn failed by, ``None`` for any other outcome;
    ``connections`` ``None`` leaves the row's as its start wrote them; ``asks_cause`` is why the asks still pending on
    the turn are withdrawn with it; ``done`` false leaves the command taken for what the turn owes an address.
    """

    number: int
    command_id: int
    run_id: str
    ended: dict[str, Any]
    outcome: RunOutcome
    error: str | None
    usage: TokenUsage | None
    connections: list[dict[str, Any]] | None
    asks_cause: WithdrawCause
    done: bool = True


def reported_usage(data: Mapping[str, Any]) -> TokenUsage:
    """The figures a kind's ``usage`` event reported: what a turn's row carries."""
    return TokenUsage(input_tokens=data["input_tokens"], output_tokens=data["output_tokens"], cost_usd=data["cost_usd"])


async def logged_usage(session_id: str, number: int) -> TokenUsage | None:
    """The turn ``number``'s own usage the kind reported, as the log holds it: a work's is never it."""
    usage = await newest_event(session_id, "usage", turn=number)
    return None if usage is None else reported_usage(usage.data)


async def logged_failure(session_id: str, number: int) -> str | None:
    """The text of the ``error`` the turn ``number`` failed by, as the log holds it; ``None`` where none failed it."""
    failure = await newest_turn_failure(session_id, number)
    return None if failure is None else str(failure.data["message"])


async def write_turn_end(
    held: HeldSession, turn: RunningTurn, read_end: Callable[[], TurnEnd], *, also: Ending | None = None
) -> None:
    """Write ``turn``'s one ``turn.ended``, ``also`` and its row's terminal in one write, then read the record.

    In the hold's writes lock the turn is marked as its end being written, from which a report of the engine's end is
    one between turns; then its end is ``read_end``'s: a fact recorded on the turn before the write took the lock is in
    its end. The asks still pending on the turn are withdrawn in the same write, and the loss of an engine's end the
    kind reported during the turn, kept on it, is written after ``also``.
    """
    async with held.fenced() as write:
        turn.end_writing = True
        end = read_end()
        record = await held.reread(write)
        await withdraw_turn_asks(held, write, end.number, end.asks_cause)
        await write.append(held.session_id, end.number, "turn.ended", end.ended)
        if also is not None:
            await also(write)
        if turn.engine_gone_message is not None:
            await write_engine_loss(held, write, turn.engine_gone_message)
        if turn_runs_or_waits(record):
            await write.set(held.session_id, state="idle", last_turn_at=await write.now())
        if end.done:
            await write.done(end.command_id)
        await get_run_index_store().update_outcome_in(
            write.conn,
            end.run_id,
            end.outcome,
            datetime.now(UTC).isoformat(),
            error=end.error,
            usage=end.usage,
            connections=end.connections,
        )
    await held.reread()


__all__ = ["TurnEnd", "logged_failure", "logged_usage", "reported_usage", "write_turn_end"]
