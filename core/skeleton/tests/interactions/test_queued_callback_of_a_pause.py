"""The callback of a background task whose run pauses, from the task's submit to the callback's own job.

Everything between is the platform's: the app's own interactions facet and tools, the park, the drive of the answer
and the delivery that queues the callback. The queue alone is a stand-in: a test runs each job it took through the
worker's own dispatch.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.tools.base import ToolResult
from tai42_contract.interactions import (
    SuspendedInteraction,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.template import TemplatedText
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.backend import (
    FOLLOW_UP_TOOL,
    BackendDispatchSettings,
    CallbackSchema,
    callback_execution,
    prepare_backend_kwargs,
    register_follow_up,
)
from tai42_kit.backend.callback_run import CALLBACK_OPTION
from tai42_kit.backend.job_run import run_dispatched_tool
from tai42_kit.backend.task_options import take_callback
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.interactions import authorization, follow_up_claim
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions.continuation_dispatch import redeliver_continuation
from tai42_skeleton.interactions.store.records import ContinuationDue
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.presets.store import PresetStoreView

from .._fakes.access_control_gate import set_execution_gate
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.mcp_surface import clean_server
from .._interactions_store import configure_interactions_store
from ._continuation_support import await_continuation_tasks, make_wired

pytestmark = pytest.mark.usefixtures(clean_server.__name__)

_SETTINGS = BackendDispatchSettings(task_timeout=90)
_FRAMES = (RecordFrame(kind="presets", name="outer"),)
_SUBMITTER = StateContext(
    door="api:tools", candidates=SubjectCandidates(target_kind="tool", target_name="asker"), thread=None, actor="alice"
)
_CALLBACK = CallbackSchema(expr=TemplatedText(content="{got: .value}"), tool="follower")


class _Queue:
    """The task door of a backend: it keeps the kwargs of each job it took; ``lost`` loses the word that it took it."""

    task_opts: Mapping[str, Any] = {}

    def __init__(self) -> None:
        self.jobs: list[dict[str, Any]] = []
        self.lost = False

    async def submit(
        self, args: tuple[Any, ...], kwargs: dict[str, Any], options: dict[str, Any], callback: Any
    ) -> int:
        self.jobs.append(kwargs)
        if self.lost:
            raise ConnectionError("the queue did not confirm the job")
        return len(self.jobs) - 1

    def task_id(self, handle: int) -> str:
        return f"job-{handle}"

    async def wait(self, handle: int, timeout: float) -> Any:
        raise AssertionError("nothing here waits for a job")

    async def run(self, index: int) -> Any:
        """Run the job ``index`` as a worker that dequeued it."""
        return await run_dispatched_tool(dict(self.jobs[index]), job_id=self.task_id(index), settings=_SETTINGS)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    set_execution_gate(monkeypatch, enable=False)
    wired = make_wired(monkeypatch, fake_redis, fake_client_ctx)
    for module in (authorization, follow_up_claim):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)
    monkeypatch.setattr(PresetStoreView, "get_active_kwargs", _fixes_nothing)
    return wired


async def _fixes_nothing(_store: PresetStoreView, _name: str) -> dict[str, Any]:
    """The arguments of the preset the task was submitted under: its callback is the submitter's own."""
    return {}


