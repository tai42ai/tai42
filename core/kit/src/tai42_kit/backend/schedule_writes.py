"""What every schedule write door shares: its checks, the stored job kwargs and the stored ownership.

Each door that writes a schedule (the schedule branch tool, the write of a schedule at a session or
an agent, update, and the import the platform's restore enters) checks what it writes, a name and a
cadence, against the backend's
:class:`~tai42_contract.backend.schedule_store.ScheduleWriter` before it writes; the writer stores
the record's target and the schedule door's signal inside the job kwargs it fires with, and the
record's ownership fields beside them, which every backend reads back through
:func:`read_stored_ownership`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from tai42_contract.app import tai42_app
from tai42_contract.backend.errors import UnsupportedScheduleError
from tai42_contract.backend.schedule_store import ScheduleStore, ScheduleWriter, StoredSchedule
from tai42_contract.backend.scheduling import (
    SCHEDULE_KIND,
    CrontabCadence,
    IntervalCadence,
    OwnedSchedule,
    ScheduleOwnership,
    ScheduleRecord,
    posix_to_utc_iso,
)

from tai42_kit.backend.schedule_fire import SCHEDULE_FEATURE
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
)


def check_name_supported(writer: ScheduleWriter, name: str, label: str) -> None:
    """Raise ``UnsupportedScheduleError`` when ``writer`` cannot hold the name ``name``; ``label`` names the backend."""
    try:
        writer.check_name(name)
    except ValueError as exc:
        raise UnsupportedScheduleError(f"the {label} backend cannot hold a schedule named {name!r}: {exc}") from exc


def check_cadence_supported(writer: ScheduleWriter, cadence: IntervalCadence | CrontabCadence, label: str) -> None:
    """Raise ``UnsupportedScheduleError`` when ``writer`` cannot fire ``cadence``; ``label`` names the backend.

    An interval whose first run is no date (:func:`check_next_run_supported`) is refused on every backend.
    """
    if isinstance(cadence, IntervalCadence):
        check_next_run_supported(datetime.now(UTC).timestamp() + cadence.every)
    try:
        writer.check_cadence(cadence)
    except ValueError as exc:
        raise UnsupportedScheduleError(f"the {label} backend cannot fire this cadence: {exc}") from exc


def check_next_run_supported(next_run_at_ts: float) -> None:
    """Raise ``UnsupportedScheduleError`` for a next run outside the years 1970 to 9999.

    No read can show a later one as a date, and the schedulers look for due runs from 1970 on.
    """
    try:
        posix_to_utc_iso(next_run_at_ts)
        shown = next_run_at_ts >= 0
    except (ValueError, OverflowError, OSError):
        shown = False
    if not shown:
        raise UnsupportedScheduleError(
            f"a schedule's next run is a POSIX timestamp in seconds, in the years 1970 to 9999; got {next_run_at_ts!r}"
        )


def fired_kwargs(record: ScheduleRecord, tool_name_arg: str) -> dict[str, Any]:
    """The job kwargs ``record`` fires with: its kwargs, its name as door signal, and its target.

    The target's name rides ``tool_name_arg``, the argument a job names what it runs under, and its kind
    :data:`~tai42_kit.utils.schedule_subject.SCHEDULE_TARGET_KIND_ARG`.
    """
    return {
        **record.kwargs,
        SCHEDULE_DOOR_ARG: record.name,
        SCHEDULE_TARGET_KIND_ARG: record.target_kind,
        tool_name_arg: record.target_name,
    }


def read_stored_ownership(name: str, raw: bytes | str | None, location: str) -> ScheduleOwnership:
    """The ownership fields a store holds for the schedule ``name`` as ``raw`` JSON, read at ``location``.

    A schedule stored without them, or with ones that do not validate, is in a format no backend
    reads, and raises ``ValueError`` naming the schedule and where it is stored.
    """
    if raw is None:
        raise ValueError(f"schedule {name!r} at {location} holds no ownership fields")
    try:
        return ScheduleOwnership.model_validate_json(raw)
    except ValidationError as exc:
        raise ValueError(f"schedule {name!r} at {location} holds malformed ownership fields: {exc}") from exc


def owned_schedule(schedule: StoredSchedule | ScheduleRecord) -> OwnedSchedule:
    """``schedule`` as the one ownership check reads it: its ownership, its kwargs' ``runs_as`` pair."""
    return OwnedSchedule.model_validate(
        {
            **schedule.ownership.model_dump(),
            "runs_as": schedule.kwargs.get(SCHEDULE_RUNS_AS_ARG),
            "runs_as_fingerprint": schedule.kwargs.get(SCHEDULE_RUNS_AS_FINGERPRINT_ARG),
        }
    )


async def owned_stored_schedule(store: ScheduleStore, name: str) -> OwnedSchedule | None:
    """The schedule ``name`` as the one ownership check reads it; ``None`` where none is stored."""
    stored = await store.read(name)
    return None if stored is None else owned_schedule(stored)


@asynccontextmanager
async def written_ownership(store: ScheduleStore, name: str) -> AsyncIterator[ScheduleOwnership]:
    """Run the ``async with`` body — a write of the schedule ``name`` — and yield the ownership it stores.

    The schedule is read under its lock, held through the body. A name already stored is its
    owner's edit, asked of the one ownership check, and keeps its ownership; a new one is a create
    owned by the owner the write decided, with a create's ownership fields.
    """
    async with tai42_app.ownership.owners_upsert(
        SCHEDULE_KIND, name, feature=SCHEDULE_FEATURE, read=lambda: owned_stored_schedule(store, name)
    ) as decided:
        record = decided.record if decided.record is not None else OwnedSchedule(owner=decided.owner)
        yield record.stored_ownership()
