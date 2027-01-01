"""The shared visit's INLINE resume drive — a REAL continuation tool through ``run_tool``.

Every resume drives the registered ``resume_tool`` face through the platform's ``run_tool`` and the
one delivery chokepoint (``drive_and_deliver``), never a fake handed the object directly. Covers:
the resume return shapes (final / re-park / ``ResumeBuffered``), the ``receives_outcome`` delivery
split (a live receiver takes the outcome inline vs a receiver-less resume subject-tracks it), the
raises that leave the answer to be delivered again, a ``RunTerminalFailed`` FAILED delivery, that a resume continuation
runs WITHOUT the door's state binding, and the undeclared-extras pre-check.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import pytest
from tai42_contract.interactions import (
    AnswerFormat,
    CallerAskLanding,
    ChainedResume,
    DeferredBinding,
    InteractionRequest,
    InteractionResponse,
    ParkRunTakenDownError,
    ResumeBuffered,
    ResumeItem,
    RunNoneAnswer,
    RunParkedAnswer,
    RunTerminalFailed,
    SuspendedInteraction,
    UndeclaredExtrasKeyError,
    VisitRequestError,
    current_caller_ask_landing,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    door_caller_ask_landing,
)
from tai42_contract.states import StateAttach, StateBinding, StateContext, StateSubject, SubjectCandidates
from tai42_contract.states.errors import OutcomeWriteRefusedError
from tai42_contract.template import TemplatedText
from tai42_kit.interactions.park_index import Waiter
from tai42_kit.time_testing import poll_until, wait_reached
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app import instance
from tai42_skeleton.interactions import caller_questions as caller_questions_module
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_dispatch as continuation_dispatch_module
from tai42_skeleton.interactions import (
    continuation_due,
    continuation_frame,
    park_turn_writes,
    reaction_failed,
    run_completion,
)
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import reaction as reaction_module
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import ContinuationDue, InteractionStore
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import tools as tools_ops
from tai42_skeleton.operations.errors import OperationFailedError
from tai42_skeleton.runs.chokepoint import collect_resumed_interactions
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.outbox.keys import subject_keys_of

from .._fakes.mcp_surface import clean_server
from .._fakes.settled_attaches import settled
from .._interactions_store import configure_interactions_store
from ._continuation_support import bind_no_identity, resume_tool_app, visit_candidates, visit_state_context
from ._neutral_driver import NeutralDriver, neutral_driver
from ._owed_record_time import now_ms

_MOD = "tests.app._fixtures.resume_tool"

#: How long after its claim a record not made due at once is due.
_CLAIM_DELAY_MS = int(InteractionsSettings().redelivery_delay_seconds * 1000)


pytestmark = pytest.mark.usefixtures(clean_server.__name__)


def _caller_park(
    store: InteractionStore,
    iid: str,
    *,
    gid: str = "g1",
    to: Literal["user", "caller"] = "caller",
    fmt: AnswerFormat = AnswerFormat.FREE,
    format_payload: dict | None = None,
    run_delivery_id: str | None = None,
    expiry_at: datetime | None = None,
    caller_ask_landing: CallerAskLanding | None = None,
    chain_keys: Sequence[str] = (),
    owner: str = "resume_tool",
) -> InteractionRequest:
    now = datetime.now(UTC)
    expiry = expiry_at or now + timedelta(minutes=60)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="proceed?",
        answer_format=fmt,
        format_payload=format_payload,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        to=to,
        chain_keys=list(chain_keys),
        continuation_tool=owner,
        continuation_identity="svc-key",
        continuation_state_context=visit_state_context(),
        expiry_at=expiry,
        run_delivery_id=run_delivery_id,
        caller_ask_landing=caller_ask_landing,
    )


@pytest.fixture(autouse=True)
def _wired(monkeypatch, fake_redis, fake_client_ctx):
    configure_interactions_store(monkeypatch)
    settings = InteractionsSettings()
    monkeypatch.setattr(visit_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(caller_questions_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(visit_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(visit_module, "interactions_store_configured", lambda: True)
    monkeypatch.setattr(continuation_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_due, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(continuation_due, "interactions_settings", lambda: settings)
    monkeypatch.setattr(delivery_ladder_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(delivery_ladder_module, "interactions_settings", lambda: settings)

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", bind_no_identity)
    return settings


@pytest.fixture
def store(_wired) -> InteractionStore:
    return InteractionStore(_wired.key_prefix)


@asynccontextmanager
async def _app_under_no_context():
    """Serve the resume tool fixture outside any state context."""
    async with instance.app.app_context(Manifest.model_validate({"tools": [{"title": "resume", "module": _MOD}]})):
        yield


async def _due_present(store: InteractionStore, fake_redis, iid: str) -> bool:
    raw = await fake_redis.hgetall(store.continuation_due_key(iid))
    return bool(raw)


# --- the caller-ask landing a resumed run is judged under ------------------------------

_STORED_CANNOT_LAND = CallerAskLanding(can_land=False, label="chat")
_RESUMER_DOOR_LANDS = CallerAskLanding(can_land=True, label="resumer")


@pytest.fixture
def landings_seen(monkeypatch) -> list[tuple[CallerAskLanding | None, CallerAskLanding | None]]:
    """Each resumed run's caller-ask landings as its continuation runs: ``(in force, the door's)``."""
    seen: list[tuple[CallerAskLanding | None, CallerAskLanding | None]] = []
    run = continuation_module._run_continuation

    async def _run(*args, **kwargs):
        seen.append((current_caller_ask_landing(), door_caller_ask_landing()))
        return await run(*args, **kwargs)

    monkeypatch.setattr(continuation_module, "_run_continuation", _run)
    return seen


async def _resume_for_landing(store, fake_redis, *, receives_outcome: bool) -> None:
    await store.add(
        fake_redis,
        _caller_park(store, "i1", run_delivery_id="rid-1", caller_ask_landing=_STORED_CANNOT_LAND),
        idle_ttl=86400,
        to="caller",
    )
    await visit_module.visit(
        target_name="t",
        cancel=[],
        resume=[ResumeItem(id="i1", payload={"value": 1})],
        start=None,
        extras={},
        receives_outcome=receives_outcome,
    )


async def test_a_resumer_that_waits_judges_the_resumed_run_by_its_doors_declaration(store, fake_redis, landings_seen):
    async with resume_tool_app():
        with declare_caller_ask_landing(_RESUMER_DOOR_LANDS):
            await _resume_for_landing(store, fake_redis, receives_outcome=True)
    # Judged by the resumer's declaration; the stored door's stays the run's own, for what it parks.
    assert landings_seen == [(_RESUMER_DOOR_LANDS, _STORED_CANNOT_LAND)]


async def test_a_resumer_that_waits_under_a_holder_judges_the_resumed_run_by_the_holders(
    store, fake_redis, landings_seen
):
    holder = CallerAskLanding(can_land=True, label="holder")
    async with resume_tool_app():
        with (
            declare_caller_ask_landing(CallerAskLanding(can_land=False, label="resumer")),
            declare_holder_caller_ask_landing(holder),
        ):
            await _resume_for_landing(store, fake_redis, receives_outcome=True)
    assert landings_seen == [(holder, _STORED_CANNOT_LAND)]


async def test_a_resumer_that_waits_under_no_declaration_makes_no_claim_over_the_stored(
    store, fake_redis, landings_seen
):
    async with resume_tool_app():
        await _resume_for_landing(store, fake_redis, receives_outcome=True)
    assert landings_seen == [(None, _STORED_CANNOT_LAND)]


async def test_a_resume_nobody_waits_for_is_judged_by_the_stored_declaration(
    store, fake_redis, rekeys, unmade, landings_seen
):
    no_turn = StateContext(door="api:tools", candidates=visit_candidates(), thread=None, actor="u-2")
    async with resume_tool_app(no_turn):
        with declare_caller_ask_landing(_RESUMER_DOOR_LANDS):
            await _resume_for_landing(store, fake_redis, receives_outcome=False)
    assert landings_seen == [(_STORED_CANNOT_LAND, _STORED_CANNOT_LAND)]


# --- the resume return shapes (receives_outcome=True, a live inline receiver) -----------


async def test_inline_resume_returns_final(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 42})], start=None, extras={}
        )
    assert outcome.action == "resumed"
    assert outcome.kind == "result"
    assert outcome.result["value"] == 42
    assert outcome.result["status"] == "success"
    assert not await _due_present(store, fake_redis, "i1")  # due record cleared after a live-receiver terminal


@pytest.mark.parametrize("answer_by", ["value", "asking_again"])
async def test_a_resume_without_a_subject_drives_the_caller_ask_it_names(store, fake_redis, answer_by):
    no_subject = StateContext(door="api:tools", candidates=None, thread=None, actor="u-1")
    for iid in ("i1", "i2"):
        park = _caller_park(store, iid).model_copy(update={"continuation_state_context": no_subject})
        await store.add(fake_redis, park, idle_ttl=86400, to="caller")
    payload = {"value": 42} if answer_by == "value" else {"kind": "repark_caller", "new_id": "i2"}
    async with resume_tool_app(no_subject):
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload=payload)], start=None, extras={}
        )
    assert outcome.action == "resumed"
    if answer_by == "value":
        assert (outcome.kind, outcome.result["value"]) == ("result", 42)
    else:
        assert (outcome.kind, [(entry.id, entry.question) for entry in outcome.asks]) == ("asks", [("i2", "proceed?")])


async def test_two_separate_questions_of_one_run_are_answered_in_one_visit(store, fake_redis):
    for iid, gid in (("i1", "g1"), ("i2", "g2")):
        park = _caller_park(store, iid, gid=gid, run_delivery_id="rid-1")
        await store.add(fake_redis, park, idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[
                ResumeItem(id="i1", payload={"kind": "buffered", "remaining": ["i2"]}),
                ResumeItem(id="i2", payload={"value": 2}),
            ],
            start=None,
            extras={},
        )
    assert (outcome.action, outcome.kind) == ("resumed", "result")
    assert outcome.result["value"] == 2
    assert await store.list_parked_for(fake_redis, visit_candidates()) == []


async def test_inline_resume_returns_a_null_final_as_a_result(store, fake_redis):
    # A null run value is the run's result, never the out-of-band "none".
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"kind": "null"})], start=None, extras={}
        )
    assert outcome.action == "resumed"
    assert outcome.kind == "result"
    assert outcome.result is None
    assert not await _due_present(store, fake_redis, "i1")


async def test_a_caller_resume_hands_the_continuation_no_quote_and_no_params(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 7})], start=None, extras={}
        )
    assert outcome.result["ask_result_received"] == {"answer": {"value": 7}, "reply_to": None, "params": None}


async def test_an_inline_resume_runs_as_the_parks_run_under_the_continuation_door(store, fake_redis, monkeypatch):
    # With no database the drive opens no runs-index row, so its context names no run.
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    # The resumer enters under its own door, subject, actor and turn; the continuation runs under the
    # park's captured context, its door ``continuation`` and its turn the resumer's.
    resumer = StateContext(
        door="api:tools",
        candidates=SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pA", "thread": "tB"}),
        thread=None,
        actor="u-2",
        turn_id="t-2",
    )
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(resumer):
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 1})], start=None, extras={}
        )
    resumed = visit_state_context().model_copy(
        update={"door": continuation_frame.CONTINUATION_DOOR.name, "turn_id": "t-2"}
    )
    assert outcome.result["state_context_received"] == resumed.model_dump(mode="json")


async def test_inline_resume_reparks_user_only(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "repark_user", "new_id": "u9"})],
            start=None,
            extras={},
        )
    assert outcome.action == "resumed"
    assert outcome.kind == "parked"
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_id == "u9"


async def test_inline_resume_returns_buffered_partitions_by_to(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    # The still-open siblings of the step: one caller ask, one user ask.
    await store.add(fake_redis, _caller_park(store, "r1", gid="g1"), idle_ttl=86400, to="caller")
    await store.add(
        fake_redis, _caller_park(store, "r2", gid="g1", to="user", fmt=AnswerFormat.TEXT), idle_ttl=86400, to="user"
    )
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "buffered", "remaining": ["r1", "r2"]})],
            start=None,
            extras={},
        )
    assert outcome.kind == "asks"
    assert [entry.id for entry in outcome.asks] == ["r1"]  # only the caller sibling surfaces


async def test_inline_resume_buffered_sentinels_carry_the_latest_open_deadline(store, fake_redis):
    # The re-park sentinel over the still-open siblings carries the latest of their stored
    # deadlines, so a caller re-parking on it can bound its own park.
    now = datetime.now(UTC)
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    await store.add(
        fake_redis, _caller_park(store, "r1", expiry_at=now + timedelta(hours=3)), idle_ttl=86400, to="caller"
    )
    await store.add(
        fake_redis,
        _caller_park(store, "r2", to="user", fmt=AnswerFormat.TEXT, expiry_at=now + timedelta(minutes=20)),
        idle_ttl=86400,
        to="user",
    )
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "buffered", "remaining": ["r1", "r2"]})],
            start=None,
            extras={},
        )
    assert outcome.kind == "asks"
    assert outcome.suspended is not None
    assert outcome.suspended.expiry_at == now + timedelta(hours=3)


async def test_inline_resume_buffered_user_only_sentinel_carries_the_latest_deadline(store, fake_redis):
    now = datetime.now(UTC)
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    for iid, minutes in (("u1", 90), ("u2", 40)):
        await store.add(
            fake_redis,
            _caller_park(store, iid, to="user", fmt=AnswerFormat.TEXT, expiry_at=now + timedelta(minutes=minutes)),
            idle_ttl=86400,
            to="user",
        )
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "buffered", "remaining": ["u1", "u2"]})],
            start=None,
            extras={},
        )
    assert outcome.kind == "parked"
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_ids == ["u1", "u2"]
    assert outcome.suspended.expiry_at == now + timedelta(minutes=90)


async def test_inline_resume_buffered_names_a_sibling_whose_own_resume_already_ended(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    await store.add(fake_redis, _caller_park(store, "u1", to="user", fmt=AnswerFormat.TEXT), idle_ttl=86400, to="user")
    answered = InteractionResponse(interaction_id="u1", answer="yes", answered_by="p-1", answered_at=datetime.now(UTC))
    assert await store.record_answer(
        fake_redis, answered, "g1", 60, continuation_horizon=86400, continuation_first_attempt_at_ms=0
    )
    await store.clear_continuation_due(fake_redis, "u1")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "buffered", "remaining": ["u1"]})],
            start=None,
            extras={},
        )
    assert outcome.kind == "parked"
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_ids == ["u1"]
    assert outcome.suspended.resume_owner == "resume_tool"


_CHAINED = "tai42:chained-park:held"


async def _buffered(store, fake_redis, *remaining: str, **reported: str) -> SuspendedInteraction:
    """The sentinel of a resume that left ``remaining`` open and ``reported`` what its driver keeps of the step."""
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    payload = {"kind": "buffered", "remaining": list(remaining), **reported}
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload=payload)], start=None, extras={}
        )
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_ids == list(remaining)
    return outcome.suspended


async def test_a_step_that_waits_with_nothing_to_answer_now_is_told_so_with_its_deadline(store, fake_redis):
    reported = datetime.now(UTC) + timedelta(hours=3)
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    payload = {"kind": "buffered", "remaining": [], "owner": "held_resume", "expiry_at": reported.isoformat()}

    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload=payload)], start=None, extras={}
        )

    waits = ResumeBuffered(resume_owner="held_resume", expiry_at=reported)
    assert (outcome.kind, outcome.suspended, outcome.asks) == ("parked", waits, [])
    answer = visit_module.run_answer(outcome)
    assert answer == RunParkedAnswer(suspended=waits)
    assert RunParkedAnswer.model_validate_json(answer.model_dump_json()) == answer


async def test_a_resume_that_has_no_end_to_deliver_comes_to_nothing(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "handed_off"})],
            start=None,
            extras={},
            receives_outcome=False,
        )
    assert (outcome.action, outcome.kind, outcome.suspended) == ("resumed", "none", None)
    assert visit_module.run_answer(outcome) == RunNoneAnswer()


@pytest.mark.parametrize("to", ["caller", "user"])
@pytest.mark.parametrize(("hours", "latest"), [(1, "reported"), (5, "stored")])
async def test_a_step_left_with_a_question_too_stands_to_the_later_deadline_under_the_reported_owner(
    store, fake_redis, to: Literal["caller", "user"], hours: int, latest: str
):
    reported, stored = datetime.now(UTC) + timedelta(hours=3), datetime.now(UTC) + timedelta(hours=hours)
    asked = _caller_park(store, "q1", to=to, fmt=AnswerFormat.TEXT, expiry_at=stored)
    await store.add(fake_redis, asked, idle_ttl=86400, to=to)

    sentinel = await _buffered(store, fake_redis, "q1", owner="held_resume", expiry_at=reported.isoformat())

    assert sentinel.resume_owner == "held_resume"
    assert sentinel.expiry_at == {"reported": reported, "stored": stored}[latest]


async def test_a_step_whose_driver_reports_nothing_stands_as_its_open_question_is_stored(store, fake_redis):
    stored = datetime.now(UTC) + timedelta(hours=2)
    asked = _caller_park(store, "q1", to="user", fmt=AnswerFormat.TEXT, expiry_at=stored)
    await store.add(fake_redis, asked, idle_ttl=86400, to="user")

    sentinel = await _buffered(store, fake_redis, "q1")

    assert (sentinel.resume_owner, sentinel.expiry_at) == ("resume_tool", stored)


async def _ask_behind(
    store, fake_redis, iid: str, *chain_keys: str, to: Literal["user", "caller"] = "caller", **asked
) -> None:
    """Store the question ``iid`` of a run nested under ``chain_keys``."""
    asked = {"gid": "nested", "fmt": AnswerFormat.TEXT, "owner": "nested_resume", **asked}
    await store.add(fake_redis, _caller_park(store, iid, to=to, chain_keys=chain_keys, **asked), idle_ttl=86400, to=to)


async def _parked_behind(driver: NeutralDriver, chained: str, *waits_on: str, hands_on: tuple[str, ...] = ()) -> None:
    """Park on ``driver`` the step of the call made under ``chained``, which waits on ``waits_on``."""
    await driver.index.persist(
        thread_id=chained,
        step=chained,
        entries={member: {"run": chained} for member in waits_on},
        expected=dict.fromkeys(waits_on),
        deadlines=dict.fromkeys(waits_on),
        entry_ttl=dict.fromkeys(waits_on, 1000),
        barrier_ttl=2000,
        waiter=Waiter(ChainedResume("held_deliver", chained, ()), None),
        under=chained,
        hands_on=hands_on,
    )


@pytest.mark.usefixtures("park_drivers_isolated")
@pytest.mark.parametrize("handed", [True, False], ids=["sent up at each level", "kept by the deeper holder"])
async def test_a_question_of_a_deeper_run_is_the_callers_where_every_run_on_its_way_hands_it_on(
    store, fake_redis, handed: bool
):
    deep = "tai42:chained-park:deep"
    held, deeper = neutral_driver("held_resume"), neutral_driver("nested_resume", namespace="nested:park")
    await _parked_behind(held, "tai42:chained-park:outer", "i1", "q1", _CHAINED, hands_on=(_CHAINED,))
    await _parked_behind(held, _CHAINED, "person", deep, hands_on=(deep,) if handed else ())
    await _parked_behind(deeper, deep, "deep")
    await _ask_behind(store, fake_redis, "deep", "tai42:chained-park:outer", _CHAINED, deep)
    await _ask_behind(store, fake_redis, "person", _CHAINED, to="user")
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    await store.add(fake_redis, _caller_park(store, "q1", to="user", fmt=AnswerFormat.TEXT), idle_ttl=86400, to="user")

    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "buffered", "remaining": ["q1", "person", "deep"]})],
            start=None,
            extras={},
        )

    assert outcome.kind == ("asks" if handed else "parked")
    assert [asked.id for asked in outcome.asks] == (["deep"] if handed else [])
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_id == "q1"
    assert outcome.suspended.interaction_ids == ["q1", "person", "deep"]
    assert outcome.suspended.caller_interaction_ids == (["deep"] if handed else [])
    assert outcome.suspended.resume_owner == "resume_tool"


async def test_inline_resume_reparks_a_new_caller_ask(store, fake_redis):
    # The resumed run re-parks by asking the CALLER again: the visit surfaces the new caller ask as an
    # ``asks`` outcome (distinct from a ``ResumeBuffered`` partial and from a user-only ``parked``).
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    # The new caller ask the resumed run re-asks, parked on the same run subject.
    await store.add(fake_redis, _caller_park(store, "c2", gid="g1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "repark_caller", "new_id": "c2"})],
            start=None,
            extras={},
        )
    assert outcome.action == "resumed"
    assert outcome.kind == "asks"
    assert [entry.id for entry in outcome.asks] == ["c2"]
    assert outcome.asks[0].to == "caller"
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.caller_interaction_ids == ["c2"]


async def test_inline_resume_repark_entries_read_where_the_resume_stored_them(store, fake_redis):
    # The park (i1) and the new caller ask it re-asks (c2) are indexed under subject A — their stored
    # ``continuation_state_context``, which the store derives the subject index from. The RESUMER
    # enters under a broader ambient subject B that includes A's key, so the resume's re-park is
    # stored on A's candidates while the visit normalises off B. The visit must still surface the
    # re-park's FULL entries — read where the resume stored them, not off the resumer's ambient
    # subject.
    b_candidates = SubjectCandidates(target_kind="agent", target_name="a", by_kind={"person": "pA", "thread": "tB"})
    b_context = StateContext(
        door="api:conversations-messages", candidates=b_candidates, thread=None, actor="u-2", turn_id="t-2"
    )
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    await store.add(fake_redis, _caller_park(store, "c2", gid="g1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(b_context):
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "repark_caller", "new_id": "c2"})],
            start=None,
            extras={},
        )
    assert outcome.kind == "asks"
    assert [entry.id for entry in outcome.asks] == ["c2"]
    assert outcome.asks[0].to == "caller"


async def test_cancel_one_and_resume_another_in_one_visit(store, fake_redis):
    # The README Part 5 "cancel + resume of another id" row: one visit tears down ``i1`` and drives
    # ``i2``'s continuation to a final — the cancel and the resume act on DIFFERENT ids of the run.
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    await store.add(fake_redis, _caller_park(store, "i2", gid="g1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=["i1"],
            resume=[ResumeItem(id="i2", payload={"value": 5})],
            start=None,
            extras={},
        )
    assert outcome.action == "resumed"
    assert outcome.cancelled == ["i1"]
    assert outcome.kind == "result"
    assert outcome.result["value"] == 5
    parked = {entry["id"] for entry in await store.list_parked_for(fake_redis, visit_candidates())}
    assert "i1" not in parked  # torn down
    assert "i2" not in parked  # resolved


async def test_resume_continuation_runs_without_the_door_binding(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 1})], start=None, extras={}
        )
    # The continuation dispatch carried NO door state binding (the binding is a START-only deposit).
    assert outcome.result["door_binding_present"] is False


async def test_a_live_resume_applies_the_updates_of_the_binding_under_the_run_it_names(store, fake_redis, monkeypatch):
    binding = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".thread_id"))])
    applied = []

    async def _apply(_app, *applied_over, idempotency_scope):
        applied.append((*applied_over, idempotency_scope))

    monkeypatch.setattr(run_completion, "apply_binding_updates", _apply)
    deferred = DeferredBinding(
        attaches=settled(binding), run_input={"x": 1}, door_id="door-1", run_delivery_id="rd-asker"
    )
    park = _caller_park(store, "i1", run_delivery_id="rd-answerer").model_copy(update={"deferred_binding": deferred})
    await store.add(fake_redis, park, idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 1})], start=None, extras={}
        )

    assert applied == [(settled(binding), {"x": 1}, outcome.result, "door-1", "rd-asker")]


# --- the effective (hidden-field-dropped) FORM answer ----------------------------------


async def test_form_resume_records_and_delivers_the_effective_answer(store, fake_redis):
    # A conditional FORM resumed via visit drops a field hidden by its ``visibleWhen`` predicate
    # (evaluated on the submitted values): the resumed run RECEIVES, and the store RECORDS, the
    # EFFECTIVE answer with the hidden field removed — exactly like the authenticated answer door.
    schema = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["a", "b"]},
            "detail": {"type": "string", "visibleWhen": {"field": "mode", "equals": "a"}},
        },
    }
    await store.add(
        fake_redis,
        _caller_park(store, "i1", fmt=AnswerFormat.FORM, format_payload={"schema": schema}),
        idle_ttl=86400,
        to="caller",
    )
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"mode": "b", "detail": "leftover"})],
            start=None,
            extras={},
        )
    # Delivered: the continuation received the effective answer (``detail`` hidden by mode="b" dropped).
    assert outcome.result["answer_received"] == {"mode": "b"}
    # Recorded: the stored answered-response carries the same effective answer, not the raw payload.
    delivered = await store.wait_for_reply(fake_redis, store.reply_key("i1"), timeout_seconds=1, grace_seconds=5)
    assert delivered is not None
    assert delivered.answer == {"mode": "b"}
    assert delivered.answered_by == "system:caller"


async def test_form_resume_reads_a_clock_time_in_the_questions_zone(store, fake_redis):
    schema = {"type": "object", "properties": {"at": {"type": "string", "format": "date-time"}}}
    park = _caller_park(store, "i1", fmt=AnswerFormat.FORM, format_payload={"schema": schema})
    request = park.model_copy(update={"time_zone": "Europe/Paris"})
    await store.add(fake_redis, request, idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"at": "2026-07-15T09:30"})],
            start=None,
            extras={},
        )
    assert outcome.result["answer_received"] == {"at": "2026-07-15T09:30:00+02:00"}


# --- the resumed-interaction record note -----------------------------------------------


async def test_a_resumed_id_is_noted_on_the_ambient_record(store, fake_redis):
    # A successfully claimed and driven resume appends its interaction id to the ambient
    # run record's resumed-interaction collector.
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        with collect_resumed_interactions() as resumed:
            await visit_module.visit(
                target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 1})], start=None, extras={}
            )
    assert resumed == ["i1"]


@pytest.mark.parametrize(
    ("kind", "raised"), [("park_failed", RunTerminalFailed), ("boom", RuntimeError)], ids=["failed-end", "plain-raise"]
)
async def test_a_resumed_id_is_noted_though_the_resumed_run_raises(store, fake_redis, kind, raised):
    await store.add(fake_redis, _caller_park(store, "i1", run_delivery_id="rid-1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        with collect_resumed_interactions() as resumed, pytest.raises(raised):
            await visit_module.visit(
                target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"kind": kind})], start=None, extras={}
            )
    assert resumed == ["i1"]


# --- the park turn's held outcome writes ------------------------------------------


@pytest.fixture
def due_at_settle() -> list[bool]:
    """Whether the park's continuation-due record still stood at each move or finish of its held writes."""
    return []


