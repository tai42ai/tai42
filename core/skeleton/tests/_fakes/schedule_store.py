"""A scheduling backend's store, holding the schedules a test gives it."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

from tai42_contract.backend import ScheduleRecord, StoredSchedule
from tai42_kit.backend import register_schedule_store
from tai42_kit.backend.schedule_writes import fired_kwargs

if TYPE_CHECKING:
    from tai42_contract.backend import ScheduleStore
    from tai42_kit.backend import BackendDispatchSettings

# Not the platform's default, so a schedule's tool is only learned by the split of the backend's own argument.
_TOOL_NAME_ARG = "fake_backend_target"


class FakeScheduleStore:
    """Answers ``records`` as a backend stores them, counting the reads; raises ``failure`` where one is set."""

    def __init__(self) -> None:
        self.records: Sequence[ScheduleRecord] = ()
        self.failure: Exception | None = None
        self.reads = 0

    async def read_all(self) -> list[StoredSchedule]:
        self.reads += 1
        if self.failure is not None:
            raise self.failure
        return [
            StoredSchedule(
                name=record.name,
                args=record.args,
                kwargs=fired_kwargs(record, _TOOL_NAME_ARG),
                cadence=record.cadence,
                paused=record.paused,
                ownership=record.ownership,
            )
            for record in self.records
        ]


def register_fake_schedule_store() -> FakeScheduleStore:
    """Register a fake store, holding no schedule, as the scheduling backend's of the generation serving."""
    store = FakeScheduleStore()
    settings = cast("BackendDispatchSettings", SimpleNamespace(tool_name_arg=_TOOL_NAME_ARG))
    register_schedule_store(cast("ScheduleStore", store), lambda: settings)
    return store
