"""The reaper's continuation-due redelivery: the ``due_continuations`` scan, the
``claim_continuation_retry`` backoff (idempotent within a window), orphan
reconciliation (``CONTINUATION_DROPPED``) with the loud terminal give-up, and
per-pass resilience to a poison member; a follow-up that hangs holding up no other due question, in
its pass or across the passes; the resume's deadline, its move where a live drive turns the
resume away, its give-up stage and its close at the bound; and a drive's end completing the kills its
taken-down run owes.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    AnswerFormat,
    ChainedResume,
    InteractionRequest,
    InteractionResponse,
    ParkRunTakenDownError,
    ResumeBuffered,
    ResumeHandedOff,
    RunTerminalFailed,
    SuspendedInteraction,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import DeliveryAddress
from tai42_kit.interactions.park_index import DriveInProgressError, Waiter
from tai42_kit.time_testing import park_until, poll_until, wait_reached

from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_due, continuation_frame
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import reaper as reaper_module
from tai42_skeleton.interactions.continuation_timing import continuation_due_timing
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import CONTINUATION_DROPPED
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.states.context import current_state_context

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.hooks_manager import RecordingHooksManager
from .._interactions_store import configure_interactions_store
from ._continuation_support import (
    async_req,
    await_continuation_tasks,
    bind_no_identity,
    drive_resumed_run,
    make_wired,
    owe_continuation,
    record_frame_binds,
    seed_due,
)
from ._neutral_driver import neutral_driver, park_seams
from ._owed_record_time import now_ms

# A park that captured a subject and an actor, and the context its resumed run drives under.
_CAPTURED = StateContext(
    door="api:tools",
    candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "p-1"}),
    thread=None,
    actor="alice",
)
_RESUMED = _CAPTURED.model_copy(update={"door": continuation_frame.CONTINUATION_DOOR.name})


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


async def test_crash_before_run_tool_is_redelivered_by_reaper(wired, monkeypatch, caplog):
    # A worker crash AFTER the answer is claimed but BEFORE ``run_tool`` returns must
    # not lose the resume: the durable record survives the failed fire and the reaper
    # redelivers it until ``run_tool`` returns, firing exactly once from the consumer's
    # (idempotent) view. The crash is surfaced loudly, never swallowed.
    settings = wired.settings.model_copy(update={"redelivery_delay_seconds": 0.01})
    # The door computes the due-record's first-attempt from ITS settings, so the record
    # is near-due immediately; the reaper reads the same tiny delay for its backoff.
    monkeypatch.setattr(ops, "interactions_settings", lambda: settings)
    monkeypatch.setattr(continuation_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(continuation_due, "interactions_settings", lambda: settings)
    monkeypatch.setattr(delivery_ladder_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(reaper_module, "interactions_settings", lambda: settings)

    applied: list[Any] = []
    attempts = {"n": 0}

    async def _flaky(
        tool,
        interaction_id,
        answer,
        park_asked_by=(),
        *,
        answered_by,
        reply_to_medium_message_id,
        params,
    ):
        attempts["n"] += 1
        drives.append(current_state_context())
        answerers.append(answered_by)
        if attempts["n"] == 1:
            raise RuntimeError("worker crashed mid-resume")
        applied.append({"identity": bound[-1][0], "tool": tool, "answer": answer})
        return SuspendedInteraction(interaction_id=interaction_id)

    drives: list[StateContext | None] = []
    answerers: list[str] = []
    bound = record_frame_binds(monkeypatch)
    monkeypatch.setattr(continuation_module, "_run_continuation", _flaky)
    request = async_req(wired.store, iid="d1", state_context=_CAPTURED)
    await wired.store.add(wired.fake, request, idle_ttl=86400, continuation_fingerprint="fp-1")
    caplog.set_level(logging.ERROR)
    with bound_caller_identity("answerer-x", is_admin=True):
        assert await ops.answer_interaction("d1", "go") == {"interaction_id": "d1", "status": "answered"}
    with pytest.raises(RuntimeError, match="worker crashed mid-resume"):
        await await_continuation_tasks()
    # The first fire crashed: nothing applied, the record was NOT cleared.
    assert applied == []
    assert attempts["n"] == 1
    assert await wired.store.due_continuations(wired.fake, datetime.now(UTC) + timedelta(hours=1)) == ["d1"]
    assert any("continuation" in rec.message and "failed" in rec.message for rec in caplog.records)

    # Past the first-attempt window, the reaper redelivers — this fire returns.
    await asyncio.sleep(0.03)
    assert await reaper_module.redeliver_due_continuations_once() == 1
    await await_continuation_tasks()
    assert len(applied) == 1
    assert applied[0] == {"identity": "svc-key", "tool": "resume_tool", "answer": "go"}
    # The answer's detached drive and the redelivery off the due record both run as the park's run.
    assert drives == [_RESUMED, _RESUMED]
    # The redelivery off the due record hands the continuation who answered, as the immediate fire did.
    assert answerers == ["answerer-x", "answerer-x"]

    # The record is cleared; a further pass redelivers nothing (exactly once applied).
    assert await reaper_module.redeliver_due_continuations_once() == 0
    await await_continuation_tasks()
    assert len(applied) == 1
    assert await wired.store.due_continuations(wired.fake, datetime.now(UTC) + timedelta(hours=1)) == []


def test_first_redelivery_waits_the_redelivery_delay_not_the_reaper_interval():
    # A short reaper pass interval must not pull a due continuation's first redelivery
    # forward: a resume still running past the pass interval is not redriven.
    settings = InteractionsSettings(expiry_reaper_interval_seconds=0.01)
    before_ms = int(datetime.now(UTC).timestamp() * 1000)
    _, first_attempt_ms = continuation_due_timing(settings)
    after_ms = int(datetime.now(UTC).timestamp() * 1000)
    delay_ms = int(settings.redelivery_delay_seconds * 1000)
    assert before_ms + delay_ms <= first_attempt_ms <= after_ms + delay_ms


async def test_redelivery_claim_is_idempotent_within_a_backoff_window(wired):
    # Two racing redelivery claims on the SAME due record within one backoff window
    # yield exactly one re-fire: the first advances the record's next-attempt score and
    # returns it, the second sees it no longer due and declines. At-least-once never
    # becomes a storm; consumer idempotency covers the rare cross-window double-fire.
    now = datetime.now(UTC)
    past_ms = int(now.timestamp() * 1000) - 1000
    await seed_due(wired.store, wired.fake, "i1", answer={"a": 1}, first_attempt_at_ms=past_ms)
    base_ms, cap_ms = 30_000, 86_400_000
    first = await wired.store.claim_continuation_retry(wired.fake, "i1", now, base_ms, cap_ms)
    second = await wired.store.claim_continuation_retry(wired.fake, "i1", now, base_ms, cap_ms)
    assert first is not None
    assert first.tool == "resume_tool"
    assert first.identity == "svc-key"
    assert first.fingerprint == "fp-1"
    assert first.answer == {"a": 1}
    assert first.answered_by == "alice"
    assert first.attempts == 1
    assert second is None  # not due again until the backoff elapses


@pytest.mark.parametrize("session", ["s-1", None])
async def test_the_due_record_carries_the_session_of_a_session_s_ask(wired, session):
    request = async_req(wired.store, iid="sd1").model_copy(update={"session": session})
    await wired.store.add(wired.fake, request, idle_ttl=86400, continuation_fingerprint="fp-1")
    now = datetime.now(UTC)
    response = InteractionResponse(interaction_id="sd1", answer="x", answered_at=now, answered_by="alice")
    first_attempt_ms = int(now.timestamp() * 1000) - 1000
    assert await wired.store.record_answer(
        wired.fake,
        response,
        "ag",
        reply_ttl=5,
        continuation_horizon=60,
        continuation_first_attempt_at_ms=first_attempt_ms,
    )

    due = await wired.store.claim_continuation_retry(wired.fake, "sd1", now, 30_000, 86_400_000)

    assert due is not None
    assert due.session == session


async def test_a_due_record_without_who_answered_raises_on_read_back(wired):
    now = datetime.now(UTC)
    past_ms = int(now.timestamp() * 1000) - 1000
    await seed_due(wired.store, wired.fake, "i2", answer={"a": 1}, first_attempt_at_ms=past_ms)
    await wired.fake.hdel(wired.store.continuation_due_key("i2"), "answered_by")
    with pytest.raises(KeyError, match="answered_by"):
        await wired.store.claim_continuation_retry(wired.fake, "i2", now, 30_000, 86_400_000)


async def test_redelivery_reconciles_orphan_index_member(wired):
    # A due-index member whose record hash has TTL-expired is an orphan: the retry
    # claim reconciles it off the index and fires nothing — never a phantom redelivery.
    # It reports the terminal drop (CONTINUATION_DROPPED), distinct from a benign
    # not-due None, so the reaper can surface a loud give-up.
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    await wired.fake.zadd(wired.store.continuation_due_index_key, {"ghost": now_ms - 1000})
    claimed = await wired.store.claim_continuation_retry(wired.fake, "ghost", now, 30_000, 86_400_000)
    assert claimed is CONTINUATION_DROPPED
    assert await wired.store.due_continuations(wired.fake, now + timedelta(hours=1)) == []


async def test_redelivery_pass_logs_loud_terminal_drop_and_emits_the_resume_abandoned_event(wired, caplog, events):
    # When a due record's retention horizon has lapsed (its hash TTL-expired, leaving an
    # orphan index member), the redelivery pass reconciles it AND emits a LOUD terminal
    # give-up — never 24h of errors then silence. It fires nothing and returns 0.
    now = datetime.now(UTC)
    now_ms = int(now.timestamp() * 1000)
    await wired.fake.zadd(wired.store.continuation_due_index_key, {"ghost": now_ms - 1000})
    caplog.set_level(logging.ERROR)
    assert await reaper_module.redeliver_due_continuations_once() == 0
    assert any("ghost" in rec.message and "aged out" in rec.message for rec in caplog.records)
    assert await wired.store.due_continuations(wired.fake, now + timedelta(hours=1)) == []
    assert [(e.topic, e.payload) for e in events.events] == [
        (reaper_module.RESUME_ABANDONED_EVENT_TOPIC, {"interaction_id": "ghost", "run_delivery_id": None})
    ]


async def test_redelivery_pass_survives_a_poison_member(wired, monkeypatch, caplog):
    # One member whose claim deterministically raises must not abort the whole pass and
    # starve the healthy members: the poison member is logged loudly and skipped, and a
    # co-due healthy record still redelivers in the same pass.
    now = datetime.now(UTC)
    past_ms = int(now.timestamp() * 1000) - 1000
    await seed_due(wired.store, wired.fake, "poison", answer={"p": 1}, first_attempt_at_ms=past_ms)
    await seed_due(wired.store, wired.fake, "healthy", answer={"h": 1}, first_attempt_at_ms=past_ms)

    real_claim = wired.store.claim_continuation_retry

    async def _claim(r, interaction_id, *a, **k):
        if interaction_id == "poison":
            raise RuntimeError("poison member")
        return await real_claim(r, interaction_id, *a, **k)

    monkeypatch.setattr(wired.store, "claim_continuation_retry", _claim)
    monkeypatch.setattr(reaper_module, "InteractionStore", lambda _prefix: wired.store)

    fired: list[str] = []
    monkeypatch.setattr(reaper_module, "redeliver_continuation", lambda store, due: fired.append(due.interaction_id))
    caplog.set_level(logging.ERROR)
    assert await reaper_module.redeliver_due_continuations_once() == 1
    assert fired == ["healthy"]
    assert any("poison" in rec.message and "skipping it this pass" in rec.message for rec in caplog.records)


async def _expiring(wired, *interaction_ids: str) -> None:
    past = datetime.now(UTC) - timedelta(seconds=1)
    for iid in interaction_ids:
        await wired.store.add(
            wired.fake,
            async_req(wired.store, iid=iid, gid=f"g-{iid}", expiry_at=past, on_expiry="kill"),
            idle_ttl=86400,
            run_delivery_id=f"rd-{iid}",
        )


@pytest.fixture
def hanging_kill(wired, monkeypatch) -> SimpleNamespace:
    """The kill of ``hangs`` claims its question, then waits for ``release``; every other one ends at once."""
    monkeypatch.setattr(reaper_module, "InteractionStore", lambda _prefix: wired.store)
    kill = SimpleNamespace(release=asyncio.Event(), claimed=asyncio.Event(), ended=[])

    async def _kill_park(r, store, interaction_id, group_id, **_door):
        await store.prune_pending(r, interaction_id, group_id, reason="expired")
        if interaction_id == "hangs":
            kill.claimed.set()
            await park_until(kill.release)
        kill.ended.append(interaction_id)
        return "pruned"

    monkeypatch.setattr(reaper_module, "kill_park", _kill_park)
    return kill


async def test_a_hanging_follow_up_holds_up_no_other_due_question_of_its_pass(wired, hanging_kill, events):
    await _expiring(wired, "hangs", "waits")

    reaping = asyncio.create_task(reaper_module.reap_expired_parks_once())
    await poll_until(lambda: hanging_kill.ended == ["waits"])
    assert not reaping.done()

    hanging_kill.release.set()
    assert await reaping == 2
    assert hanging_kill.ended == ["waits", "hangs"]


async def test_a_hanging_follow_up_holds_up_no_later_pass(wired, monkeypatch, hanging_kill, events):
    monkeypatch.setattr(wired.settings, "expiry_reaper_interval_seconds", 0.01)
    await _expiring(wired, "hangs")

    loop = asyncio.create_task(reaper_module.run_expiry_reaper_loop())
    await wait_reached(hanging_kill.claimed, "the hanging kill")
    await _expiring(wired, "later")
    await poll_until(lambda: hanging_kill.ended == ["later"])

    # The loop's cancellation ends the follow-up still running with it.
    loop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loop
    assert hanging_kill.ended == ["later"]


@pytest.mark.parametrize("leg", ["continuations", "kills"])
async def test_a_hanging_redelivery_holds_up_no_other_owed_record_of_its_pass(wired, monkeypatch, leg):
    monkeypatch.setattr(reaper_module, "InteractionStore", lambda _prefix: wired.store)
    release = asyncio.Event()
    ended: list[str] = []

    async def _due(_r, _now):
        return ["hangs", "waits"]

    async def _redeliver(_r, _store, interaction_id, _now):
        if interaction_id == "hangs":
            await park_until(release)
        ended.append(interaction_id)
        return True

    monkeypatch.setattr(wired.store, f"due_{leg}", _due)
    monkeypatch.setattr(reaper_module, f"_redeliver_one_{leg.removesuffix('s')}", _redeliver)

    redelivering = asyncio.create_task(getattr(reaper_module, f"redeliver_due_{leg}_once")())
    await poll_until(lambda: ended == ["waits"])
    release.set()
    assert await redelivering == 2


# --- the resume's deadline, its give-up and its bound -------------------------------------------

_ADDRESS = DeliveryAddress(tool="deliver_tool", context=None)
_K1 = "tai42:chained-park:k1"


@pytest.fixture
def events(monkeypatch) -> RecordingHooksManager:
    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    return hooks


@pytest.fixture
def tools(monkeypatch) -> list[dict[str, Any]]:
    """Every address fire, recorded; the run's address is ``deliver_tool``."""
    fired: list[dict[str, Any]] = []

    async def run_tool(key, arguments, *, offload_sync=False, continues_chain=None):
        fired.append({"key": key, **dict(arguments)})

    monkeypatch.setattr(
        tai42_app,
        "_impl",
        SimpleNamespace(tools=SimpleNamespace(run_tool=run_tool), channels=None, interactions=park_seams()),
    )
    return fired