@pytest.fixture
def rekeys(monkeypatch, store, fake_redis, due_at_settle) -> list[tuple[str, str, list[str]]]:
    moved: list[tuple[str, str, list[str]]] = []

    async def _rekey(from_turn: str, to_turn: str, subject_keys: Sequence[str]) -> int:
        due_at_settle.append(await _due_present(store, fake_redis, "i1"))
        moved.append((from_turn, to_turn, list(subject_keys)))
        return 1

    monkeypatch.setattr(park_turn_writes, "rekey_outcome_writes", _rekey)
    return moved


@pytest.fixture
def unmade(monkeypatch, store, fake_redis, due_at_settle) -> list[str]:
    finished: list[str] = []

    async def _unmade(turn_id: str) -> int:
        due_at_settle.append(await _due_present(store, fake_redis, "i1"))
        finished.append(turn_id)
        return 1

    monkeypatch.setattr(park_turn_writes, "finish_outcome_writes_unmade", _unmade)
    return finished


@pytest.fixture
def driven_turns(monkeypatch) -> list[str | None]:
    """The turn each resumed drive runs under, the one its held writes are keyed by."""
    turns: list[str | None] = []
    run = continuation_module._run_continuation

    async def _run(*args, **kwargs):
        drive_context = current_state_context()
        turns.append(drive_context.turn_id if drive_context is not None else None)
        return await run(*args, **kwargs)

    monkeypatch.setattr(continuation_module, "_run_continuation", _run)
    return turns


