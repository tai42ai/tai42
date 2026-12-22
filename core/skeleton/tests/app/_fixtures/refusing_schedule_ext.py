"""A fake backend's branch extensions whose schedule store refuses a name holding a space and a relative interval.

The branches are the kit's own, registered over the store as a real backend registers them, so a refusal travels
the path a backend's does.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleStore, TaskDoor
from tai42_kit.backend import BackendDispatchSettings, register_task_branches


class _NoTaskDoor:
    """The task door a schedule branch never reaches."""

    @property
    def task_opts(self) -> Mapping[str, Any]:
        return {}


class _RefusingStore:
    """The checks a schedule's create asks of its store; nothing it refuses reaches a write."""

    def check_name(self, name: str) -> None:
        if " " in name:
            raise ValueError("a name holds no space")

    def check_cadence(self, cadence: IntervalCadence | CrontabCadence) -> None:
        if isinstance(cadence, IntervalCadence) and cadence.relative:
            raise ValueError("an interval runs on its own clock")


register_task_branches(
    cast("TaskDoor[Any]", _NoTaskDoor()), cast(ScheduleStore, _RefusingStore()), BackendDispatchSettings, "acme"
)
