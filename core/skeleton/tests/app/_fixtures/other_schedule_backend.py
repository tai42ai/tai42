"""Another scheduling backend: its store, registered at import, holds the one schedule ``weekly``."""

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

from tai42_contract.backend import StoredSchedule
from tai42_kit.backend import register_schedule_store

if TYPE_CHECKING:
    from tai42_contract.backend import ScheduleStore
    from tai42_kit.backend import BackendDispatchSettings


class _Store:
    async def read_all(self) -> list[StoredSchedule]:
        return [
            StoredSchedule.model_validate(
                {
                    "name": "weekly",
                    "args": [],
                    "kwargs": {"other_target": "demo_report", "backend_schedule_target_kind": "tool"},
                    "cadence": {"kind": "interval", "every": 60},
                    "paused": False,
                    "ownership": {"owner": "alice", "visibility": "private", "enabled": True, "shared_with": None},
                }
            )
        ]


def _settings() -> "BackendDispatchSettings":
    return cast("BackendDispatchSettings", SimpleNamespace(tool_name_arg="other_target"))


register_schedule_store(cast("ScheduleStore", _Store()), _settings)