@pytest.fixture
def seams(monkeypatch, park_drivers_isolated) -> SimpleNamespace:
    """A neutral driver holding the parks the test names, given up or ended as it says; the frame binds no identity."""
    monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)

    async def _giveup(give_up_with: Any, key: str) -> None:
        await neutral_driver(give_up_with=give_up_with).park(key)

    async def _kill(on_end: Any, key: str, *, waiting: str | None = None, run: str | None = None) -> None:
        driver = neutral_driver(on_end=on_end)
        routing = None if waiting is None else ChainedResume("deliver_chained", waiting, ("a",))
        if waiting is not None:
            await driver.park(waiting)
        await driver.park(key, waiter=None if routing is None else Waiter(routing, run))

    return SimpleNamespace(giveup=_giveup, kill=_kill)


def _addressed(iid: str, run_delivery_id: str, *, chain_keys: list[str] | None = None) -> InteractionRequest:
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id=iid,
        group_id="ag",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=f"reply:{iid}",
        created_at=now,
        timeout_at=now + timedelta(hours=1),
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=now + timedelta(hours=1),
        run_delivery_id=run_delivery_id,
        delivery=_ADDRESS,
        chain_keys=chain_keys or [],
    )


async def test_a_resume_past_its_deadline_opens_its_give_up_once_then_closes_at_its_bound(
    wired, monkeypatch, tools, seams, events
):
    monkeypatch.setattr(reaper_module, "InteractionStore", lambda _prefix: wired.store)

    async def _never(interaction_id, failure):
        raise RuntimeError("the give-up never completes")

    await seams.giveup(_never, "ow")
    horizon_ms = wired.settings.idle_ttl_seconds * 1000
    before = now_ms()
    await owe_continuation(wired, _addressed("ow", "rd-ow"))
    record = await wired.fake.hgetall(wired.store.continuation_due_key("ow"))
    assert before + horizon_ms <= int(record["deadline_ms"]) <= now_ms() + horizon_ms
    assert await wired.fake.ttl(wired.store.continuation_due_key("ow")) > wired.settings.idle_ttl_seconds

    # Past the deadline: the give-up stage opens once, its backoff restarting at the base delay.
    await wired.fake.hset(wired.store.continuation_due_key("ow"), "deadline_ms", str(now_ms() - 1000))
    pass_at = now_ms()
    await reaper_module.redeliver_due_continuations_once()
    record = await wired.fake.hgetall(wired.store.continuation_due_key("ow"))
    assert int(record["giveup_since"]) >= pass_at
    assert record["attempts"] == "0"
    base_ms = int(wired.settings.redelivery_delay_seconds * 1000)
    next_at = await wired.fake.zscore(wired.store.continuation_due_index_key, "ow")
    assert pass_at + base_ms <= next_at <= now_ms() + base_ms
    assert tools == []

    # At the deadline plus one horizon the give-up raises again: the run's FAILED delivered once, the event once, the
    # record and the member cleared.
    await wired.fake.hset(wired.store.continuation_due_key("ow"), "deadline_ms", str(now_ms() - horizon_ms - 1000))
    await wired.fake.zadd(wired.store.continuation_due_index_key, {"ow": 0})
    await reaper_module.redeliver_due_continuations_once()

    assert [(f["key"], f["status"], f["result"]) for f in tools] == [
        ("deliver_tool", PARK_COMPLETION_FAILED, {"tai42:resume_abandoned": True})
    ]
    assert [e.topic for e in events.events] == [reaper_module.RESUME_ABANDONED_EVENT_TOPIC]
    assert not await wired.store.continuation_due_present(wired.fake, "ow")
    assert await wired.store.run_members(wired.fake, "rd-ow") == []
    assert await wired.store.due_continuations(wired.fake, datetime.now(UTC) + timedelta(days=9)) == []


