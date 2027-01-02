"""Op-level oracles for the human answer operation.

These pin ``answer_interaction``'s store-logic branches DIRECTLY through the
operation (typed raises, not the route's JSON responses) — independent of the
router adapter and its body extractor — plus the format-validation helper's
server-bug guard and the declared destructive/error-class metadata. Redis is the
shared in-memory fake wired at the operation module's ``client_ctx`` seam.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from tai42_contract.interactions import AnswerFormat, InteractionRequest, InteractionResponse

from tai42_skeleton.interactions import reaction as reaction_module
from tai42_skeleton.interactions import reaction_failed
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations import interactions as ops
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PayloadTooLargeError,
    UpstreamError,
)

from .._fakes.caller_identity import deployment_caller
from .._interactions_store import configure_interactions_store


@pytest.fixture(autouse=True)
def _interactions_store_configured(monkeypatch):
    configure_interactions_store(monkeypatch)


@pytest.fixture(autouse=True)
def _deployment_caller() -> Iterator[None]:
    # A door always runs with its caller bound; with access control off that is the deployment.
    with deployment_caller():
        yield


@pytest.fixture
def wired(monkeypatch, fake_redis, fake_client_ctx):
    settings = InteractionsSettings()
    monkeypatch.setattr(ops, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(ops, "interactions_settings", lambda: settings)
    store = InteractionStore(settings.key_prefix)
    return SimpleNamespace(settings=settings, store=store, fake=fake_redis)


def _req(store, fmt, *, iid="p1", gid="pg", payload=None, session=None) -> InteractionRequest:
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="?",
        answer_format=fmt,
        format_payload=payload,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=now + timedelta(seconds=60),
        session=session,
    )


async def test_answer_unknown_interaction_raises_not_found(wired):
    with pytest.raises(NotFoundError, match="Interaction not found"):
        await ops.answer_interaction("ghost", "hi")


async def test_answer_external_raises_bad_request(wired):
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.EXTERNAL, payload={"url": "x"}), idle_ttl=86400)
    with pytest.raises(BadRequestError, match="callback URL"):
        await ops.answer_interaction("p1", "x")


async def test_answer_text_success_then_conflict(wired):
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.TEXT), idle_ttl=86400)
    assert await ops.answer_interaction("p1", "hello") == {"interaction_id": "p1", "status": "answered"}
    with pytest.raises(ConflictError, match="already answered"):
        await ops.answer_interaction("p1", "again")


async def test_an_answers_reply_list_outlives_the_deadline_by_the_blocking_reads_grace(wired, monkeypatch):
    settings = wired.settings.model_copy(update={"blocking_grace_seconds": 1.5})
    monkeypatch.setattr(ops, "interactions_settings", lambda: settings)
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.TEXT), idle_ttl=86400)

    await ops.answer_interaction("p1", "hello")

    assert await wired.fake.ttl(wired.store.reply_key("p1")) == 62


async def test_answer_invalid_value_raises_bad_request(wired):
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.CONFIRM), idle_ttl=86400)
    with pytest.raises(BadRequestError, match="must be a boolean"):
        await ops.answer_interaction("p1", "not-a-bool")


@pytest.mark.parametrize(
    ("schema", "reply", "answer"),
    [
        (None, '{"approve": true}', {"approve": True}),
        (None, "done for now", "done for now"),
        ({"type": "string"}, '"yes"', '"yes"'),
        ({"type": "number"}, "42", 42),
    ],
    ids=["no-schema-object", "no-schema-text", "string-quoted", "number"],
)
async def test_a_person_s_reply_to_a_free_ask_is_recorded_as_the_reader_reads_it(wired, schema, reply, answer):
    payload = None if schema is None else {"schema": schema}
    await wired.store.add(
        wired.fake, _req(wired.store, AnswerFormat.FREE, payload=payload, session="s1"), idle_ttl=86400
    )
    assert await ops.answer_interaction("p1", ops.PersonReply(reply)) == {"interaction_id": "p1", "status": "answered"}
    state = await wired.store.get_state(wired.fake, "p1")
    assert state is not None
    assert state.response is not None
    assert state.response.answer == answer


async def test_a_person_s_reply_the_reader_refuses_is_a_400_and_the_ask_stands(wired):
    payload = {"schema": {"type": "object", "required": ["a"]}}
    await wired.store.add(
        wired.fake, _req(wired.store, AnswerFormat.FREE, payload=payload, session="s1"), idle_ttl=86400
    )
    with pytest.raises(BadRequestError) as excinfo:
        await ops.answer_interaction("p1", ops.PersonReply('{"b": 1}'))
    assert excinfo.value.message == (
        "answer does not match schema: as text, the reply is not of type 'object'; "
        "as a value, 'a' is a required property"
    )
    state = await wired.store.get_state(wired.fake, "p1")
    assert state is not None
    assert state.status == "pending"


async def test_a_person_s_reply_to_a_text_ask_is_the_text_as_given(wired):
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.TEXT), idle_ttl=86400)
    await ops.answer_interaction("p1", ops.PersonReply(' "42" '))
    state = await wired.store.get_state(wired.fake, "p1")
    assert state is not None
    assert state.response is not None
    assert state.response.answer == ' "42" '


async def test_a_person_s_reply_to_a_confirm_ask_is_refused_and_the_ask_stands(wired):
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.CONFIRM), idle_ttl=86400)
    with pytest.raises(BadRequestError) as excinfo:
        await ops.answer_interaction("p1", ops.PersonReply("yes"))
    assert excinfo.value.message == "a confirm ask takes answer, not answer_text"
    state = await wired.store.get_state(wired.fake, "p1")
    assert state is not None
    assert state.status == "pending"


async def test_a_person_s_reply_to_an_external_ask_is_refused_by_the_reader_and_the_ask_stands(wired):
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.EXTERNAL, payload={"url": "x"}), idle_ttl=86400)
    with pytest.raises(BadRequestError) as excinfo:
        await ops.answer_interaction("p1", ops.PersonReply("yes"))
    assert excinfo.value.message == "an external ask takes answer, not answer_text"
    state = await wired.store.get_state(wired.fake, "p1")
    assert state is not None
    assert state.status == "pending"


async def test_answer_form_schema_mismatch_names_the_field(wired):
    # The 400 text is the plain sentence led by the failing field's label (its title, else its
    # name), so a human on any surface can tell WHICH field failed and how.
    schema = {
        "type": "object",
        "properties": {"count": {"type": "integer"}, "qty": {"type": "integer", "title": "Qty"}},
    }
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.FORM, payload={"schema": schema}), idle_ttl=86400)
    with pytest.raises(BadRequestError, match=r"^count: Enter a whole number$"):
        await ops.answer_interaction("p1", {"count": "abc"})
    with pytest.raises(BadRequestError, match=r"^Qty: Enter a whole number$"):
        await ops.answer_interaction("p1", {"qty": "abc"})


async def test_answer_form_array_per_send_options_accept_and_reject(wired):
    # An inbox form ask with a multi-select (array-of-strings) property carrying a
    # per-send option list: the choices apply to the array's ITEMS, so a valid subset
    # answer is accepted while a value outside the per-send list is a 400 naming the
    # field. An enum placed on the array itself would reject even the valid answer.
    schema = {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
    }
    data = {"options": {"tags": [{"value": "a"}, {"value": "b"}]}}
    payload = {"schema": schema, "data": data}
    await wired.store.add(
        wired.fake, _req(wired.store, AnswerFormat.FORM, iid="fa", gid="fg", payload=payload), idle_ttl=86400
    )
    assert await ops.answer_interaction("fa", {"tags": ["a", "b"]}) == {"interaction_id": "fa", "status": "answered"}

    await wired.store.add(
        wired.fake, _req(wired.store, AnswerFormat.FORM, iid="fr", gid="fg2", payload=payload), idle_ttl=86400
    )
    with pytest.raises(BadRequestError, match="tags"):
        await ops.answer_interaction("fr", {"tags": ["a", "z"]})


def test_metadata_declares_destructive_and_the_full_error_set():
    meta = operation_metadata_of(ops.answer_interaction)
    assert meta.destructive is True
    assert meta.meta_executor is False
    assert meta.reload_gated is False
    assert set(meta.error_classes) == {
        BadRequestError,
        ConflictError,
        ForbiddenError,
        NotFoundError,
        PayloadTooLargeError,
        UpstreamError,
    }


# -- cancel_interaction -------------------------------------------------------


def _async_park(store, *, iid="ap", gid="apg", expiry_minutes=60) -> InteractionRequest:
    now = datetime.now(UTC)
    expiry = now + timedelta(minutes=expiry_minutes)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=expiry,
    )


async def test_cancel_pending_succeeds_then_gone(wired):
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.TEXT), idle_ttl=86400)
    assert await ops.cancel_interaction("p1") == {"interaction_id": "p1", "status": "cancelled"}
    # The state is gone (withdrawn); it no longer appears pending.
    assert await wired.store.get_state(wired.fake, "p1") is None
    assert [q.request.interaction_id for q in (await wired.store.pending(wired.fake))[0]] == []
    # Idempotent at the store seam: a re-cancel finds it gone → a clean 404, never a
    # double-teardown.
    with pytest.raises(NotFoundError, match="Interaction not found"):
        await ops.cancel_interaction("p1")


async def test_cancel_answered_raises_conflict(wired):
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.TEXT), idle_ttl=86400)
    assert await ops.answer_interaction("p1", "done") == {"interaction_id": "p1", "status": "answered"}
    with pytest.raises(ConflictError, match="already answered"):
        await ops.cancel_interaction("p1")


async def test_cancel_unknown_raises_not_found(wired):
    with pytest.raises(NotFoundError, match="Interaction not found"):
        await ops.cancel_interaction("ghost")


async def test_cancel_is_answer_format_agnostic_external(wired):
    # Unlike the answer door (which rejects EXTERNAL), cancel WITHDRAWS a pending ask of
    # any format — an external ask is a pending ask an operator may withdraw.
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.EXTERNAL, payload={"url": "x"}), idle_ttl=86400)
    assert await ops.cancel_interaction("p1") == {"interaction_id": "p1", "status": "cancelled"}


def _caller_park(store, *, iid="c1", gid="cg", expiry_minutes=60) -> InteractionRequest:
    now = datetime.now(UTC)
    expiry = now + timedelta(minutes=expiry_minutes)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=expiry,
        to="caller",
    )


async def test_answer_caller_ask_raises_conflict(wired):
    # A caller ask is addressed to the calling run and resolved only by that run resuming;
    # the human answer door refuses it loudly, never answers it.
    await wired.store.add(wired.fake, _caller_park(wired.store), idle_ttl=86400, to="caller")
    with pytest.raises(ConflictError, match="calling run"):
        await ops.answer_interaction("c1", "hi")


async def test_cancel_caller_ask_accepted(wired):
    # Cancel is a TEARDOWN door, so it ACCEPTS a caller ask (unlike the answer door which
    # refuses it), routing the withdrawal through the kill seam.
    await wired.store.add(wired.fake, _caller_park(wired.store), idle_ttl=86400, to="caller")
    assert await ops.cancel_interaction("c1") == {"interaction_id": "c1", "status": "cancelled"}
    assert await wired.store.get_state(wired.fake, "c1") is None


async def test_list_interactions_hides_caller_ask(wired):
    # The inbox read hides a caller ask (the store's ``to`` filter) while a co-pending user
    # ask still lists.
    await wired.store.add(wired.fake, _caller_park(wired.store, iid="c1", gid="cg"), idle_ttl=86400, to="caller")
    await wired.store.add(wired.fake, _req(wired.store, AnswerFormat.TEXT, iid="u1", gid="ug"), idle_ttl=86400)
    result = await ops.list_interactions()
    assert [item["interaction_id"] for item in result["items"]] == ["u1"]
    assert result["total"] == 1


async def test_list_pending_interactions_hides_caller_ask(wired):
    # The parked-ask audit hides a caller ask (async, so expiry-indexed) while a user park
    # still lists.
    await wired.store.add(wired.fake, _caller_park(wired.store, iid="c1", gid="cg"), idle_ttl=86400, to="caller")
    await wired.store.add(wired.fake, _async_park(wired.store, iid="u1", gid="ug"), idle_ttl=86400)
    result = await ops.list_pending_interactions()
    assert [item["interaction_id"] for item in result["items"]] == ["u1"]
    assert result["count"] == 1


async def test_cancel_async_park_fires_no_continuation(wired):
    # Cancel tears the park down via ``prune_pending``, which NEVER enqueues a
    # continuation: the parked run can never resume. Proof: a late answer claims
    # nothing and the expiry reaper has nothing to fire.
    await wired.store.add(wired.fake, _async_park(wired.store), idle_ttl=86400, continuation_fingerprint="fp")
    assert await ops.cancel_interaction("ap") == {"interaction_id": "ap", "status": "cancelled"}
    claimed = await wired.store.record_answer(
        wired.fake,
        InteractionResponse(interaction_id="ap", answer="late", answered_by="op", answered_at=datetime.now(UTC)),
        group_id="apg",
        reply_ttl=60,
        continuation_horizon=3600,
        continuation_first_attempt_at_ms=0,
    )
    assert claimed is False
    assert await wired.store.due_expiries(wired.fake, datetime.now(UTC) + timedelta(days=1)) == []


def test_cancel_metadata_declares_destructive_and_error_set():
    meta = operation_metadata_of(ops.cancel_interaction)
    assert meta.destructive is True
    assert meta.meta_executor is False
    assert meta.reload_gated is False
    # A subset of the answer door's set: no body is parsed, so no BadRequest/413.
    assert set(meta.error_classes) == {ConflictError, ForbiddenError, NotFoundError}


async def test_cancel_off_when_store_unconfigured_raises_not_found(monkeypatch):
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    with pytest.raises(NotFoundError, match="Interaction not found"):
        await ops.cancel_interaction("ghost")


# -- the store-unconfigured OFF gate ------------------------------------


async def test_answer_off_when_store_unconfigured_raises_not_found(monkeypatch):
    # With no interactions Redis no interaction can exist — the answer door raises the
    # SAME 404 as a genuine miss (delenv BOTH vars, overriding the autouse setenv), so
    # the door is no oracle for the store's absence.
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    with pytest.raises(NotFoundError, match="Interaction not found"):
        await ops.answer_interaction("ghost", "hi")


# -- the server-side submitted check on the authenticated answer door ----------
#
# A reacting FORM that declares ``submitted`` has its handler run BY THIS DOOR, after the
# schema check and before the record, via ``enforce_submitted_check``. The answer is posted
# DIRECTLY to the door with NO prior reaction call; a handler returning per-field errors
# refuses the answer (mapped to a 400 ``BadRequestError``) and the form stays pending, while a
# clean handler lets the answer record. The reaction chokepoint reads its own module seams, so
# the test wires the fake store there too and stubs the handler run.

_REACTING_FORM_SCHEMA = {"type": "object", "properties": {"slot": {"type": "string", "enum": ["9am", "10am"]}}}
_SUBMITTED_REACTIONS = {"submitted": True, "choices": ["slot"]}


def _reacting_form(store, *, iid="rf", gid="rfg", reactions, schema) -> InteractionRequest:
    now = datetime.now(UTC)
    future = now + timedelta(hours=1)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="Fill?",
        answer_format=AnswerFormat.FORM,
        format_payload={"schema": schema, "reactions": reactions},
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=future,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=future,
        reaction_tool="react_tool",
    )


def _wire_submitted(wired, monkeypatch, fake_client_ctx, *, returns, captured) -> None:
    # The answer door calls ``enforce_submitted_check`` -> ``react`` -> ``_run_reaction``, all
    # read off the reaction module's own seams: point its store at the same fake and stub the
    # handler run so the returned form update is this test's.
    for module in (reaction_module, reaction_failed):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
        monkeypatch.setattr(module, "interactions_settings", lambda: wired.settings)

    async def _run(**kwargs):
        captured.update(kwargs)
        return returns

    monkeypatch.setattr(reaction_module, "_run_reaction", _run)


async def test_answer_door_submitted_rejection_refuses_and_keeps_pending(wired, monkeypatch, fake_client_ctx):
    captured: dict = {}
    _wire_submitted(wired, monkeypatch, fake_client_ctx, returns={"errors": {"slot": "taken"}}, captured=captured)
    await wired.store.add(
        wired.fake,
        _reacting_form(wired.store, reactions=_SUBMITTED_REACTIONS, schema=_REACTING_FORM_SCHEMA),
        idle_ttl=86400,
    )
    with pytest.raises(BadRequestError, match=r"^slot: taken$"):
        await ops.answer_interaction("rf", {"slot": "9am"})
    # The server RAN the submit check with the answer, on the submitted event.
    assert captured["event"] == {"kind": "submitted"}
    assert captured["values"] == {"slot": "9am"}
    # Refused: the form stays open, nothing recorded. If the enforcement were removed the
    # answer would record and the door would return "answered" — these assertions would fail.
    state = await wired.store.get_state(wired.fake, "rf")
    assert state is not None
    assert state.status == "pending"
    assert state.response is None


async def test_answer_door_submitted_clean_records_the_answer(wired, monkeypatch, fake_client_ctx):
    # The clean submit check lets the answer record; the detached continuation fire a claimed
    # async park schedules is a separate concern, stubbed to a no-op here.
    async def _noop_fire(*args, **kwargs):
        return None

    monkeypatch.setattr(ops, "fire_continuation_after_claim", _noop_fire)
    captured: dict = {}
    _wire_submitted(wired, monkeypatch, fake_client_ctx, returns={}, captured=captured)
    await wired.store.add(
        wired.fake,
        _reacting_form(wired.store, reactions=_SUBMITTED_REACTIONS, schema=_REACTING_FORM_SCHEMA),
        idle_ttl=86400,
    )
    assert await ops.answer_interaction("rf", {"slot": "9am"}) == {"interaction_id": "rf", "status": "answered"}
    assert captured["event"] == {"kind": "submitted"}  # the server RAN the submit check here too
    state = await wired.store.get_state(wired.fake, "rf")
    assert state is not None
    assert state.status == "answered"
    assert state.response is not None
    assert state.response.answer == {"slot": "9am"}
