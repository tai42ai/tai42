"""Engine-free seams the branch tools are registered over, and the app capturing their factories.

:class:`FakeTaskDoor` records what each branch submits and answers a wait with a set result or
error; :class:`BranchApp` is the app ``tai42_app`` binds to, capturing each registered extension
factory by name. The schedule branch writes through the surface tests' store
(:class:`~tests.backend.surface_fakes.FakeStore`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic_settings import SettingsConfigDict
from tai42_contract.backend import CallbackSchema

from tai42_kit.backend import BackendDispatchSettings
from tai42_kit.backend.testing import RecordingWorkerTools, WorkerLifecycle
from tai42_kit.plugins.testing import RecordingExtensions

from .job_fakes import FakeJobInteractions
from .surface_fakes import SurfaceOwnership


class BranchSettings(BackendDispatchSettings):
    model_config = SettingsConfigDict(env_prefix="BRANCHFAKE_")


@dataclass
class Submitted:
    """One submit the door received."""

    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    options: dict[str, Any]
    callback: CallbackSchema | None


@dataclass
class FakeTaskDoor:
    """A task door whose handle is the submit's index; its wait returns ``result`` or raises ``error``.

    A submit raises ``submit_error`` where one is set.
    """

    task_opts: Mapping[str, Any] = field(default_factory=lambda: {"priority": int | None})
    result: Any = None
    error: BaseException | None = None
    submit_error: Exception | None = None
    submitted: list[Submitted] = field(default_factory=list)
    waits: list[tuple[int, float, bool]] = field(default_factory=list)
    lifecycle: WorkerLifecycle | None = None

    async def submit(
        self, args: tuple[Any, ...], kwargs: dict[str, Any], options: dict[str, Any], callback: CallbackSchema | None
    ) -> int:
        self.submitted.append(Submitted(args, kwargs, options, callback))
        if self.submit_error is not None:
            raise self.submit_error
        return len(self.submitted) - 1

    def task_id(self, handle: int) -> str:
        return f"task-{handle}"

    async def wait(self, handle: int, timeout: float) -> Any:
        self.waits.append((handle, timeout, self.lifecycle is not None and self.lifecycle.waiting_on_fleet))
        if self.error is not None:
            raise self.error
        return self.result


class BranchApp:
    """The app ``tai42_app`` binds to while branches are registered and dispatched."""

    def __init__(self) -> None:
        self.extensions = RecordingExtensions()
        self.lifecycle = WorkerLifecycle()
        self.interactions = FakeJobInteractions()
        self.tools = RecordingWorkerTools()
        self.ownership = SurfaceOwnership()
