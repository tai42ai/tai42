"""The backend's schedule store, built per generation, and the platform's read of every schedule it holds.

A backend registers its one store with its schedule tools, handle-free at plain module import, into
the generation under construction; the worker's fire and every in-process reader of the stored
schedules read the committed generation's here. So a backend taken out, changed for another, or whose
build failed takes its store with its generation. :func:`stored_schedule_records` answers every owner's
schedules whole, private ones among them, and checks no caller: what of them a caller is told is
its reader's to decide.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tai42_contract.backend.scheduling import ScheduleRecord

from tai42_kit.backend.schedule_writes import split_fired_target
from tai42_kit.registry import StagedGeneration

if TYPE_CHECKING:
    from collections.abc import Callable

    from tai42_contract.backend.schedule_store import ScheduleStore

    from tai42_kit.backend.settings import BackendDispatchSettings


@dataclass(frozen=True)
class _RegisteredStore:
    store: ScheduleStore
    settings: Callable[[], BackendDispatchSettings]


@dataclass
class _StoreSlot:
    registered: _RegisteredStore | None = None


_STORE = StagedGeneration(_StoreSlot)


def register_schedule_store(store: ScheduleStore, settings: Callable[[], BackendDispatchSettings]) -> None:
    """Register ``store`` as the schedule store of the generation under construction.

    ``settings`` is the backend's settings accessor, read at each read for the argument the stored job
    kwargs carry the fired target under.
    """
    _STORE.write_target().registered = _RegisteredStore(store, settings)


def schedule_store_registered() -> bool:
    """Whether the committed generation holds a schedule store: a scheduling backend is installed in it."""
    return _STORE.committed().registered is not None


def schedule_store() -> ScheduleStore:
    """The committed generation's schedule store; raises ``RuntimeError`` where it holds none."""
    return _registered().store


async def stored_schedule_records() -> list[ScheduleRecord]:
    """Every stored schedule's definition, by name: a store promises no order.

    Raises ``RuntimeError`` where the committed generation holds no store, and ``ValueError`` for a stored schedule
    that was not created through the backend's schedule door.
    """
    registered = _registered()
    tool_name_arg = registered.settings().tool_name_arg
    records: list[ScheduleRecord] = []
    for stored in sorted(await registered.store.read_all(), key=lambda schedule: schedule.name):
        target_kind, target_name, kwargs = split_fired_target(stored.name, stored.kwargs, tool_name_arg)
        records.append(
            ScheduleRecord(
                name=stored.name,
                target_kind=target_kind,
                target_name=target_name,
                args=stored.args,
                kwargs=kwargs,
                cadence=stored.cadence,
                paused=stored.paused,
                ownership=stored.ownership,
            )
        )
    return records


def _registered() -> _RegisteredStore:
    registered = _STORE.committed().registered
    if registered is None:
        raise RuntimeError("no scheduling backend registered a schedule store in the generation serving")
    return registered


def reset_registry() -> None:
    """Clear the generation under construction."""
    _STORE.write_target().registered = None


def registrations_kept() -> AbstractContextManager[None]:
    """Run the block; on exit the committed store is again the one registered on entry."""
    return _STORE.committed_kept()


def registrations_fresh() -> AbstractContextManager[None]:
    """Run the block on no store and no staging; on exit those of entry are back."""
    return _STORE.fresh()


def begin_staging() -> None:
    """Open a fresh staged generation the epoch build registers into."""
    _STORE.begin()


def commit_staging() -> None:
    """Promote the staged generation in one reference assignment; a no-op when none is open."""
    _STORE.commit()


def abort_staging() -> None:
    """Drop the staged generation on a failed build; a no-op when none is open."""
    _STORE.abort()


__all__ = [
    "abort_staging",
    "begin_staging",
    "commit_staging",
    "register_schedule_store",
    "registrations_fresh",
    "registrations_kept",
    "reset_registry",
    "schedule_store",
    "schedule_store_registered",
    "stored_schedule_records",
]
