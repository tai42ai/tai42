"""The Slack stores: the thread and form contract ports, a form question's record, the views open on it,
the release of all of them, and the Events delivery guard."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.channels import ChannelDeliveryError, Correlation
from tai42_contract.interactions.models import AnswerMismatchPolicy, Wording
from tai42_kit.conversations.inbound_claim import DeliveryInFlightError
from tai42_kit.conversations.pending_reply import PendingReplyExistsError
from tai42_kit.settings import NotConfiguredError

from tai42_channel_slack.correlation import (
    QuestionRecord,
    ViewLine,
    ViewRecord,
    claim_delivery,
    complete_question,
    get_question,
    get_view,
    mark_waiting,
    open_view,
    release_question,
    reserve_question,
    save_view,
    settle_delivery,
    slack_form_correlation_store,
    slack_thread_correlation_store,
    store_correlation,
    thread_key,
)

pytestmark = pytest.mark.usefixtures("slack_env")

_CALLBACK = "http://gateway/api/interactions/callback/ticket-9"
_SCHEMA = {"type": "object", "properties": {"full_name": {"type": "string"}}, "required": ["full_name"]}


def _deadline(seconds: float = 300) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def _corr(callback_url: str = _CALLBACK, interaction_id: str = "int-1") -> Correlation:
    return Correlation(callback_url=callback_url, interaction_id=interaction_id, ttl_deadline=_deadline())


def _question(interaction_id: str = "int-9", *, timeout_at: datetime | None = None, **changes: Any) -> QuestionRecord:
    record = QuestionRecord(
        interaction_id=interaction_id,
        question="Give details",
        schema=_SCHEMA,
        pages=[{"title": "One", "fields": ["full_name"]}],
        reactions={"tool": "react", "fields": ["full_name"]},
        wording=None,
        values={"full_name": "Alice"},
        options={"color": ["red", "blue"]},
        display={"full_name": {"label": "Name"}},
        time_zone="Asia/Tokyo",
        timeout_at=timeout_at or _deadline(),
        conversation=None,
        thread_key=None,
    )
    return replace(record, **changes)


async def _reserve(record: QuestionRecord, **entry: Any) -> None:
    await reserve_question(
        record,
        Correlation(
            callback_url=_CALLBACK, interaction_id=record.interaction_id, ttl_deadline=record.timeout_at, **entry
        ),
    )


def _view(view_id: str = "V1", interaction_id: str = "int-9", **changes: Any) -> ViewRecord:
    record = ViewRecord(
        view_id=view_id,
        workspace_id="T0WORKSPACE",
        interaction_id=interaction_id,
        stage="fields",
        values={"full_name": "Alice"},
        options={"color": ["red"]},
        display={},
        lines=(
            ViewLine(field="full_name", text="Too short", about="full_name", painted=2),
            ViewLine(field=None, text="Saved", about=None, painted=None),
        ),
        counts={"full_name": 1},
        time_zone="Asia/Tokyo",
        paints=0,
    )
    return replace(record, **changes)


# -- the thread store as the contract port ---------------------------


async def test_thread_set_get_round_trip(fake_redis):
    stored = await slack_thread_correlation_store.set_correlation(
        "11.22", _corr(interaction_id="int-9"), ttl_seconds=60
    )
    assert stored is True
    got = await slack_thread_correlation_store.get_correlation("11.22")
    assert got is not None
    assert got.callback_url == _CALLBACK
    assert got.interaction_id == "int-9"
    # Non-destructive peek: the reservation survives.
    assert await slack_thread_correlation_store.get_correlation("11.22") is not None


async def test_thread_round_trip_carries_on_mismatch_and_wording(fake_redis):
    # The ask's digression policy and per-send catalogue ride the thread record so the shared
    # answer ladder, reading it on a threaded reply, honours the policy and the caller's words.
    wording = Wording.model_validate({"answer": {"rejected": "Please answer yes or no: {reason}"}})
    entry = Correlation(
        callback_url=_CALLBACK,
        interaction_id="int-9",
        ttl_deadline=_deadline(),
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
        wording=wording,
    )
    await slack_thread_correlation_store.set_correlation("11.22", entry, ttl_seconds=60)

    got = await slack_thread_correlation_store.get_correlation("11.22")
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert got.wording is not None
    assert got.wording.answer is not None
    assert got.wording.answer.rejected == "Please answer yes or no: {reason}"


async def test_thread_round_trip_defaults_policy_and_wording_when_unset(fake_redis):
    await slack_thread_correlation_store.set_correlation("11.22", _corr(), ttl_seconds=60)
    got = await slack_thread_correlation_store.get_correlation("11.22")
    assert got is not None
    assert got.on_mismatch is AnswerMismatchPolicy.RETRY
    assert got.wording is None


async def test_thread_get_unknown_returns_none(fake_redis):
    assert await slack_thread_correlation_store.get_correlation("99.99") is None


async def test_thread_set_is_nx(fake_redis):
    first = await slack_thread_correlation_store.set_correlation("11.22", _corr(interaction_id="a"), ttl_seconds=60)
    assert first is True
    second = await slack_thread_correlation_store.set_correlation("11.22", _corr(interaction_id="b"), ttl_seconds=60)
    assert second is False
    held = await slack_thread_correlation_store.get_correlation("11.22")
    assert held is not None
    assert held.interaction_id == "a"


@pytest.mark.parametrize("store", [slack_thread_correlation_store, slack_form_correlation_store])
@pytest.mark.parametrize("ttl", [0, -5])
async def test_port_non_positive_ttl_raises(fake_redis, store, ttl: int):
    with pytest.raises(ValueError, match="TTL must be positive"):
        await store.set_correlation("11.22", _corr(), ttl_seconds=ttl)
    assert fake_redis.store == {}


async def test_thread_release_is_idempotent(fake_redis):
    await slack_thread_correlation_store.set_correlation("11.22", _corr(), ttl_seconds=60)
    await slack_thread_correlation_store.release_correlation("11.22")
    assert await slack_thread_correlation_store.get_correlation("11.22") is None
    await slack_thread_correlation_store.release_correlation("11.22")  # no-op, never an error


# -- the deliver-path front door for the thread store ----------------------------


async def test_store_correlation_writes_record_and_positive_ttl(fake_redis):
    timeout_at = datetime.now(UTC) + timedelta(seconds=120)

    await store_correlation("11.22", _CALLBACK, "int-9", timeout_at)

    record = Correlation.model_validate_json(fake_redis.store["channel:slack:corr:11.22"])
    assert record.callback_url == _CALLBACK
    assert record.interaction_id == "int-9"
    assert record.ttl_deadline == timeout_at
    ttl = fake_redis.ttls["channel:slack:corr:11.22"]
    assert ttl is not None
    assert 0 < ttl <= 120


async def test_store_correlation_carries_on_mismatch_and_wording(fake_redis):
    timeout_at = datetime.now(UTC) + timedelta(seconds=120)
    wording = Wording.model_validate({"lines": {"reply": "Reply below."}})

    await store_correlation(
        "11.22",
        _CALLBACK,
        "int-9",
        timeout_at,
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
        wording=wording,
    )

    record = Correlation.model_validate_json(fake_redis.store["channel:slack:corr:11.22"])
    assert record.on_mismatch == AnswerMismatchPolicy.BRIDGE
    assert record.wording == wording


async def test_store_correlation_expired_budget_raises_and_writes_nothing(fake_redis):
    with pytest.raises(ChannelDeliveryError, match="has already passed"):
        await store_correlation("11.22", _CALLBACK, "int-9", datetime.now(UTC) - timedelta(seconds=1))

    assert fake_redis.store == {}


async def test_store_correlation_refuses_a_ts_already_held(fake_redis):
    await store_correlation("11.22", _CALLBACK, "int-9", _deadline())

    with pytest.raises(PendingReplyExistsError):
        await store_correlation("11.22", _CALLBACK, "int-10", _deadline())

    held = await slack_thread_correlation_store.get_correlation("11.22")
    assert held is not None
    assert held.interaction_id == "int-9"


async def test_a_thread_is_held_apart_in_two_workspaces_and_two_conversations(fake_redis):
    keys = [thread_key("T1", "C1", "11.22"), thread_key("T1", "C2", "11.22"), thread_key("T2", "C1", "11.22")]
    assert keys[0] == "T1:C1:11.22"

    for index, key in enumerate(keys):
        await store_correlation(key, _CALLBACK, f"int-{index}", _deadline())

    for index, key in enumerate(keys):
        held = await slack_thread_correlation_store.get_correlation(key)
        assert held is not None
        assert held.interaction_id == f"int-{index}"


# -- a form question's record, and the contract port over it -----------------


async def test_a_question_reads_back_as_it_was_reserved_until_its_deadline(fake_redis):
    record = _question(timeout_at=_deadline(120))

    await _reserve(record)

    assert await get_question("int-9") == record
    assert 0 < fake_redis.ttls["channel:slack:form:int-9"] <= 120
    assert await get_question("nope") is None


async def test_a_questions_wording_is_its_entrys(fake_redis):
    wording = Wording.model_validate({"form": {"title": "Tell us about you"}})

    await _reserve(_question(), wording=wording)

    held = await get_question("int-9")
    assert held is not None
    assert held.wording is not None
    assert Wording.model_validate(held.wording) == wording


async def test_the_form_port_reads_the_correlation_beside_the_question(fake_redis):
    wording = Wording.model_validate({"answer": {"rejected": "No: {reason}"}})
    await _reserve(_question(), wording=wording, on_mismatch=AnswerMismatchPolicy.BRIDGE)

    got = await slack_form_correlation_store.get_correlation("int-9")

    assert got is not None
    assert (got.callback_url, got.interaction_id) == (_CALLBACK, "int-9")
    assert got.on_mismatch is AnswerMismatchPolicy.BRIDGE
    assert got.wording == wording
    assert await slack_form_correlation_store.get_correlation("nope") is None


async def test_a_question_past_its_deadline_is_refused_and_writes_nothing(fake_redis):
    with pytest.raises(ChannelDeliveryError, match="has already passed"):
        await _reserve(_question(timeout_at=_deadline(-1)))

    assert fake_redis.store == {}


async def test_a_question_already_held_is_refused_and_kept(fake_redis):
    await _reserve(_question(question="first"))

    with pytest.raises(PendingReplyExistsError):
        await _reserve(_question(question="second"))

    held = await get_question("int-9")
    assert held is not None
    assert held.question == "first"


async def test_a_posted_question_names_where_it_stands_and_keeps_its_deadline(fake_redis):
    record = _question(timeout_at=_deadline(120))
    await _reserve(record)

    await complete_question("int-9", conversation="C1", thread_key="T1:C1:11.22")

    assert await get_question("int-9") == replace(record, conversation="C1", thread_key="T1:C1:11.22")
    assert 0 < fake_redis.ttls["channel:slack:form:int-9"] <= 120


async def test_a_question_that_ended_before_its_post_answered_is_not_written_back(fake_redis):
    await complete_question("int-9", conversation="C1", thread_key="T1:C1:11.22")

    assert fake_redis.store == {}


# -- the views open on a question --------------------------------------------


async def test_an_open_view_reads_back_and_lapses_with_its_question(fake_redis):
    await _reserve(_question(timeout_at=_deadline(120)))

    await open_view(_view())

    assert await get_view("V1") == _view()
    assert 0 < fake_redis.ttls["channel:slack:view:V1"] <= 120
    assert 0 < fake_redis.ttls["channel:slack:form-views:int-9"] <= 120
    assert await get_view("nope") is None


async def test_a_view_opened_after_its_question_ended_is_not_held(fake_redis):
    await open_view(_view())

    assert fake_redis.store == {}


async def test_two_peoples_views_of_one_question_are_kept_apart(fake_redis):
    question = _question()
    await _reserve(question)
    await open_view(_view("V1"))
    await open_view(_view("V2"))

    assert await save_view(_view("V1", values={"full_name": "Bob"}, paints=1))

    assert await get_view("V1") == _view("V1", values={"full_name": "Bob"}, paints=1)
    assert await get_view("V2") == _view("V2")
    assert await get_question("int-9") == question


async def test_a_saved_view_writes_its_stage_only_when_told(fake_redis):
    await _reserve(_question())
    await open_view(_view())
    await mark_waiting("V1")

    # The act read the record before the stage was written.
    assert await save_view(_view(paints=1))
    assert await get_view("V1") == _view(stage="waiting", paints=1)

    assert await save_view(_view(paints=2), stage="review")
    assert await get_view("V1") == _view(stage="review", paints=2)
    assert fake_redis.ttls["channel:slack:view:V1"] > 0


async def test_a_released_view_is_never_written_back(fake_redis):
    await _reserve(_question())
    await open_view(_view())
    await release_question("int-9")

    assert not await save_view(_view(), stage="sent")
    await mark_waiting("V1")

    assert fake_redis.store == {}


# -- the release ---------------------------------------------------------------


async def test_a_question_released_by_its_id_takes_every_record_of_it_and_no_other(fake_redis):
    for interaction_id, view_ids in (("int-9", ("V1", "V2")), ("int-10", ("V3",))):
        await _reserve(_question(interaction_id))
        for view_id in view_ids:
            await open_view(_view(view_id, interaction_id))
    others = {key for key in fake_redis.store if "int-10" in key or key.endswith("V3")}

    await release_question("int-9")
    await release_question("int-9")

    assert set(fake_redis.store) == others
    assert len(others) == 3


async def test_a_threads_question_released_by_its_id_frees_the_thread(fake_redis):
    await store_correlation("T1:C1:11.22", _CALLBACK, "int-9", _deadline())

    await release_question("int-9")

    assert fake_redis.store == {}


async def test_a_thread_held_for_a_later_question_stays(fake_redis):
    await store_correlation("T1:C1:11.22", _CALLBACK, "int-9", _deadline())
    await slack_thread_correlation_store.release_correlation("T1:C1:11.22")
    await store_correlation("T1:C1:11.22", _CALLBACK, "int-10", _deadline())

    await release_question("int-9")

    held = await slack_thread_correlation_store.get_correlation("T1:C1:11.22")
    assert held is not None
    assert held.interaction_id == "int-10"


async def test_the_form_ports_release_takes_the_views_too(fake_redis):
    await _reserve(_question())
    await open_view(_view())

    await slack_form_correlation_store.release_correlation("int-9")

    assert fake_redis.store == {}


# -- the Events-API delivery guard -----------------------------------------------


async def test_a_claimed_event_is_in_flight_then_done_for_the_dedupe_window(fake_redis):
    claim = await claim_delivery("Ev1")
    assert claim is not None
    with pytest.raises(DeliveryInFlightError):
        await claim_delivery("Ev1")
    async with settle_delivery(claim):
        pass
    assert fake_redis.store["channel:slack:event:Ev1"] == "done"
    assert fake_redis.ttls["channel:slack:event:Ev1"] == 172_800
    assert await claim_delivery("Ev1") is None


async def test_a_failed_event_releases_its_claim_for_the_retry(fake_redis):
    claim = await claim_delivery("Ev1")
    assert claim is not None
    with pytest.raises(RuntimeError):
        async with settle_delivery(claim):
            raise RuntimeError("handling failed")
    assert await claim_delivery("Ev1") is not None


async def test_missing_redis_url_fails_loudly_through_the_kit_client(stub_app, monkeypatch: pytest.MonkeyPatch):
    # Every record reaches Redis through the kit client, which refuses an unset URL and names the
    # channel's own setting.
    from tai42_kit.clients import client_ctx
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_SLACK_REDIS_URL")
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    reset_all_settings()
    monkeypatch.setattr(stub_app.clients, "client_ctx", client_ctx)

    for call in (
        slack_thread_correlation_store.set_correlation("11.22", _corr(), ttl_seconds=60),
        slack_thread_correlation_store.get_correlation("11.22"),
        slack_thread_correlation_store.release_correlation("11.22"),
        slack_form_correlation_store.get_correlation("int-9"),
        slack_form_correlation_store.release_correlation("int-9"),
        store_correlation("11.22", _CALLBACK, "int-9", _deadline()),
        _reserve(_question()),
        complete_question("int-9", conversation="C1", thread_key="T1:C1:11.22"),
        get_question("int-9"),
        open_view(_view()),
        get_view("V1"),
        save_view(_view()),
        mark_waiting("V1"),
        release_question("int-9"),
        claim_delivery("Ev1"),
    ):
        with pytest.raises(NotConfiguredError, match="CHANNEL_SLACK_REDIS_URL"):
            await call


async def test_specific_redis_url_configures_the_store(fake_redis):
    # The store URL is set by slack_env — a store call goes through, no config error.
    assert await slack_thread_correlation_store.get_correlation("nope") is None


async def test_default_namespace_redis_url_configures_the_store(fake_redis, stub_app, monkeypatch: pytest.MonkeyPatch):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_SLACK_REDIS_URL")
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://shared:6379/0")
    reset_all_settings()
    urls: list[str] = []
    stub_ctx = stub_app.clients.client_ctx

    def recording_ctx(client_cls: type, settings: Any = None, **kwargs: Any) -> Any:
        urls.append(settings.client_kwargs()["url"])
        return stub_ctx(client_cls, settings, **kwargs)

    monkeypatch.setattr(stub_app.clients, "client_ctx", recording_ctx)

    # The resolved setting falls back to the default namespace.
    assert await slack_thread_correlation_store.get_correlation("nope") is None
    assert urls == ["redis://shared:6379/0"]
