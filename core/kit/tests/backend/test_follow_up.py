"""The callback of a task whose run paused: queued by the hidden follow-up tool over the run's end, and run once.

The platform runs the tool under its own delivery; the job the tool queues runs through the worker's own
dispatch, over the door and the tools the test binds.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import RunFollowUp
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PRESET_KIND
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TOOL_META_HIDDEN

from tai42_kit.backend import FOLLOW_UP_TOOL, BackendDispatchSettings, CallbackSchema, register_follow_up
from tai42_kit.backend.callback_run import CALLBACK_OPTION
from tai42_kit.backend.job_run import run_dispatched_tool
from tai42_kit.backend.task_options import take_callback
from tai42_kit.backend.testing import RecordingWorkerTools, StoredTemplates
from tai42_kit.presets.testing import StoredPresets
from tai42_kit.utils.data.jq_library_testing import OwnerViews, provider_bound
from tai42_kit.utils.schedule_subject import (
    FOLLOW_UP_ARG,
    FORWARDED_RECORD_FRAMES_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
)

from .branch_fakes import FakeTaskDoor
from .job_fakes import FakeJobInteractions, bound_identity

_SETTINGS = BackendDispatchSettings(task_timeout=90)
_FRAME = RecordFrame(kind=PRESET_KIND.key, name="outer")
_CARRIED = {
    SCHEDULE_RUNS_AS_ARG: "svc",
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1",
    FORWARDED_RECORD_FRAMES_ARG: [_FRAME.model_dump(mode="json")],
}


class _Tools(RecordingWorkerTools):
    def __init__(self) -> None:
        super().__init__()
        self.registered_with: dict[str, Any] = {}
        self.ran_under: list[tuple[str | None, tuple[RecordFrame, ...]]] = []

    def tool(self, *args: Any, **kwargs: Any) -> Any:
        self.registered_with = kwargs
        return super().tool(*args, **kwargs)

    async def run_tool(self, key: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
        self.ran_under.append((bound_identity(), tai42_app.interactions.current_record_frames()))
        return await super().run_tool(key, arguments, **kwargs)


@pytest.fixture
def app() -> Iterator[SimpleNamespace]:
    fake = SimpleNamespace(
        tools=_Tools(),
        interactions=FakeJobInteractions(gate_on=True),
        storage=SimpleNamespace(resource_manager=StoredTemplates()),
        presets=StoredPresets(),
        lifecycle=SimpleNamespace(admitted_job=nullcontext),
    )
    fake.presets.put(_FRAME.name, owner="alice", fixed_kwargs={CALLBACK_OPTION: {"expr": {"content": "whose"}}})
    with tai42_app.bound(fake):
        yield fake


@pytest.fixture
def door(app: SimpleNamespace) -> FakeTaskDoor:
    door = FakeTaskDoor()
    register_follow_up(door, lambda: _SETTINGS, "tai42_backend_fake")
    return door


def _followed(callback: CallbackSchema, queue: str | None = None) -> RunFollowUp:
    """What follows the paused run of a task submitted with ``callback``, as its job carries it."""
    kwargs: dict[str, Any] = dict(_CARRIED)
    take_callback({CALLBACK_OPTION: callback, "queue": queue}, kwargs)
    return RunFollowUp.model_validate(kwargs[FOLLOW_UP_ARG])


async def _deliver(app: SimpleNamespace, follow_up: RunFollowUp, result: Any, completion_id: str = "end-1") -> None:
    """Run the follow-up's tool over ``result`` as the platform's delivery of ``completion_id``."""
    app.interactions.delivering = completion_id
    assert isinstance(follow_up.context, dict)
    arguments = {**follow_up.context, "result": result, "completion_id": completion_id}
    arguments["callback"] = CallbackSchema.model_validate(arguments["callback"])
    await app.tools.registered[follow_up.tool](**arguments)


async def _run(door: FakeTaskDoor, index: int) -> Any:
    submitted = door.submitted[index]
    return await run_dispatched_tool(dict(submitted.kwargs), job_id=f"job-{index}", settings=_SETTINGS)


def test_the_tool_is_hidden_mandatory_and_the_backend_s_own(app: SimpleNamespace, door: FakeTaskDoor) -> None:
    assert app.tools.registered_with == {"tags": {"backend"}, "meta": {TOOL_META_HIDDEN: True}, "force": True}
    assert app.tools.registered[FOLLOW_UP_TOOL].__module__ == "tai42_backend_fake"


async def test_the_callback_runs_over_the_run_s_end_as_the_task_s_job_would(
    app: SimpleNamespace, door: FakeTaskDoor
) -> None:
    app.tools.run_result = "followed"
    follow_up = _followed(CallbackSchema(expr=TemplatedText(content="{got: .value}"), tool="next"))

    await _deliver(app, follow_up, {"value": 5})

    assert app.tools.run_calls == []
    assert await _run(door, 0) == "followed"
    assert app.tools.run_calls == [("next", {"got": 5})]
    assert app.tools.ran_under == [("svc", (_FRAME,))]
    assert (app.tools.detached_seen, app.tools.bounded_seen) == ([True], [True])


async def test_the_callback_a_preset_fixes_composes_in_its_owner_s_view_over_the_run_s_end(
    app: SimpleNamespace, door: FakeTaskDoor
) -> None:
    await _deliver(app, _followed(CallbackSchema(expr=TemplatedText(content="whose"))), None)
    with provider_bound(OwnerViews(alice='def whose: "alice";')):
        assert await _run(door, 0) == "alice"


@pytest.mark.parametrize(("queue", "options"), [(None, {}), ("gpu", {"queue": "gpu"})])
async def test_the_callback_is_queued_where_the_task_was(
    app: SimpleNamespace, door: FakeTaskDoor, queue: str | None, options: dict[str, Any]
) -> None:
    await _deliver(app, _followed(CallbackSchema(tool="next"), queue), "done")
    [submitted] = door.submitted
    assert (submitted.args, submitted.options, submitted.callback) == ((), options, None)


async def test_an_end_handed_over_twice_runs_the_callback_once(app: SimpleNamespace, door: FakeTaskDoor) -> None:
    app.tools.run_result = "followed"
    follow_up = _followed(CallbackSchema(tool="next"))
    await _deliver(app, follow_up, "done")
    await _deliver(app, follow_up, "done")
    await _deliver(app, follow_up, "another's", "end-2")

    assert [await _run(door, index) for index in range(3)] == ["followed", None, "followed"]
    assert len(app.tools.run_calls) == 2


async def test_an_end_that_is_a_failed_call_s_result_runs_no_callback(app: SimpleNamespace, door: FakeTaskDoor) -> None:
    failed = {"content": [{"type": "text", "text": "the relay is down"}], "isError": True}
    await _deliver(app, _followed(CallbackSchema(tool="next")), failed)
    assert await _run(door, 0) is None
    assert app.tools.run_calls == []


async def test_a_call_that_is_not_the_platform_s_delivery_is_refused_and_queues_nothing(
    app: SimpleNamespace, door: FakeTaskDoor
) -> None:
    with pytest.raises(PermissionError):
        await app.tools.registered[FOLLOW_UP_TOOL](
            callback=CallbackSchema(tool="next"), queue=None, result=1, completion_id="end-1"
        )
    assert door.submitted == []