def _fail_due_clear_once(monkeypatch) -> None:
    """Make the next clear of a continuation-due record raise, standing in for a death before it."""
    clear = InteractionStore.clear_continuation_due
    failed: list[bool] = []

    async def _clear(self: InteractionStore, r, interaction_id: str) -> None:
        if not failed:
            failed.append(True)
            raise ConnectionError("interactions store down")
        await clear(self, r, interaction_id)

    monkeypatch.setattr(InteractionStore, "clear_continuation_due", _clear)


async def _redeliver(store: InteractionStore, fake_redis, iid: str) -> None:
    """Run the reaper's redelivery of ``iid``'s standing continuation-due record to its end."""
    due = await store.claim_continuation_retry(fake_redis, iid, datetime.now(UTC) + timedelta(days=1), 1000, 10000)
    assert isinstance(due, ContinuationDue)
    continuation_dispatch_module.redeliver_continuation(store, due)
    await poll_until(lambda: all(task.done() for task in continuation_dispatch_module._CONTINUATION_TASKS))
    await asyncio.sleep(0)


async def test_a_resume_from_another_turn_moves_the_park_turns_held_writes_to_it(
    store, fake_redis, rekeys, unmade, driven_turns, due_at_settle
):
    resumer = StateContext(
        door="api:conversations-messages", candidates=visit_candidates(), thread=None, actor="u-2", turn_id="t-2"
    )
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(resumer):
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 1})], start=None, extras={}
        )
    assert outcome.kind == "result"
    assert rekeys == [("t-1", "t-2", subject_keys_of(visit_candidates()))]
    assert unmade == []
    assert driven_turns == ["t-2"]
    # The move follows the clear of the due record, which names the park's context as the re-drive.
    assert due_at_settle == [False]