@pytest.fixture
async def followed() -> AsyncIterator[list[tuple[Any, ...]]]:
    """The app serving a tool that asks, the driver that resumes it and the callback's tool; each run of the last."""
    runs: list[tuple[Any, ...]] = []
    async with app.app_context(Manifest.model_validate({})):

        @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
        async def asker() -> SuspendedInteraction:
            """Pause on a question."""
            driver = set_resume_continuation_tool("asker_resume")
            try:
                expiry = datetime.now(UTC) + timedelta(hours=1)
                asked = await helper_module.ask("proceed?", mode="async", expiry_at=expiry)
            finally:
                reset_resume_continuation_tool(driver)
            assert isinstance(asked, SuspendedInteraction)
            return asked

        @app.tools.tool(force=True)
        async def asker_resume(interaction_id: str, ask_result: dict[str, Any], answered_by: str) -> Any:
            """End the run with what was answered; an answer of ``no`` ends it as a failed call."""
            await app.interactions.assert_resume_authorized(interaction_id)
            if ask_result["answer"] == "no":
                return ToolResult(content="refused", is_error=True)
            return {"value": ask_result["answer"]}

        @app.tools.tool(force=True)
        async def follower(got: str) -> str:
            """Record the run, and the identity and the records it is made under."""
            identity = get_execution_identity()
            runs.append((got, identity and identity.user_id, app.interactions.current_record_frames()))
            return "followed"

        yield runs


@pytest.fixture
def queue(followed: list[tuple[Any, ...]]) -> _Queue:
    queue = _Queue()
    register_follow_up(queue, lambda: _SETTINGS, "tai42_backend_stand_in")
    return queue


async def _paused_task(queue: _Queue) -> str:
    """Submit the asking tool with a callback and run its job, the callback chained to it too; its question's id."""

    async def asker() -> None: ...

    with state_context(_SUBMITTER), app.interactions.record_frames_bound(_FRAMES):
        kwargs = await prepare_backend_kwargs(asker, _SETTINGS.tool_name_arg, "asker", {})
    callback = take_callback({CALLBACK_OPTION: _CALLBACK.model_copy()}, kwargs)
    assert callback is not None
    await queue.submit((), kwargs, {}, callback)
    paused = await queue.run(0)
    assert isinstance(paused, SuspendedInteraction)
    assert await callback_execution(paused, callback, settings=_SETTINGS) is None
    return paused.interaction_id


async def _answer(question: str, answer: str = "yes") -> None:
    with bound_caller_identity("answerer", is_admin=True):
        await ops.answer_interaction(question, answer)
    await await_continuation_tasks()


async def test_the_callback_of_a_task_that_paused_is_queued_at_its_end_and_runs_over_it(
    wired: SimpleNamespace, followed: list[tuple[Any, ...]], queue: _Queue
) -> None:
    question = await _paused_task(queue)
    assert (len(queue.jobs), followed) == (1, [])

    await _answer(question)

    assert [job[_SETTINGS.tool_name_arg] for job in queue.jobs] == ["asker", FOLLOW_UP_TOOL]
    assert followed == []
    assert await queue.run(1) == "followed"
    assert followed == [("yes", "deployment", _FRAMES)]


async def test_the_callback_of_a_task_that_paused_and_ended_as_a_failed_call_is_not_run(
    wired: SimpleNamespace, followed: list[tuple[Any, ...]], queue: _Queue
) -> None:
    await _answer(await _paused_task(queue), "no")

    assert [job[_SETTINGS.tool_name_arg] for job in queue.jobs] == ["asker", FOLLOW_UP_TOOL]
    assert await queue.run(1) is None
    assert followed == []


async def test_an_end_the_platform_delivers_again_runs_the_callback_once(
    wired: SimpleNamespace, followed: list[tuple[Any, ...]], queue: _Queue
) -> None:
    question = await _paused_task(queue)
    queue.lost = True
    with pytest.raises(ConnectionError, match="did not confirm"):
        await _answer(question)
    queue.lost = False

    due = await wired.store.claim_continuation_retry(
        wired.fake, question, datetime.now(UTC) + timedelta(hours=1), backoff_base_ms=1000, backoff_cap_ms=10000
    )
    assert isinstance(due, ContinuationDue)
    redeliver_continuation(wired.store, due)
    await await_continuation_tasks()

    assert [job[_SETTINGS.tool_name_arg] for job in queue.jobs] == ["asker", FOLLOW_UP_TOOL, FOLLOW_UP_TOOL]
    assert [await queue.run(1), await queue.run(2)] == ["followed", None]
    assert [run[0] for run in followed] == ["yes"]
