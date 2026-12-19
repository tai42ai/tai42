"""The shared visit's INLINE resume drive — a REAL continuation tool through ``run_tool``.

Every resume drives the registered ``resume_tool`` face through the platform's ``run_tool`` and the
one delivery chokepoint (``drive_and_deliver``), never a fake handed the object directly. Covers:
the resume return shapes (final / re-park / ``ResumeBuffered``), the ``receives_outcome`` delivery
split (a live receiver takes the outcome inline vs a receiver-less resume subject-tracks it), the
two plain-raise arms, a ``RunTerminalFailed`` FAILED delivery, that a resume continuation
runs WITHOUT the door's state binding, and the undeclared-extras pre-check.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from tai42_contract.interactions import (
    AnswerFormat,
    CallerAskLanding,
    InteractionRequest,
    ParkRunTakenDownError,
    ResumeItem,
    RunTerminalFailed,
    UndeclaredExtrasKeyError,
    VisitRequestError,
    current_caller_ask_landing,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    door_caller_ask_landing,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_kit.time_testing import poll_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app import instance
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_dispatch as continuation_dispatch_module
from tai42_skeleton.interactions import continuation_frame, park_turn_writes
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import reaction as reaction_module
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import ContinuationDue, InteractionStore
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.runs.chokepoint import collect_resumed_interactions
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.outbox.keys import subject_keys_of

from .._fakes.mcp_surface import clean_server, remove_every_surface_tool
from .._interactions_store import configure_interactions_store
from ._continuation_support import bind_no_identity, resume_tool_app, visit_candidates, visit_state_context

_MOD = "tests.app._fixtures.resume_tool"
_AGENT_MOD = "tests.fixtures.extras_agent"

pytestmark = pytest.mark.usefixtures(clean_server.__name__)


def _caller_park(
    store: InteractionStore,
    iid: str,
    *,
    gid: str = "g1",
    to: str = "caller",
    fmt: AnswerFormat = AnswerFormat.FREE,
    format_payload: dict | None = None,
    run_delivery_id: str | None = None,
    expiry_at: datetime | None = None,
    caller_ask_landing: CallerAskLanding | None = None,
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
        to=to,  # type: ignore[arg-type]
        continuation_tool="resume_tool",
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
    monkeypatch.setattr(visit_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(visit_module, "interactions_store_configured", lambda: True)
    monkeypatch.setattr(continuation_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_module, "interactions_settings", lambda: settings)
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


@asynccontextmanager
async def _agent_app():
    """A tool app that ALSO registers the ``extras_agent`` agent, for the agent-target extras check."""
    await remove_every_surface_tool()
    manifest = Manifest.model_validate(
        {
            "tools": [{"title": "resume", "module": _MOD}],
            "agents": [{"title": "agents", "module": _AGENT_MOD, "include": ["extras_agent"]}],
        }
    )
    async with instance.app.app_context(manifest):
        with state_context(visit_state_context()):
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


async def test_an_inline_resume_runs_as_the_parks_run_under_the_continuation_door(store, fake_redis):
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
    assert outcome.suspended is not None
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
    assert outcome.suspended is not None
    assert outcome.suspended.interaction_ids == ["u1", "u2"]
    assert outcome.suspended.expiry_at == now + timedelta(minutes=90)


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
    assert outcome.suspended is not None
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


async def test_a_hook_resume_drives_under_the_parks_own_context(store, fake_redis, rekeys, unmade):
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


@pytest.mark.parametrize(
    "resumer",
    [
        StateContext(
            door="api:conversations-messages", candidates=visit_candidates(), thread=None, actor="u-2", turn_id="t-2"
        ),
        StateContext(door="api:tools", candidates=visit_candidates(), thread=None, actor="u-2"),
    ],
    ids=["another-turn", "no-turn"],
)
async def test_a_live_resume_whose_due_clear_fails_leaves_the_park_turns_writes_to_the_reaper(
    store, fake_redis, monkeypatch, rekeys, unmade, resumer
):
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


async def test_a_live_raise_moves_the_park_turns_held_writes_after_the_due_is_cleared(
    store, fake_redis, rekeys, unmade, due_at_settle
):
    # The resumer's turn lands an error record, which finishes what it then holds unmade.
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
    assert rekeys == [("t-1", "t-2", subject_keys_of(visit_candidates()))]
    assert unmade == []
    assert due_at_settle == [False]
    assert not await _due_present(store, fake_redis, "i1")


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


# --- the two plain-raise arms ---------------------------------------------------


async def test_plain_raise_with_receiver_clears_due_and_propagates(store, fake_redis):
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
    assert not await _due_present(store, fake_redis, "i1")  # a live receiver owns the failure: due cleared


async def test_plain_raise_receiverless_keeps_due_for_the_reaper(store, fake_redis):
    await store.add(fake_redis, _caller_park(store, "i1", run_delivery_id="rid-1"), idle_ttl=86400, to="caller")
    async with resume_tool_app():
        with pytest.raises(RuntimeError, match="resume drive blew up"):
            await visit_module.visit(
                target_name="t",
                cancel=[],
                resume=[ResumeItem(id="i1", payload={"kind": "boom"})],
                start=None,
                extras={},
                receives_outcome=False,
            )
    assert await _due_present(store, fake_redis, "i1")  # no receiver: the record is KEPT so the reaper redelivers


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


async def test_agent_target_undeclared_extras_key_raises_before_start(store):
    # An AGENT target declares its keys through its ``extras_keys`` class attribute; an undeclared
    # key is refused by the same pre-check, before the start runs.
    async def _start(extras):
        raise AssertionError("start must not run when an agent extras key is undeclared")

    async with _agent_app():
        with pytest.raises(UndeclaredExtrasKeyError):
            await visit_module.visit(
                target_name="extras_agent", cancel=[], resume=[], start=_start, extras={"undeclared": 1}
            )


async def test_agent_target_declared_extras_key_is_accepted(store):
    # The key the agent declares through ``extras_keys`` passes the pre-check and the start runs.
    async def _start(extras):
        return dict(extras)

    async with _agent_app():
        outcome = await visit_module.visit(
            target_name="extras_agent", cancel=[], resume=[], start=_start, extras={"declared": 5}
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
    monkeypatch.setattr(reaction_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(reaction_module, "interactions_settings", InteractionsSettings)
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