async def test_a_give_up_a_live_drive_turns_away_moves_the_deadline_and_the_drives_end_lands_whole(
    wired, monkeypatch, tools, seams, events
):
    monkeypatch.setattr(reaper_module, "InteractionStore", lambda _prefix: wired.store)

    async def _live(interaction_id, failure):
        raise DriveInProgressError("thread-1", interaction_id)

    await seams.giveup(_live, "lv")
    await owe_continuation(wired, _addressed("lv", "rd-lv"), deadline_ms=now_ms() - 1000)
    await wired.fake.hset(wired.store.continuation_due_key("lv"), "giveup_since", str(now_ms() - 500))
    before = now_ms()

    await reaper_module.redeliver_due_continuations_once()

    record = await wired.fake.hgetall(wired.store.continuation_due_key("lv"))
    assert int(record["deadline_ms"]) >= before + wired.settings.idle_ttl_seconds * 1000
    assert "giveup_since" not in record
    assert tools == []

    async def _terminal(*_args, **_kwargs):
        return {"done": True}

    monkeypatch.setattr(continuation_module, "_run_continuation", _terminal)
    await drive_resumed_run(
        wired, tool="resume_tool", interaction_id="lv", delivery=_ADDRESS, run_delivery_id="rd-lv", ticket=False
    )
    assert [(f["key"], f["status"]) for f in tools] == [("deliver_tool", PARK_COMPLETION_SUCCEEDED)]
    assert not await wired.store.continuation_due_present(wired.fake, "lv")
    assert events.events == []


