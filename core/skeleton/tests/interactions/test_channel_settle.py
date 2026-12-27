"""A delivered question's end before its deadline owes its channel one settle, completed at least once.

The store writes the owed settle in the write that ends the question: an answer, a withdrawal and a prune
before the question's deadline, for a question a channel delivered to a person. Where the delivery is
over, the door that ended it completes it at once, but an answer to a sync question, whose waiting ask
does; the delivery's own exit completes what ended while it ran; the reaper's settle leg completes what
none of them could. An end at or past the deadline owes nothing,
so an expiry calls no channel. The whole-run kill and the delivery's exit are proven beside their own
suites.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.channels import ChannelSettlement
from tai42_contract.interactions import (
    AnswerFormat,
    AskAnswer,
    InteractionRequest,
    InteractionResponse,
    InteractionState,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, wait_reached

from tai42_skeleton.channels import settle as settle_module
from tai42_skeleton.channels.settle import complete_owed_settle
from tai42_skeleton.interactions import continuation_dispatch as continuation_dispatch_module
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions import withdrawal as withdrawal_module
from tai42_skeleton.interactions.ask import wait as wait_module
from tai42_skeleton.interactions.ask.errors import InteractionTimeoutError
from tai42_skeleton.interactions.ask.timing import DeadlineWindow
from tai42_skeleton.interactions.store import InteractionStore, SettleDue
from tai42_skeleton.interactions.withdrawal import cancel_session_ask, withdraw_session_ask
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.routers.interactions.callback import _record_callback_answer

from .._ask_delivery import delivery_window
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.settling_channel import record_settles
from .._interactions_store import configure_interactions_store
from ._continuation_support import async_req, await_continuation_tasks, make_captured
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


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _delivered(request: InteractionRequest) -> InteractionRequest:
    """``request`` as a channel delivered it to an address."""
    return request.model_copy(update={"channel": "neutral", "recipient": "r1", "sender_identity": "line-1"})


def _settled(request: InteractionRequest, end: str) -> tuple[str, ChannelSettlement]:
    """The settle the channel that delivered ``request`` is handed for ``end``."""
    settlement = ChannelSettlement(
        interaction_id=request.interaction_id,
        recipient="r1",
        sender_identity="line-1",
        timeout_at=request.timeout_at,
        end=end,  # type: ignore[arg-type]
    )
    return ("neutral", settlement)


async def _add_delivered(wired, request: InteractionRequest, *, over: bool = True) -> None:
    """Persist ``request`` as a channel delivered it; ``over``: its delivery has reported its exit."""
    await wired.store.add(wired.fake, _delivered(request), idle_ttl=86400)
    if over:
        await wired.store.mark_delivery_over(wired.fake, request.interaction_id, _ms(request.timeout_at))


async def _owed(wired, interaction_id: str) -> SettleDue | None:
    return await wired.store.read_settle_due(wired.fake, interaction_id)


async def _answered_at_the_inbox(interaction_id: str, answer: str) -> None:
    with bound_caller_identity("answerer-x", is_admin=True):
        await ops.answer_interaction(interaction_id, answer)


# --- the store's one gate: an end before the deadline owes the delivering channel one settle ---------


def _response(interaction_id: str) -> InteractionResponse:
    return InteractionResponse(
        interaction_id=interaction_id, answer="x", answered_by="t", answered_at=datetime.now(UTC)
    )


async def _end(wired, how: str, interaction_id: str) -> None:
    if how == "answer":
        assert await wired.store.record_answer(
            wired.fake,
            _response(interaction_id),
            "ag",
            reply_ttl=60,
            continuation_horizon=60,
            continuation_first_attempt_at_ms=_ms(datetime.now(UTC) + timedelta(hours=1)),
        )
    elif how == "withdrawal":
        assert await wired.store.record_withdrawal(wired.fake, _response(interaction_id), "ag", cause="stopped")
    else:
        assert await wired.store.prune_pending(wired.fake, interaction_id, "ag") == "pruned"


_ENDS = [("answer", "answered"), ("withdrawal", "withdrawn"), ("prune", "withdrawn")]


@pytest.mark.parametrize(("how", "end"), _ENDS)
async def test_an_end_before_the_deadline_owes_the_delivering_channel_one_settle(wired, how, end):
    deadline = datetime.now(UTC) + timedelta(seconds=1)
    await _add_delivered(wired, async_req(wired.store, iid="g1", expiry_at=deadline), over=False)

    await _end(wired, how, "g1")

    owed = await _owed(wired, "g1")
    assert owed == SettleDue(
        interaction_id="g1",
        channel="neutral",
        recipient="r1",
        sender_identity="line-1",
        end=end,
        attempts=0,
        timeout_at=deadline,
    )
    assert await wired.fake.zscore(wired.store.settle_due_index_key, "g1") is not None


@pytest.mark.parametrize(("how", "end"), _ENDS)
async def test_an_end_at_the_deadline_owes_nothing(wired, how, end):
    await _add_delivered(wired, async_req(wired.store, iid="g2", expiry_at=datetime.now(UTC)), over=False)

    await _end(wired, how, "g2")

    assert await _owed(wired, "g2") is None
    assert await wired.fake.zcard(wired.store.settle_due_index_key) == 0


@pytest.mark.parametrize(("how", "end"), _ENDS)
async def test_a_question_no_channel_delivered_owes_nothing(wired, how, end):
    await wired.store.add(wired.fake, async_req(wired.store, iid="g3"), idle_ttl=86400)

    await _end(wired, how, "g3")

    assert await _owed(wired, "g3") is None


async def test_a_caller_addressed_ask_owes_nothing(wired):
    await wired.store.add(wired.fake, _delivered(async_req(wired.store, iid="g4")), idle_ttl=86400, to="caller")

    await _end(wired, "prune", "g4")

    assert await _owed(wired, "g4") is None


# --- the completion ------------------------------------------------------------------------------


async def _owe(wired, interaction_id: str, *, over: bool = True) -> InteractionRequest:
    """A delivered question withdrawn before its deadline, its settle owed; the question's request."""
    request = async_req(wired.store, iid=interaction_id)
    await _add_delivered(wired, request, over=over)
    await _end(wired, "withdrawal", interaction_id)
    return request