async def test_a_resume_from_the_park_turn_itself_moves_nothing(store, fake_redis, rekeys, unmade, driven_turns):
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 1})], start=None, extras={}
        )
    assert rekeys == []
    assert unmade == []
    assert driven_turns == ["t-1"]


async def test_a_resume_from_outside_a_turn_finishes_the_park_turns_held_writes_unmade(
    store, fake_redis, rekeys, unmade, driven_turns, due_at_settle
):
    # The resumed run's reply lands no conversation record, so it never has a delivery status:
    # what the park turn held for its reply is finished unmade once the due record is cleared, and
    # the drive holds nothing under a turn that never lands.
    no_turn = StateContext(door="api:tools", candidates=visit_candidates(), thread=None, actor="u-2")
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(no_turn):
        await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 1})], start=None, extras={}
        )
    assert rekeys == []
    assert unmade == ["t-1"]
    assert driven_turns == [None]
    assert due_at_settle == [False]


async def test_a_resume_under_no_state_context_finishes_the_park_turn_and_drives_under_no_turn(
    store, fake_redis, rekeys, unmade, driven_turns, due_at_settle
):
    # A live receiver resuming with no state context of its own: no record lands under the park turn,
    # so what it held is finished unmade, and the drive holds nothing under a turn that never lands.
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with _app_under_no_context():
        await visit_module._resume_one(store, None, ResumeItem(id="i1", payload={"value": 1}), True, {"value": 1}, None)
    assert rekeys == []
    assert unmade == ["t-1"]
    assert driven_turns == [None]
    assert due_at_settle == [False]


