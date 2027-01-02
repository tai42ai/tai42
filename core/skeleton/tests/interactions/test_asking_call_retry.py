"""A tool call that waited for a person's answer is made once at every retry level, however the question ended, and
whoever asked it: the tool, a task it started, a tool it called, an elicitation, a job or a session's
turn the call waited for."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from fastmcp import Client, Context
from fastmcp.client.elicitation import ElicitResult
from mcp.shared.exceptions import McpError
from tai42_contract.backend import TaskRunCutError, TaskWaitTimeoutError
from tai42_contract.interactions import InteractionResponse
from tai42_contract.retry import RetryLevel
from tai42_contract.tools import person_wait_scope
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from tai42_skeleton.app.instance import app
from tai42_skeleton.authz.identity import INTERNAL_PRINCIPAL
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions.ask import waited_under
from tai42_skeleton.interactions.ask.errors import InteractionCancelledError, InteractionTimeoutError
from tai42_skeleton.interactions.cancel_response import CANCEL_ANSWERED_BY
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.sessions.turn_wait import wait_for_input_turn
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.tools.context_bridge import PlatformBridgeContext
from tai42_skeleton.tools.retry import dispatch_with_retry

from .._fakes.scripted_session_log import logged, script_session_log
from .._fakes.worker_task_door import TASK_TIMEOUT_SECONDS, serve_task_branches
from .._interactions_store import await_add_event, configure_interactions_store, wire_ask_client

_WIDER = pytest.mark.parametrize("level", [RetryLevel.NOT_KNOWN, RetryLevel.RETURNED_FAILURE], ids=str)
_EVERY_LEVEL = pytest.mark.parametrize("level", list(RetryLevel), ids=str)


class _Person:
    """The person every question of the store is put to: what they were asked, and what each is answered and by whom."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.answer: Any = "yes"
        self.answered_by = "alice"


@pytest.fixture
async def person(monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx) -> AsyncIterator[_Person]:
    """A person who answers each question as it is put, on the store ``ask`` writes to."""
    configure_interactions_store(monkeypatch)
    wire_ask_client(monkeypatch, fake_client_ctx)
    monkeypatch.setattr(waited_under, "client_ctx", fake_client_ctx)
    store = InteractionStore(helper_module.interactions_settings().key_prefix)
    person = _Person()

    async def answers() -> None:
        while True:
            for _entry_id, fields in await fake_redis.xrange(store.events_key):
                asked = fields["interaction_id"]
                if fields["type"] == "interaction.add" and asked not in person.asked:
                    person.asked.append(asked)
                    answer = InteractionResponse(
                        interaction_id=asked,
                        answer=person.answer,
                        answered_by=person.answered_by,
                        answered_at=datetime.now(UTC),
                    )
                    await store.record_answer(fake_redis, answer, fields["group_id"], reply_ttl=60)
            await asyncio.sleep(0.001)

    answering = asyncio.create_task(answers())
    yield person
    answering.cancel()


class _Tool:
    """A tool that asks as ``asks`` does, acts, then fails with ``error``."""

    def __init__(self, asks: Callable[[], Awaitable[Any]], error: Exception) -> None:
        self._asks = asks
        self._error = error
        self.acted = 0

    async def __call__(self) -> None:
        await self._asks()
        self.acted += 1
        raise self._error


async def _asks() -> None:
    await ask("go on?", timeout=WAIT_TIMEOUT_S)


async def _asks_in_a_task_it_started() -> None:
    await asyncio.gather(_asks())


async def _elicits_in_a_task_it_started() -> None:
    await asyncio.gather(PlatformBridgeContext(fastmcp=app.fastmcp).elicit("go on?", str))


async def _calls_a_tool_that_asks() -> None:
    await dispatch_with_retry("asking", RetryLevel.NEVER_REACHED, _asks)


@pytest.mark.parametrize(
    "asks",
    [_asks, _asks_in_a_task_it_started, _calls_a_tool_that_asks],
    ids=["the-tool", "a-task", "a-nested-tool"],
)
@pytest.mark.parametrize("error", [TimeoutError("no answer"), RuntimeError("it broke")], ids=["unanswered", "failed"])
@_EVERY_LEVEL
async def test_a_call_answered_by_a_person_that_then_fails_is_made_once(
    person: _Person, asks: Callable[[], Awaitable[Any]], error: Exception, level: RetryLevel
) -> None:
    tool = _Tool(asks, error)
    with pytest.raises(type(error)):
        await dispatch_with_retry("asking", level, tool)
    assert (len(person.asked), tool.acted) == (1, 1)


