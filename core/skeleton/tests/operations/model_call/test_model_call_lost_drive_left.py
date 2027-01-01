"""What a lost drive left on its thread is taken down by whoever then ends the run's step: the redelivery that finds
it begun or fails before that, or the platform's give-up; and, where no step of it was indexed, by the next call on the
thread."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.interactions import (
    SUSPENDED_INTERACTION_MARKER_KEY,
    RunFailed,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_kit.interactions.park_marker import suspended_interaction_marker

from tai42_skeleton.interactions import reaper
from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.model_call import operation
from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL
from tai42_skeleton.operations.model_call.pause import drive, resume
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.middleware import LEFT_PAUSE_END

from ..._fakes.scripted_chat import answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._lost_drive import (
    answered,
    cut_off,
    lose_once_indexed,
    refresh_at_once,
    stopped_while_a_tool_runs,
    worker_lost_while_a_tool_runs,
)
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    refresh_at_once(monkeypatch)
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _ends_cut_off(platform: AskingPlatform, question: str) -> dict[str, Any]:
    """Redeliver the resume of ``question``, whose lost drive had begun: the outcome its run failed with, its model
    asked nothing."""
    model = platform.stores.script(answer("never asked"))
    await platform.redeliver_resume(question)
    assert model.sent == []
    platform.stores.models.clear()
    [end] = await platform.ends("t")
    assert end.resolution == "terminal"
    assert isinstance(end.value, RunFailed)
    assert cut_off(end.value.outcome)
    return end.value.outcome


async def _lost_with_a_question(platform: AskingPlatform) -> tuple[str, str]:
    """A resume whose worker was lost while its step ran, one call of the step asking: its question and the new one."""
    first, resumed, held = await answered(platform, "ask", step(ask_call("c2"), tool_call("slow", "c3")))
    await worker_lost_while_a_tool_runs(platform, resumed, held)
    [second] = await platform.standing()
    return first, second


async def test_a_run_whose_worker_was_lost_in_a_step_ends_failed_and_its_question_is_withdrawn(
    platform: AskingPlatform,
) -> None:
    first, second = await _lost_with_a_question(platform)

    outcome = await _ends_cut_off(platform, first)

    assert await platform.waiting_outcomes() == [("failed", outcome)]
    assert await platform.standing() == []
    assert await platform.live_steps("t") == []
    with pytest.raises(NotFoundError):
        await platform.answer(second, "red")

    platform.stores.script(answer("went on"))
    on_t: dict[str, Any] = {"thread": "t", "checkpoint_provider": DURABLE}
    assert await platform.run(input={"text": "next"}, **on_t) == "went on"
    assert LEFT_PAUSE_END in platform.tool_lines("t")


async def test_a_redelivery_that_fails_before_it_pauses_withdraws_the_question_the_lost_drive_left(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = await _lost_with_a_question(platform)

    async def _refused(*_arguments: Any) -> None:
        raise ConnectionError("the tools are out of reach")

    monkeypatch.setattr(resume, "build_loop_parts", _refused)
    await platform.redeliver_resume(first)

    failed = {"status": "error", "error_type": "ConnectionError", "error": "the tools are out of reach"}
    assert await platform.waiting_outcomes() == [("failed", failed)]
    assert await platform.standing() == []
    assert await platform.live_steps("t") == []
    [end] = await platform.ends("t")
    assert (end.resolution, end.value) == ("terminal", RunFailed(outcome=failed))
    with pytest.raises(NotFoundError):
        await platform.answer(second, "red")


async def test_a_give_up_withdraws_the_question_the_lost_drive_left(platform: AskingPlatform) -> None:
    first, _second = await _lost_with_a_question(platform)

    await platform.let_resume_lapse(first)
    await reaper.redeliver_due_continuations_once()

    assert await platform.standing() == []
    assert await platform.live_steps("t") == []
    [end] = await platform.ends("t")
    assert isinstance(end.value, RunFailed)
    assert await platform.waiting_outcomes() == [("failed", end.value.outcome)]


async def _lost_with_a_chained_call(platform: AskingPlatform) -> tuple[str, str, str]:
    """A resume whose worker was lost while its step ran, one call of the step a nested run paused on thread ``n``: its
    question, the nested run's, and the key the chained call was claimed under."""
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    nested_call = tool_call("nested", "c2", input={"text": "ask"})
    first, resumed, held = await answered(platform, "nested", step(nested_call, tool_call("slow", "c3")))
    platform.stores.script(step(ask_call("n1")))
    await worker_lost_while_a_tool_runs(platform, resumed, held)
    [question] = await platform.standing()
    [chain] = await platform.waiting_on(question)
    assert await pause_index().read_entry(chain.chain_key) is None
    return first, question, chain.chain_key


