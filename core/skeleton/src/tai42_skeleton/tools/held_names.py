"""The tool names the records in flight hold, and whose right each is used with.

A dispatch runs under the records its frames name (:func:`~tai42_skeleton.tools.stage_frames.current_record_frames`).
A name one of them holds is used with the right of that record's owner, the innermost holder deciding; a name none
holds is the acting principal's. Each record is read as it stands now, at most once, and only as far out as the
answer needs: a holder is asked of whoever holds it in turn, so a record its own holder may no longer use lends its
owner's right to nothing.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from tai42_contract.ownership import (
    OwnedRecord,
    OwnershipAct,
    RecordDisabledError,
    RecordFrame,
    RecordOutOfReachError,
)
from tai42_contract.presets import PRESET_KIND
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, AgentTemplate
from tai42_kit.ownership import held_name_gone

from tai42_skeleton.app import instance
from tai42_skeleton.ownership.check import check_act, check_principal_act
from tai42_skeleton.tools.binding.errors import UnreachedToolError
from tai42_skeleton.tools.stage_frames import current_record_frames

#: The kinds whose records a dispatch runs under, by key.
_KINDS: Final = {kind.key: kind for kind in (PRESET_KIND, AGENT_TEMPLATE_KIND)}


@dataclass(frozen=True, slots=True)
class HoldingRecord:
    """A record in flight as it stands: its ownership and the tool names it holds."""

    ownership: OwnedRecord
    tools: frozenset[str]


#: By the key of a kind, the check of its record in flight by name: the record as it stands, ``None`` where it is gone.
type InFlightChecks = Mapping[str, Callable[[str], Awaitable[HoldingRecord | None]]]

_in_flight_checks: InFlightChecks | None = None


def install_in_flight_checks(checks: InFlightChecks) -> None:
    """Install the check of a record in flight of each kind a dispatch runs under."""
    global _in_flight_checks
    _in_flight_checks = checks


def in_flight_checks() -> InFlightChecks:
    """The installed checks of a record in flight; raises while none are installed."""
    if _in_flight_checks is None:
        raise RuntimeError("in_flight_checks is not installed: the build of the process app installs it")
    return _in_flight_checks


def with_origins(names: Collection[str]) -> frozenset[str]:
    """``names`` with the tools each extension branch among them stands on, which it may call by name."""
    return frozenset(names).union(*(instance.app.tools.tools_beneath(name) for name in names))


async def _read(frame: RecordFrame) -> HoldingRecord | None:
    """The record ``frame`` names as it stands, ``None`` where none does."""
    return await in_flight_checks()[frame.kind](frame.name)


class HeldNames:
    """The tool names the records of ``frames``, outermost first, hold."""

    def __init__(self, frames: Sequence[RecordFrame], read: dict[int, HoldingRecord | None] | None = None) -> None:
        """Over ``frames``; ``read`` holds the records already read, by their place among them."""
        self._frames = frames
        self._records = {} if read is None else read

    @classmethod
    def in_flight(cls) -> HeldNames:
        """The names held by the records the dispatches in flight here run under."""
        return cls(current_record_frames())

    @classmethod
    def of_template(cls, template: AgentTemplate, holding: HoldingRecord) -> HeldNames:
        """The names the version ``template`` holds, its record read as ``holding``."""
        return cls((RecordFrame(kind=AGENT_TEMPLATE_KIND.key, name=template.name),), {0: holding})

    async def owner_holding(self, name: str) -> str | None:
        """The owner whose right ``name`` is used with; ``None`` where no record holds it, so it is the caller's.

        Raises :class:`~tai42_skeleton.tools.binding.errors.UnreachedToolError` where a record that may
        hold it is gone, in a held name's words, or is out of its own holder's reach.
        """
        return await self._owner_holding(name, name, len(self._frames))

    async def _owner_holding(self, name: str, asked: str, below: int) -> str | None:
        """The owner of the innermost record outside place ``below`` that holds ``name``; a refusal is of ``asked``."""
        for place in reversed(range(below)):
            holding = await self._record(place, asked)
            if name in holding.tools:
                await self._assert_usable(place, holding, asked)
                return holding.ownership.owner
        return None

    async def _record(self, place: int, asked: str) -> HoldingRecord:
        frame = self._frames[place]
        if place not in self._records:
            self._records[place] = await _read(frame)
        holding = self._records[place]
        if holding is None:
            raise UnreachedToolError(asked, held_name_gone(_KINDS[frame.kind].noun.one, frame.name))
        return holding

    async def _assert_usable(self, place: int, holding: HoldingRecord, asked: str) -> None:
        """Assert the record at ``place`` is still its holder's to use: an outer record's owner, else the caller."""
        frame = self._frames[place]
        # An agent is opened by its caller: no record holds it as a tool.
        holder = await self._owner_holding(frame.name, asked, place) if frame.kind == PRESET_KIND.key else None
        try:
            if holder is None:
                await check_act(holding.ownership, OwnershipAct.USE, name=frame.name)
            else:
                await check_principal_act(holder, holding.ownership, OwnershipAct.USE, name=frame.name)
        except (RecordDisabledError, RecordOutOfReachError) as exc:
            raise UnreachedToolError(asked) from exc


__all__ = ["HeldNames", "HoldingRecord", "in_flight_checks", "install_in_flight_checks", "with_origins"]