async def test_a_receiverless_turnless_resume_leaves_the_park_turns_writes_to_its_reply(
    store, fake_redis, rekeys, unmade, driven_turns
):
    # Without a receiver the run's own delivery lands its reply under the park turn, whose landing
    # settles what it held: nothing is moved or finished, and the drive holds under that same turn.
    no_turn = StateContext(door="api:tools", candidates=visit_candidates(), thread=None, actor="u-2")
    await store.add(fake_redis, _caller_park(store, "i1", run_delivery_id="rid-1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(no_turn):
        await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"value": 1})],
            start=None,
            extras={},
            receives_outcome=False,
        )
    assert rekeys == []
    assert unmade == []
    assert driven_turns == ["t-1"]


async def test_a_hook_resume_drives_under_the_parks_own_context(store, fake_redis, monkeypatch, rekeys, unmade):
    # With no database the drive opens no runs-index row, so its context names no run.
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    # A hook door resumes under its own door and no turn; the run's reply is its own delivery under
    # the park turn, so the drive holds its outcome writes on that turn, under the ``continuation``
    # door, and a re-park records that same context.
    hook = StateContext(door="hook", candidates=visit_candidates(), thread=None, actor=None)
    await store.add(fake_redis, _caller_park(store, "i1", run_delivery_id="rid-1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(hook):
        await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "outcome_context"})],
            start=None,
            extras={},
            receives_outcome=False,
        )
    assert rekeys == []
    assert unmade == []
    (finished,) = [e for e in await store.list_parked_for(fake_redis, visit_candidates()) if e["status"] == "finished"]
    assert finished["result"]["held_turn"] == "t-1"
    assert finished["result"]["held_door"] == continuation_frame.CONTINUATION_DOOR.name
    resumed = visit_state_context().model_copy(update={"door": continuation_frame.CONTINUATION_DOOR.name})
    assert finished["result"]["repark_context"] == resumed.model_dump(mode="json")