def _turned_away(monkeypatch) -> list[str]:
    """Every resume meets a live drive of its step; the ids of the resumes attempted."""
    attempted: list[str] = []

    async def _live(tool, interaction_id, *_args, **_kwargs):
        attempted.append(interaction_id)
        raise DriveInProgressError("thread-1", interaction_id)

    monkeypatch.setattr(continuation_module, "_run_continuation", _live)
    return attempted


def _assert_turned_away_at_info(caplog, interaction_id: str) -> None:
    logged = [rec for rec in caplog.records if interaction_id in rec.getMessage()]
    assert [(rec.levelno, rec.exc_info) for rec in logged] == [(logging.INFO, None)]
    assert "a live drive turned its resume away" in logged[0].getMessage()
    assert [rec for rec in caplog.records if rec.levelno >= logging.ERROR] == []


async def test_a_receiverless_drive_that_keeps_raising_is_driven_again_at_the_reapers_backoff(
    wired, monkeypatch, tools, seams
):
    drives: list[str] = []

    passed = asyncio.Event()

    async def _raise(_tool, interaction_id, *_args, **_kwargs):
        drives.append(interaction_id)
        await park_until(passed)
        raise ConnectionError("the driver is out of reach")

    monkeypatch.setattr(continuation_module, "_run_continuation", _raise)
    await owe_continuation(wired, _addressed("bo", "rd-bo"))
    index = wired.store.continuation_due_index_key
    base_ms = int(wired.settings.redelivery_delay_seconds * 1000)

    for attempt in (1, 2):
        await wired.fake.zadd(index, {"bo": 0})
        before = now_ms()
        assert await reaper_module.redeliver_due_continuations_once() == 1
        passed.set()
        with pytest.raises(ConnectionError, match="out of reach"):
            await await_continuation_tasks()
        passed.clear()
        assert await reaper_module.redeliver_due_continuations_once() == 0
        assert drives == ["bo"] * attempt
        assert await wired.fake.zscore(index, "bo") >= before + base_ms * 2 ** (attempt - 1)
    assert tools == []