async def test_the_completion_returns_where_nothing_is_owed(wired, settles):
    await complete_owed_settle(wired.fake, wired.store, "none")

    assert settles == []


async def _past_deadline_record(wired, interaction_id: str, *, over: bool) -> None:
    """A settle owed past its deadline, due now; ``over``: its delivery reported its exit."""
    await wired.fake.hset(
        wired.store.settle_due_key(interaction_id),
        mapping={
            "channel": "neutral",
            "recipient": "r1",
            "end": "withdrawn",
            "attempts": "0",
            "timeout_at": "1970-01-01T00:00:00.001000+00:00",
        },
    )
    await wired.fake.zadd(wired.store.settle_due_index_key, {interaction_id: 0})
    if over:
        await wired.store.mark_delivery_over(wired.fake, interaction_id, _ms(datetime.now(UTC) + timedelta(hours=1)))


def _levels(caplog, interaction_id: str) -> list[int]:
    return [r.levelno for r in caplog.records if interaction_id in r.getMessage()]


@pytest.mark.parametrize(("over", "level"), [(True, logging.INFO), (False, logging.WARNING)])
async def test_the_completion_clears_a_settle_past_its_deadline_and_calls_nothing(wired, settles, caplog, over, level):
    await _past_deadline_record(wired, "late", over=over)

    with caplog.at_level(logging.INFO, logger=settle_module.__name__):
        assert await complete_owed_settle(wired.fake, wired.store, "late") is False

    assert settles == []
    assert await _owed(wired, "late") is None
    assert await wired.fake.zscore(wired.store.settle_due_index_key, "late") is None
    # A delivery that never reported its exit is the lapse the contract states, logged louder.
    assert _levels(caplog, "late") == [level]


