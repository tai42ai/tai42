"""How long a model call declares its own thread kept: carried to every write, mark and pause of the thread, kept by a
pause, and refused where the installation does not admit it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import RunFailed, SuspendedInteraction
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure
from tai42_kit.interactions.park_index import ParkIndex
from tai42_kit.interactions.park_wait import give_up
from tai42_kit.llm.checkpoint.retention import ThreadRetention
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.names import thread_key
from tai42_skeleton.operations.model_call.pause import takedown
from tai42_skeleton.operations.model_call.pause.driver import MODEL_CALL_DRIVER
from tai42_skeleton.operations.model_call.pause.errors import PauseExpiryExceedsRetentionError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.operations.model_call.pause.takedown import abort_step
from tai42_skeleton.operations.model_call.thread_store import CallThread

from ..._fakes.scripted_chat import answer, call
from ._rig import DURABLE, Rig, asking_tool, rig_bound

_OWN = {"waiting_minutes": 120, "finished_minutes": 5}
_KEPT = ThreadRetention(waiting_minutes=120, finished_minutes=5)
_FAILURE = ParkGiveUpFailure(
    outcome={"gave": "up"},
    message="never driven",
    error_type="GaveUp",
    kind=ErrorKind.UNAVAILABLE,
    transport=False,
    answer_abandoned=True,
)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


def _lower_the_installations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_RETENTION_WAITING_MINUTES", "60")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_RETENTION_FINISHED_MINUTES", "60")
    reset_all_settings()


async def _paused(rig: Rig, **fields: Any) -> dict[str, Any]:
    """A call with no thread of its caller paused on ``q1``, what it opened and marked forgotten; the pause's entry."""
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))
    paused = await rig.call(input={"text": "go"}, tools=["ask"], **fields)
    assert isinstance(paused, SuspendedInteraction)
    assert rig.finished == []
    entry = await pause_index().read_entry("q1")
    assert entry is not None
    rig.opened_for.clear()
    return entry


def _tool_lines(rig: Rig, entry: dict[str, Any]) -> list[Any]:
    latest = rig.savers[DURABLE].get_tuple({"configurable": {"thread_id": entry["stored_name"]}})
    assert latest is not None
    return [m.content for m in latest.checkpoint["channel_values"]["messages"] if isinstance(m, ToolMessage)]


