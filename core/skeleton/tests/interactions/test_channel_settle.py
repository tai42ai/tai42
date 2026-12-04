"""A delivered question's end settles its channel delivery at every door that ends it but the channel's own reply.

Each door settles once, after its end is committed and only where its own claim won: the inbox answer and the
session's own withdrawal and a person's cancel of a session's ask, the expiry reaper's resume claim and the sync
wait's timeout prune and cancel prune. A question no channel delivered settles nothing. The callback door and the
whole-run kill are proven beside their own suites.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.channels import ChannelDeliveryError, ChannelSettlement
from tai42_contract.interactions import AnswerFormat, InteractionRequest, InteractionResponse

from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions import withdrawal as withdrawal_module
from tai42_skeleton.interactions.ask import wait as wait_module
from tai42_skeleton.interactions.ask.errors import InteractionTimeoutError
from tai42_skeleton.interactions.ask.timing import DeadlineWindow
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.interactions.withdrawal import cancel_session_ask, withdraw_session_ask
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.operations.errors import ConflictError

from .._fakes.caller_identity import bound_caller_identity
from .._helpers import record_settles
from ._continuation_support import async_req, await_continuation_tasks, configure_interactions_store, make_captured
from ._continuation_support import make_wired as _make_wired


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    w = _make_wired(monkeypatch, fake_redis, fake_client_ctx)
    monkeypatch.setattr(withdrawal_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(withdrawal_module, "interactions_settings", lambda: w.settings)
    return w


@pytest.fixture
def captured(monkeypatch):
    return make_captured(monkeypatch)


@pytest.fixture
def settles(monkeypatch):
    return record_settles(monkeypatch)


def _delivered(request: InteractionRequest) -> InteractionRequest:
    """``request`` as a channel delivered it to an address."""
    return request.model_copy(update={"channel": "neutral", "recipient": "r1"})


def _settled(interaction_id: str, end: str) -> tuple[str, ChannelSettlement]:
    return ("neutral", ChannelSettlement(interaction_id=interaction_id, recipient="r1", end=end))  # type: ignore[arg-type]


async def _answered_at_the_inbox(interaction_id: str, answer: str) -> None:
    with bound_caller_identity("answerer-x", is_admin=True):
        await ops.answer_interaction(interaction_id, answer)


async def test_an_answer_at_the_inbox_settles_the_delivery_answered(wired, captured, settles):
    await wired.store.add(wired.fake, _delivered(async_req(wired.store, iid="a1")), idle_ttl=86400)

    await _answered_at_the_inbox("a1", "yes")

    assert settles == [_settled("a1", "answered")]


async def test_an_answer_that_lost_its_claim_settles_nothing(wired, captured, settles):
    await wired.store.add(wired.fake, _delivered(async_req(wired.store, iid="a2")), idle_ttl=86400)
    await _answered_at_the_inbox("a2", "first")

    with pytest.raises(ConflictError):
        await _answered_at_the_inbox("a2", "second")

    assert settles == [_settled("a2", "answered")]


async def test_a_question_no_channel_delivered_settles_nothing(wired, captured, settles):
    await wired.store.add(wired.fake, async_req(wired.store, iid="a3"), idle_ttl=86400)

    await _answered_at_the_inbox("a3", "yes")

    assert settles == []


async def test_a_person_s_cancel_of_a_session_s_ask_settles_the_delivery_withdrawn_where_it_won(
    wired, captured, settles
):
    await wired.store.add(wired.fake, _delivered(async_req(wired.store, iid="c1")), idle_ttl=86400)
    state = await wired.store.get_state(wired.fake, "c1")
    assert state is not None

    assert await cancel_session_ask(wired.fake, wired.store, state) is True
    assert await cancel_session_ask(wired.fake, wired.store, state) is False

    assert settles == [_settled("c1", "withdrawn")]


async def test_a_session_s_own_withdrawal_settles_the_delivery_withdrawn_where_it_won(wired, settles):
    await wired.store.add(wired.fake, _delivered(async_req(wired.store, iid="w1")), idle_ttl=86400)

    assert await withdraw_session_ask("w1", "stopped") is True
    assert await withdraw_session_ask("w1", "stopped") is False

    assert settles == [_settled("w1", "withdrawn")]


async def test_the_reaper_s_resume_expiry_settles_the_delivery_expired_where_it_claimed(wired, captured, settles):
    past = datetime.now(UTC) - timedelta(seconds=1)
    await wired.store.add(wired.fake, _delivered(async_req(wired.store, iid="e1", expiry_at=past)), idle_ttl=86400)

    assert await reaper_module.reap_expired_parks_once() == 1
    await await_continuation_tasks()
    assert await reaper_module.reap_expired_parks_once() == 0

    assert settles == [_settled("e1", "expired")]


async def test_an_expiry_that_lost_to_an_answer_settles_only_the_answer(wired, captured, settles):
    past = datetime.now(UTC) - timedelta(seconds=1)
    await wired.store.add(wired.fake, _delivered(async_req(wired.store, iid="e2", expiry_at=past)), idle_ttl=86400)
    await _answered_at_the_inbox("e2", "human")

    assert await reaper_module.reap_expired_parks_once() == 0

    assert settles == [_settled("e2", "answered")]


def _sync_request(store, iid: str) -> InteractionRequest:
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id=iid,
        group_id="sg",
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
    )


def _spent_window() -> DeadlineWindow:
    now = datetime.now(UTC)
    return DeadlineWindow(budget=5, created_at=now, timeout_at=now, deadline=asyncio.get_running_loop().time() - 1)


async def _waited_out(store, iid: str) -> None:
    with pytest.raises(InteractionTimeoutError):
        await wait_module.await_answer(
            store,
            _spent_window(),
            interaction_id=iid,
            group="sg",
            reply_key=store.reply_key(iid),
            question="proceed?",
            sensitive=False,
            channel="neutral",
            recipient="r1",
        )


async def test_a_sync_wait_that_times_out_and_prunes_settles_the_delivery_expired(wired, settles):
    await wired.store.add(wired.fake, _delivered(_sync_request(wired.store, "s1")), idle_ttl=100)

    await _waited_out(wired.store, "s1")

    assert settles == [_settled("s1", "expired")]


async def test_a_sync_wait_that_times_out_on_an_answered_question_settles_nothing(wired, settles):
    await wired.store.add(wired.fake, _delivered(_sync_request(wired.store, "s2")), idle_ttl=100)
    response = InteractionResponse(
        interaction_id="s2", answer="late", answered_by="tester", answered_at=datetime.now(UTC)
    )
    assert await wired.store.record_answer(wired.fake, response, "sg", reply_ttl=60) is True

    await _waited_out(wired.store, "s2")

    assert settles == []


def _open_window() -> DeadlineWindow:
    now = datetime.now(UTC)
    deadline = asyncio.get_running_loop().time() + 60
    return DeadlineWindow(budget=60, created_at=now, timeout_at=now + timedelta(seconds=60), deadline=deadline)


async def _cancelled_while_waiting(monkeypatch, store, iid: str, *, before_cancel=None) -> asyncio.Task:
    """Start a sync wait on ``iid`` that blocks on its reply, run ``before_cancel``, cancel it; the finished task."""
    waiting = asyncio.Event()

    async def _blocks(self, *args, **kwargs):
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(InteractionStore, "wait_for_reply", _blocks)
    task = asyncio.create_task(
        wait_module.await_answer(
            store,
            _open_window(),
            interaction_id=iid,
            group="sg",
            reply_key=store.reply_key(iid),
            question="proceed?",
            sensitive=False,
            channel="neutral",
            recipient="r1",
        )
    )
    await waiting.wait()
    if before_cancel is not None:
        await before_cancel()
    task.cancel()
    await asyncio.wait([task])
    return task


async def test_a_sync_wait_cancelled_while_pending_settles_the_delivery_withdrawn(monkeypatch, wired, settles):
    await wired.store.add(wired.fake, _delivered(_sync_request(wired.store, "s3")), idle_ttl=100)

    task = await _cancelled_while_waiting(monkeypatch, wired.store, "s3")

    assert task.cancelled()
    assert settles == [_settled("s3", "withdrawn")]


async def test_a_sync_wait_cancelled_after_an_answer_settles_nothing(monkeypatch, wired, settles):
    await wired.store.add(wired.fake, _delivered(_sync_request(wired.store, "s4")), idle_ttl=100)
    response = InteractionResponse(
        interaction_id="s4", answer="yes", answered_by="tester", answered_at=datetime.now(UTC)
    )

    async def _answered() -> None:
        assert await wired.store.record_answer(wired.fake, response, "sg", reply_ttl=60) is True

    task = await _cancelled_while_waiting(monkeypatch, wired.store, "s4", before_cancel=_answered)

    assert task.cancelled()
    assert settles == []


async def test_a_settle_fault_in_a_cancelled_sync_wait_surfaces_chained_on_the_cancellation(monkeypatch, wired):
    settles = record_settles(monkeypatch, faults=1)
    await wired.store.add(wired.fake, _delivered(_sync_request(wired.store, "s5")), idle_ttl=100)

    task = await _cancelled_while_waiting(monkeypatch, wired.store, "s5")

    error = task.exception()
    assert isinstance(error, ChannelDeliveryError)
    assert isinstance(error.__context__, asyncio.CancelledError)
    assert settles == [_settled("s5", "withdrawn")]
