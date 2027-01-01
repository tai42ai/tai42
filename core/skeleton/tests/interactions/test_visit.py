"""The shared visit's pre-check, cancel, take, start and normalisation.

These cover the parts of the visit order that never drive a continuation: the structural
pre-check (every refusal raises with NOTHING cancelled and NOTHING resumed), the cancel and take
actions, the start-path normalisation, the door state-binding scoping, and the parked-run API
(:mod:`tai42_skeleton.interactions.parked_runs`) driven through them. The inline-resume drive
(a REAL continuation tool through ``run_tool``) is exercised in ``test_visit_resume.py``.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Literal

import pytest
from tai42_contract.interactions import (
    AnswerFormat,
    AnswerMismatchError,
    InteractionRequest,
    ParkableRunFailedError,
    ParkedEntryGoneError,
    ResumeItem,
    RunTerminalFailed,
    SuspendedInteraction,
    TakeItem,
    VisitAct,
    VisitRequestError,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.states.binding import StateAttach, StateBinding
from tai42_contract.template import TemplatedText
from tai42_contract.tools import current_tool_invocation
from tai42_kit.utils.state_context import state_context
from tests.tools._answer_cases import nested_lists

from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import continuation_due
from tai42_skeleton.interactions import delivery_ladder as delivery_ladder_module
from tai42_skeleton.interactions import parked_runs as parked_runs_module
from tai42_skeleton.interactions import visit as visit_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.interactions.store.writes_base import AskTo
from tai42_skeleton.runs.chokepoint import collect_resumed_interactions

from .._interactions_store import configure_interactions_store

_NON_FINITE = (math.nan, math.inf, -math.inf)


def _candidates(target_name: str = "a", **by_kind: str) -> SubjectCandidates:
    return SubjectCandidates(target_kind="agent", target_name=target_name, by_kind=dict(by_kind or {"person": "pA"}))


def _context(candidates: SubjectCandidates | None) -> StateContext:
    return StateContext(
        door="api:conversations-messages",
        candidates=candidates,
        thread=None,
        actor="u-1",
        turn_id="t-1",
        inbound_id="in-1",
    )


def _park(
    store: InteractionStore,
    iid: str,
    *,
    gid: str = "g1",
    fmt: AnswerFormat = AnswerFormat.TEXT,
    candidates: SubjectCandidates | None = None,
    asked_by: list[str] | None = None,
    continuation_tool: str = "resume_tool",
    expiry_at: datetime | None = None,
    run_delivery_id: str | None = None,
) -> InteractionRequest:
    now = datetime.now(UTC)
    expiry = expiry_at or now + timedelta(minutes=60)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="proceed?",
        answer_format=fmt,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        continuation_tool=continuation_tool,
        continuation_identity="svc-key",
        continuation_state_context=_context(candidates) if candidates is not None else None,
        expiry_at=expiry,
        asked_by=asked_by or [],
        run_delivery_id=run_delivery_id,
    )


@pytest.fixture(autouse=True)
def _wired(monkeypatch, fake_redis, fake_client_ctx):
    """Point the visit + continuation store seams at the shared fake and mark the store configured."""
    configure_interactions_store(monkeypatch)
    settings = InteractionsSettings()
    monkeypatch.setattr(visit_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(visit_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(visit_module, "interactions_store_configured", lambda: True)
    monkeypatch.setattr(parked_runs_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(parked_runs_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(parked_runs_module, "interactions_store_configured", lambda: True)
    monkeypatch.setattr(continuation_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_due, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(delivery_ladder_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(continuation_module, "interactions_settings", lambda: settings)
    monkeypatch.setattr(continuation_due, "interactions_settings", lambda: settings)
    monkeypatch.setattr(delivery_ladder_module, "interactions_settings", lambda: settings)
    return settings


@pytest.fixture
def store(_wired) -> InteractionStore:
    return InteractionStore(_wired.key_prefix)


async def _seed_caller(store: InteractionStore, fake_redis, iid: str, **kwargs) -> None:
    cands = kwargs.pop("candidates", _candidates())
    await store.add(fake_redis, _park(store, iid, candidates=cands, **kwargs), idle_ttl=86400, to="caller")


async def _seed_user(store: InteractionStore, fake_redis, iid: str, **kwargs) -> None:
    cands = kwargs.pop("candidates", _candidates())
    await store.add(fake_redis, _park(store, iid, candidates=cands, **kwargs), idle_ttl=86400, to="user")


async def _seed_outcome(
    store: InteractionStore, fake_redis, cid: str, status: Literal["finished", "failed"], result
) -> None:
    await store.add_outcome(
        fake_redis,
        completion_id=cid,
        interaction_id=cid,
        status=status,
        result=result,
        candidates=_candidates(),
        retention_ttl=3600,
    )


async def _is_parked(store: InteractionStore, fake_redis, iid: str) -> bool:
    entries = await store.list_parked_for(fake_redis, _candidates())
    return any(entry["id"] == iid for entry in entries)


# --- cancel + start + none -------------------------------------------------------------


async def test_cancel_only_tears_down_and_reports_none(store, fake_redis):
    await _seed_caller(store, fake_redis, "i1")
    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=["i1"], resume=[], start=None, extras={})
    assert outcome.action == "none"
    assert outcome.cancelled == ["i1"]
    assert outcome.kind == "none"
    assert not await _is_parked(store, fake_redis, "i1")


async def test_cancel_and_start(store, fake_redis):
    await _seed_caller(store, fake_redis, "i1")

    async def _start(extras):
        return {"ok": 1}

    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=["i1"], resume=[], start=_start, extras={})
    assert outcome.action == "started"
    assert outcome.cancelled == ["i1"]
    assert outcome.kind == "result"
    assert outcome.result == {"ok": 1}
    assert not await _is_parked(store, fake_redis, "i1")


async def test_start_only_returns_result():
    async def _start(extras):
        return {"r": 2}

    outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.action == "started"
    assert outcome.kind == "result"
    assert outcome.result == {"r": 2}


async def test_start_returns_user_park_is_parked():
    async def _start(extras):
        return SuspendedInteraction(interaction_id="u9", caller_interaction_ids=[])

    outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.action == "started"
    assert outcome.kind == "parked"
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_id == "u9"


async def test_start_returns_caller_asks(store, fake_redis):
    await _seed_caller(store, fake_redis, "c1")

    async def _start(extras):
        return SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])

    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.action == "started"
    assert outcome.kind == "asks"
    assert [entry.id for entry in outcome.asks] == ["c1"]
    assert outcome.asks[0].to == "caller"
    # The asks outcome ALSO carries the re-park sentinel over every still-open id of the step, so a
    # caller passing the step up hands the sentinel itself back.
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_ids == ["c1"]
    assert outcome.suspended.caller_interaction_ids == ["c1"]
    assert outcome.suspended.resume_owner == "resume_tool"


async def test_asks_outcome_sentinel_splits_a_mixed_step(store, fake_redis):
    # A step with BOTH a caller and a user ask open → the asks outcome returns the caller entries and
    # a sentinel over ALL open ids, with the caller subset split into caller_interaction_ids.
    await _seed_caller(store, fake_redis, "c1")
    await _seed_user(store, fake_redis, "u2")

    async def _start(extras):
        return SuspendedInteraction(interaction_id="c1", interaction_ids=["c1", "u2"], caller_interaction_ids=["c1"])

    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.kind == "asks"
    assert [entry.id for entry in outcome.asks] == ["c1"]
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_ids == ["c1", "u2"]
    assert outcome.suspended.caller_interaction_ids == ["c1"]
    assert outcome.suspended.resume_owner == "resume_tool"


async def test_asks_outcome_sentinel_carries_the_deadline_of_the_step(store, fake_redis):
    # A run face surfaces its step with its deadline; the re-park sentinel a send-up caller
    # hands back as its own park must carry that deadline, or the caller cannot bound its park.
    deadline = datetime.now(UTC) + timedelta(minutes=45)
    await _seed_caller(store, fake_redis, "c1", expiry_at=deadline)

    async def _start(extras):
        return SuspendedInteraction(
            interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"], expiry_at=deadline
        )

    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.kind == "asks"
    assert outcome.suspended is not None
    assert outcome.suspended.expiry_at == deadline


async def test_asks_outcome_sentinel_takes_the_latest_stored_deadline_of_the_open_ids(store, fake_redis):
    # A sentinel that names its ids without a deadline: the re-park sentinel reads each open ask's
    # stored deadline and carries the latest, the moment past which none of them remains open.
    now = datetime.now(UTC)
    await _seed_caller(store, fake_redis, "c1", expiry_at=now + timedelta(hours=2))
    await _seed_user(store, fake_redis, "u2", expiry_at=now + timedelta(minutes=30))

    async def _start(extras):
        return SuspendedInteraction(interaction_id="c1", interaction_ids=["c1", "u2"], caller_interaction_ids=["c1"])

    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.kind == "asks"
    assert outcome.suspended is not None
    assert outcome.suspended.expiry_at == now + timedelta(hours=2)


async def test_asks_outcome_sentinel_takes_the_later_of_stored_and_reported_deadlines(store, fake_redis):
    # An open id the interactions store does not hold (a chained key waiting on a nested call) has
    # its deadline only on the incoming sentinel; when a stored ask's deadline is later, the step's
    # deadline is that later stored one.
    now = datetime.now(UTC)
    await _seed_caller(store, fake_redis, "c1", expiry_at=now + timedelta(hours=2))

    async def _start(extras):
        return SuspendedInteraction(
            interaction_id="c1",
            interaction_ids=["c1", "chained-k"],
            caller_interaction_ids=["c1"],
            expiry_at=now + timedelta(minutes=10),
        )

    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.suspended is not None
    assert outcome.suspended.expiry_at == now + timedelta(hours=2)


async def test_asks_outcome_sentinel_keeps_a_later_deadline_the_run_reported(store, fake_redis):
    # An open id the interactions store does not hold (a chained key waiting on a nested call) has
    # its deadline only on the incoming sentinel; when that reported deadline is later than every
    # stored ask's, the step's deadline is that later reported one.
    now = datetime.now(UTC)
    await _seed_caller(store, fake_redis, "c1", expiry_at=now + timedelta(hours=2))

    async def _start(extras):
        return SuspendedInteraction(
            interaction_id="c1",
            interaction_ids=["c1", "chained-k"],
            caller_interaction_ids=["c1"],
            expiry_at=now + timedelta(hours=3),
        )

    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.suspended is not None
    assert outcome.suspended.expiry_at == now + timedelta(hours=3)


async def test_asks_outcome_sentinel_keeps_the_resume_owner_the_run_reported(store, fake_redis):
    # A holder chain three levels deep (an outer holder over a middle holder over an agent): the open ask was
    # stored by the INNERMOST run under its own continuation, but the run reporting the step is the
    # MIDDLE holder, which owns the re-park under its own resume continuation. The re-park sentinel
    # must keep the owner the run reported, so a holder above it adopts rather than chains.
    await _seed_caller(store, fake_redis, "c1", continuation_tool="inner_agent_resume")

    async def _start(extras):
        return SuspendedInteraction(
            interaction_id="c1",
            interaction_ids=["c1"],
            caller_interaction_ids=["c1"],
            resume_owner="middle_resume",
        )

    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.kind == "asks"
    assert outcome.suspended is not None
    assert outcome.suspended.resume_owner == "middle_resume"


async def test_asks_outcome_sentinel_derives_the_owner_when_the_run_reported_none(store, fake_redis):
    # A run that reports no owner on its sentinel falls back to the continuation stored on the open
    # asks (one step shares one), so the common two-level case keeps working.
    await _seed_caller(store, fake_redis, "c1")

    async def _start(extras):
        return SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])

    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.kind == "asks"
    assert outcome.suspended is not None
    assert outcome.suspended.resume_owner == "resume_tool"


async def test_asks_outcome_sentinel_raises_on_differing_resume_owners(store, fake_redis):
    # One step has one resume owner; differing owners across its open ids is a corrupt step.
    await _seed_caller(store, fake_redis, "c1")
    await _seed_user(store, fake_redis, "u2", continuation_tool="other_tool")

    async def _start(extras):
        return SuspendedInteraction(interaction_id="c1", interaction_ids=["c1", "u2"], caller_interaction_ids=["c1"])

    with state_context(_context(_candidates())), pytest.raises(RuntimeError, match="differing resume owners"):
        await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})


async def test_a_start_whose_run_value_is_null_is_a_result():
    async def _start(extras):
        return None

    outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.action == "started"
    assert outcome.kind == "result"
    assert outcome.result is None


async def test_nothing_is_none():
    outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=None, extras={})
    assert outcome.action == "none"
    assert outcome.kind == "none"
    assert outcome.cancelled == []


# --- the structural pre-check: every refusal leaves NOTHING done -----------------------


async def test_cancel_resume_overlap_raises_nothing_done(store, fake_redis):
    await _seed_caller(store, fake_redis, "i1")
    with state_context(_context(_candidates())), pytest.raises(VisitRequestError) as exc:
        await visit_module.visit(
            target_name="t", cancel=["i1"], resume=[ResumeItem(id="i1", payload="x")], start=None, extras={}
        )
    assert exc.value.rule == "cancel_resume_overlap"
    assert await _is_parked(store, fake_redis, "i1")  # nothing cancelled


async def test_bad_id_raises_gone(store, fake_redis):
    with state_context(_context(_candidates())), pytest.raises(ParkedEntryGoneError):
        await visit_module.visit(target_name="t", cancel=["nope"], resume=[], start=None, extras={})


async def test_resume_with_extras_raises(store, fake_redis):
    await _seed_caller(store, fake_redis, "i1")
    with state_context(_context(_candidates())), pytest.raises(VisitRequestError) as exc:
        await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload="x")], start=None, extras={"k": 1}
        )
    assert exc.value.rule == "resume_extras"
    assert await _is_parked(store, fake_redis, "i1")


async def test_resume_answer_mismatch_raises_nothing_claimed(store, fake_redis):
    await _seed_caller(store, fake_redis, "i1", fmt=AnswerFormat.CONFIRM)
    with state_context(_context(_candidates())), pytest.raises(AnswerMismatchError):
        await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="i1", payload="not-a-bool")], start=None, extras={}
        )
    entries = {entry["id"]: entry for entry in await store.list_parked_for(fake_redis, _candidates())}
    assert entries["i1"]["status"] == "asking"  # nothing claimed


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        *(({"x": [1.5, number]}, f"holds a number JSON cannot carry ({number})") for number in _NON_FINITE),
        (nested_lists(230), "cannot be stored and read back: "),
        (nested_lists(3000), "cannot be stored and read back: "),
    ],
    ids=["nan", "inf", "-inf", "deep", "deeper"],
)
async def test_a_resume_answer_the_store_cannot_hold_is_refused_before_anything_acts(store, fake_redis, answer, why):
    await _seed_caller(store, fake_redis, "k1", gid="g9", asked_by=["other"])
    for iid in ("i1", "i2"):
        free_ask = _park(store, iid, candidates=_candidates()).model_copy(
            update={"to": "caller", "answer_format": AnswerFormat.FREE}
        )
        await store.add(fake_redis, free_ask, idle_ttl=86400, to="caller")
    acts: list[VisitAct] = []

    async def _on_act(act: VisitAct) -> None:
        acts.append(act)

    refusal = "^" + re.escape(f"the answer of interaction 'i1' {why}")
    with state_context(_context(_candidates())), pytest.raises(AnswerMismatchError, match=refusal):
        await visit_module.visit(
            target_name="t",
            cancel=["k1"],
            resume=[ResumeItem(id="i1", payload=answer), ResumeItem(id="i2", payload={"ok": 1})],
            start=None,
            extras={},
            on_act=_on_act,
        )
    assert acts == []
    entries = {entry["id"]: entry for entry in await store.list_parked_for(fake_redis, _candidates())}
    assert [entries[iid]["status"] for iid in ("k1", "i1", "i2")] == ["asking", "asking", "asking"]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"run_delivery_id": "rid-1"}, {"run_delivery_id": "rid-2"}),
        (
            {"run_delivery_id": "rid-1", "asked_by": ["main", "left"]},
            {"run_delivery_id": "rid-1", "asked_by": ["main", "right"]},
        ),
    ],
    ids=["two-runs", "two-nested-runs"],
)
async def test_answers_of_two_runs_in_one_visit_raise_with_nothing_claimed(store, fake_redis, first, second):
    # The questions share a group: a group is a thread's, never the name of a run.
    await _seed_caller(store, fake_redis, "i1", gid="g1", **first)
    await _seed_caller(store, fake_redis, "i2", gid="g1", **second)
    with state_context(_context(_candidates())), pytest.raises(VisitRequestError) as exc:
        await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload="x"), ResumeItem(id="i2", payload="y")],
            start=None,
            extras={},
        )
    assert exc.value.rule == "multi_run"
    entries = {entry["id"]: entry for entry in await store.list_parked_for(fake_redis, _candidates())}
    assert [entries[iid]["status"] for iid in ("i1", "i2")] == ["asking", "asking"]


async def test_payload_on_finished_entry_raises(store, fake_redis):
    await _seed_outcome(store, fake_redis, "cid", "finished", {"v": 1})
    with state_context(_context(_candidates())), pytest.raises(VisitRequestError) as exc:
        await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="cid", payload="x")], start=None, extras={}
        )
    assert exc.value.rule == "finished_payload"


async def test_payload_on_failed_entry_raises(store, fake_redis):
    # A ``failed`` waiting outcome is settled just like a ``finished`` one: a resume PAYLOAD cannot
    # re-drive it, so the pre-check refuses it under the same ``finished_payload`` rule.
    await _seed_outcome(store, fake_redis, "cid", "failed", {"error": "boom"})
    with state_context(_context(_candidates())), pytest.raises(VisitRequestError) as exc:
        await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="cid", payload="x")], start=None, extras={}
        )
    assert exc.value.rule == "finished_payload"


async def test_user_ask_in_resume_raises(store, fake_redis):
    await _seed_user(store, fake_redis, "u1")
    with state_context(_context(_candidates())), pytest.raises(VisitRequestError) as exc:
        await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="u1", payload="x")], start=None, extras={}
        )
    assert exc.value.rule == "user_ask_in_resume"


async def test_take_and_resume_in_one_visit_raises_multi_run(store, fake_redis):
    await _seed_caller(store, fake_redis, "i1")
    await _seed_outcome(store, fake_redis, "cid", "finished", {"v": 1})
    with state_context(_context(_candidates())), pytest.raises(VisitRequestError) as exc:
        await visit_module.visit(
            target_name="t",
            cancel=[],
            resume=[ResumeItem(id="i1", payload="x"), TakeItem(id="cid")],
            start=None,
            extras={},
        )
    assert exc.value.rule == "multi_run"


# --- take ------------------------------------------------------------------------------


async def test_take_finished_returns_result(store, fake_redis):
    await _seed_outcome(store, fake_redis, "cid", "finished", {"v": 7})
    with state_context(_context(_candidates())):
        outcome = await visit_module.visit(
            target_name="t", cancel=[], resume=[TakeItem(id="cid")], start=None, extras={}
        )
    assert outcome.action == "taken"
    assert outcome.kind == "result"
    assert outcome.result == {"v": 7}
    assert await store.claim_outcome(fake_redis, "cid") is None  # already taken


async def test_take_failed_raises_into_the_door(store, fake_redis):
    await _seed_outcome(store, fake_redis, "cid", "failed", {"error": "boom"})
    with state_context(_context(_candidates())), pytest.raises(ParkableRunFailedError) as exc:
        await visit_module.visit(target_name="t", cancel=[], resume=[TakeItem(id="cid")], start=None, extras={})
    assert exc.value.error == {"error": "boom"}
    # Every door reads the failure a run raises, so the take is that failure, its stored outcome whole.
    assert isinstance(exc.value, RunTerminalFailed)
    assert exc.value.outcome == {"error": "boom"}


@pytest.mark.parametrize("second", ["finished", "failed"])
async def test_two_takes_in_one_visit_raise_multi_run_with_both_still_waiting(store, fake_redis, second):
    await _seed_outcome(store, fake_redis, "c1", "finished", {"v": 1})
    await _seed_outcome(store, fake_redis, "c2", second, {"v": 2})
    with state_context(_context(_candidates())), pytest.raises(VisitRequestError) as exc:
        await visit_module.visit(
            target_name="t", cancel=[], resume=[TakeItem(id="c1"), TakeItem(id="c2")], start=None, extras={}
        )
    assert exc.value.rule == "multi_run"
    assert await store.outcome_waiting(fake_redis, "c1")
    assert await store.outcome_waiting(fake_redis, "c2")


# --- the resumed-interaction record note -----------------------------------------------


async def test_a_taken_id_is_noted_on_the_ambient_record(store, fake_redis):
    # An atomically claimed (taken) waiting outcome appends its id to the ambient run
    # record's resumed-interaction collector.
    await _seed_outcome(store, fake_redis, "cid", "finished", {"v": 7})
    with state_context(_context(_candidates())), collect_resumed_interactions() as resumed:
        await visit_module.visit(target_name="t", cancel=[], resume=[TakeItem(id="cid")], start=None, extras={})
    assert resumed == ["cid"]


async def test_a_refused_visit_notes_nothing(store, fake_redis):
    # A pre-check refusal raises before any resume/take acts, so no id is recorded — the
    # collector stays empty.
    await _seed_user(store, fake_redis, "u1")
    with (
        state_context(_context(_candidates())),
        collect_resumed_interactions() as resumed,
        pytest.raises(VisitRequestError),
    ):
        await visit_module.visit(
            target_name="t", cancel=[], resume=[ResumeItem(id="u1", payload="x")], start=None, extras={}
        )
    assert resumed == []


# --- door state-binding scoping (deposited ONLY around start) --------------------------


async def test_state_binding_is_deposited_around_start_only():
    binding = StateBinding(states=[StateAttach(state="s", subject_expr=TemplatedText(content=".c"))])
    seen: dict[str, object] = {}

    async def _start(extras):
        invocation = current_tool_invocation()
        seen["tool_name"] = invocation.tool_name if invocation is not None else None
        seen["binding"] = invocation.state_binding if invocation is not None else None
        seen["owner"] = invocation.binding_owner if invocation is not None else None
        return {"ok": 1}

    outcome = await visit_module.visit(
        target_name="tgt",
        cancel=[],
        resume=[],
        start=_start,
        extras={},
        state_binding=binding,
        binding_owner="alice",
    )
    assert outcome.action == "started"
    assert seen["tool_name"] == "tgt"
    assert seen["binding"] is binding
    assert seen["owner"] == "alice"
    # Reset after the visit: no ambient invocation lingers.
    assert current_tool_invocation() is None


async def test_no_binding_deposits_nothing_around_start():
    seen: dict[str, object] = {}

    async def _start(extras):
        seen["invocation"] = current_tool_invocation()
        return 1

    await visit_module.visit(target_name="tgt", cancel=[], resume=[], start=_start, extras={}, state_binding=None)
    assert seen["invocation"] is None


# --- the parked-run API -------------------------------------------------------------


async def test_list_parked_returns_entries(store, fake_redis):
    await _seed_caller(store, fake_redis, "i1")
    await _seed_caller(store, fake_redis, "i2", gid="g2")
    with state_context(_context(_candidates())):
        entries = await parked_runs_module.list_parked()
    assert sorted(entry.id for entry in entries) == ["i1", "i2"]
    assert all(entry.to == "caller" for entry in entries)
    assert all(entry.on_expiry == "kill" for entry in entries)


async def test_resume_parked_take_finished(store, fake_redis):
    await _seed_outcome(store, fake_redis, "cid", "finished", {"v": 9})
    with state_context(_context(_candidates())):
        outcome = await parked_runs_module.resume_parked("cid")
    assert outcome.action == "taken"
    assert outcome.result == {"v": 9}


async def test_cancel_parked_tears_down(store, fake_redis):
    await _seed_caller(store, fake_redis, "i1")
    with state_context(_context(_candidates())):
        outcome = await parked_runs_module.cancel_parked(["i1"])
    assert outcome.cancelled == ["i1"]
    assert not await _is_parked(store, fake_redis, "i1")


# --- a visit that addresses no subject ---------------------------------------------------


async def _seed_without_subject(store: InteractionStore, fake_redis, iid: str, to: AskTo = "caller", **over) -> None:
    """Seed ``iid``, asked of ``to`` by a run whose door resolved no subject."""
    request = _park(store, iid).model_copy(update={"continuation_state_context": _context(None), "to": to, **over})
    await store.add(fake_redis, request, idle_ttl=86400, to=to)


async def _act_on(act: str, iid: str) -> None:
    """Cancel or resume ``iid``, as ``act`` names, under the context in force."""
    await visit_module.visit(
        target_name="t",
        cancel=[iid] if act == "cancel" else [],
        resume=[ResumeItem(id=iid, payload="x")] if act == "resume" else [],
        start=None,
        extras={},
    )


async def test_a_start_without_a_subject_answers_its_caller_ask_with_the_question(store, fake_redis):
    await _seed_without_subject(store, fake_redis, "c1")

    async def _start(extras):
        return SuspendedInteraction(interaction_id="c1", interaction_ids=["c1"], caller_interaction_ids=["c1"])

    with state_context(_context(None)):
        outcome = await visit_module.visit(target_name="t", cancel=[], resume=[], start=_start, extras={})
    assert outcome.kind == "asks"
    assert [(entry.id, entry.question, entry.to) for entry in outcome.asks] == [("c1", "proceed?", "caller")]


async def test_a_visit_without_a_subject_cancels_the_caller_ask_it_names(store, fake_redis):
    await _seed_without_subject(store, fake_redis, "c1")
    with state_context(_context(None)):
        outcome = await visit_module.visit(target_name="t", cancel=["c1"], resume=[], start=None, extras={})
    assert outcome.cancelled == ["c1"]
    assert await store.get_state(fake_redis, "c1") is None


@pytest.mark.parametrize("act", ["cancel", "resume"])
@pytest.mark.parametrize(
    "asked",
    [
        {"to": "user"},
        {
            "to": "user",
            "mode": "sync",
            "continuation_tool": None,
            "continuation_identity": None,
            "continuation_state_context": None,
            "expiry_at": None,
        },
        {"to": "user", "session": "s1", "continuation_tool": "session_answer"},
    ],
    ids=["async", "blocking", "session"],
)
async def test_a_visit_without_a_subject_never_reaches_a_persons_question(store, fake_redis, asked, act):
    await _seed_without_subject(store, fake_redis, "u1", **asked)
    with state_context(_context(None)), pytest.raises(ParkedEntryGoneError, match="is not parked"):
        await _act_on(act, "u1")
    assert await store.question_pending(fake_redis, "u1")


@pytest.mark.parametrize("on_subject", [True, False], ids=["a-subjects-ask", "an-ask-on-none"])
@pytest.mark.parametrize("act", ["cancel", "resume"])
async def test_a_subject_and_no_subject_never_reach_each_others_asks(store, fake_redis, on_subject, act):
    if on_subject:
        await _seed_caller(store, fake_redis, "c1")
    else:
        await _seed_without_subject(store, fake_redis, "c1")
    visitor = _context(None if on_subject else _candidates())
    with state_context(visitor), pytest.raises(ParkedEntryGoneError, match="is not parked"):
        await _act_on(act, "c1")
    assert await store.question_pending(fake_redis, "c1")