async def test_the_completion_leaves_the_settle_to_a_delivery_still_running(wired, settles):
    await _owe(wired, "run", over=False)

    await complete_owed_settle(wired.fake, wired.store, "run")

    assert settles == []
    assert await _owed(wired, "run") is not None


async def test_the_completion_settles_the_channel_with_the_question_s_deadline_and_clears_the_record(wired, settles):
    request = await _owe(wired, "done")

    await complete_owed_settle(wired.fake, wired.store, "done")

    assert settles == [_settled(request, "withdrawn")]
    assert await _owed(wired, "done") is None
    assert await wired.fake.zscore(wired.store.settle_due_index_key, "done") is None


@pytest.mark.parametrize(("how", "end"), _ENDS)
async def test_the_settle_hands_the_channel_the_very_deadline_its_delivery_carried(wired, settles, how, end):
    deadline = (datetime.now(UTC) + timedelta(hours=1)).replace(microsecond=490049)
    request = async_req(wired.store, iid="exact", expiry_at=deadline)
    await _add_delivered(wired, request)
    await _end(wired, how, "exact")

    await complete_owed_settle(wired.fake, wired.store, "exact")

    ((_, settlement),) = settles
    assert (settlement.timeout_at, settlement.end) == (request.timeout_at, end)


async def test_a_channel_fault_leaves_the_record_for_the_reaper_and_is_logged(wired, monkeypatch, caplog):
    settles = record_settles(monkeypatch, faults=1)
    request = await _owe(wired, "fault")

    with caplog.at_level(logging.ERROR, logger=settle_module.__name__):
        await complete_owed_settle(wired.fake, wired.store, "fault")

    assert settles == [_settled(request, "withdrawn")]
    assert await _owed(wired, "fault") is not None
    assert any("fault" in record.getMessage() for record in caplog.records if record.levelno == logging.ERROR)


async def test_an_unregistered_channel_leaves_the_record_and_is_logged(wired, caplog):
    await _owe(wired, "unreg")

    with caplog.at_level(logging.ERROR, logger=settle_module.__name__):
        await complete_owed_settle(wired.fake, wired.store, "unreg")

    assert await _owed(wired, "unreg") is not None
    assert any(record.levelno == logging.ERROR for record in caplog.records)


async def test_a_channel_that_declares_no_settle_member_clears_the_record(wired, monkeypatch):
    monkeypatch.setattr(settle_module, "resolve_channel", lambda name: object())
    await _owe(wired, "plain")

    await complete_owed_settle(wired.fake, wired.store, "plain")

    assert await _owed(wired, "plain") is None


# --- the doors -----------------------------------------------------------------------------------


async def test_an_answer_at_the_inbox_settles_the_delivery_answered(wired, captured, settles):
    request = async_req(wired.store, iid="a1")
    await _add_delivered(wired, request)

    await _answered_at_the_inbox("a1", "yes")

    assert settles == [_settled(request, "answered")]
    assert await _owed(wired, "a1") is None


async def _answered_over_the_callback(wired, state: InteractionState) -> None:
    interaction_id = state.request.interaction_id
    reply = await _record_callback_answer(wired.fake, wired.store, wired.settings, "TKT", interaction_id, state, "yes")
    assert reply.status_code == 200


async def _answered_at_the_door(wired, state: InteractionState) -> None:
    await _answered_at_the_inbox(state.request.interaction_id, "yes")


async def _cancelled(wired, state: InteractionState) -> None:
    assert await cancel_session_ask(wired.fake, wired.store, state.request.interaction_id, state.group_id) is True