async def test_a_redelivered_resume_a_live_drive_turns_away_moves_the_deadline_and_delivers_nothing(
    wired, monkeypatch, tools, seams, events, caplog
):
    attempted = _turned_away(monkeypatch)
    await owe_continuation(wired, _addressed("ra", "rd-ra"), deadline_ms=now_ms() + 60_000)
    key = wired.store.continuation_due_key("ra")
    owed = await wired.fake.hgetall(key)
    caplog.set_level(logging.INFO)
    before = now_ms()

    assert await reaper_module.redeliver_due_continuations_once() == 1
    await await_continuation_tasks()

    assert attempted == ["ra"]
    record = await wired.fake.hgetall(key)
    assert int(record.pop("deadline_ms")) >= before + wired.settings.idle_ttl_seconds * 1000
    # Nothing but the deadline and the claim's own attempt count moved: the backoff goes on.
    assert record == {name: value for name, value in owed.items() if name != "deadline_ms"} | {
        "attempts": str(int(owed["attempts"]) + 1)
    }
    assert await wired.fake.zscore(wired.store.continuation_due_index_key, "ra") > before
    assert await wired.store.run_members(wired.fake, "rd-ra") == ["ra"]
    assert tools == []
    assert events.events == []
    _assert_turned_away_at_info(caplog, "ra")