async def test_a_failed_move_after_the_due_is_cleared_raises_to_the_receiver(
    store, fake_redis, monkeypatch, driven_turns
):
    due_at_move: list[bool] = []

    async def _rekey(from_turn: str, to_turn: str, subject_keys: Sequence[str]) -> int:
        due_at_move.append(await _due_present(store, fake_redis, "i1"))
        raise ConnectionError("states store down")

    monkeypatch.setattr(park_turn_writes, "rekey_outcome_writes", _rekey)
    resumer = StateContext(
        door="api:conversations-messages", candidates=visit_candidates(), thread=None, actor="u-2", turn_id="t-2"
    )
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(resumer):
        with pytest.raises(ConnectionError, match="states store down"):
            await visit_module.visit(
                target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 1})], start=None, extras={}
            )
    assert driven_turns == ["t-2"]
    assert due_at_move == [False]
    assert not await _due_present(store, fake_redis, "i1")


async def test_a_live_resume_whose_due_clear_fails_leaves_the_park_turns_writes_to_the_reaper(
    store, fake_redis, monkeypatch, rekeys, unmade
):
    resumer = StateContext(
        door="api:conversations-messages", candidates=visit_candidates(), thread=None, actor="u-2", turn_id="t-2"
    )
    # The due record still names the park's own context as the run's re-drive, so the park turn's
    # held writes stay where that re-drive's reply lands: under the park turn.
    _fail_due_clear_once(monkeypatch)
    await store.add(
        fake_redis,
        _caller_park(store, "i1", run_delivery_id="rid-1"),
        idle_ttl=86400,
        to="caller",
        run_delivery_id="rid-1",
    )
    async with resume_tool_app(resumer):
        with pytest.raises(ConnectionError, match="interactions store down"):
            await visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id="i1", payload={"kind": "outcome_context"})],
                start=None,
                extras={},
            )
        assert rekeys == []
        assert unmade == []
        assert await _due_present(store, fake_redis, "i1")

        await _redeliver(store, fake_redis, "i1")

    (finished,) = [e for e in await store.list_parked_for(fake_redis, visit_candidates()) if e["status"] == "finished"]
    assert finished["result"]["held_turn"] == "t-1"
    assert finished["result"]["held_door"] == continuation_frame.CONTINUATION_DOOR.name
    assert rekeys == []
    assert unmade == []
    assert not await _due_present(store, fake_redis, "i1")


async def test_a_live_resume_that_raises_leaves_its_record_due_now_and_the_park_turns_writes_to_the_reaper(
    store, fake_redis, rekeys, unmade
):
    # The resumer has no turn, so the run's write on the reply's outcome raises inside the drive: the end is not
    # recorded, the receiver reads the raise, and the record is made due at once for a delivery with no receiver.
    resumer = StateContext(door="api:tools", candidates=visit_candidates(), thread=None, actor="u-2")
    await store.add(
        fake_redis,
        _caller_park(store, "i1", run_delivery_id="rid-1"),
        idle_ttl=86400,
        to="caller",
        run_delivery_id="rid-1",
    )
    async with resume_tool_app(resumer):
        with pytest.raises(OutcomeWriteRefusedError):
            await visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id="i1", payload={"kind": "outcome_context"})],
                start=None,
                extras={},
            )
        assert rekeys == []
        assert unmade == []
        assert await _due_present(store, fake_redis, "i1")
        assert await fake_redis.zscore(store.continuation_due_index_key, "i1") <= now_ms()

        await _redeliver(store, fake_redis, "i1")

    (finished,) = [e for e in await store.list_parked_for(fake_redis, visit_candidates()) if e["status"] == "finished"]
    assert finished["result"]["held_turn"] == "t-1"
    assert rekeys == []
    assert not await _due_present(store, fake_redis, "i1")