@pytest.mark.parametrize(
    ("end_it", "end"),
    [
        (_answered_at_the_door, "answered"),
        (_answered_over_the_callback, "answered"),
        (_cancelled, "withdrawn"),
    ],
    ids=["inbox", "callback", "cancel"],
)
async def test_the_channel_is_told_of_the_end_before_the_run_goes_on(wired, monkeypatch, settles, end_it, end):
    request = async_req(wired.store, iid="o1")
    await _add_delivered(wired, request)
    state = await wired.store.get_state(wired.fake, "o1")
    assert state is not None
    told_as_the_run_goes_on: list[list] = []
    monkeypatch.setattr(
        continuation_dispatch_module,
        "dispatch_continuation",
        lambda *_args: told_as_the_run_goes_on.append(list(settles)),
    )

    await end_it(wired, state)

    assert told_as_the_run_goes_on == [[_settled(request, end)]]


async def test_an_answer_that_lost_its_claim_settles_nothing_more(wired, captured, settles):
    request = async_req(wired.store, iid="a2")
    await _add_delivered(wired, request)
    await _answered_at_the_inbox("a2", "first")

    with pytest.raises(ConflictError):
        await _answered_at_the_inbox("a2", "second")

    assert settles == [_settled(request, "answered")]


async def test_a_question_no_channel_delivered_settles_nothing(wired, captured, settles):
    await wired.store.add(wired.fake, async_req(wired.store, iid="a3"), idle_ttl=86400)

    await _answered_at_the_inbox("a3", "yes")

    assert settles == []


async def test_a_door_that_ends_a_question_whose_delivery_still_runs_leaves_its_settle_owed(wired, captured, settles):
    await _add_delivered(wired, async_req(wired.store, iid="a4"), over=False)

    await _answered_at_the_inbox("a4", "yes")

    assert settles == []
    assert (await _owed(wired, "a4")) is not None


async def test_a_person_s_cancel_of_a_session_s_ask_settles_the_delivery_withdrawn_where_it_won(
    wired, captured, settles
):
    request = async_req(wired.store, iid="c1")
    await _add_delivered(wired, request)
    state = await wired.store.get_state(wired.fake, "c1")
    assert state is not None

    assert await cancel_session_ask(wired.fake, wired.store, state.request.interaction_id, state.group_id) is True
    assert await cancel_session_ask(wired.fake, wired.store, state.request.interaction_id, state.group_id) is False

    assert settles == [_settled(request, "withdrawn")]


async def test_a_session_s_own_withdrawal_settles_the_delivery_withdrawn_where_it_won(wired, settles):
    expiry = datetime.now(UTC) + timedelta(hours=1)
    request = async_req(wired.store, iid="w1", expiry_at=expiry)
    await _add_delivered(wired, request)

    assert await withdraw_session_ask("w1", "stopped", expiry_at=expiry) is True
    assert await withdraw_session_ask("w1", "stopped", expiry_at=expiry) is False

    assert settles == [_settled(request, "withdrawn")]


async def test_a_withdrawal_whose_settle_faults_is_completed_by_the_reaper(wired, monkeypatch):
    settles = record_settles(monkeypatch, faults=1)
    expiry = datetime.now(UTC) + timedelta(hours=1)
    request = async_req(wired.store, iid="w2", expiry_at=expiry)
    await _add_delivered(wired, request)

    assert await withdraw_session_ask("w2", "stopped", expiry_at=expiry) is True
    # The command's re-execution finds the ask resolved: nothing is written or settled by it.
    assert await withdraw_session_ask("w2", "stopped", expiry_at=expiry) is False
    assert settles == [_settled(request, "withdrawn")]
    owed = await _owed(wired, "w2")
    assert owed is not None
    assert owed.attempts == 0

    assert await reaper_module.redeliver_due_settles_once() == 1

    assert settles == [_settled(request, "withdrawn")] * 2
    assert await _owed(wired, "w2") is None