async def test_an_answers_first_resume_a_live_drive_turns_away_moves_the_deadline(
    wired, monkeypatch, tools, seams, caplog
):
    key = wired.store.continuation_due_key("fa")

    async def _live_near_the_deadline(*_args, **_kwargs):
        await wired.fake.hset(key, "deadline_ms", str(now_ms() + 60_000))
        raise DriveInProgressError("thread-1", "fa")

    monkeypatch.setattr(continuation_module, "_run_continuation", _live_near_the_deadline)
    await wired.store.add(wired.fake, async_req(wired.store, iid="fa"), idle_ttl=86400, continuation_fingerprint="fp-1")
    caplog.set_level(logging.INFO)
    before = now_ms()

    with bound_caller_identity("answerer-x", is_admin=True):
        await ops.answer_interaction("fa", "go")
    await await_continuation_tasks()

    assert int(await wired.fake.hget(key, "deadline_ms")) >= before + wired.settings.idle_ttl_seconds * 1000
    assert tools == []
    _assert_turned_away_at_info(caplog, "fa")


async def test_a_turned_away_resume_whose_record_was_cleared_meanwhile_writes_none(wired, monkeypatch, tools, seams):
    await owe_continuation(wired, _addressed("cm", "rd-cm"), deadline_ms=now_ms() + 60_000)

    async def _live_then_delivered(*_args, **_kwargs):
        await wired.store.clear_continuation_due(wired.fake, "cm")
        raise DriveInProgressError("thread-1", "cm")

    monkeypatch.setattr(continuation_module, "_run_continuation", _live_then_delivered)
    assert await reaper_module.redeliver_due_continuations_once() == 1
    await await_continuation_tasks()

    assert await wired.fake.hgetall(wired.store.continuation_due_key("cm")) == {}
    assert await wired.store.due_continuations(wired.fake, datetime.now(UTC) + timedelta(days=9)) == []
    assert tools == []