@_WIDER
async def test_a_call_whose_question_the_person_cancels_is_made_once(person: _Person, level: RetryLevel) -> None:
    person.answered_by = CANCEL_ANSWERED_BY
    outcomes: list[dict[str, Any]] = []
    with pytest.raises(InteractionCancelledError):
        await dispatch_with_retry("asking", level, _asks, on_attempt=outcomes.append)
    assert (len(person.asked), [outcome["retried"] for outcome in outcomes]) == (1, [False])


@_WIDER
async def test_a_call_whose_question_nobody_answers_in_time_is_made_once_and_ran(
    monkeypatch: pytest.MonkeyPatch, fake_client_ctx, level: RetryLevel
) -> None:
    configure_interactions_store(monkeypatch)
    wire_ask_client(monkeypatch, fake_client_ctx)
    outcomes: list[dict[str, Any]] = []

    async def asking() -> None:
        await ask("go on?", timeout=0.05)

    with pytest.raises(InteractionTimeoutError):
        await dispatch_with_retry("asking", level, asking, on_attempt=outcomes.append)
    assert outcomes == [{"attempt": 1, "outcome": "error", "error_kind": "timed_out", "state": "ran", "retried": False}]


async def test_a_call_cancelled_as_its_wait_is_noted_leaves_no_question_open(
    monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx
) -> None:
    configure_interactions_store(monkeypatch)
    wire_ask_client(monkeypatch, fake_client_ctx)
    noting = asyncio.Event()

    async def note() -> None:
        noting.set()
        await asyncio.Event().wait()

    with person_wait_scope(on_waited=note):
        asking = asyncio.create_task(_asks())
        await park_until(noting)
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
    store = InteractionStore(helper_module.interactions_settings().key_prefix)
    interaction_id, _group = await await_add_event(fake_redis, store)
    assert await store.get_state(fake_redis, interaction_id) is None


async def test_a_call_whose_question_was_refused_before_anyone_saw_it_waited_for_nobody() -> None:
    outcomes: list[dict[str, Any]] = []

    async def asking() -> None:
        await ask("go on?", audience=" ")

    with pytest.raises(ValueError, match="audience must be a non-empty identity"):
        await dispatch_with_retry("asking", RetryLevel.RETURNED_FAILURE, asking, on_attempt=outcomes.append)
    assert [outcome["retried"] for outcome in outcomes] == [True, False]


@_WIDER
async def test_a_call_whose_elicitation_was_answered_through_the_platform_is_made_once(
    person: _Person, level: RetryLevel
) -> None:
    person.answer = {"value": "yes"}
    with pytest.raises(TimeoutError):
        await dispatch_with_retry("asking", level, _Tool(_elicits_in_a_task_it_started, TimeoutError("no answer")))
    assert len(person.asked) == 1


async def _elicited_by_a_client(level: RetryLevel, **client: Any) -> int:
    """How often a tool called at ``level`` within a client's own call runs, eliciting and then failing."""
    ran: list[str] = []
    async with app.app_context(Manifest.model_validate({})):

        @app.tools.tool(force=True)
        async def elicits(ctx: Context) -> None:
            """Elicit, then fail."""
            ran.append("elicits")
            await ctx.elicit("go on?", str)
            raise TimeoutError("no answer")

        @app.tools.tool(force=True)
        async def calls_elicits() -> str:
            """Call the eliciting tool."""
            try:
                await app.tools.run_tool("elicits", {}, retry=level)
            except (TimeoutError, McpError) as exc:
                return type(exc).__name__
            raise AssertionError("the eliciting tool did not fail")

        async with Client(app.fastmcp, **client) as calling:
            await calling.call_tool("calls_elicits", {})
    return len(ran)