async def test_a_live_repark_moves_the_park_turns_held_writes_after_the_due_is_cleared(
    store, fake_redis, rekeys, unmade, due_at_settle
):
    resumer = StateContext(
        door="api:conversations-messages", candidates=visit_candidates(), thread=None, actor="u-2", turn_id="t-2"
    )
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    await store.add(fake_redis, _caller_park(store, "c2", gid="g1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(resumer):
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "repark_caller", "new_id": "c2"})],
            start=None,
            extras={},
        )
    assert outcome.kind == "asks"
    assert rekeys == [("t-1", "t-2", subject_keys_of(visit_candidates()))]
    assert unmade == []
    assert due_at_settle == [False]


async def test_a_live_raise_keeps_the_park_turns_held_writes_for_the_delivery_made_due_now(
    store, fake_redis, rekeys, unmade
):
    resumer = StateContext(
        door="api:conversations-messages", candidates=visit_candidates(), thread=None, actor="u-2", turn_id="t-2"
    )
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(resumer):
        with pytest.raises(RuntimeError, match="resume drive blew up"):
            await visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id="i1", payload={"kind": "boom"})],
                start=None,
                extras={},
            )
    assert rekeys == []
    assert unmade == []
    assert await _due_present(store, fake_redis, "i1")


async def test_a_live_failed_terminal_moves_the_park_turns_held_writes_after_the_due_is_cleared(
    store, fake_redis, rekeys, unmade, due_at_settle
):
    resumer = StateContext(
        door="api:conversations-messages", candidates=visit_candidates(), thread=None, actor="u-2", turn_id="t-2"
    )
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(resumer):
        with pytest.raises(RunTerminalFailed):
            await visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id="i1", payload={"kind": "park_failed", "reason": "aborted"})],
                start=None,
                extras={},
            )
    assert rekeys == [("t-1", "t-2", subject_keys_of(visit_candidates()))]
    assert unmade == []
    assert due_at_settle == [False]
    assert not await _due_present(store, fake_redis, "i1")


async def test_a_live_drive_of_a_run_taken_down_mid_drive_settles_after_the_due_is_cleared(
    store, fake_redis, monkeypatch, rekeys, unmade, due_at_settle
):
    # The kill finishes the park turn's held writes unmade first; the drive is then refused, and the
    # live arm still settles after the clear (moving whatever the park turn holds, nothing here).
    async def _taken_down_mid_drive(*args, **kwargs):
        await park_turn_writes.finish_turn_writes_unmade("t-1")
        raise ParkRunTakenDownError("resume of 'i1' refused: its run was taken down")

    monkeypatch.setattr(continuation_module, "_run_continuation", _taken_down_mid_drive)
    resumer = StateContext(
        door="api:conversations-messages", candidates=visit_candidates(), thread=None, actor="u-2", turn_id="t-2"
    )
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app(resumer):
        with pytest.raises(ParkRunTakenDownError):
            await visit_module.visit(
                target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload={"value": 1})], start=None, extras={}
            )
    assert unmade == ["t-1"]
    assert rekeys == [("t-1", "t-2", subject_keys_of(visit_candidates()))]
    assert due_at_settle == [True, False]
    assert not await _due_present(store, fake_redis, "i1")


# --- the receives_outcome delivery split -----------------------------------------


async def test_receiverless_resume_subject_tracks_the_terminal(store, fake_redis):
    # A hook/schedule resume of a caller ask: no live receiver, so the chokepoint subject-tracks
    # the terminal (no address on the run) rather than returning it inline.
    await store.add(fake_redis, _caller_park(store, "i1", run_delivery_id="rid-1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"value": 7})],
            start=None,
            extras={},
            receives_outcome=False,
        )
    assert outcome.action == "resumed"
    assert outcome.kind == "none"  # nothing returned inline
    # The terminal waits on the subject under the run's completion id, for the next caller run to take.
    entries = await store.list_parked_for(fake_redis, visit_candidates())
    finished = [e for e in entries if e["status"] == "finished"]
    assert len(finished) == 1
    assert finished[0]["result"]["value"] == 7
    assert finished[0]["result"]["status"] == "success"


# --- a raise that leaves the answer to be delivered again -----------------------


async def test_plain_raise_with_receiver_makes_the_record_due_now_and_propagates(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        with pytest.raises(RuntimeError, match="resume drive blew up"):
            await visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id="i1", payload={"kind": "boom"})],
                start=None,
                extras={},
            )
    # The receiver reads the raise; the end was not recorded, so the answer is delivered again with no receiver.
    assert await _due_present(store, fake_redis, "i1")
    assert await fake_redis.zscore(store.continuation_due_index_key, "i1") <= now_ms()


@pytest.mark.parametrize("receives_outcome", [True, False], ids=["receiver", "receiver-less"])
async def test_a_cancelled_drives_record_is_due_now_with_a_receiver_alone_and_the_cancel_goes_on(
    store, fake_redis, monkeypatch, receives_outcome: bool
):
    await store.add(fake_redis, _caller_park(store, "i1", run_delivery_id="rid-1"), idle_ttl=86400, to="caller")
    driving = asyncio.Event()

    async def _held(*_arguments: Any, **_named: Any) -> Any:
        driving.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(continuation_module, "_run_continuation", _held)
    async with resume_tool_app():
        before = now_ms()
        visiting = asyncio.create_task(
            visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id="i1", payload="go")],
                start=None,
                extras={},
                receives_outcome=receives_outcome,
            )
        )
        await wait_reached(driving, "the resume's drive")
        visiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await visiting

    assert await _due_present(store, fake_redis, "i1")
    due_at = await fake_redis.zscore(store.continuation_due_index_key, "i1")
    if receives_outcome:
        assert due_at <= now_ms()
    else:
        assert due_at >= before + _CLAIM_DELAY_MS


async def test_a_plain_raise_with_no_receiver_leaves_the_record_at_its_own_time_and_propagates(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1", run_delivery_id="rid-1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        before = now_ms()
        with pytest.raises(RuntimeError, match="resume drive blew up"):
            await visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id="i1", payload={"kind": "boom"})],
                start=None,
                extras={},
                receives_outcome=False,
            )
    assert await _due_present(store, fake_redis, "i1")
    assert await fake_redis.zscore(store.continuation_due_index_key, "i1") >= before + _CLAIM_DELAY_MS


async def test_park_resume_failed_delivers_failed(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1", run_delivery_id="rid-1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"kind": "park_failed", "reason": "aborted"})],
            start=None,
            extras={},
            receives_outcome=False,
        )
    assert outcome.action == "resumed"
    # A failed terminal is subject-tracked FAILED and the due record is cleared (no redelivery).
    assert not await _due_present(store, fake_redis, "i1")
    entries = await store.list_parked_for(fake_redis, visit_candidates())
    failed = [e for e in entries if e["status"] == "failed"]
    assert len(failed) == 1