async def test_the_reaper_s_resume_expiry_calls_no_channel(wired, captured, settles):
    past = datetime.now(UTC) - timedelta(seconds=1)
    await _add_delivered(wired, async_req(wired.store, iid="e1", expiry_at=past))

    assert await reaper_module.reap_expired_parks_once() == 1
    await await_continuation_tasks()

    assert settles == []
    assert await _owed(wired, "e1") is None


async def test_the_expiry_kill_calls_no_channel(wired, captured, settles):
    past = datetime.now(UTC) - timedelta(seconds=1)
    await _add_delivered(wired, async_req(wired.store, iid="e2", expiry_at=past, on_expiry="kill"))

    assert await reaper_module.reap_expired_parks_once() == 1

    assert settles == []
    assert await _owed(wired, "e2") is None


async def test_the_reaper_counts_the_parks_it_resolved_by_expiry(wired, captured, settles):
    past = datetime.now(UTC) - timedelta(seconds=1)
    await _add_delivered(wired, async_req(wired.store, iid="e3", expiry_at=past))
    await _add_delivered(wired, async_req(wired.store, iid="e4", expiry_at=past, on_expiry="kill"))

    assert await reaper_module.reap_expired_parks_once() == 2
    await await_continuation_tasks()


# --- the reaper's settle leg ----------------------------------------------------------------------


async def _due_now(wired, interaction_id: str) -> None:
    await wired.fake.zadd(wired.store.settle_due_index_key, {interaction_id: 0})


async def test_the_settle_leg_completes_a_due_record_whose_delivery_is_over(wired, settles):
    request = await _owe(wired, "r1")

    assert await reaper_module.redeliver_due_settles_once() == 1

    assert settles == [_settled(request, "withdrawn")]
    assert await _owed(wired, "r1") is None


async def test_the_settle_leg_leaves_a_record_whose_delivery_still_runs_to_its_backoff(wired, settles):
    await _owe(wired, "r2", over=False)

    assert await reaper_module.redeliver_due_settles_once() == 0

    assert settles == []
    owed = await _owed(wired, "r2")
    assert owed is not None
    assert owed.attempts == 1
    assert await wired.fake.zscore(wired.store.settle_due_index_key, "r2") > _ms(datetime.now(UTC))


@pytest.mark.parametrize(("over", "level"), [(True, logging.INFO), (False, logging.WARNING)])
async def test_the_settle_leg_clears_a_record_past_its_deadline_through_the_completion(
    wired, settles, caplog, over, level
):
    await _past_deadline_record(wired, "r3", over=over)

    with caplog.at_level(logging.INFO):
        assert await reaper_module.redeliver_due_settles_once() == 0

    assert settles == []
    assert await _owed(wired, "r3") is None
    assert await wired.fake.zscore(wired.store.settle_due_index_key, "r3") is None
    assert [(r.name, r.levelno) for r in caplog.records if "r3" in r.getMessage()] == [(settle_module.__name__, level)]


async def test_the_settle_leg_reconciles_an_orphan_member_off_with_a_warning(wired, settles, caplog):
    await _due_now(wired, "r5")

    with caplog.at_level(logging.INFO, logger=reaper_module.__name__):
        assert await reaper_module.redeliver_due_settles_once() == 0

    assert settles == []
    assert await wired.fake.zscore(wired.store.settle_due_index_key, "r5") is None
    assert [r.levelno for r in caplog.records if "r5" in r.getMessage()] == [logging.WARNING]


async def test_a_channel_slow_to_settle_holds_up_no_other_settle(wired, monkeypatch):
    others_settled = asyncio.Event()

    class SlowForOne:
        async def settle(self, settlement: ChannelSettlement) -> None:
            if settlement.interaction_id == "r6":
                await park_until(others_settled)
            else:
                others_settled.set()

    monkeypatch.setattr(settle_module, "resolve_channel", lambda _name: SlowForOne())
    await _owe(wired, "r6")
    await _owe(wired, "r7")

    async with asyncio.timeout(WAIT_TIMEOUT_S):
        assert await reaper_module.redeliver_due_settles_once() == 2


