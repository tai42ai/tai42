"""The one end of a turn: its ``turn.ended``, the session's state, its command done and its row's terminal."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tai42_contract.monitoring import TokenUsage

from tai42_skeleton.runs.models import RunOutcome
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor.failure import Ending
from tai42_skeleton.sessions.actor.held import HeldSession


@dataclass(frozen=True, slots=True)
class TurnEnd:
    """How a turn ended: its ``turn.ended`` data, its command, and its row's outcome, usage and connections.

    ``connections`` ``None`` leaves the row's as its start wrote them.
    """

    number: int
    command_id: int
    run_id: str
    ended: dict[str, Any]
    outcome: RunOutcome
    usage: TokenUsage | None
    connections: list[dict[str, Any]] | None


def reported_usage(data: Mapping[str, Any]) -> TokenUsage:
    """The figures a kind's ``usage`` event reported: what a turn's row carries."""
    return TokenUsage(input_tokens=data["input_tokens"], output_tokens=data["output_tokens"], cost_usd=data["cost_usd"])


async def write_turn_end(held: HeldSession, end: TurnEnd, *, also: Ending | None = None) -> None:
    """Write the turn's one ``turn.ended``, ``also`` and its row's terminal in one write, then read the record."""
    async with held.fenced() as write:
        record = await held.reread(write)
        await write.append(held.session_id, end.number, "turn.ended", end.ended)
        if also is not None:
            await also(write)
        if record.state in {"running", "waiting"}:
            await write.set(held.session_id, state="idle", last_turn_at=await write.now())
        await write.done(end.command_id)
        await get_run_index_store().update_outcome_in(
            write.conn,
            end.run_id,
            end.outcome,
            datetime.now(UTC).isoformat(),
            usage=end.usage,
            connections=end.connections,
        )
    await held.reread()


__all__ = ["TurnEnd", "reported_usage", "write_turn_end"]