@pytest.mark.usefixtures("door_context", "as_the_platform")
@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
@_WIDER
async def test_a_call_whose_elicitation_a_client_s_person_was_asked_is_made_once(
    level: RetryLevel, action: Any
) -> None:
    asked: list[str] = []

    async def handler(message: str, response_type: Any, _params: Any, _context: Any) -> Any:
        asked.append(message)
        return response_type(value="yes") if action == "accept" else ElicitResult(action=action)

    assert await _elicited_by_a_client(level, elicitation_handler=handler) == 1
    assert asked == ["go on?"]


@pytest.mark.usefixtures("door_context", "as_the_platform")
async def test_a_call_whose_client_takes_no_elicitation_waited_for_nobody() -> None:
    assert await _elicited_by_a_client(RetryLevel.RETURNED_FAILURE) == 2


@pytest.mark.usefixtures("person")
async def test_a_wait_is_noted_by_its_key_for_the_life_it_is_given(fake_redis) -> None:
    await app.interactions.note_waited_under("job:j1", for_seconds=180)
    assert [await app.interactions.waited_under(key) for key in ("job:j1", "job:j2")] == [True, False]
    noted = InteractionStore(helper_module.interactions_settings().key_prefix).waited_under_key("job:j1")
    assert await fake_redis.ttl(noted) == 180