# --- the sync wait ---------------------------------------------------------------------------------


def _sync_request(store, iid: str, *, timeout_at: datetime) -> InteractionRequest:
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id=iid,
        group_id="sg",
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=timeout_at,
    )


def _spent_window() -> DeadlineWindow:
    now = datetime.now(UTC)
    return DeadlineWindow(budget=5, created_at=now, timeout_at=now, deadline=asyncio.get_running_loop().time() - 1)


async def test_a_sync_wait_returns_its_answer_once_the_channel_was_told(wired, settles):
    request = _open_sync_request(wired.store, "s0")
    await _add_delivered(wired, request)
    assert await wired.store.record_answer(wired.fake, _response("s0"), "sg", reply_ttl=60) is True

    answered = await wait_module.await_answer(
        wired.store,
        delivery_window(60),
        interaction_id="s0",
        group="sg",
        reply_key=wired.store.reply_key("s0"),
        question="proceed?",
        sensitive=False,
    )

    assert answered.answer == "x"
    assert settles == [_settled(request, "answered")]
    assert await _owed(wired, "s0") is None


async def _await_with_spent_budget(store, iid: str) -> AskAnswer:
    return await wait_module.await_answer(
        store,
        _spent_window(),
        interaction_id=iid,
        group="sg",
        reply_key=store.reply_key(iid),
        question="proceed?",
        sensitive=False,
    )


async def _waited_out(store, iid: str) -> InteractionTimeoutError:
    with pytest.raises(InteractionTimeoutError) as raised:
        await _await_with_spent_budget(store, iid)
    return raised.value


async def test_a_sync_wait_that_times_out_and_prunes_calls_no_channel(wired, settles):
    await _add_delivered(wired, _sync_request(wired.store, "s1", timeout_at=datetime.now(UTC)))

    error = await _waited_out(wired.store, "s1")

    assert "s1" in str(error)
    assert settles == []
    assert await _owed(wired, "s1") is None


async def test_a_sync_wait_with_its_budget_spent_returns_the_answer_recorded_before(wired, settles):
    await _add_delivered(wired, _sync_request(wired.store, "s2", timeout_at=datetime.now(UTC)))
    assert await wired.store.record_answer(wired.fake, _response("s2"), "sg", reply_ttl=60) is True

    answered = await _await_with_spent_budget(wired.store, "s2")

    assert answered.answer == "x"
    # The channel's hold lapsed with the deadline.
    assert settles == []
    assert await _owed(wired, "s2") is None


async def test_a_sync_wait_whose_answer_lands_after_its_last_read_names_it_and_calls_no_channel(
    monkeypatch, wired, settles
):
    await _add_delivered(wired, _sync_request(wired.store, "s2", timeout_at=datetime.now(UTC)))
    read = InteractionStore.wait_for_reply

    async def _answered_after_the_read(self, *args, **kwargs):
        response = await read(self, *args, **kwargs)
        assert await wired.store.record_answer(wired.fake, _response("s2"), "sg", reply_ttl=60) is True
        return response

    monkeypatch.setattr(InteractionStore, "wait_for_reply", _answered_after_the_read)

    error = await _waited_out(wired.store, "s2")

    assert "an answer was recorded after the budget" in str(error)
    assert settles == []


async def test_a_sync_wait_that_times_out_on_a_withdrawn_question_names_it_and_calls_no_channel(wired, settles):
    await _add_delivered(wired, _sync_request(wired.store, "s2", timeout_at=datetime.now(UTC)))
    assert await wired.store.record_withdrawal(wired.fake, _response("s2"), "sg", cause="stopped") is True

    error = await _waited_out(wired.store, "s2")

    assert "withdrawn after the budget" in str(error)
    assert settles == []


