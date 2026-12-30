"""The schedule store: the vendor's durable home of a backend's schedules.

A backend implements :class:`ScheduleStore` over its own schedule storage; the platform's
schedule tools (list, get, update, pause, resume, run now, exists, delete, import) and
its in-process read of every schedule go through it. Its :class:`ScheduleWriter` part is what every write door needs
(the schedule branch tool included): the one writer, and the names and cadences it honours. A read hands
back a :class:`StoredSchedule`: the definition as stored, the fired target's kind and name still
inside its ``kwargs``.
"""

from __future__ import annotations

from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.backend.scheduling import (
    CrontabCadence,
    IntervalCadence,
    OwnedSchedule,
    ScheduleCadence,
    ScheduleOwnership,
    ScheduleRecord,
    ScheduleRowError,
)


class StoredSchedule(BaseModel):
    """One schedule as its store holds it, with its runtime state.

    ``kwargs`` are the stored job kwargs: the fired target's name under the backend's tool-name
    argument, its kind, a tool's arguments and the reserved stamps. ``next_run_at_ts`` is the next run's
    POSIX timestamp, ``None`` when the store records no next run; for a paused schedule it is the
    run it makes if resumed before then. ``ownership`` is the schedule's ownership fields as its store
    holds them. ``error`` is the store's last scheduling failure for the schedule, when it records
    one: what :meth:`ScheduleStore.set_fire_error` or :meth:`ScheduleStore.set_fire_outcome` recorded among them.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    cadence: ScheduleCadence
    paused: bool
    ownership: ScheduleOwnership
    next_run_at_ts: float | None = None
    error: ScheduleRowError | None = None


class ScheduleWriter(Protocol):
    """A backend's schedule writer: the one write every schedule write door goes through.

    Every write door calls :meth:`check_name` on a name and :meth:`check_cadence` on a cadence before
    it writes them.
    """

    def check_name(self, name: str) -> None:
        """Raise ``ValueError`` giving the reason when the backend cannot hold a schedule named ``name``."""
        ...

    def check_cadence(self, cadence: IntervalCadence | CrontabCadence) -> None:
        """Raise ``ValueError`` giving the reason when the backend's scheduler cannot fire ``cadence``."""
        ...

    async def write(self, record: ScheduleRecord) -> None:
        """Create or replace the schedule ``record`` names, as ``record`` defines it.

        The one writer behind the schedule branch, create, update and import. ``record.target_name``
        is stored inside the job kwargs under the backend's tool-name argument, ``record.target_kind``
        beside it. The write is durable when this returns; it raises on a store failure.
        """
        ...


class ScheduleStore(ScheduleWriter, Protocol):
    """A backend's schedule storage: its capabilities, its reads and its writes.

    A write or a read raises on a store failure; ``False`` or ``None`` answers only "no such
    schedule".
    """

    @property
    def holds_paused(self) -> bool:
        """Whether the store holds a paused schedule (``paused=True``) as such.

        A store that holds none keeps every schedule it stores running: :meth:`write` refuses a
        paused record and :meth:`set_paused` is never called on it.
        """
        ...

    async def exists(self, name: str) -> bool:
        """Whether a schedule named ``name`` is stored."""
        ...

    async def read(self, name: str) -> StoredSchedule | None:
        """The schedule named ``name``, or ``None`` when none is stored."""
        ...

    async def read_all(self) -> list[StoredSchedule]:
        """Every stored schedule, paused or not; one deleted while the store is read is left out."""
        ...

    async def delete(self, name: str) -> bool:
        """Remove the schedule ``name``; ``False`` when none was stored."""
        ...

    async def set_paused(self, name: str, paused: bool) -> bool:
        """Pause or resume the schedule ``name``; ``False`` when none is stored.

        A paused schedule's runs are passed over, and resuming it makes none of them up: a next run
        that came while it was paused moves to the cadence's next time from now, one still to come is
        kept.
        """
        ...

    async def run_now(self, name: str) -> bool:
        """Make the schedule ``name`` run once at once, its cadence and its next run kept, a paused one staying paused.

        ``False`` when none is stored.
        """
        ...

    async def set_ownership(self, name: str, record: OwnedSchedule) -> bool:
        """Replace the schedule ``name``'s ownership fields and its ``runs_as`` pair with ``record``'s, in one write.

        The rest of its definition and its runs are kept. The pair is written into the job kwargs, where the
        fire reads it; a ``record`` that runs as no key leaves none there. ``False`` when none is stored; a
        schedule no longer stored is not written.
        """
        ...

    async def set_fire_error(self, name: str, error: ScheduleRowError | None) -> bool:
        """Record ``error`` as the schedule ``name``'s error, or clear it with ``None``.

        Such an error is that the target it names was removed; a fire's own outcome is
        :meth:`set_fire_outcome`'s to write. The write replaces or clears what either member recorded
        before it, whenever that was written. ``False`` when none is stored; a schedule no longer stored
        records nothing.
        """
        ...

    async def set_fire_outcome(
        self, name: str, outcome: ScheduleRowError | None, *, read: ScheduleRowError | None
    ) -> bool:
        """Write ``outcome``, a fire's failure or ``None`` for one that worked, as the schedule ``name``'s error.

        ``read`` is the schedule's error as the fire read it before its run. An error written since in the field
        this write replaces, one other than ``read`` and not older than it, stands, and the outcome is not
        written. The store decides on that field alone, as it stands when the write is made: what else the
        ``error`` of a read is composed of is neither compared nor touched. ``False`` when none is stored; a
        schedule no longer stored is not written.
        """
        ...

    async def update(
        self,
        name: str,
        *,
        cadence: IntervalCadence | CrontabCadence | None,
        next_run_at_ts: float | None,
    ) -> bool:
        """Change the schedule ``name`` in one step; ``False`` when none is stored.

        ``cadence``, when given, replaces its cadence; ``next_run_at_ts``, when given, moves its
        next run to that POSIX timestamp. At least one is given. A new cadence without a
        ``next_run_at_ts`` first runs at its next time from now: one interval on, or the crontab's
        next match.
        """
        ...