async def test_no_wait_is_noted_by_a_key_where_no_store_holds_questions(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("INTERACTIONS_REDIS_URL", "TAI_DEFAULT_REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    assert not await app.interactions.waited_under("job:j1")


async def _jobs_queued(
    monkeypatch: pytest.MonkeyPatch,
    level: RetryLevel,
    wait_error: Exception | None,
    waits: Callable[[], Awaitable[Any]] | None,
) -> int:
    """How many jobs a call at ``level`` queues whose tool ``waits``, then fails; its wait ends with ``wait_error``."""
    async with app.app_context(Manifest.model_validate({})):

        @app.tools.tool(force=True)
        async def acts() -> None:
            """Act, then fail."""
            if waits is not None:
                await waits()
            raise TimeoutError("no answer")

        door = serve_task_branches(monkeypatch, INTERNAL_PRINCIPAL)
        await app.preset_manager.register("queued", "acts", {}, [["sync_task"]], "The queued tool.")
        if wait_error is not None:
            own_wait = door.wait

            async def wait(handle: int, timeout: float) -> Any:
                with pytest.raises(TimeoutError):
                    await own_wait(handle, timeout)
                raise wait_error

            monkeypatch.setattr(door, "wait", wait)
        with pytest.raises((TimeoutError, TaskRunCutError, ConnectionError)):
            await app.tools.run_tool("queued_sync_task", {}, retry=level)
        return len(door.jobs)


@pytest.mark.usefixtures("door_context", "as_the_platform", "preset_use_admitted")
@pytest.mark.parametrize(
    "wait_error",
    [None, TaskRunCutError("the worker died"), TaskWaitTimeoutError("still running")],
    ids=["failed", "cut", "unfinished"],
)
@pytest.mark.parametrize(("asking", "queued"), [(True, 1), (False, 2)], ids=["asked", "asked-nobody"])
@_WIDER
async def test_a_call_whose_job_asked_a_person_queues_no_second_job(
    person: _Person,
    monkeypatch: pytest.MonkeyPatch,
    level: RetryLevel,
    wait_error: Exception | None,
    asking: bool,
    queued: int,
) -> None:
    assert await _jobs_queued(monkeypatch, level, wait_error, _asks if asking else None) == queued
    assert len(person.asked) == int(asking)


@pytest.mark.usefixtures("person", "door_context", "as_the_platform", "preset_use_admitted")
async def test_a_call_whose_failed_job_s_wait_cannot_be_read_queues_no_second_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unread(_key: str) -> bool:
        raise ConnectionError("the store gave no reply")

    monkeypatch.setattr(waited_under, "waited_under", unread)
    assert await _jobs_queued(monkeypatch, RetryLevel.RETURNED_FAILURE, None, None) == 1


async def _asks_and_acts(monkeypatch: pytest.MonkeyPatch, level: RetryLevel) -> tuple[int, int]:
    """Call at ``level`` a queued tool that asks, then acts: the jobs queued, and how often the tool acted."""
    acted: list[str] = []
    async with app.app_context(Manifest.model_validate({})):

        @app.tools.tool(force=True)
        async def acts() -> None:
            """Ask, then act."""
            await _asks()
            acted.append("acts")

        door = serve_task_branches(monkeypatch, INTERNAL_PRINCIPAL)
        await app.preset_manager.register("queued", "acts", {}, [["sync_task"]], "The queued tool.")
        await app.tools.run_tool("queued_sync_task", {}, retry=level)
        return len(door.jobs), len(acted)


@pytest.mark.usefixtures("door_context", "as_the_platform", "preset_use_admitted")
@_WIDER
async def test_a_job_whose_wait_cannot_be_noted_never_waits_and_its_tool_acts_once(
    person: _Person, monkeypatch: pytest.MonkeyPatch, level: RetryLevel
) -> None:
    noted, unwritten = waited_under.note_waited_under, [ConnectionError("the store gave no reply")]

    async def note_waited_under(*args: Any, **kwargs: Any) -> None:
        if unwritten:
            raise unwritten.pop()
        await noted(*args, **kwargs)

    monkeypatch.setattr(waited_under, "note_waited_under", note_waited_under)
    assert await _asks_and_acts(monkeypatch, level) == (2, 1)
    assert len(person.asked) == 2


@pytest.fixture
def groups_kept_briefly(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store keeps a group with nothing open for five seconds."""
    monkeypatch.setenv("INTERACTIONS_IDLE_TTL_SECONDS", "5")
    helper_module.interactions_settings.cache_clear()


@pytest.mark.usefixtures("door_context", "as_the_platform", "preset_use_admitted")
@pytest.mark.parametrize("wait_error", [None, TaskWaitTimeoutError("still running")], ids=["failed", "unfinished"])
async def test_a_job_s_wait_is_read_for_as_long_as_its_call_waits(
    groups_kept_briefly: None,
    person: _Person,
    monkeypatch: pytest.MonkeyPatch,
    fake_redis,
    wait_error: Exception | None,
) -> None:
    async def asks_early() -> None:
        await _asks()
        # The whole time a call waits for its job, and more than the store keeps a group with nothing open.
        fake_redis.advance(TASK_TIMEOUT_SECONDS)

    assert await _jobs_queued(monkeypatch, RetryLevel.RETURNED_FAILURE, wait_error, asks_early) == 1
    assert len(person.asked) == 1


def _stopped_turn(monkeypatch: pytest.MonkeyPatch, *asked: LoggedEvent) -> None:
    """Script the turn of ``in1``: ``asked`` in it as its reader waits, then stopped."""
    stopped = logged(3, "turn.ended", stopped=True)
    script_session_log(monkeypatch, [logged(1, "turn.started", input_id="in1"), *asked], [stopped])


async def _waits_on_a_turn() -> dict[str, Any]:
    return await dispatch_with_retry("session_wait", RetryLevel.NEVER_REACHED, lambda: wait_for_input_turn("s1", "in1"))


_IN_A_TURN = pytest.mark.parametrize(
    ("asked", "made"),
    [([logged(2, "ask", ask_id="a-link", answer_format="external")], 1), ([], 2)],
    ids=["asked-at-a-link", "asked-nobody"],
)


@pytest.mark.usefixtures("person", "door_context", "as_the_platform", "preset_use_admitted")
@_IN_A_TURN
async def test_a_call_whose_job_waited_on_a_turn_a_person_was_asked_in_queues_no_second_job(
    monkeypatch: pytest.MonkeyPatch, asked: list[LoggedEvent], made: int
) -> None:
    _stopped_turn(monkeypatch, *asked)
    assert await _jobs_queued(monkeypatch, RetryLevel.RETURNED_FAILURE, None, _waits_on_a_turn) == made


@_IN_A_TURN
async def test_a_call_that_waited_on_a_turn_a_person_was_asked_in_is_made_once(
    monkeypatch: pytest.MonkeyPatch, asked: list[LoggedEvent], made: int
) -> None:
    _stopped_turn(monkeypatch, *asked)
    driven: list[bool] = []

    async def drives_a_turn() -> None:
        driven.append((await _waits_on_a_turn())["stopped"])
        raise RuntimeError("the turn was stopped")

    with pytest.raises(RuntimeError, match="the turn was stopped"):
        await dispatch_with_retry("driving", RetryLevel.RETURNED_FAILURE, drives_a_turn)
    assert driven == [True] * made
