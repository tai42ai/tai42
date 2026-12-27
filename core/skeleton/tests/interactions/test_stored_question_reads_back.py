"""A question and an answer are stored only where the store reads them back; a deeper one is refused, nothing kept."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import (
    InteractionResponse,
    SuspendedInteraction,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.states import StateContext, SubjectCandidates
from tai42_contract.tools import tool_call_frame
from tai42_kit.utils.state_context import state_context
from tests.tools._answer_cases import nested_lists

from tai42_skeleton.authz.execution_identity import reset_execution_identity, set_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.interactions import InteractionStore, ask
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.utils.finite_json import UnstorableJsonError

from .._interactions_store import configure_interactions_store

_SUBJECT = SubjectCandidates(target_kind="tool", target_name="a", by_kind={"thread": "t1"})


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, fake_client_ctx: Any) -> InteractionStore:
    configure_interactions_store(monkeypatch)
    settings = InteractionsSettings()
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(helper_module, "interactions_settings", lambda: settings)
    return InteractionStore(settings.key_prefix)


async def _ask(**question: Any) -> SuspendedInteraction:
    """Park ``question`` of a run on the subject."""
    identity = set_execution_identity(CallerIdentity(user_id="svc-key", key_fingerprint="fp-1"))
    resumer = set_resume_continuation_tool("resume_tool")
    try:
        with tool_call_frame(), state_context(StateContext(door="api:tools-run", candidates=_SUBJECT, thread=None)):
            parked = await ask("ready?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1), **question)
    finally:
        reset_resume_continuation_tool(resumer)
        reset_execution_identity(identity)
    assert isinstance(parked, SuspendedInteraction)
    return parked


async def _ask_the_caller(levels: int) -> SuspendedInteraction:
    """Ask the caller with a payload of ``levels`` containers, itself the first."""
    return await _ask(to="caller", payload={"d": nested_lists(levels - 1)})


async def _ask_a_person(levels: int) -> SuspendedInteraction:
    """Ask a person for a form whose field holds a note of ``levels`` lists."""
    field = {"type": "string", "x-note": nested_lists(levels)}
    return await _ask(answer_format="form", schema={"type": "object", "properties": {"a": field}})


async def test_the_deepest_question_parks_and_is_listed(store, fake_redis) -> None:
    parked = await _ask_the_caller(199)
    [listed] = await store.list_parked_for(fake_redis, _SUBJECT)
    assert listed["id"] == parked.interaction_id
    state = await store.get_state(fake_redis, parked.interaction_id)
    assert state is not None
    assert state.request.payload == {"d": nested_lists(198)}


@pytest.mark.parametrize("levels", [200, 300])
async def test_a_deeper_question_to_the_caller_is_refused_and_nothing_of_it_is_kept(store, fake_redis, levels) -> None:
    kept = await _ask_the_caller(1)
    with pytest.raises(
        UnstorableJsonError, match=r"^the request of interaction '[^']+' cannot be stored and read back: "
    ):
        await _ask_the_caller(levels)
    assert [entry["id"] for entry in await store.list_parked_for(fake_redis, _SUBJECT)] == [kept.interaction_id]
    assert await fake_redis.zcard(store.open_caller_key) == 1


async def test_a_deeper_question_to_a_person_is_refused_and_the_pending_list_still_answers(store, fake_redis) -> None:
    kept = await _ask_a_person(1)
    with pytest.raises(
        UnstorableJsonError, match=r"^the request of interaction '[^']+' cannot be stored and read back: "
    ):
        await _ask_a_person(230)
    assert [entry.request.interaction_id for entry in (await store.pending(fake_redis))[0]] == [kept.interaction_id]
    assert await fake_redis.zcard(store.open_key) == 1


@pytest.mark.parametrize("levels", [230, 300])
async def test_a_deeper_answer_is_refused_and_its_question_stays_open(store, fake_redis, levels) -> None:
    parked = await _ask_the_caller(1)
    state = await store.get_state(fake_redis, parked.interaction_id)
    assert state is not None
    answer = InteractionResponse(
        interaction_id=parked.interaction_id,
        answer=nested_lists(levels),
        answered_by="u-1",
        answered_at=datetime.now(UTC),
    )
    refusal = rf"^the answer of interaction '{parked.interaction_id}' cannot be stored and read back: "
    with pytest.raises(UnstorableJsonError, match=refusal):
        await store.record_answer(
            fake_redis,
            answer,
            state.group_id,
            60,
            continuation_horizon=60,
            continuation_first_attempt_at_ms=0,
        )
    state = await store.get_state(fake_redis, parked.interaction_id)
    assert state is not None
    assert (state.status, state.response) == ("pending", None)


async def test_a_failed_end_is_listed_with_its_error_and_a_finished_one_with_its_result(store, fake_redis) -> None:
    for run, status in (("run-1", "finished"), ("run-2", "failed")):
        await store.add_outcome(
            fake_redis,
            completion_id=run,
            interaction_id=f"i-{run}",
            status=status,
            result={"of": run},
            candidates=_SUBJECT,
            retention_ttl=60,
        )

    listed = await store.list_parked_for(fake_redis, _SUBJECT)

    assert sorted(listed, key=lambda entry: entry["id"]) == [
        {"id": "run-1", "status": "finished", "result": {"of": "run-1"}},
        {"id": "run-2", "status": "failed", "error": {"of": "run-2"}},
    ]