@pytest.fixture(autouse=True)
def durable_deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A deployment on the durable provider, so a pausing call that names no thread mints one."""
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", DURABLE)
    reset_all_settings()
    yield
    monkeypatch.undo()
    reset_all_settings()


async def test_a_named_thread_is_written_and_marked_active_by_the_calls_own(rig: Rig) -> None:
    rig.script(answer("done"))
    await rig.call(input={"text": "hi"}, thread="t", thread_retention=_OWN)
    assert rig.opened_for[0] == _KEPT
    assert rig.active_for == [_KEPT]
    assert rig.finished == []


@pytest.mark.parametrize("own", [{}, {"thread_retention": {}}])
async def test_a_call_that_declares_nothing_hands_no_retention(rig: Rig, own: dict[str, Any]) -> None:
    rig.script(answer("done"))
    await rig.call(input={"text": "hi"}, thread="t", **own)
    assert set(rig.opened_for) == {None}
    assert rig.active_for == [None]


async def test_a_minted_thread_records_its_waiting_and_is_finished_by_the_calls_own(rig: Rig) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.script(answer("no need to ask"))
    await rig.call(input={"text": "hi"}, tools=["ask"], thread_retention=_OWN)
    assert rig.active == rig.finished
    assert (rig.active_for, rig.finished_for) == ([_KEPT], [_KEPT])


async def test_a_minted_thread_of_a_call_that_declares_nothing_records_none(rig: Rig) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.script(answer("no need to ask"))
    await rig.call(input={"text": "hi"}, tools=["ask"])
    assert rig.active == []
    assert rig.finished_for == [None]


async def test_a_question_that_outlives_the_calls_own_waiting_is_refused(rig: Rig) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))
    with pytest.raises(PauseExpiryExceedsRetentionError):
        await rig.call(input={"text": "go"}, tools=["ask"], thread_retention={"waiting_minutes": 30})


def test_a_threads_bound_is_its_own_waiting(rig: Rig) -> None:
    bound = CallThread(provider=DURABLE, stored_name="s", given="t", retention=_KEPT).retention_bound()
    assert bound is not None
    assert bound < datetime.now(UTC) + timedelta(minutes=120)


@pytest.mark.parametrize("named", [{}, {"thread": "t"}])
async def test_a_declaration_over_the_installations_is_refused_before_anything_is_written(
    rig: Rig, named: dict[str, Any]
) -> None:
    model = rig.script(answer("never"))
    with pytest.raises(BadRequestError, match=r"waiting_minutes \(99999 min\) exceeds the platform's 10080 min"):
        await rig.call(input={"text": "hi"}, thread_retention={"waiting_minutes": 99999}, **named)
    assert (model.sent, rig.opened_for, rig.active) == ([], [], [])


async def _resumed(_entry: dict[str, Any]) -> Any:
    return await resume_model_call("q1", "blue")


async def _killed(entry: dict[str, Any]) -> Any:
    index = pause_index()
    async with index.claim(entry["thread_key"], entry["superstep_id"]) as lease:
        barrier = await index.read_barrier(entry["thread_key"], entry["superstep_id"])
        assert barrier is not None
        return await MODEL_CALL_DRIVER.end_step(lease, barrier, "cancelled")


async def _aborted(entry: dict[str, Any]) -> Any:
    async with pause_index().claim(entry["thread_key"], entry["superstep_id"]) as lease:
        await abort_step(lease, "cancelled")


async def _given_up(_entry: dict[str, Any]) -> Any:
    return await give_up("q1", _FAILURE)


End = Callable[[dict[str, Any]], Awaitable[Any]]

_ENDS = [
    pytest.param(_killed, "withdrawn: cancelled", 1, id="a kill"),
    pytest.param(_aborted, "withdrawn: cancelled", 0, id="an abort, the run ended by its caller"),
    pytest.param(_given_up, "withdrawn: never driven", 1, id="a give-up"),
]


async def test_a_resume_goes_on_and_finishes_by_the_calls_own(rig: Rig) -> None:
    await _paused(rig, thread_retention=_OWN)
    rig.script(answer("blue it is"))
    assert await _resumed({}) == "blue it is"
    assert rig.opened_for[0] == _KEPT
    assert rig.finished_for == [_KEPT]


async def test_a_resumed_run_that_fails_is_ended_by_the_calls_own(rig: Rig) -> None:
    await _paused(rig, thread_retention=_OWN)
    rig.script(RuntimeError("the provider is down"))
    assert isinstance(await _resumed({}), RunFailed)
    assert set(rig.opened_for) == {_KEPT}
    assert rig.finished_for == [_KEPT]


@pytest.mark.parametrize(("end", "written", "marks"), _ENDS)
async def test_an_end_with_no_drive_is_written_by_the_calls_own(rig: Rig, end: End, written: str, marks: int) -> None:
    entry = await _paused(rig, thread_retention=_OWN)
    await end(entry)
    assert _tool_lines(rig, entry) == [written]
    assert (rig.opened_for, rig.finished_for) == ([_KEPT], [_KEPT] * marks)


@pytest.mark.parametrize("named", [True, False], ids=["a named thread", "a minted thread"])
async def test_a_step_its_drive_indexed_and_left_is_ended_by_the_calls_own(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    persist = ParkIndex.persist
    entries: list[dict[str, Any]] = []

    async def _ended_once_written(self: ParkIndex, **fields: Any) -> None:
        await persist(self, **fields)
        entries.extend(fields["entries"].values())
        raise ConnectionError

    async def _withdraw(_interaction_id: str) -> str:
        return "pruned"

    monkeypatch.setattr(ParkIndex, "persist", _ended_once_written)
    monkeypatch.setattr(takedown, "withdraw_left_question", _withdraw)
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))
    thread = {"thread": "t"} if named else {}
    with pytest.raises(ConnectionError):
        await rig.call(input={"text": "go"}, tools=["ask"], thread_retention=_OWN, **thread)

    [entry] = entries
    assert _tool_lines(rig, entry) == [f"withdrawn: {takedown.LEFT_STEP_CAUSE}"]
    assert await pause_index().live_steps(thread_key(entry["provider"], entry["stored_name"])) == []
    assert rig.opened_for[-1] == _KEPT
    assert rig.finished_for == ([] if named else [_KEPT])


async def test_a_resume_the_lowered_installation_does_not_admit_ends_the_run_failed_and_recorded(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await _paused(rig, thread_retention=_OWN)
    _lower_the_installations(monkeypatch)
    model = rig.script(answer("never asked"))

    end = await _resumed(entry)

    assert isinstance(end, RunFailed)
    assert end.outcome["error_type"] == "ThreadRetentionError"
    assert "waiting_minutes (120 min) exceeds the platform's 60 min" in end.outcome["error"]
    assert model.sent == []
    assert _tool_lines(rig, entry) == ["blue"]
    assert (rig.opened_for, rig.finished_for) == ([None], [None])
    assert await pause_index().live_steps(entry["thread_key"]) == []
    assert await _resumed(entry) == end
    assert "is written under the installation's retention" in caplog.text


@pytest.mark.parametrize(("end", "written", "marks"), _ENDS)
async def test_an_end_the_lowered_installation_does_not_admit_the_retention_of_completes_as_the_installations(
    rig: Rig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    end: End,
    written: str,
    marks: int,
) -> None:
    entry = await _paused(rig, thread_retention=_OWN)
    _lower_the_installations(monkeypatch)

    await end(entry)

    assert _tool_lines(rig, entry) == [written]
    assert (rig.opened_for, rig.finished_for) == ([None], [None] * marks)
    assert "waiting_minutes (120 min) exceeds the platform's 60 min" in caplog.text
