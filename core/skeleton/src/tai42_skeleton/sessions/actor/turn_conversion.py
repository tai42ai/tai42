"""The conversion of a turn's files, its one call: by which place's lines, under the turn's identity, ended as a call.

It covers every file the turn hands its kind, the input's and its lines', before any is placed. It runs among the
hold's calls in flight, so the turn's stop and the hold's end end it as they end a tool the agent called.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tai42_contract.conversations import ROUTE_KIND
from tai42_contract.media_formats import ConversionLine
from tai42_contract.sessions import AGENT_TEMPLATE_KIND

from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.media_formats.convert import ConvertingPlace, convert_files
from tai42_skeleton.sessions.actor.bridge import CONVERSION_CALL, run_among_calls
from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn
from tai42_skeleton.sessions.actor.turn_stop import stopped_or_due_at_engine_end
from tai42_skeleton.sessions.template_reach import stored_template_ownership

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.route_turns import TurnShaping


@dataclass(frozen=True, slots=True)
class TurnConversion:
    """What a turn converts by: the lines, the place they stand on, and the owner of that place's record."""

    place: ConvertingPlace
    lines: Sequence[ConversionLine]
    owner: str


@dataclass(frozen=True, slots=True)
class ConvertedFiles:
    """What the placing of a turn's files reads of their conversion: the turn's lines, and the ids of files gone."""

    lines: Sequence[ConversionLine] = ()
    gone: Collection[str] = frozenset()


async def turn_conversion(held: HeldSession, shaping: TurnShaping) -> TurnConversion | None:
    """What the turn shaped as ``shaping`` converts by; ``None`` where it has no line.

    An input a route brought has the route's lines and owner as they stood at its opening, never the template's, on a
    route with no line too. Any other has the lines of the template version the session is pinned to, and the
    template's owner as its record stands.
    """
    opened = shaping.opened
    if opened is not None:
        if not opened.conversions:
            return None
        return TurnConversion(ConvertingPlace(ROUTE_KIND, opened.route_name), opened.conversions, opened.route_owner)
    lines = held.template.conversions
    if not lines:
        return None
    name = held.template.name
    ownership = await stored_template_ownership(name)
    return TurnConversion(ConvertingPlace(AGENT_TEMPLATE_KIND, name), lines, ownership.owner)


async def convert_turn_files(held: HeldSession, turn: RunningTurn, shaping: TurnShaping) -> ConvertedFiles | None:
    """Convert the files ``turn`` hands its kind; ``None`` where the turn is stopped, or due it, before their placing.

    A turn stopped by then begins no conversion, and one stopped during it has waited for its end.
    """
    conversion = await turn_conversion(held, shaping)
    if stopped_or_due_at_engine_end(turn):
        return None
    if conversion is None:
        return ConvertedFiles()
    handed = shaping.input
    media_ids = [*handed.attachments, *(media_id for line in handed.unseen for media_id in line.attachments)]

    async def convert() -> frozenset[str]:
        with execution_identity_scope(held.turn_binds[turn.number].identity):
            return await convert_files(conversion.place, conversion.lines, conversion.owner, media_ids)

    gone = await run_among_calls(held.bridge_calls, CONVERSION_CALL, turn.number, convert)
    if gone is None or stopped_or_due_at_engine_end(turn):
        return None
    return ConvertedFiles(conversion.lines, gone)


__all__ = ["ConvertedFiles", "TurnConversion", "convert_turn_files", "turn_conversion"]