# --- undeclared extras ------------------------------------------------------------


async def test_undeclared_extras_key_raises_before_start(store):
    async def _start(extras):
        raise AssertionError("start must not run when an extras key is undeclared")

    async with resume_tool_app():
        with pytest.raises(UndeclaredExtrasKeyError):
            await visit_module.visit(
                target_name="extras_target", cancel=[], resume=[], start=_start, extras={"undeclared": 1}
            )


async def test_declared_extras_key_is_accepted(store):
    async def _start(extras):
        return dict(extras)

    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="extras_target", cancel=[], resume=[], start=_start, extras={"declared": 5}
        )
    assert outcome.kind == "result"
    assert outcome.result == {"declared": 5}


# --- the server-side submitted check on the caller-resume door --------------------------
#
# A caller-resume records an answer, so the resume of a reacting FORM declaring ``submitted``
# runs that handler through ``enforce_submitted_check`` in the visit's pre-check phase, BEFORE
# anything is cancelled or resumed. A handler returning per-field errors refuses the WHOLE
# visit (``VisitRequestError`` rule ``submitted_rejected``) with nothing resolved; a clean
# handler lets the resume drive to its terminal. The reaction chokepoint reads its own module
# seams, so the test wires its store to the same fake and stubs the handler run.

_SUBMITTED_SCHEMA = {"type": "object", "properties": {"slot": {"type": "string", "enum": ["9am", "10am"]}}}
_SUBMITTED_REACTIONS = {"submitted": True, "choices": ["slot"]}


def _reacting_caller_park(store: InteractionStore, iid: str, *, reactions: dict, schema: dict) -> InteractionRequest:
    now = datetime.now(UTC)
    expiry = now + timedelta(minutes=60)
    return InteractionRequest(
        interaction_id=iid,
        group_id="g1",
        question="?",
        answer_format=AnswerFormat.FORM,
        format_payload={"schema": schema, "reactions": reactions},
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        to="caller",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        continuation_state_context=visit_state_context(),
        expiry_at=expiry,
        reaction_tool="react_tool",
    )


def _wire_submitted(monkeypatch, fake_client_ctx, *, returns, captured) -> None:
    # The reaction chokepoint reads its own module seams; its settings default to the SAME
    # key_prefix/redis the ``store`` fixture resolves, so react's store is the same fake.
    for module in (reaction_module, reaction_failed):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", InteractionsSettings)
    monkeypatch.setattr(reaction_module, "interactions_store_configured", lambda: True)

    async def _run(**kwargs):
        captured.update(kwargs)
        return returns

    monkeypatch.setattr(reaction_module, "_run_reaction", _run)


async def test_caller_resume_submitted_rejection_refuses_the_visit(store, fake_redis, fake_client_ctx, monkeypatch):
    captured: dict = {}
    _wire_submitted(monkeypatch, fake_client_ctx, returns={"errors": {"slot": "taken"}}, captured=captured)
    await store.add(
        fake_redis,
        _reacting_caller_park(store, "i1", reactions=_SUBMITTED_REACTIONS, schema=_SUBMITTED_SCHEMA),
        idle_ttl=86400,
        to="caller",
    )
    async with resume_tool_app():
        with pytest.raises(VisitRequestError) as exc:
            await visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id="i1", payload={"slot": "9am"})],
                start=None,
                extras={},
            )
    assert exc.value.rule == "submitted_rejected"
    # The server RAN the submit check with the resume answer, on the submitted event.
    assert captured["event"] == {"kind": "submitted"}
    assert captured["values"] == {"slot": "9am"}
    # Nothing resolved: the caller ask stays pending (the pre-check refused before cancel/resume).
    # If the enforcement were removed the resume would claim and drive, resolving the ask — these
    # assertions would fail.
    state = await store.get_state(fake_redis, "i1")
    assert state is not None
    assert state.status == "pending"
    assert state.response is None


async def test_caller_resume_submitted_clean_resolves(store, fake_redis, fake_client_ctx, monkeypatch):
    captured: dict = {}
    _wire_submitted(monkeypatch, fake_client_ctx, returns={}, captured=captured)
    await store.add(
        fake_redis,
        _reacting_caller_park(store, "i1", reactions=_SUBMITTED_REACTIONS, schema=_SUBMITTED_SCHEMA),
        idle_ttl=86400,
        to="caller",
    )
    async with resume_tool_app():
        outcome = await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload={"slot": "9am"})],
            start=None,
            extras={},
        )
    assert outcome.action == "resumed"
    assert outcome.kind == "result"
    # The clean check let the resume drive to its terminal with the effective answer delivered.
    assert outcome.result["answer_received"] == {"slot": "9am"}
    assert captured["event"] == {"kind": "submitted"}  # the server RAN the submit check here too


async def test_a_caller_resume_whose_submit_check_gives_an_invalid_update_shows_no_value_at_its_door(
    store, fake_redis, fake_client_ctx, monkeypatch, caplog
):
    typed = "typed-by-a-person"
    _wire_submitted(monkeypatch, fake_client_ctx, returns={"values": {"slot": [typed]}}, captured={})
    await store.add(
        fake_redis,
        _reacting_caller_park(store, "i1", reactions=_SUBMITTED_REACTIONS, schema=_SUBMITTED_SCHEMA),
        idle_ttl=86400,
        to="caller",
    )
    resume = {
        "title": "interactions",
        "module": "tai42_skeleton.tools.builtin.interactions",
        "include": ["resume_parked"],
    }
    subject = StateSubject(target_kind="agent", target_name="a", kind="person", key="pA")
    async with instance.app.app_context(Manifest.model_validate({"tools": [resume]})):
        with state_context(visit_state_context()), pytest.raises(OperationFailedError) as answered:
            await tools_ops.run_tool("resume_parked", {"interaction_id": "i1", "payload": {"slot": typed}}, subject)

    misfit = "reaction update values are not of the type of fields ['slot']"
    assert misfit in answered.value.message
    assert typed not in answered.value.message
    # The door logs the failure with its traceback.
    assert "run-tool 'resume_parked' raised during execution" in caplog.text
    assert misfit in caplog.text
    assert typed not in caplog.text