async def _detached(key: str) -> bool:
    tombstone = await pause_index().read_entry(key)
    return tombstone is not None and pause_index().tombstone_kind(tombstone) == "detached"


async def test_a_run_whose_worker_was_lost_in_a_step_ends_failed_and_its_chained_call_is_detached(
    platform: AskingPlatform,
) -> None:
    first, question, chain_key = await _lost_with_a_chained_call(platform)

    outcome = await _ends_cut_off(platform, first)

    assert await _detached(chain_key)
    assert await platform.standing() == [question]
    platform.stores.script(answer("nested done"))
    await platform.answer(question, "red")
    [nested_end] = await platform.ends("n")
    assert (nested_end.resolution, nested_end.value) == ("terminal", "nested done")
    outcomes = await platform.waiting_outcomes()
    assert sorted(outcomes, key=lambda told: told[0]) == [("failed", outcome), ("finished", "nested done")]


async def _lost_once_indexed(platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """A resume that lost its thread once its next pause was indexed: its question and the new one."""
    first, resumed, _held = await answered(platform, "ask", step(ask_call("c2")))
    lose_once_indexed(monkeypatch, platform)
    with pytest.raises(Exception, match="lost its hold on thread"):
        await resumed
    [second] = await platform.standing()
    assert len(await platform.live_steps("t")) == 1
    return first, second


async def test_a_redelivery_pauses_on_the_step_the_lost_drive_indexed(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = await _lost_once_indexed(platform, monkeypatch)

    platform.stores.script()
    await platform.redeliver_resume(first)
    assert await platform.standing() == [second]
    assert len(await platform.live_steps("t")) == 1

    platform.stores.models.clear()
    platform.stores.script(answer("done"))
    await platform.answer(second, "red")
    assert await platform.waiting_outcomes() == [("finished", "done")]
    assert await platform.live_steps("t") == []


async def test_a_question_the_lost_drive_indexed_is_answered_before_the_redelivery(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = await _lost_once_indexed(platform, monkeypatch)

    platform.stores.script(answer("done"))
    await platform.answer(second, "red")
    platform.stores.script()
    await platform.redeliver_resume(first)
    assert await platform.waiting_outcomes() == [("finished", "done")]
    assert await platform.live_steps("t") == []


async def test_a_question_the_lost_drive_indexed_is_answered_and_asks_again_before_the_redelivery(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = await _lost_once_indexed(platform, monkeypatch)

    platform.stores.script(step(ask_call("c3")))
    await platform.answer(second, "red")
    [third] = await platform.standing()
    platform.stores.script()
    await platform.redeliver_resume(first)
    assert await platform.standing() == [third]
    assert len(await platform.live_steps("t")) == 1

    platform.stores.models.clear()
    platform.stores.script(answer("done"))
    await platform.answer(third, "green")
    assert await platform.waiting_outcomes() == [("finished", "done")]
    assert await platform.live_steps("t") == []


async def test_a_first_call_that_loses_its_thread_once_its_pause_is_indexed_leaves_nothing(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    lose_once_indexed(monkeypatch, platform)
    platform.stores.script(step(ask_call("c1")))
    with pytest.raises(Exception, match="lost its hold on thread"):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
    assert len(await platform.questions()) == 1
    assert await platform.standing() == []
    assert await platform.live_steps("t") == []


async def test_the_next_call_withdraws_the_question_a_first_call_lost_before_its_step_was_indexed_left(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _worker_gone(*_arguments: Any, **_named: Any) -> None:
        raise ConnectionError("the worker is gone")

    async def _nothing_runs_after(*_arguments: Any) -> None:
        return None

    with monkeypatch.context() as patched:
        patched.setattr(drive, "persist_pause", _worker_gone)
        patched.setattr(operation, "end_left", _nothing_runs_after)
        platform.stores.script(step(ask_call("c1")))
        with pytest.raises(Exception, match="the worker is gone"):
            await platform.run(input={"text": "ask me"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
    [question] = await platform.standing()
    assert await platform.live_steps("t") == []

    platform.stores.script(answer("went on"))
    assert await platform.run(input={"text": "next"}, thread="t", checkpoint_provider=DURABLE) == "went on"

    assert platform.tool_lines("t") == [LEFT_PAUSE_END]
    assert await platform.standing() == []
    with pytest.raises(NotFoundError):
        await platform.answer(question, "red")


async def test_a_run_taken_down_detaches_the_chained_call_its_lost_drive_left(platform: AskingPlatform) -> None:
    _first, question, chain_key = await _lost_with_a_chained_call(platform)

    await platform.cancel(question)

    assert await _detached(chain_key)
    assert await platform.standing() == []
    assert await platform.live_steps("t") == []
    assert await platform.live_steps("n") == []


async def test_a_marker_whose_deadline_is_unreadable_is_passed_over_as_the_run_ends(platform: AskingPlatform) -> None:
    @platform.app.tools.tool(force=True, name="misnames_it")
    async def misnames_it() -> dict[str, Any]:
        """Return a pause marker whose deadline is no date."""
        marker = suspended_interaction_marker(
            "q-9", None, MODEL_CALL_RESUME_TOOL, interaction_ids=["q-9"], caller_interaction_ids=[]
        )
        marker[SUSPENDED_INTERACTION_MARKER_KEY]["expiry_at"] = "soon"
        return marker

    running = step(tool_call("misnames_it", "c2"), tool_call("slow", "c3"))
    first, resumed, held = await answered(platform, "misnames_it", running)
    await worker_lost_while_a_tool_runs(platform, resumed, held)

    outcome = await _ends_cut_off(platform, first)

    assert await platform.waiting_outcomes() == [("failed", outcome)]
    assert await platform.live_steps("t") == []


async def _pausing_on_thread_u(platform: AskingPlatform) -> None:
    platform.stores.script(step(ask_call("u1")))
    await platform.run(input={"text": "go"}, thread="u", checkpoint_provider=DURABLE, tools=["ask"])


async def _asked_by_another_driver(platform: AskingPlatform) -> None:
    token = set_resume_continuation_tool("another_drivers_resume")
    try:
        await platform.run("ask", **ask_call("u1")["args"])
    finally:
        reset_resume_continuation_tool(token)


@pytest.mark.parametrize(
    ("asked", "owner"), [(_asked_by_another_driver, None), (_pausing_on_thread_u, MODEL_CALL_RESUME_TOOL)]
)
async def test_another_runs_question_named_on_the_lost_drives_thread_stands(
    platform: AskingPlatform,
    asked: Callable[[AskingPlatform], Awaitable[None]],
    owner: str | None,
) -> None:
    await asked(platform)
    [others] = await platform.questions()

    @platform.app.tools.tool(force=True, name="names_it")
    async def names_it() -> dict[str, Any]:
        """Return the marker of a question another run waits on."""
        return suspended_interaction_marker(others, None, owner, interaction_ids=[others], caller_interaction_ids=[])

    running = step(tool_call("names_it", "c2"), tool_call("slow", "c3"))
    first, resumed, held = await answered(platform, "names_it", running)
    await worker_lost_while_a_tool_runs(platform, resumed, held)

    outcome = await _ends_cut_off(platform, first)

    assert await platform.waiting_outcomes() == [("failed", outcome)]
    assert await platform.standing() == [others]


async def test_a_drive_stopped_with_its_worker_ends_aborted_and_its_answer_delivered_again_tells_it(
    platform: AskingPlatform,
) -> None:
    question, resumed, held = await answered(platform, "ask", step(tool_call("slow", "c2")))

    await stopped_while_a_tool_runs(resumed, held)

    aborted = {"status": "aborted", "reason": "CancelledError"}
    [end] = await platform.ends("t")
    assert (end.resolution, end.value) == ("aborted", RunFailed(outcome=aborted))
    assert await platform.live_steps("t") == []
    model = platform.stores.script(answer("went on"))
    await platform.redeliver_resume(question)
    assert model.sent == []
    assert await platform.ends("t") == [end]
    assert await platform.waiting_outcomes() == [("failed", aborted)]
