"""The drivers that park runs on a park index of their own, each registered once, and the failures they end steps by.

A driver owns its own step: what it stores to rebuild its run, how that step ends, how it is given up on, how long its
checkpoint lives. The kit reaches any driver's index through this registry: it reads which index holds a key, and asks
that driver alone to end its step.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

if TYPE_CHECKING:
    from datetime import datetime

    from tai42_contract.errors import ErrorKind
    from tai42_contract.interactions import RunFailed

    from tai42_kit.interactions.park_index import Barrier, DriveLease, ParkIndex

__all__ = [
    "ParkDriver",
    "ParkGiveUpFailure",
    "ParkKillNotReadyError",
    "ParkKillOwnerMissingError",
    "owner_of",
    "park_drivers",
    "register_park_driver",
]


class ParkKillNotReadyError(RuntimeError):
    """A kill step cannot finish yet, a live drive aside; the platform keeps the kill's record and redelivers it."""

    def __init__(self, key: str, detail: str) -> None:
        """Name the ``key`` whose kill step cannot finish and ``detail``, why."""
        super().__init__(f"kill of {key!r} is not ready: {detail}")
        self.key = key


class ParkKillOwnerMissingError(ParkKillNotReadyError):
    """No registered driver holds a key that a kill must find held."""


class ParkGiveUpFailure(NamedTuple):
    """The failure a park is given up with, declared whole by the caller that knows its cause.

    ``outcome`` is the FAILED outcome mapping (opaque; no driver reads a key out of it), ``message`` the human text,
    ``error_type`` the failure's type name, ``kind`` its :class:`~tai42_contract.errors.ErrorKind`, and ``transport``
    whether it is a failure of a transport the platform owns (the contract's transport axis, independent of the kind).
    ``answer_abandoned`` says whether the platform has stopped delivering the park's answer.
    """

    outcome: Mapping[str, Any]
    message: str
    error_type: str
    kind: ErrorKind
    transport: bool
    answer_abandoned: bool


class ParkDriver(Protocol):
    """A driver that parks runs on its own park index."""

    @property
    def index(self) -> ParkIndex:
        """The index the driver's steps are parked on."""
        ...

    @property
    def continuation_tool(self) -> str:
        """The resume continuation the driver's parks are stored with."""
        ...

    async def end_step(self, lease: DriveLease, barrier: Barrier, reason: str) -> RunFailed:
        """End the step ``lease`` holds for a run taken down for ``reason``; return its aborted end, a failure."""
        ...

    async def give_up_step(self, lease: DriveLease, barrier: Barrier, failure: ParkGiveUpFailure) -> Any:
        """End the step ``lease`` holds with ``failure``; return the step's failed end."""
        ...

    async def abort_live_drive(self, entry: Mapping[str, Any], reason: str) -> None:
        """Ask the drive that holds the step of the live ``entry`` to stop, its run taken down for ``reason``.

        A request and no wait: the kill is delivered again, and ends what the drive then left standing. A driver whose
        drives cannot be asked does nothing.
        """
        ...

    async def keep_thread(self, entry: Mapping[str, Any], until: datetime) -> None:
        """Keep the run state of the live ``entry`` at least until ``until``."""
        ...

    def horizon_bound(self, entry: Mapping[str, Any]) -> datetime | None:
        """The latest deadline the live ``entry`` may wait to, ``None`` for no bound."""
        ...


_park_drivers: list[ParkDriver] = []


def register_park_driver(driver: ParkDriver) -> None:
    """Register ``driver``; registering it again changes nothing.

    Raises:
        ValueError: Another registered driver keeps its index under ``driver``'s namespace.
    """
    if any(registered is driver for registered in _park_drivers):
        return
    if any(registered.index.namespace == driver.index.namespace for registered in _park_drivers):
        raise ValueError(f"a park driver already keeps its index under {driver.index.namespace!r}")
    _park_drivers.append(driver)


def park_drivers() -> tuple[ParkDriver, ...]:
    """Every registered driver, in registration order."""
    return tuple(_park_drivers)


async def owner_of(key: str) -> tuple[ParkDriver, dict[str, Any]] | None:
    """The driver whose index holds an entry or a tombstone for ``key``, with what it holds; ``None`` if none.

    An index with no Redis to reach holds nothing.
    """
    for driver in _park_drivers:
        if not driver.index.reachable:
            continue
        entry = await driver.index.read_entry(key)
        if entry is not None:
            return driver, entry
    return None