async def test_a_redelivered_resume_that_raises_anything_else_logs_at_error_and_moves_nothing(
    wired, monkeypatch, tools, seams, caplog
):
    passed = asyncio.Event()

    async def _broken(*_args, **_kwargs):
        await park_until(passed)
        raise RuntimeError("the drive broke")

    monkeypatch.setattr(continuation_module, "_run_continuation", _broken)
    deadline_ms = now_ms() + 60_000
    await owe_continuation(wired, _addressed("br", "rd-br"), deadline_ms=deadline_ms)
    caplog.set_level(logging.INFO)

    assert await reaper_module.redeliver_due_continuations_once() == 1
    passed.set()
    with pytest.raises(RuntimeError, match="the drive broke"):
        await await_continuation_tasks()

    assert await wired.fake.hget(wired.store.continuation_due_key("br"), "deadline_ms") == str(deadline_ms)
    assert tools == []
    errors = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR]
    assert errors == ["interaction br continuation 'resume_tool' failed"]


async def test_a_live_receivers_resume_a_live_drive_turns_away_leaves_its_record_standing_and_raises(
    wired, monkeypatch, tools, seams
):
    _turned_away(monkeypatch)
    await owe_continuation(wired, _addressed("lr", "rd-lr"))
    before = now_ms()

    with pytest.raises(DriveInProgressError):
        await drive_resumed_run(
            wired,
            tool="resume_tool",
            interaction_id="lr",
            delivery=_ADDRESS,
            run_delivery_id="rd-lr",
            receives_outcome=True,
        )

    record = await wired.fake.hgetall(wired.store.continuation_due_key("lr"))
    assert int(record["deadline_ms"]) >= before + wired.settings.idle_ttl_seconds * 1000
    assert tools == []


def _left_with_no_question(monkeypatch) -> None:
    """Every resume answers the last question its run waits on, while another worker drives that run."""

    async def _handed_off(*_args, **_kwargs):
        return ResumeHandedOff()

    monkeypatch.setattr(continuation_module, "_run_continuation", _handed_off)


async def test_a_live_receiver_of_a_run_left_with_no_question_is_turned_away_with_its_record_standing(
    wired, monkeypatch, tools, seams
):
    _left_with_no_question(monkeypatch)
    await owe_continuation(wired, _addressed("lq", "rd-lq"))

    with pytest.raises(DriveInProgressError, match="'lq'"):
        await drive_resumed_run(
            wired,
            tool="resume_tool",
            interaction_id="lq",
            delivery=_ADDRESS,
            run_delivery_id="rd-lq",
            receives_outcome=True,
        )

    assert await wired.store.continuation_due_present(wired.fake, "lq")
    assert tools == []


async def test_a_live_receiver_of_a_step_that_waits_with_no_question_open_is_handed_the_wait(
    wired, monkeypatch, tools, seams
):
    waits = ResumeBuffered(expiry_at=datetime(2030, 1, 2, tzinfo=UTC))

    async def _still_waits(*_args, **_kwargs):
        return waits

    monkeypatch.setattr(continuation_module, "_run_continuation", _still_waits)
    await owe_continuation(wired, _addressed("wq", "rd-wq"))

    result = await drive_resumed_run(
        wired,
        tool="resume_tool",
        interaction_id="wq",
        delivery=_ADDRESS,
        run_delivery_id="rd-wq",
        receives_outcome=True,
    )

    assert result == waits
    assert not await wired.store.continuation_due_present(wired.fake, "wq")
    assert tools == []


async def test_a_resume_nobody_waits_for_that_leaves_its_run_no_question_stays_parked(wired, monkeypatch, tools, seams):
    _left_with_no_question(monkeypatch)
    await owe_continuation(wired, _addressed("dq", "rd-dq"))

    result = await drive_resumed_run(
        wired, tool="resume_tool", interaction_id="dq", delivery=_ADDRESS, run_delivery_id="rd-dq", ticket=False
    )

    assert result == ResumeHandedOff()
    assert not await wired.store.continuation_due_present(wired.fake, "dq")
    assert tools == []