async def test_a_sync_wait_that_times_out_on_a_gone_question_names_it(wired, settles):
    error = await _waited_out(wired.store, "s-gone")

    assert "already gone" in str(error)
    assert settles == []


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
            delivery_window(60),
            interaction_id=iid,
            group="sg",
            reply_key=store.reply_key(iid),
            question="proceed?",
            sensitive=False,
        )
    )
    await wait_reached(waiting, "the ask's wait")
    if before_cancel is not None:
        await before_cancel()
    task.cancel()
    await poll_until(task.done)
    return task


def _open_sync_request(store, iid: str) -> InteractionRequest:
    return _sync_request(store, iid, timeout_at=datetime.now(UTC) + timedelta(seconds=60))


async def test_a_sync_wait_cancelled_while_pending_settles_the_delivery_withdrawn(monkeypatch, wired, settles):
    request = _open_sync_request(wired.store, "s3")
    await _add_delivered(wired, request)

    task = await _cancelled_while_waiting(monkeypatch, wired.store, "s3")

    assert task.cancelled()
    assert settles == [_settled(request, "withdrawn")]
    assert await _owed(wired, "s3") is None


async def test_a_sync_wait_cancelled_after_an_answer_settles_the_delivery_answered(monkeypatch, wired, settles):
    request = _open_sync_request(wired.store, "s4")
    await _add_delivered(wired, request)

    async def _answered() -> None:
        await _answered_at_the_inbox("s4", "yes")

    task = await _cancelled_while_waiting(monkeypatch, wired.store, "s4", before_cancel=_answered)

    assert task.cancelled()
    assert settles == [_settled(request, "answered")]
    assert await _owed(wired, "s4") is None


_ANSWER_DOORS = pytest.mark.parametrize(
    "answer_it", [_answered_at_the_door, _answered_over_the_callback], ids=["inbox", "callback"]
)


@_ANSWER_DOORS
async def test_an_answer_to_a_waiting_ask_tells_the_channel_once(wired, monkeypatch, answer_it):
    told: list[ChannelSettlement] = []

    class TakesAWhile:
        async def settle(self, settlement: ChannelSettlement) -> None:
            told.append(settlement)
            await asyncio.sleep(0.05)

    monkeypatch.setattr(settle_module, "resolve_channel", lambda _name: TakesAWhile())
    request = _open_sync_request(wired.store, "s6")
    await _add_delivered(wired, request)
    state = await wired.store.get_state(wired.fake, "s6")
    assert state is not None

    waiting = wait_module.await_answer(
        wired.store,
        delivery_window(60),
        interaction_id="s6",
        group="sg",
        reply_key=wired.store.reply_key("s6"),
        question="proceed?",
        sensitive=False,
    )
    answered, _ = await asyncio.gather(waiting, answer_it(wired, state))

    assert answered.answer == "yes"
    assert told == [_settled(request, "answered")[1]]
    assert await _owed(wired, "s6") is None


@_ANSWER_DOORS
async def test_an_answer_whose_waiting_ask_is_gone_is_told_to_the_channel_by_the_reaper(wired, settles, answer_it):
    request = _open_sync_request(wired.store, "s7")
    await _add_delivered(wired, request)
    state = await wired.store.get_state(wired.fake, "s7")
    assert state is not None

    await answer_it(wired, state)
    assert settles == []

    assert await reaper_module.redeliver_due_settles_once() == 1
    assert settles == [_settled(request, "answered")]
    assert await _owed(wired, "s7") is None


async def test_a_settle_fault_in_a_cancelled_sync_wait_is_logged_and_the_cancellation_propagates(
    monkeypatch, wired, caplog
):
    settles = record_settles(monkeypatch, faults=1)
    request = _open_sync_request(wired.store, "s5")
    await _add_delivered(wired, request)

    with caplog.at_level(logging.ERROR, logger=settle_module.__name__):
        task = await _cancelled_while_waiting(monkeypatch, wired.store, "s5")

    assert task.cancelled()
    assert settles == [_settled(request, "withdrawn")]
    assert await _owed(wired, "s5") is not None
    assert any(record.levelno == logging.ERROR for record in caplog.records)
