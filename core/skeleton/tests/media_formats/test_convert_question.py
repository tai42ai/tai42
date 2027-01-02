"""A converting tool that stops to ask: the file's failure, the questions it left withdrawn."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import AnswerFormat, InteractionRequest, SuspendedInteraction
from tai42_contract.states import StateContext
from tai42_contract.tools import get_run_delivery_id
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_skeleton.interactions import parked_runs
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.media_formats import convert
from tai42_skeleton.states.context import state_context

from .._interactions_store import configure_interactions_store
from ..interactions._continuation_support import make_wired
from ._converting import Rig, convert_in, failed_words, run_error, warnings_of


class _Questions:
    """The question store, a tool that leaves its questions there and pauses, and the ids of the runs it ran in."""

    def __init__(self, rig: Rig, store: InteractionStore, redis: Any) -> None:
        self.rig, self.store, self.redis = rig, store, redis
        self.run_ids: list[str] = []

    async def ask(self, interaction_id: str) -> None:
        """Store a question of the run in force."""
        run_id = get_run_delivery_id()
        assert run_id is not None
        self.run_ids.append(run_id)
        now = datetime.now(UTC)
        deadline = now + timedelta(hours=1)
        request = InteractionRequest(
            interaction_id=interaction_id,
            group_id="g",
            question="which page?",
            answer_format=AnswerFormat.TEXT,
            reply_to=self.store.reply_key(interaction_id),
            created_at=now,
            timeout_at=deadline,
            mode="async",
            continuation_tool="resume_tool",
            continuation_identity="alice",
            expiry_at=deadline,
            run_delivery_id=run_id,
        )
        await self.store.add(
            self.redis,
            request,
            idle_ttl=86400,
            continuation_fingerprint="",
            thread_id=None,
            to="user",
            delivery=None,
            run_delivery_id=run_id,
        )

    def serve_asking(self, *interaction_ids: str) -> None:
        """Serve the pair's default: it leaves the questions and pauses on them."""

        @self.rig.app.tools.tool(force=True, meta={"tai42/pauses": True})
        async def reader(source: str) -> SuspendedInteraction:
            """Ask and pause."""
            for interaction_id in interaction_ids:
                await self.ask(interaction_id)
            return SuspendedInteraction(
                interaction_id=interaction_ids[0],
                expiry_at=datetime.now(UTC) + timedelta(hours=1),
                resume_owner="resume_tool",
                interaction_ids=list(interaction_ids),
            )

        self.rig.declare("reader")

    async def held(self, interaction_id: str) -> bool:
        """Whether the store still holds the question."""
        return await self.store.get_state(self.redis, interaction_id) is not None


@pytest.fixture
def questions(rig: Rig, monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> _Questions:
    configure_interactions_store(monkeypatch)
    interactions_settings.cache_clear()
    wired = make_wired(monkeypatch, fake_redis, fake_client_ctx)
    monkeypatch.setattr(parked_runs, "client_ctx", client_ctx_yielding(fake_redis))
    return _Questions(rig, wired.store, fake_redis)


_PAUSED = "reader stopped to ask a question"


@pytest.mark.parametrize("nested", [False, True], ids=["own run", "a preset's run"])
@pytest.mark.parametrize("asked", [("q1",), ("q1", "q2")], ids=["one", "two"])
async def test_a_tool_that_stops_to_ask_fails_and_its_questions_are_withdrawn(
    questions: _Questions, caplog: pytest.LogCaptureFixture, asked: tuple[str, ...], nested: bool
) -> None:
    rig, store, redis = questions.rig, questions.store, questions.redis
    questions.serve_asking(*asked)
    media_id = await rig.upload()
    await convert_in(rig, media_id, nested=nested)
    assert await rig.error(media_id) == _PAUSED
    assert warnings_of(caplog) == [failed_words(media_id, _PAUSED)]
    assert run_error(rig, nested=nested) == _PAUSED
    assert [await questions.held(interaction_id) for interaction_id in asked] == [False] * len(asked)
    [run_id] = set(questions.run_ids)
    assert await store.run_members(redis, run_id) == []
    assert not await store.run_killed(redis, run_id)
    assert not await redis.exists(*(store.kill_due_key(interaction_id) for interaction_id in asked))


async def test_a_question_its_run_asked_beside_the_conversion_stays(questions: _Questions) -> None:
    rig = questions.rig
    questions.serve_asking("q1")
    media_id = await rig.upload()

    @rig.app.tools.tool(force=True)
    async def place() -> str:
        """Ask, then convert the file."""
        await questions.ask("sibling")
        await rig.convert(media_id)
        return "went on"

    with state_context(StateContext(door="api:tools", candidates=None, thread=None)):
        assert await rig.app.tools.run_tool("place", {}) == "went on"
    assert (await questions.held("sibling"), await questions.held("q1")) == (True, False)
    [run_id] = set(questions.run_ids)
    assert await questions.store.run_members(questions.redis, run_id) == ["sibling"]


async def test_a_withdrawal_that_raises_is_the_file_s_failure(
    questions: _Questions, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreachable(_interaction_id: str) -> None:
        raise ConnectionError("the question store is unreachable")

    monkeypatch.setattr(convert, "withdraw_left_question", unreachable)
    questions.serve_asking("q1")
    media_id = await questions.rig.upload()
    await questions.rig.convert(media_id)
    assert await questions.rig.error(media_id) == "the question store is unreachable"