async def _ends_with_a_terminal() -> Any:
    return {"done": True}


async def _ends_with_a_failure() -> Any:
    raise RunTerminalFailed({"why": "failed"})


async def _ends_with_a_plain_raise() -> Any:
    raise RuntimeError("the drive broke")


async def _ends_finding_the_run_taken_down() -> Any:
    raise ParkRunTakenDownError("its run was taken down")


@pytest.mark.parametrize("chained", [False, True], ids=["unchained", "chained"])
@pytest.mark.parametrize("receives_outcome", [False, True], ids=["receiver-less", "live receiver"])
@pytest.mark.parametrize(
    ("ending", "raises"),
    [
        (_ends_with_a_terminal, (None, None)),
        (_ends_with_a_failure, (None, RunTerminalFailed)),
        (_ends_with_a_plain_raise, (RuntimeError, RuntimeError)),
        (_ends_finding_the_run_taken_down, (None, ParkRunTakenDownError)),
    ],
    ids=["terminal", "failure", "plain raise", "run taken down"],
)
async def test_a_drive_ending_under_a_taken_down_run_completes_the_kills_it_owes(
    wired, monkeypatch, tools, seams, events, ending, raises, receives_outcome, chained
):
    from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN

    from tai42_skeleton.interactions.kill import kill_park

    monkeypatch.setattr(reaper_module, "InteractionStore", lambda _prefix: wired.store)
    chain_keys = [_K1] if chained else []
    holding = {"on": False}
    ended: list[str] = []

    async def _driver(key: str, reason: str) -> None:
        if key == "dk" and holding["on"]:
            raise DriveInProgressError("thread-1", key)
        ended.append(key)

    await seams.kill(_driver, "dk", waiting=_K1 if chained else None, run="rd-dk")
    await owe_continuation(
        wired, _addressed("dk", "rd-dk", chain_keys=chain_keys), first_attempt_at_ms=now_ms() + 60_000
    )

    async def _drive(*_args, **_kwargs):
        holding["on"] = True
        try:
            await kill_park(wired.fake, wired.store, "dk", None, reason="cancelled", terminal=PARK_COMPLETION_WITHDRAWN)
            assert await wired.store.read_kill_due(wired.fake, "dk") is not None
            return await ending()
        finally:
            holding["on"] = False

    monkeypatch.setattr(continuation_module, "_run_continuation", _drive)
    expected = raises[1] if receives_outcome else raises[0]
    drive = drive_resumed_run(
        wired,
        tool="resume_tool",
        interaction_id="dk",
        delivery=_ADDRESS,
        run_delivery_id="rd-dk",
        ticket=False,
        receives_outcome=receives_outcome,
    )
    if expected is None:
        await drive
    else:
        with pytest.raises(expected):
            await drive

    assert ended == ["dk", *chain_keys]
    assert [(f["key"], f["status"]) for f in tools] == [("deliver_tool", PARK_COMPLETION_WITHDRAWN)]
    assert await wired.store.read_kill_due(wired.fake, "dk") is None
    assert await wired.store.run_members(wired.fake, "rd-dk") == []
    assert await wired.store.due_kills(wired.fake, datetime.now(UTC) + timedelta(days=9)) == []
    assert await reaper_module.redeliver_due_kills_once() == 0
    assert events.events == []


async def test_an_ordinary_drives_end_reads_the_runs_mark_once_and_completes_nothing(wired, monkeypatch, tools, seams):
    reads: list[str] = []
    real = wired.store.run_killed

    async def _run_killed(r, run_delivery_id):
        reads.append(run_delivery_id)
        return await real(r, run_delivery_id)

    monkeypatch.setattr(wired.store, "run_killed", _run_killed)
    fired: list[str] = []

    async def _driver(key: str, reason: str) -> None:
        fired.append(key)

    await seams.kill(_driver, "od")

    async def _terminal(*_args, **_kwargs):
        return {"done": True}

    monkeypatch.setattr(continuation_module, "_run_continuation", _terminal)
    await drive_resumed_run(wired, tool="resume_tool", interaction_id="od", delivery=_ADDRESS, run_delivery_id="rd-od")

    assert reads == ["rd-od"]
    assert fired == []
    assert [(f["key"], f["status"]) for f in tools] == [("deliver_tool", PARK_COMPLETION_SUCCEEDED)]
